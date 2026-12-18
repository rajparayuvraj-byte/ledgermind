"""
Company Extractor — Fetches the list of available companies from Tally.

Uses a Company collection export — works on any TallyPrime
installation with zero custom TDL.
"""

import logging
from typing import Any

from .base import TallyExtractor


logger = logging.getLogger("ledgermind.extractor.company")


class CompanyExtractor(TallyExtractor):
    """Fetches company list from Tally via native XML API."""

    def fetch_companies(self) -> list[dict[str, Any]]:
        """
        Fetch all companies loaded in the connected Tally instance.

        Sends a Company collection export with no SVCURRENTCOMPANY, which
        TallyPrime answers with every loaded company:
            <COLLECTION><COMPANY NAME="Acme Corp">…</COMPANY>…</COLLECTION>

        (The old "List of Companies" report does not exist in TallyPrime; it
        answers "Could not find Report 'List of Companies'!".)

        Returns:
            List of company dicts. Each dict contains at minimum a 'NAME' field.
            Example: [{"NAME": "Acme Corp Pvt Ltd"}, {"NAME": "Beta Industries"}]
        """
        xml = self._build_collection_envelope(
            collection_name="CompanyList",
            entity_type="Company",
            native_methods=["Name"],
        )
        logger.info("Fetching company list from Tally...")

        response = self._post_xml(xml)

        # Normalize response
        companies = self._extract_company_names(response)

        logger.info(f"Found {len(companies)} companies")
        for c in companies:
            name = c.get("NAME", c.get("name", "Unknown"))
            logger.debug(f"  • {name}")

        return companies

    def fetch_company_names(self) -> list[str]:
        """
        Convenience method — returns just the company names as strings.

        Returns:
            List of company name strings.
        """
        companies = self.fetch_companies()
        return [
            c.get("NAME", c.get("name", "Unknown"))
            for c in companies
        ]

    def _extract_company_names(self, response: Any) -> list[dict]:
        """
        Extract company names from the Tally XML response.

        Tally's "List of Companies" response can have various shapes:

        Shape 1 (common):
            <ENVELOPE>
              <BODY>
                <DATA>
                  <COLLECTION>
                    <COMPANY>
                      <NAME>Acme Corp</NAME>
                    </COMPANY>
                    <COMPANY>
                      <NAME>Beta Ltd</NAME>
                    </COMPANY>
                  </COLLECTION>
                </DATA>
              </BODY>
            </ENVELOPE>

        Shape 2 (SVCURRENTCOMPANY):
            <ENVELOPE>
              <SVCURRENTCOMPANY>Acme Corp</SVCURRENTCOMPANY>
            </ENVELOPE>

        Shape 3 (COMPANYNAME list):
            <ENVELOPE>
              <BODY>
                <DATA>
                  <COLLECTION>
                    <COMPANYNAME>Acme Corp</COMPANYNAME>
                    <COMPANYNAME>Beta Ltd</COMPANYNAME>
                  </COLLECTION>
                </DATA>
              </BODY>
            </ENVELOPE>
        """
        if not isinstance(response, dict):
            logger.warning(f"Unexpected response type: {type(response)}")
            return []

        companies = []

        # Try extracting from COLLECTION → COMPANY
        collection_companies = self._extract_collection(response, "COMPANY")
        if collection_companies:
            for item in collection_companies:
                if isinstance(item, dict):
                    companies.append(item)
                elif isinstance(item, str) and item.strip():
                    companies.append({"NAME": item.strip()})
            if companies:
                return companies

        # Try SVCURRENTCOMPANY (single company response)
        current = response.get("SVCURRENTCOMPANY")
        if current:
            if isinstance(current, str) and current.strip():
                return [{"NAME": current.strip()}]

        # Try COMPANYNAME tags
        body = response.get("BODY", response)
        data = body.get("DATA", body) if isinstance(body, dict) else body
        collection = data.get("COLLECTION", data) if isinstance(data, dict) else data

        if isinstance(collection, dict):
            companynames = collection.get("COMPANYNAME", [])
            if isinstance(companynames, str):
                companynames = [companynames]
            if isinstance(companynames, list):
                for name in companynames:
                    if isinstance(name, str) and name.strip():
                        companies.append({"NAME": name.strip()})
                if companies:
                    return companies

        # Deep search: look for any NAME fields anywhere
        companies = self._deep_find_companies(response)
        if companies:
            return companies

        logger.warning("Could not extract company names from response")
        return []

    def _deep_find_companies(self, data: Any, depth: int = 0) -> list[dict]:
        """Recursively search for company name patterns in nested dicts."""
        if depth > 10:
            return []

        results = []

        if isinstance(data, dict):
            # Check if this dict has a NAME field (it might be a company)
            if "NAME" in data and isinstance(data["NAME"], str):
                # Only add if it looks like a company-level dict
                if depth > 1:
                    results.append(data)

            # Recurse into children
            for key, value in data.items():
                results.extend(self._deep_find_companies(value, depth + 1))

        elif isinstance(data, list):
            for item in data:
                results.extend(self._deep_find_companies(item, depth + 1))

        return results
