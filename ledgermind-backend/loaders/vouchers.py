"""
Vouchers Loader — Upserts voucher headers and explodes line items.

For each voucher:
  1. Upsert the voucher header into `vouchers`
  2. DELETE existing child entries (idempotent reload)
  3. INSERT exploded ledger entries into `voucher_ledger_entries`
  4. INSERT exploded inventory entries into `voucher_inventory_entries`
  5. Resolve ledger_id and stock_item_id FKs by name lookup
"""

import json
import logging
from datetime import datetime, date
from typing import Any

from .base import BaseLoader


logger = logging.getLogger("ledgermind.loader.vouchers")


class VouchersLoader(BaseLoader):
    """Loads voucher headers and exploded line items into PostgreSQL."""

    # ── Public API ────────────────────────────────────────────────────

    def load_vouchers(
        self,
        company_id: int,
        vouchers: list[dict],
        features: dict[str, bool] | None = None,
    ) -> dict[str, int]:
        """
        Load all vouchers with their ledger and inventory entries.
        Conditionally explodes godown allocations and cost centre allocations
        based on the company's feature profile.

        Args:
            company_id: The company ID in our database.
            vouchers: List of voucher dicts from VouchersExtractor.
            features: Feature profile for conditional processing.

        Returns:
            Stats dict with counts for all entry types.
        """
        if features is None:
            features = {}

        stats = {
            "inserted": 0,
            "updated": 0,
            "skipped": 0,
            "ledger_entries": 0,
            "inventory_entries": 0,
            "godown_allocations": 0,
            "cost_centre_allocations": 0,
        }

        for record in vouchers:
            guid = record.get("GUID", record.get("guid", ""))
            if not guid:
                stats["skipped"] += 1
                continue

            try:
                result = self._upsert_voucher_with_entries(
                    company_id, guid, record, features
                )
                stats[result["action"]] += 1
                stats["ledger_entries"] += result["ledger_entries"]
                stats["inventory_entries"] += result["inventory_entries"]
                stats["godown_allocations"] += result.get("godown_allocations", 0)
                stats["cost_centre_allocations"] += result.get("cost_centre_allocations", 0)
            except Exception as e:
                logger.error(
                    f"Failed to load voucher {guid}: {e}"
                )
                stats["skipped"] += 1

        # Resolve FKs after all vouchers loaded
        self._resolve_voucher_fks(company_id, features)

        logger.info(
            f"  Vouchers: {stats['inserted']} inserted, {stats['updated']} updated, "
            f"{stats['skipped']} skipped"
        )
        logger.info(
            f"  Line items: {stats['ledger_entries']} ledger entries, "
            f"{stats['inventory_entries']} inventory entries"
        )
        if stats["godown_allocations"] > 0:
            logger.info(f"  Godown allocations: {stats['godown_allocations']}")
        if stats["cost_centre_allocations"] > 0:
            logger.info(f"  Cost centre allocations: {stats['cost_centre_allocations']}")

        return stats

    # ── Internal ──────────────────────────────────────────────────────

    def _upsert_voucher_with_entries(
        self, company_id: int, guid: str, record: dict,
        features: dict[str, bool] | None = None,
    ) -> dict:
        """
        Upsert a single voucher and its child entries atomically.
        Conditionally explodes godown allocations and cost centre allocations.

        Returns:
            {"action": "inserted"|"updated"|"skipped",
             "ledger_entries": N, "inventory_entries": N,
             "godown_allocations": N, "cost_centre_allocations": N}
        """
        if features is None:
            features = {}

        alterid = self.safe_int(record.get("ALTERID", record.get("alterid")))
        voucher_date = self._parse_date(
            record.get("DATE", record.get("date", ""))
        )

        # Calculate total amount from ledger entries
        ledger_entries = record.get(
            "ALLLEDGERENTRIES_LIST",
            record.get("ALLLEDGERENTRIES.LIST", [])
        )
        if not isinstance(ledger_entries, list):
            ledger_entries = []

        inventory_entries = record.get(
            "ALLINVENTORYENTRIES_LIST",
            record.get("ALLINVENTORYENTRIES.LIST", [])
        )
        if not isinstance(inventory_entries, list):
            inventory_entries = []

        # Total amount = sum of positive (debit) amounts
        total_amount = sum(
            self.safe_numeric(e.get("AMOUNT", 0))
            for e in ledger_entries
            if self.safe_numeric(e.get("AMOUNT", 0)) > 0
        )

        with self.get_cursor() as cur:
            # 1. Upsert voucher header
            cur.execute(
                """
                INSERT INTO vouchers (
                    company_id, tally_guid, tally_alterid, voucher_number,
                    voucher_type, date, party_ledger_name, narration,
                    reference, is_cancelled, is_optional, total_amount, raw_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tally_guid) DO UPDATE
                    SET tally_alterid = EXCLUDED.tally_alterid,
                        voucher_number = EXCLUDED.voucher_number,
                        voucher_type = EXCLUDED.voucher_type,
                        date = EXCLUDED.date,
                        party_ledger_name = EXCLUDED.party_ledger_name,
                        narration = EXCLUDED.narration,
                        reference = EXCLUDED.reference,
                        is_cancelled = EXCLUDED.is_cancelled,
                        is_optional = EXCLUDED.is_optional,
                        total_amount = EXCLUDED.total_amount,
                        raw_json = EXCLUDED.raw_json,
                        synced_at = NOW()
                    WHERE EXCLUDED.tally_alterid > vouchers.tally_alterid
                        OR vouchers.tally_alterid IS NULL
                RETURNING id, (xmax = 0) AS is_insert
                """,
                (
                    company_id,
                    guid,
                    alterid,
                    record.get("VOUCHERNUMBER", record.get("voucher_number")),
                    record.get("VOUCHERTYPENAME", record.get("voucher_type", "Unknown")),
                    voucher_date,
                    record.get("PARTYLEDGERNAME", record.get("party_ledger_name")),
                    record.get("NARRATION", record.get("narration")),
                    record.get("REFERENCE", record.get("reference")),
                    record.get("ISCANCELLED", record.get("is_cancelled", False)),
                    record.get("ISOPTIONAL", record.get("is_optional", False)),
                    total_amount,
                    self.to_jsonb(record),
                ),
            )

            row = cur.fetchone()
            if row is None:
                # AlterID guard prevented update — record is unchanged
                return {
                    "action": "skipped",
                    "ledger_entries": 0,
                    "inventory_entries": 0,
                    "godown_allocations": 0,
                    "cost_centre_allocations": 0,
                }

            voucher_id = row[0]
            is_insert = row[1]

            # 2. Delete existing child entries (CASCADE handles allocations too)
            if not is_insert:
                cur.execute(
                    "DELETE FROM voucher_ledger_entries WHERE voucher_id = %s",
                    (voucher_id,),
                )
                cur.execute(
                    "DELETE FROM voucher_inventory_entries WHERE voucher_id = %s",
                    (voucher_id,),
                )

            # 3. Insert ledger entries + cost centre allocations
            le_count = 0
            cca_count = 0
            for entry in ledger_entries:
                ledger_name = entry.get("LEDGERNAME", entry.get("ledger_name", ""))
                amount = self.safe_numeric(entry.get("AMOUNT", entry.get("amount", 0)))

                if not ledger_name:
                    continue

                cur.execute(
                    """
                    INSERT INTO voucher_ledger_entries (
                        voucher_id, ledger_name, amount, raw_json
                    ) VALUES (%s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        voucher_id,
                        ledger_name,
                        amount,
                        self.to_jsonb(entry),
                    ),
                )
                le_row = cur.fetchone()
                le_id = le_row[0] if le_row else None
                le_count += 1

                # Explode cost centre allocations if feature is active
                if le_id and features.get("is_cost_centres_active", False):
                    cc_allocs = self._cost_centre_allocations(entry)

                    for alloc in cc_allocs:
                        cc_name = alloc.get("NAME", alloc.get("name", ""))
                        if not cc_name:
                            continue

                        cur.execute(
                            """
                            INSERT INTO cost_centre_allocations (
                                ledger_entry_id, cost_centre_name, amount, raw_json
                            ) VALUES (%s, %s, %s, %s)
                            """,
                            (
                                le_id,
                                cc_name,
                                self.safe_numeric(alloc.get("AMOUNT", alloc.get("amount")), None),
                                self.to_jsonb(alloc),
                            ),
                        )
                        cca_count += 1

            # 4. Insert inventory entries + godown allocations
            ie_count = 0
            ga_count = 0
            for entry in inventory_entries:
                stock_name = entry.get(
                    "STOCKITEMNAME", entry.get("stock_item_name", "")
                )
                if not stock_name:
                    continue

                cur.execute(
                    """
                    INSERT INTO voucher_inventory_entries (
                        voucher_id, stock_item_name, rate,
                        actual_qty, billed_qty, amount, raw_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        voucher_id,
                        stock_name,
                        self.safe_numeric(entry.get("RATE", entry.get("rate")), None),
                        entry.get("ACTUALQTY", entry.get("actual_qty")),
                        entry.get("BILLEDQTY", entry.get("billed_qty")),
                        self.safe_numeric(entry.get("AMOUNT", entry.get("amount")), None),
                        self.to_jsonb(entry),
                    ),
                )
                ie_row = cur.fetchone()
                ie_id = ie_row[0] if ie_row else None
                ie_count += 1

                # Explode godown allocations if feature is active
                if ie_id and features.get("is_multi_godown_active", False):
                    gd_allocs = entry.get(
                        "BATCHALLOCATIONS_LIST",
                        entry.get("BATCHALLOCATIONS.LIST", [])
                    )
                    if not isinstance(gd_allocs, list):
                        gd_allocs = [gd_allocs] if gd_allocs else []

                    for alloc in gd_allocs:
                        gd_name = alloc.get("GODOWNNAME", alloc.get("godown_name", ""))
                        if not gd_name:
                            continue

                        cur.execute(
                            """
                            INSERT INTO godown_allocations (
                                inventory_entry_id, godown_name, rate, amount,
                                actual_qty, billed_qty, raw_json
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                ie_id,
                                gd_name,
                                self.safe_numeric(alloc.get("RATE", alloc.get("rate")), None),
                                self.safe_numeric(alloc.get("AMOUNT", alloc.get("amount")), None),
                                alloc.get("ACTUALQTY", alloc.get("actual_qty")),
                                alloc.get("BILLEDQTY", alloc.get("billed_qty")),
                                self.to_jsonb(alloc),
                            ),
                        )
                        ga_count += 1

        action = "inserted" if is_insert else "updated"
        return {
            "action": action,
            "ledger_entries": le_count,
            "inventory_entries": ie_count,
            "godown_allocations": ga_count,
            "cost_centre_allocations": cca_count,
        }

    def _resolve_voucher_fks(
        self, company_id: int, features: dict[str, bool] | None = None
    ) -> None:
        """Resolve FKs on voucher-related tables after all vouchers are loaded."""
        if features is None:
            features = {}

        logger.info("  Resolving voucher FKs...")

        with self.get_cursor() as cur:
            # Vouchers → party ledger (ALWAYS)
            cur.execute(
                """
                UPDATE vouchers v
                SET party_ledger_id = l.id
                FROM ledgers l
                WHERE v.party_ledger_name = l.name
                  AND v.company_id = l.company_id
                  AND v.company_id = %s
                  AND v.party_ledger_id IS DISTINCT FROM l.id
                  AND v.party_ledger_name IS NOT NULL
                """,
                (company_id,),
            )
            logger.debug(f"    Vouchers → Party Ledger FK: {cur.rowcount} resolved")

            # Voucher ledger entries → ledgers (ALWAYS)
            cur.execute(
                """
                UPDATE voucher_ledger_entries vle
                SET ledger_id = l.id
                FROM ledgers l, vouchers v
                WHERE v.id = vle.voucher_id
                  AND vle.ledger_name = l.name
                  AND v.company_id = l.company_id
                  AND v.company_id = %s
                  AND vle.ledger_id IS DISTINCT FROM l.id
                """,
                (company_id,),
            )
            logger.debug(
                f"    Ledger Entries → Ledgers FK: {cur.rowcount} resolved"
            )

            # Voucher inventory entries → stock items
            cur.execute(
                """
                UPDATE voucher_inventory_entries vie
                SET stock_item_id = si.id
                FROM stock_items si, vouchers v
                WHERE v.id = vie.voucher_id
                  AND vie.stock_item_name = si.name
                  AND v.company_id = si.company_id
                  AND v.company_id = %s
                  AND vie.stock_item_id IS DISTINCT FROM si.id
                """,
                (company_id,),
            )
            logger.debug(
                f"    Inventory Entries → Stock Items FK: {cur.rowcount} resolved"
            )

            # Godown allocations → godowns (conditional)
            if features.get("is_multi_godown_active", False):
                cur.execute(
                    """
                    UPDATE godown_allocations ga
                    SET godown_id = g.id
                    FROM godowns g, voucher_inventory_entries vie, vouchers v
                    WHERE vie.id = ga.inventory_entry_id
                      AND v.id = vie.voucher_id
                      AND ga.godown_name = g.name
                      AND v.company_id = g.company_id
                      AND v.company_id = %s
                      AND ga.godown_id IS DISTINCT FROM g.id
                    """,
                    (company_id,),
                )
                logger.debug(
                    f"    Godown Allocations → Godowns FK: {cur.rowcount} resolved"
                )

            # Cost centre allocations → cost centres (conditional)
            if features.get("is_cost_centres_active", False):
                cur.execute(
                    """
                    UPDATE cost_centre_allocations cca
                    SET cost_centre_id = cc.id
                    FROM cost_centres cc, voucher_ledger_entries vle, vouchers v
                    WHERE vle.id = cca.ledger_entry_id
                      AND v.id = vle.voucher_id
                      AND cca.cost_centre_name = cc.name
                      AND v.company_id = cc.company_id
                      AND v.company_id = %s
                      AND cca.cost_centre_id IS DISTINCT FROM cc.id
                    """,
                    (company_id,),
                )
                logger.debug(
                    f"    Cost Centre Allocations → Cost Centres FK: {cur.rowcount} resolved"
                )

        logger.info("  ✅ Voucher FK resolution complete")

    # ── Utilities ─────────────────────────────────────────────────────

    @staticmethod
    def _as_list(value: Any) -> list:
        if isinstance(value, list):
            return value
        return [value] if isinstance(value, dict) else []

    @classmethod
    def _cost_centre_allocations(cls, entry: dict) -> list[dict]:
        """
        Collect cost centre allocations for a ledger entry.

        Tally nests them under a cost category:
            ALLLEDGERENTRIES.LIST → CATEGORYALLOCATIONS.LIST → COSTCENTREALLOCATIONS.LIST
        Older exports may place them directly on the entry; accept both.
        """
        allocs = cls._as_list(entry.get("COSTCENTREALLOCATIONS.LIST"))
        for category in cls._as_list(entry.get("CATEGORYALLOCATIONS.LIST")):
            allocs += cls._as_list(category.get("COSTCENTREALLOCATIONS.LIST"))
        return allocs

    @staticmethod
    def _parse_date(date_str: str) -> date | None:
        """
        Parse Tally date formats: "20260401" or "2026-04-01".
        Returns None on failure.
        """
        if not date_str:
            return None

        for fmt in ("%Y%m%d", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(str(date_str).strip(), fmt).date()
            except ValueError:
                continue

        logger.warning(f"Could not parse date: {date_str}")
        return None
