"""
Discovery Extractor — Queries Tally's F11 feature configuration via native XML.

Before syncing any data, this extractor probes the company's active features
(Inventory, Multi-Godown, Batches, Cost Centres) so the pipeline knows which
extractors to run and which tables to populate.

This is the "intelligence" layer — it makes the schema self-configuring.
"""

import logging
from typing import Any

from .base import TallyExtractor


logger = logging.getLogger("ledgermind.extractor.discovery")


class DiscoveryExtractor(TallyExtractor):
    """Discovers which Tally features are active for a company."""

    def discover_features(self, company_name: str) -> dict[str, bool]:
        """
        Query Tally's F11 configuration for the selected company.

        Sends a Collection export request to fetch the Company object
        and inspects its feature flags (ISINVENTORYON, ISMULTIGODOWNON, etc.)

        Args:
            company_name: The Tally company name.

        Returns:
            Dict mapping feature names to booleans:
            {
                "is_inventory_active": True,
                "is_multi_godown_active": False,
                "is_batches_active": False,
                "is_cost_centres_active": True,
            }
        """
        logger.info(f"🔎 Discovering features for '{company_name}'...")

        xml = self._build_collection_envelope(
            collection_name="CompanyFeatures",
            entity_type="Company",
            native_methods=[
                "Name",
                "ISINVENTORYON",
                "ISMULTIGODOWNON",
                "ISBATCHWISEON",
                "ISCOSTCENTRESON",
            ],
            company_name=company_name,
        )

        try:
            response = self._post_xml(xml)
            features = self._extract_flags(response, company_name)
        except Exception as e:
            logger.warning(f"Feature discovery failed: {e}")
            logger.warning("  Defaulting all features to OFF for safety.")
            features = {
                "is_inventory_active": False,
                "is_multi_godown_active": False,
                "is_batches_active": False,
                "is_cost_centres_active": False,
            }

        logger.info(f"  Feature profile:")
        logger.info(f"    Inventory:    {'✅' if features['is_inventory_active'] else '⬜'}")
        logger.info(f"    Multi-Godown: {'✅' if features['is_multi_godown_active'] else '⬜'}")
        logger.info(f"    Batches:      {'✅' if features['is_batches_active'] else '⬜'}")
        logger.info(f"    Cost Centres: {'✅' if features['is_cost_centres_active'] else '⬜'}")

        return features

    def _extract_flags(self, response: dict, company_name: str) -> dict[str, bool]:
        """
        Extract boolean feature flags from a Tally company XML response.

        Navigates the parsed XML dict to find the Company object
        and reads Yes/No flags.
        """
        # Try to extract from collection
        companies = self._extract_collection(response, "COMPANY")

        if companies:
            # Find our specific company
            for company in companies:
                if isinstance(company, dict):
                    name = company.get("NAME", company.get("@NAME", ""))
                    if name == company_name or not name:
                        return self._flags_from_dict(company)

            # If exact match not found, use first company
            if isinstance(companies[0], dict):
                return self._flags_from_dict(companies[0])

        # Fallback: search the response dict directly
        return self._flags_from_dict(response)

    def _flags_from_dict(self, data: dict) -> dict[str, bool]:
        """Extract feature flags from a company dict."""
        if not isinstance(data, dict):
            return {
                "is_inventory_active": False,
                "is_multi_godown_active": False,
                "is_batches_active": False,
                "is_cost_centres_active": False,
            }

        # Search at all levels for the flags
        flat = self._flatten_search(data)

        return {
            "is_inventory_active": self._to_bool(
                flat.get("ISINVENTORYON", False)
            ),
            "is_multi_godown_active": self._to_bool(
                flat.get("ISMULTIGODOWNON", False)
            ),
            "is_batches_active": self._to_bool(
                flat.get("ISBATCHWISEON", False)
            ),
            "is_cost_centres_active": self._to_bool(
                flat.get("ISCOSTCENTRESON", False)
            ),
        }

    @staticmethod
    def _flatten_search(data: dict, depth: int = 0) -> dict:
        """
        Search a nested dict for known flag keys at any level.
        Returns a flat dict of found keys.
        """
        if depth > 5 or not isinstance(data, dict):
            return {}

        result = {}
        target_keys = {"ISINVENTORYON", "ISMULTIGODOWNON", "ISBATCHWISEON", "ISCOSTCENTRESON"}

        for key, value in data.items():
            if key.upper() in target_keys:
                result[key.upper()] = value
            elif isinstance(value, dict):
                result.update(DiscoveryExtractor._flatten_search(value, depth + 1))
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        result.update(DiscoveryExtractor._flatten_search(item, depth + 1))

        return result

    @staticmethod
    def _to_bool(value: Any) -> bool:
        """Convert Tally's Yes/No/True/False to Python bool."""
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("yes", "true", "1")
        return bool(value)
