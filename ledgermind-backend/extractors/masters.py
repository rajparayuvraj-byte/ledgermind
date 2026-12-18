"""
Masters Extractor — Fetches all accounting & inventory master data from Tally.

Uses Tally's native XML Collection export — no custom TDL required.

Covers all master entity types:
  - Accounting: Group, Ledger
  - Inventory: StockGroup, StockItem, Unit
  - Advanced:  Godown, CostCentre (+ Batches via StockItem sub-objects)
"""

import logging
from typing import Any

from .base import TallyExtractor


logger = logging.getLogger("ledgermind.extractor.masters")


class MastersExtractor(TallyExtractor):
    """Extracts all master data entities from Tally via native XML API."""

    # ── Accounting Masters ────────────────────────────────────────────

    def fetch_groups(self) -> list[dict[str, Any]]:
        """
        Fetch all accounting groups.

        XML Collection: TYPE=Group, fetches Name, Parent, GUID, ALTERID.
        """
        xml = self._build_collection_envelope(
            collection_name="AllGroups",
            entity_type="Group",
            native_methods=["Name", "Parent", "GUID", "ALTERID"],
        )
        logger.info("Extracting accounting groups...")

        response = self._post_xml(xml)
        groups = self._extract_collection(response, "GROUP")

        logger.info(f"  ✅ {len(groups)} groups extracted")
        return groups

    def fetch_ledgers(self) -> list[dict[str, Any]]:
        """
        Fetch all accounting ledgers.

        XML Collection: TYPE=Ledger, fetches core accounting fields.
        """
        xml = self._build_collection_envelope(
            collection_name="AllLedgers",
            entity_type="Ledger",
            native_methods=[
                "Name", "Parent", "OpeningBalance", "ClosingBalance",
                "CountryName", "LedgerState", "GSTIn", "CreditPeriod",
                "GUID", "ALTERID",
            ],
        )
        logger.info("Extracting accounting ledgers...")

        response = self._post_xml(xml)
        ledgers = self._extract_collection(response, "LEDGER")

        logger.info(f"  ✅ {len(ledgers)} ledgers extracted")
        return ledgers

    def fetch_ledger_balances(self) -> list[dict[str, Any]]:
        """
        Fetch every ledger's current closing balance (Name + ClosingBalance only).

        Closing balance is derived from vouchers: editing a voucher moves it
        without bumping the ledger's ALTERID. So balances are always fetched
        in full, even during an incremental sync.
        """
        min_alterid, self.min_alterid = self.min_alterid, None
        try:
            xml = self._build_collection_envelope(
                collection_name="LedgerBalances",
                entity_type="Ledger",
                native_methods=["Name", "ClosingBalance"],
            )
            response = self._post_xml(xml)
        finally:
            self.min_alterid = min_alterid
        return self._extract_collection(response, "LEDGER")

    # table name → (Tally object type, XML tag, feature flag that gates it)
    GUID_TRACKED = {
        "groups":       ("Group", "GROUP", None),
        "ledgers":      ("Ledger", "LEDGER", None),
        "units":        ("Unit", "UNIT", "is_inventory_active"),
        "stock_groups": ("StockGroup", "STOCKGROUP", "is_inventory_active"),
        "stock_items":  ("StockItem", "STOCKITEM", "is_inventory_active"),
        "godowns":      ("Godown", "GODOWN", "is_multi_godown_active"),
        "cost_centres": ("CostCentre", "COSTCENTRE", "is_cost_centres_active"),
    }

    def fetch_master_guids(self, features: dict[str, bool]) -> dict[str, set[str]]:
        """
        GUIDs of every master Tally currently holds, per table (GUID-only
        requests, no ALTERID filter). Deleting a master in Tally bumps no
        ALTERID, so this is how deletions are detected. Batches are skipped:
        they are sub-objects of stock items with no GUID of their own.
        """
        min_alterid, self.min_alterid = self.min_alterid, None
        out: dict[str, set[str]] = {}
        try:
            for table, (entity_type, tag, flag) in self.GUID_TRACKED.items():
                if flag and not features.get(flag, False):
                    continue
                xml = self._build_collection_envelope(
                    collection_name=f"{entity_type}Guids",
                    entity_type=entity_type,
                    native_methods=["GUID"],
                )
                out[table] = {
                    r.get("GUID") for r in self._extract_collection(self._post_xml(xml), tag)
                    if isinstance(r, dict) and r.get("GUID")
                }
        finally:
            self.min_alterid = min_alterid
        return out

    def fetch_ledgers_by_group(self, group_name: str) -> list[dict[str, Any]]:
        """
        Fetch ledgers belonging to a specific group.

        Uses a TDL FILTER to restrict results:
            <FILTER>GroupFilter</FILTER>
            <SYSTEM TYPE="Formulae" NAME="GroupFilter">$Parent = "Sundry Debtors"</SYSTEM>
        """
        xml = self._build_collection_envelope(
            collection_name="LedgersByGroup",
            entity_type="Ledger",
            native_methods=[
                "Name", "Parent", "OpeningBalance", "ClosingBalance",
                "GUID", "ALTERID",
            ],
            filters={"GroupFilter": f'$Parent = "{group_name}"'},
        )
        logger.info(f"Extracting ledgers for group '{group_name}'...")

        response = self._post_xml(xml)
        ledgers = self._extract_collection(response, "LEDGER")

        logger.info(f"  ✅ {len(ledgers)} ledgers in group '{group_name}'")
        return ledgers

    # ── Inventory Masters ─────────────────────────────────────────────

    def fetch_stock_groups(self) -> list[dict[str, Any]]:
        """
        Fetch all inventory stock groups.

        XML Collection: TYPE=StockGroup.
        """
        xml = self._build_collection_envelope(
            collection_name="AllStockGroups",
            entity_type="StockGroup",
            native_methods=["Name", "Parent", "GUID", "ALTERID"],
        )
        logger.info("Extracting inventory stock groups...")

        response = self._post_xml(xml)
        stock_groups = self._extract_collection(response, "STOCKGROUP")

        logger.info(f"  ✅ {len(stock_groups)} stock groups extracted")
        return stock_groups

    def fetch_stock_items(self) -> list[dict[str, Any]]:
        """
        Fetch all inventory stock items.

        XML Collection: TYPE=StockItem with batch sub-object fetch.
        """
        xml = self._build_collection_envelope(
            collection_name="AllStockItems",
            entity_type="StockItem",
            native_methods=[
                "Name", "Parent", "BaseUnits", "OpeningBalance",
                "OpeningRate", "OpeningValue", "GSTApplicable", "HSNCode",
                "GUID", "ALTERID",
            ],
            fetch_fields=["BATCHALLOCATIONS.*"],
        )
        logger.info("Extracting inventory stock items...")

        response = self._post_xml(xml)
        stock_items = self._extract_collection(response, "STOCKITEM")

        logger.info(f"  ✅ {len(stock_items)} stock items extracted")
        return stock_items

    def fetch_stock_items_by_group(self, group_name: str) -> list[dict[str, Any]]:
        """
        Fetch stock items belonging to a specific stock group.
        """
        xml = self._build_collection_envelope(
            collection_name="StockItemsByGroup",
            entity_type="StockItem",
            native_methods=[
                "Name", "Parent", "BaseUnits", "OpeningBalance",
                "GUID", "ALTERID",
            ],
            filters={"GroupFilter": f'$Parent = "{group_name}"'},
        )
        logger.info(f"Extracting stock items for group '{group_name}'...")

        response = self._post_xml(xml)
        items = self._extract_collection(response, "STOCKITEM")

        logger.info(f"  ✅ {len(items)} stock items in group '{group_name}'")
        return items

    def fetch_units(self) -> list[dict[str, Any]]:
        """
        Fetch all units of measurement.

        XML Collection: TYPE=Unit.
        """
        xml = self._build_collection_envelope(
            collection_name="AllUnits",
            entity_type="Unit",
            native_methods=[
                "Name", "FormalName", "DecimalPlaces",
                "IsCompound", "FirstUnit", "Conversion", "SecondUnit",
                "GUID", "ALTERID",
            ],
        )
        logger.info("Extracting units of measurement...")

        response = self._post_xml(xml)
        units = self._extract_collection(response, "UNIT")

        logger.info(f"  ✅ {len(units)} units extracted")
        return units

    # ── Feature-Conditional Masters ───────────────────────────────────

    def fetch_godowns(self) -> list[dict[str, Any]]:
        """
        Fetch all godowns (warehouses / storage locations).

        XML Collection: TYPE=Godown.
        """
        xml = self._build_collection_envelope(
            collection_name="AllGodowns",
            entity_type="Godown",
            native_methods=[
                "Name", "Parent", "HasSubGodowns", "GUID", "ALTERID",
            ],
        )
        logger.info("Extracting godowns...")

        response = self._post_xml(xml)
        godowns = self._extract_collection(response, "GODOWN")

        logger.info(f"  ✅ {len(godowns)} godowns extracted")
        return godowns

    def fetch_cost_centres(self) -> list[dict[str, Any]]:
        """
        Fetch all cost centres / profit centres.

        XML Collection: TYPE=CostCentre.
        """
        xml = self._build_collection_envelope(
            collection_name="AllCostCentres",
            entity_type="CostCentre",
            native_methods=[
                "Name", "Parent", "Category", "GUID", "ALTERID",
            ],
        )
        logger.info("Extracting cost centres...")

        response = self._post_xml(xml)
        cost_centres = self._extract_collection(response, "COSTCENTRE")

        logger.info(f"  ✅ {len(cost_centres)} cost centres extracted")
        return cost_centres

    def fetch_batches(self) -> list[dict[str, Any]]:
        """
        Fetch all batch/lot definitions from stock items.

        Tally doesn't have a standalone Batch collection — batches are
        sub-objects of StockItems. We fetch stock items with their
        BATCHALLOCATIONS and extract batch records from them.
        """
        xml = self._build_collection_envelope(
            collection_name="StockItemBatches",
            entity_type="StockItem",
            native_methods=["Name", "GUID"],
            fetch_fields=["BATCHALLOCATIONS.*"],
        )
        logger.info("Extracting batches from stock items...")

        response = self._post_xml(xml)
        stock_items = self._extract_collection(response, "STOCKITEM")

        # Explode: extract batch sub-objects from each stock item
        batches = []
        for item in stock_items:
            if not isinstance(item, dict):
                continue

            item_name = item.get("NAME", item.get("@NAME", ""))
            item_guid = item.get("GUID", "")

            # Batch allocations can be in various keys
            batch_list = item.get(
                "BATCHALLOCATIONS.LIST",
                item.get("BATCHALLOCATIONS", [])
            )
            if isinstance(batch_list, dict):
                batch_list = [batch_list]
            if not isinstance(batch_list, list):
                continue

            for batch in batch_list:
                if isinstance(batch, dict):
                    batch["STOCKITEMNAME"] = item_name
                    # Generate a pseudo-GUID if not present
                    if "GUID" not in batch:
                        batch_name = batch.get("NAME", batch.get("@NAME", ""))
                        godown_name = batch.get("GODOWNNAME", "")
                        batch["GUID"] = f"{item_guid}-batch-{batch_name}-{godown_name}"
                    batches.append(batch)

        logger.info(f"  ✅ {len(batches)} batches extracted")
        return batches

    # ── Fetch All Masters ─────────────────────────────────────────────

    def fetch_all_masters(
        self, features: dict[str, bool] | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Fetch all master entities in the correct order for FK resolution.
        Conditionally skips entities based on the company's feature profile.

        Load order:
          1. groups         (always — accounting core)
          2. ledgers        (always — accounting core)
          3. units          (only if inventory active)
          4. stock_groups   (only if inventory active)
          5. stock_items    (only if inventory active)
          6. godowns        (only if multi-godown active)
          7. cost_centres   (only if cost centres active)
          8. batches        (only if batches active)

        Args:
            features: Dict from DiscoveryExtractor.discover_features().
                      If None, extracts everything (safe fallback).

        Returns:
            Dict mapping entity name to list of records.
        """
        if features is None:
            features = {
                "is_inventory_active": True,
                "is_multi_godown_active": True,
                "is_batches_active": True,
                "is_cost_centres_active": True,
            }

        result: dict[str, list[dict]] = {}

        # Always extract accounting core
        result["groups"] = self.fetch_groups()
        result["ledgers"] = self.fetch_ledgers()

        # Conditional: Inventory
        if features.get("is_inventory_active", False):
            result["units"] = self.fetch_units()
            result["stock_groups"] = self.fetch_stock_groups()
            result["stock_items"] = self.fetch_stock_items()
        else:
            logger.info("  ⬜ Inventory OFF — skipping units, stock_groups, stock_items")
            result["units"] = []
            result["stock_groups"] = []
            result["stock_items"] = []

        # Conditional: Multi-Godown
        if features.get("is_multi_godown_active", False):
            result["godowns"] = self.fetch_godowns()
        else:
            logger.info("  ⬜ Multi-Godown OFF — skipping godowns")
            result["godowns"] = []

        # Conditional: Cost Centres
        if features.get("is_cost_centres_active", False):
            result["cost_centres"] = self.fetch_cost_centres()
        else:
            logger.info("  ⬜ Cost Centres OFF — skipping cost_centres")
            result["cost_centres"] = []

        # Conditional: Batches
        if features.get("is_batches_active", False):
            result["batches"] = self.fetch_batches()
        else:
            logger.info("  ⬜ Batches OFF — skipping batches")
            result["batches"] = []

        return result
