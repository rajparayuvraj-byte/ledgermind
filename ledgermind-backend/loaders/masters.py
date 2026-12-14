"""
Masters Loader — Upserts accounting & inventory master data into PostgreSQL.

Handles FK resolution in the correct dependency order:
  Core:     groups, ledgers (always)
  Inventory: units, stock_groups, stock_items (if inventory active)
  Godowns:  godowns (if multi-godown active)
  Batches:  batches (if batches active, depends on stock_items + godowns)
  Cost Centres: cost_centres (if cost centres active)
"""

import json
import logging
from datetime import datetime, date
from typing import Any

from .base import BaseLoader


logger = logging.getLogger("ledgermind.loader.masters")


class MastersLoader(BaseLoader):
    """Loads all master entities with FK-aware upsert logic."""

    # ── Feature Profile Management ────────────────────────────────────

    def save_feature_profile(
        self, company_id: int, features: dict[str, bool]
    ) -> None:
        """
        Save the discovered feature profile for a company.
        Upserts into company_feature_profiles.
        """
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO company_feature_profiles (
                    company_id, is_inventory_active, is_multi_godown_active,
                    is_batches_active, is_cost_centres_active
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (company_id) DO UPDATE
                    SET is_inventory_active = EXCLUDED.is_inventory_active,
                        is_multi_godown_active = EXCLUDED.is_multi_godown_active,
                        is_batches_active = EXCLUDED.is_batches_active,
                        is_cost_centres_active = EXCLUDED.is_cost_centres_active,
                        discovered_at = NOW()
                """,
                (
                    company_id,
                    features.get("is_inventory_active", False),
                    features.get("is_multi_godown_active", False),
                    features.get("is_batches_active", False),
                    features.get("is_cost_centres_active", False),
                ),
            )
        logger.info("  Feature profile saved to database")

    def get_feature_profile(self, company_id: int) -> dict[str, bool] | None:
        """Load a previously saved feature profile. Returns None if not found."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                SELECT is_inventory_active, is_multi_godown_active,
                       is_batches_active, is_cost_centres_active
                FROM company_feature_profiles
                WHERE company_id = %s
                """,
                (company_id,),
            )
            row = cur.fetchone()
            if row:
                return {
                    "is_inventory_active": row[0],
                    "is_multi_godown_active": row[1],
                    "is_batches_active": row[2],
                    "is_cost_centres_active": row[3],
                }
        return None

    _DELETABLE = {"groups", "ledgers", "units", "stock_groups", "stock_items",
                  "godowns", "cost_centres"}

    def delete_missing_masters(self, company_id: int, table: str, tally_guids: set[str]) -> int:
        """
        Delete masters Tally no longer has. Rows referencing them keep their
        name and lose only the resolved id (FKs are ON DELETE SET NULL).
        Skipped when Tally returned no GUIDs at all, so an empty or failed
        response can never wipe a table.
        """
        if table not in self._DELETABLE:
            raise ValueError(f"not a deletable master table: {table}")
        if not tally_guids:
            return 0
        with self.get_cursor() as cur:
            cur.execute(
                f"DELETE FROM {table} WHERE company_id = %s AND NOT (tally_guid = ANY(%s))",
                (company_id, list(tally_guids)),
            )
            return cur.rowcount

    def refresh_ledger_balances(self, company_id: int, ledgers: list[dict]) -> int:
        """Overwrite closing balances regardless of ALTERID (they change without one)."""
        from psycopg2.extras import execute_values

        rows = [(company_id, l.get("NAME"), self.safe_numeric(l.get("CLOSINGBALANCE")))
                for l in ledgers if l.get("NAME")]
        if not rows:
            return 0
        with self.get_cursor() as cur:
            execute_values(
                cur,
                """
                UPDATE ledgers l SET closing_balance = v.closing::numeric
                FROM (VALUES %s) AS v(company_id, name, closing)
                WHERE l.company_id = v.company_id AND l.name = v.name
                  AND l.closing_balance IS DISTINCT FROM v.closing::numeric
                """,
                rows,
            )
            return cur.rowcount

    def create_dynamic_indexes(self, features: dict[str, bool]) -> None:
        """
        Create targeted indexes only when the corresponding feature is active.
        Zero overhead for simple companies — indexes are never created if not needed.
        """
        with self.get_cursor() as cur:
            if features.get("is_multi_godown_active", False):
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ga_godown_name "
                    "ON godown_allocations(godown_name)"
                )
                logger.info("  📇 Created godown allocation indexes")

            if features.get("is_cost_centres_active", False):
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cca_cc_name "
                    "ON cost_centre_allocations(cost_centre_name)"
                )
                logger.info("  📇 Created cost centre allocation indexes")

            if features.get("is_batches_active", False):
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_batches_name "
                    "ON batches(company_id, name)"
                )
                logger.info("  📇 Created batch indexes")

    # ── Public API ────────────────────────────────────────────────────

    def load_all_masters(
        self,
        company_id: int,
        masters_data: dict[str, list[dict]],
        features: dict[str, bool] | None = None,
    ) -> dict[str, dict[str, int]]:
        """
        Load all master entities in FK-dependency order.
        Only loads entities that were actually extracted (non-empty lists).

        Args:
            company_id: The company ID in our database.
            masters_data: Dict from MastersExtractor.fetch_all_masters()
            features: Feature profile for conditional processing.

        Returns:
            Dict mapping entity name to stats: {"inserted": N, "updated": N, "skipped": N}
        """
        if features is None:
            features = {
                "is_inventory_active": True,
                "is_multi_godown_active": True,
                "is_batches_active": True,
                "is_cost_centres_active": True,
            }

        results = {}

        # 1. Groups (always — accounting core)
        results["groups"] = self.load_groups(company_id, masters_data.get("groups", []))

        # 2. Ledgers (always — FK → groups)
        results["ledgers"] = self.load_ledgers(company_id, masters_data.get("ledgers", []))

        # 3-5. Inventory entities (conditional)
        if features.get("is_inventory_active", False):
            results["units"] = self.load_units(company_id, masters_data.get("units", []))
            results["stock_groups"] = self.load_stock_groups(
                company_id, masters_data.get("stock_groups", [])
            )
            results["stock_items"] = self.load_stock_items(
                company_id, masters_data.get("stock_items", [])
            )

        # 6. Godowns (conditional — load before batches since batches FK → godowns)
        if features.get("is_multi_godown_active", False):
            results["godowns"] = self.load_godowns(
                company_id, masters_data.get("godowns", [])
            )

        # 7. Cost Centres (conditional)
        if features.get("is_cost_centres_active", False):
            results["cost_centres"] = self.load_cost_centres(
                company_id, masters_data.get("cost_centres", [])
            )

        # 8. Batches (conditional — FK → stock_items, godowns)
        if features.get("is_batches_active", False):
            results["batches"] = self.load_batches(
                company_id, masters_data.get("batches", [])
            )

        # FK resolution passes
        self._resolve_all_fks(company_id, features)

        # Create dynamic indexes for active features
        self.create_dynamic_indexes(features)

        # Refresh materialized views for flattened hierarchy queries
        self._refresh_hierarchy_views()

        return results

    # ── Individual Entity Loaders ─────────────────────────────────────

    def load_units(self, company_id: int, units: list[dict]) -> dict[str, int]:
        """Upsert units into the units table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in units:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_unit(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Units: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def load_groups(self, company_id: int, groups: list[dict]) -> dict[str, int]:
        """Upsert groups into the groups table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in groups:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_group(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Groups: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def load_stock_groups(
        self, company_id: int, stock_groups: list[dict]
    ) -> dict[str, int]:
        """Upsert stock groups into the stock_groups table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in stock_groups:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_stock_group(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Stock Groups: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def load_ledgers(self, company_id: int, ledgers: list[dict]) -> dict[str, int]:
        """Upsert ledgers into the ledgers table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in ledgers:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_ledger(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Ledgers: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def load_stock_items(
        self, company_id: int, stock_items: list[dict]
    ) -> dict[str, int]:
        """Upsert stock items into the stock_items table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in stock_items:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_stock_item(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Stock Items: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    # ── Upsert Implementations ───────────────────────────────────────

    def _upsert_unit(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single unit. Returns 'inserted', 'updated', or 'skipped'."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO units (
                    company_id, tally_guid, tally_alterid, name, formal_name,
                    is_compound, first_unit, conversion, second_unit,
                    decimal_places, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        formal_name = EXCLUDED.formal_name,
                        is_compound = EXCLUDED.is_compound,
                        first_unit = EXCLUDED.first_unit,
                        conversion = EXCLUDED.conversion,
                        second_unit = EXCLUDED.second_unit,
                        decimal_places = EXCLUDED.decimal_places,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > units.tally_alterid
                        OR units.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    record.get("FORMALNAME", record.get("formal_name")),
                    record.get("IS_COMPOUND", False),
                    record.get("FIRST_UNIT", record.get("first_unit")),
                    self.safe_numeric(record.get("CONVERSION", record.get("conversion")), None),
                    record.get("SECOND_UNIT", record.get("second_unit")),
                    self.safe_int(record.get("DECIMALPLACES", record.get("decimal_places")), 0),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    def _upsert_group(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single accounting group."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO groups (
                    company_id, tally_guid, tally_alterid, name, parent_name,
                    is_revenue, is_addable, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        parent_name = EXCLUDED.parent_name,
                        is_revenue = EXCLUDED.is_revenue,
                        is_addable = EXCLUDED.is_addable,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > groups.tally_alterid
                        OR groups.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    self.clean_name(record.get("PARENT", record.get("parent"))),
                    record.get("ISREVENUE", record.get("is_revenue", False)),
                    record.get("ISADDABLE", record.get("is_addable", True)),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    def _upsert_stock_group(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single stock group."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO stock_groups (
                    company_id, tally_guid, tally_alterid, name, parent_name, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        parent_name = EXCLUDED.parent_name,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > stock_groups.tally_alterid
                        OR stock_groups.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    self.clean_name(record.get("PARENT", record.get("parent"))),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    def _upsert_ledger(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single accounting ledger."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO ledgers (
                    company_id, tally_guid, tally_alterid, name, parent_name,
                    opening_balance, closing_balance, country_name,
                    ledger_state, gst_in, credit_period, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        parent_name = EXCLUDED.parent_name,
                        opening_balance = EXCLUDED.opening_balance,
                        closing_balance = EXCLUDED.closing_balance,
                        country_name = EXCLUDED.country_name,
                        ledger_state = EXCLUDED.ledger_state,
                        gst_in = EXCLUDED.gst_in,
                        credit_period = EXCLUDED.credit_period,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > ledgers.tally_alterid
                        OR ledgers.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    self.clean_name(record.get("PARENT", record.get("parent"))),
                    self.safe_numeric(record.get("OPENINGBALANCE", record.get("opening_balance"))),
                    self.safe_numeric(record.get("CLOSINGBALANCE", record.get("closing_balance"))),
                    record.get("COUNTRYNAME", record.get("country_name")),
                    record.get("LEDGERSTATE", record.get("ledger_state")),
                    record.get("GSTIN", record.get("gst_in")),
                    self.safe_int(record.get("CREDITPERIOD", record.get("credit_period")), None),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    def _upsert_stock_item(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single stock item."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO stock_items (
                    company_id, tally_guid, tally_alterid, name, parent_name,
                    base_units, opening_balance, opening_rate, opening_value,
                    gst_applicable, hsn_code, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        parent_name = EXCLUDED.parent_name,
                        base_units = EXCLUDED.base_units,
                        opening_balance = EXCLUDED.opening_balance,
                        opening_rate = EXCLUDED.opening_rate,
                        opening_value = EXCLUDED.opening_value,
                        gst_applicable = EXCLUDED.gst_applicable,
                        hsn_code = EXCLUDED.hsn_code,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > stock_items.tally_alterid
                        OR stock_items.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    self.clean_name(record.get("PARENT", record.get("parent"))),
                    record.get("BASEUNITS", record.get("base_units")),
                    self.safe_numeric(record.get("OPENINGBALANCE", record.get("opening_balance"))),
                    self.safe_numeric(record.get("OPENINGRATE", record.get("opening_rate"))),
                    self.safe_numeric(record.get("OPENINGVALUE", record.get("opening_value"))),
                    record.get("GSTAPPLICABLE", record.get("gst_applicable")),
                    record.get("HSNCODE", record.get("hsn_code")),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    # ── Feature-Conditional Entity Loaders ────────────────────────────

    def load_godowns(self, company_id: int, godowns: list[dict]) -> dict[str, int]:
        """Upsert godowns into the godowns table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in godowns:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_godown(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Godowns: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def load_cost_centres(
        self, company_id: int, cost_centres: list[dict]
    ) -> dict[str, int]:
        """Upsert cost centres into the cost_centres table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in cost_centres:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_cost_centre(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Cost Centres: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def load_batches(self, company_id: int, batches: list[dict]) -> dict[str, int]:
        """Upsert batches into the batches table."""
        stats = {"inserted": 0, "updated": 0, "skipped": 0}

        for record in batches:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
            result = self._upsert_batch(company_id, guid, alterid, record)
            stats[result] += 1

        logger.info(
            f"  Batches: {stats['inserted']} inserted, "
            f"{stats['updated']} updated, {stats['skipped']} skipped"
        )
        return stats

    def _upsert_godown(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single godown."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO godowns (
                    company_id, tally_guid, tally_alterid, name, parent_name,
                    has_sub_godowns, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        parent_name = EXCLUDED.parent_name,
                        has_sub_godowns = EXCLUDED.has_sub_godowns,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > godowns.tally_alterid
                        OR godowns.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    self.clean_name(record.get("PARENT", record.get("parent"))),
                    record.get("HASSUBGODOWNS", record.get("has_sub_godowns", False)),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    def _upsert_cost_centre(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single cost centre."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO cost_centres (
                    company_id, tally_guid, tally_alterid, name, parent_name,
                    category, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        parent_name = EXCLUDED.parent_name,
                        category = EXCLUDED.category,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > cost_centres.tally_alterid
                        OR cost_centres.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    self.clean_name(record.get("PARENT", record.get("parent"))),
                    record.get("CATEGORY", record.get("category")),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    def _upsert_batch(
        self, company_id: int, guid: str, alterid: int, record: dict
    ) -> str:
        """Upsert a single batch."""
        mfg_date = self._parse_date_safe(record.get("MFGDATE", record.get("mfg_date")))
        expiry_date = self._parse_date_safe(record.get("EXPIRYDATE", record.get("expiry_date")))

        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO batches (
                    company_id, tally_guid, tally_alterid, name,
                    stock_item_name, godown_name,
                    mfg_date, expiry_date,
                    opening_balance, opening_rate, opening_value, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        name = EXCLUDED.name,
                        stock_item_name = EXCLUDED.stock_item_name,
                        godown_name = EXCLUDED.godown_name,
                        mfg_date = EXCLUDED.mfg_date,
                        expiry_date = EXCLUDED.expiry_date,
                        opening_balance = EXCLUDED.opening_balance,
                        opening_rate = EXCLUDED.opening_rate,
                        opening_value = EXCLUDED.opening_value,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > batches.tally_alterid
                        OR batches.tally_alterid IS NULL
                RETURNING (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("NAME", record.get("name", "")),
                    record.get("STOCKITEMNAME", record.get("stock_item_name")),
                    record.get("GODOWNNAME", record.get("godown_name")),
                    mfg_date,
                    expiry_date,
                    self.safe_numeric(record.get("OPENINGBALANCE", record.get("opening_balance"))),
                    self.safe_numeric(record.get("OPENINGRATE", record.get("opening_rate"))),
                    self.safe_numeric(record.get("OPENINGVALUE", record.get("opening_value"))),
                    self.to_jsonb(record),
                ),
            )
            row = cur.fetchone()
            if row is None:
                return "skipped"
            return "inserted" if row[0] else "updated"

    @staticmethod
    def _parse_date_safe(date_str) -> date | None:
        """Parse a Tally date string, returning None on failure."""
        if not date_str:
            return None
        from datetime import datetime as dt
        for fmt in ("%Y%m%d", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                return dt.strptime(str(date_str).strip(), fmt).date()
            except ValueError:
                continue
        return None

    # ── FK Resolution ─────────────────────────────────────────────────

    def _resolve_all_fks(
        self, company_id: int, features: dict[str, bool] | None = None
    ) -> None:
        """
        Resolve all foreign keys by name-matching after all masters are loaded.
        Conditionally resolves FKs for feature-gated entities.
        """
        if features is None:
            features = {}

        logger.info("  Resolving foreign keys...")

        with self.get_cursor() as cur:
            # Groups → parent group (self-referencing) — ALWAYS
            cur.execute(
                """
                UPDATE groups g
                SET parent_id = p.id
                FROM groups p
                WHERE g.parent_name = p.name
                  AND g.company_id = p.company_id
                  AND g.company_id = %s
                  AND g.parent_id IS DISTINCT FROM p.id
                  AND g.parent_name IS NOT NULL
                """,
                (company_id,),
            )
            logger.debug(f"    Groups parent FK: {cur.rowcount} resolved")

            # Ledgers → groups — ALWAYS
            cur.execute(
                """
                UPDATE ledgers l
                SET group_id = g.id
                FROM groups g
                WHERE l.parent_name = g.name
                  AND l.company_id = g.company_id
                  AND l.company_id = %s
                  AND l.group_id IS DISTINCT FROM g.id
                  AND l.parent_name IS NOT NULL
                """,
                (company_id,),
            )
            logger.debug(f"    Ledgers → Groups FK: {cur.rowcount} resolved")

            # Stock Groups → parent stock group (self-referencing)
            if features.get("is_inventory_active", True):
                cur.execute(
                    """
                    UPDATE stock_groups sg
                    SET parent_id = p.id
                    FROM stock_groups p
                    WHERE sg.parent_name = p.name
                      AND sg.company_id = p.company_id
                      AND sg.company_id = %s
                      AND sg.parent_id IS DISTINCT FROM p.id
                      AND sg.parent_name IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Stock Groups parent FK: {cur.rowcount} resolved")

                # Stock Items → stock groups
                cur.execute(
                    """
                    UPDATE stock_items si
                    SET stock_group_id = sg.id
                    FROM stock_groups sg
                    WHERE si.parent_name = sg.name
                      AND si.company_id = sg.company_id
                      AND si.company_id = %s
                      AND si.stock_group_id IS DISTINCT FROM sg.id
                      AND si.parent_name IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Stock Items → Stock Groups FK: {cur.rowcount} resolved")

                # Stock Items → units
                cur.execute(
                    """
                    UPDATE stock_items si
                    SET unit_id = u.id
                    FROM units u
                    WHERE si.base_units = u.name
                      AND si.company_id = u.company_id
                      AND si.company_id = %s
                      AND si.unit_id IS DISTINCT FROM u.id
                      AND si.base_units IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Stock Items → Units FK: {cur.rowcount} resolved")

            # Godowns → parent godown (self-referencing)
            if features.get("is_multi_godown_active", False):
                cur.execute(
                    """
                    UPDATE godowns g
                    SET parent_id = p.id
                    FROM godowns p
                    WHERE g.parent_name = p.name
                      AND g.company_id = p.company_id
                      AND g.company_id = %s
                      AND g.parent_id IS DISTINCT FROM p.id
                      AND g.parent_name IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Godowns parent FK: {cur.rowcount} resolved")

            # Cost Centres → parent cost centre (self-referencing)
            if features.get("is_cost_centres_active", False):
                cur.execute(
                    """
                    UPDATE cost_centres cc
                    SET parent_id = p.id
                    FROM cost_centres p
                    WHERE cc.parent_name = p.name
                      AND cc.company_id = p.company_id
                      AND cc.company_id = %s
                      AND cc.parent_id IS DISTINCT FROM p.id
                      AND cc.parent_name IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Cost Centres parent FK: {cur.rowcount} resolved")

            # Batches → stock items + godowns
            if features.get("is_batches_active", False):
                cur.execute(
                    """
                    UPDATE batches b
                    SET stock_item_id = si.id
                    FROM stock_items si
                    WHERE b.stock_item_name = si.name
                      AND b.company_id = si.company_id
                      AND b.company_id = %s
                      AND b.stock_item_id IS DISTINCT FROM si.id
                      AND b.stock_item_name IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Batches → Stock Items FK: {cur.rowcount} resolved")

                cur.execute(
                    """
                    UPDATE batches b
                    SET godown_id = g.id
                    FROM godowns g
                    WHERE b.godown_name = g.name
                      AND b.company_id = g.company_id
                      AND b.company_id = %s
                      AND b.godown_id IS DISTINCT FROM g.id
                      AND b.godown_name IS NOT NULL
                    """,
                    (company_id,),
                )
                logger.debug(f"    Batches → Godowns FK: {cur.rowcount} resolved")

        logger.info("  ✅ FK resolution complete")

    def _refresh_hierarchy_views(self) -> None:
        """
        Refresh materialized views that flatten group hierarchies.

        These views pre-compute the recursive parent→ancestor chain so
        downstream queries can use simple JOINs instead of recursive CTEs.

        Example after refresh:
            SELECT SUM(l.closing_balance)
            FROM ledgers l
            JOIN mv_group_ancestors ga ON l.group_id = ga.group_id
            WHERE ga.ancestor_name = 'Sundry Debtors';
        """
        logger.info("  Refreshing hierarchy materialized views...")

        with self.get_cursor() as cur:
            # Check if views exist before refreshing
            cur.execute(
                """
                SELECT matviewname FROM pg_matviews
                WHERE matviewname IN ('mv_group_ancestors', 'mv_stock_group_ancestors')
                """
            )
            existing_views = {row[0] for row in cur.fetchall()}

            if "mv_group_ancestors" in existing_views:
                cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_group_ancestors")
                logger.debug("    mv_group_ancestors refreshed")
            else:
                logger.warning("    mv_group_ancestors does not exist — run sql/003_materialized_views.sql")

            if "mv_stock_group_ancestors" in existing_views:
                cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_stock_group_ancestors")
                logger.debug("    mv_stock_group_ancestors refreshed")
            else:
                logger.warning("    mv_stock_group_ancestors does not exist — run sql/003_materialized_views.sql")

        logger.info("  ✅ Hierarchy views refreshed")
