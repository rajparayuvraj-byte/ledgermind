"""
Base Tally Extractor — Native XML API.

Handles HTTP POST to Tally with retry + exponential backoff.
Sends XML envelopes, receives XML responses, and converts them
to Python dicts so the rest of the pipeline doesn't care about
the wire format.

Uses Python's built-in xml.etree.ElementTree — zero new dependencies.
"""

import json
import re
import time
import logging
import xml.etree.ElementTree as ET
from typing import Any
from collections import defaultdict

import requests
from xml.sax.saxutils import escape as xml_escape

from config import settings


logger = logging.getLogger("ledgermind.extractor")

# Real TallyPrime marks the root of the group tree as "&#4; Primary": a
# top-level group's PARENT is <PARENT TYPE="String">&#4; Primary</PARENT>.
# Treat it as "no parent", which is what the loaders expect for primary groups.
_PRIMARY_PARENT = re.compile(r">\s*(?:&#0*4;|&#x0*4;|\x04)\s*Primary\s*<")

# &#4; and other control characters are forbidden in XML 1.0 and ElementTree
# rejects the whole document, so drop any that remain before parsing.
_INVALID_XML_CHARS = re.compile(
    r"&#(?:0*(?:[0-8]|1[124-9]|2\d|3[01])|x0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F]));"
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f]"
)


def _strip_invalid_xml_chars(text: str) -> str:
    return _INVALID_XML_CHARS.sub("", _PRIMARY_PARENT.sub("><", text))


class TallyExtractor:
    """Base class for all Tally extractors. Sends XML, receives dicts."""

    # Attributes that only describe a leaf's data type and carry no data.
    _TYPE_ONLY_ATTRS = frozenset({"TYPE"})

    def __init__(self, company_name: str | None = None):
        # Target company for every request (SVCURRENTCOMPANY). Without it Tally
        # answers from whichever company happens to be active in its UI.
        self.company_name = company_name
        # Incremental sync: when set, collection requests only return objects
        # whose ALTERID is greater than this (Tally bumps ALTERID on every edit).
        self.min_alterid: int | None = None
        self.url = settings.tally_url
        self.timeout = settings.request_timeout
        self.max_retries = settings.max_retries
        self.retry_backoff = settings.retry_backoff

    # ── Core HTTP ─────────────────────────────────────────────────────

    def _post_xml(self, xml_payload: str) -> Any:
        """
        POST an XML payload to Tally with retry + exponential backoff.

        Args:
            xml_payload: Raw XML string to send.

        Returns:
            Parsed response as a Python dict (converted from XML).

        Raises:
            requests.exceptions.RequestException: After all retries exhausted.
        """
        last_error = None

        for attempt in range(1, self.max_retries + 1):
            try:
                logger.debug(
                    f"POST {self.url} (attempt {attempt}/{self.max_retries})"
                )
                logger.debug(f"Payload: {xml_payload[:500]}")

                response = requests.post(
                    self.url,
                    data=xml_payload.encode("utf-8"),
                    headers={"Content-Type": "text/xml; charset=utf-8"},
                    timeout=self.timeout,
                )
                response.raise_for_status()

                # Parse XML response into dict
                raw_text = response.text.strip()
                if not raw_text:
                    logger.warning("Empty response from Tally")
                    return {}

                # Check for Tally error responses
                if "<RESPONSE>" in raw_text and "Unknown Request" in raw_text:
                    raise ValueError(
                        f"Tally rejected the request: {raw_text[:200]}"
                    )

                root = ET.fromstring(_strip_invalid_xml_chars(raw_text))
                data = self._xml_to_dict(root)

                logger.debug(
                    f"Response: {str(data)[:200]}..."
                    if len(str(data)) > 200
                    else f"Response: {data}"
                )
                return data

            except requests.exceptions.Timeout as e:
                last_error = e
                logger.warning(
                    f"Timeout on attempt {attempt}/{self.max_retries}: {e}"
                )
            except requests.exceptions.ConnectionError as e:
                last_error = e
                logger.warning(
                    f"Connection error on attempt {attempt}/{self.max_retries}: {e}"
                )
            except requests.exceptions.HTTPError as e:
                last_error = e
                logger.warning(
                    f"HTTP error on attempt {attempt}/{self.max_retries}: {e}"
                )
            except ET.ParseError as e:
                last_error = e
                logger.warning(
                    f"Invalid XML response on attempt {attempt}/{self.max_retries}: {e}"
                )
                logger.debug(f"Raw response text: {response.text[:500]}")

            # Exponential backoff before retry
            if attempt < self.max_retries:
                wait = self.retry_backoff ** attempt
                logger.info(f"Retrying in {wait}s...")
                time.sleep(wait)

        # All retries exhausted
        logger.error(
            f"All {self.max_retries} attempts failed for {self.url}"
        )
        if last_error is not None:
            raise last_error
        raise Exception("Max retries exhausted with no specific error details.")

    # ── XML → Dict Converter ──────────────────────────────────────────

    @staticmethod
    def _xml_to_dict(element: ET.Element) -> dict:
        """
        Recursively convert an XML ElementTree element into a Python dict.

        Handles:
        - Leaf nodes:       <NAME>Cash</NAME>         → {"NAME": "Cash"}
        - Repeated tags:    <LEDGER>...</LEDGER> ×N   → {"LEDGER": [dict1, dict2, ...]}
        - Nested children:  <PARENT><NAME>X</NAME>... → {"PARENT": {"NAME": "X", ...}}
        - Attributes:       <COMPANY NAME="X">        → preserved as "@NAME": "X"
        - Empty tags:       <FIELD/>                   → {"FIELD": ""}
        - ".LIST" suffixes: <ALLLEDGERENTRIES.LIST>    → treated as list containers

        Returns:
            A dict representation of the XML tree.
        """
        result = {}

        # Preserve XML attributes
        if element.attrib:
            for attr_key, attr_val in element.attrib.items():
                result[f"@{attr_key}"] = attr_val

        # Group children by tag name to detect repeated tags
        children_by_tag: dict[str, list] = defaultdict(list)
        for child in element:
            children_by_tag[child.tag].append(child)

        if not children_by_tag:
            # Leaf node — return text content
            text = (element.text or "").strip()
            # Tally's collection export tags every field with its data type,
            # e.g. <ALTERID TYPE="Number"> 42</ALTERID>. TYPE is metadata, not
            # data: unwrap it so the field is a plain value like any other.
            if result and set(element.attrib) <= TallyExtractor._TYPE_ONLY_ATTRS:
                return text
            if result:
                # Has attributes + text
                result["#text"] = text
                return result
            return text if text else ""

        # Process children
        for tag, children in children_by_tag.items():
            if len(children) == 1 and not tag.endswith(".LIST"):
                # Single child — recurse
                child_val = TallyExtractor._xml_to_dict(children[0])
                result[tag] = child_val
            else:
                # Multiple children with same tag OR a .LIST tag → always a list
                result[tag] = [
                    TallyExtractor._xml_to_dict(child) for child in children
                ]

        return result

    @staticmethod
    def _extract_collection(response: dict, entity_tag: str) -> list[dict]:
        """
        Extract a list of entity dicts from a parsed Tally XML response.

        Tally wraps collection responses like:
            <ENVELOPE>
              <BODY>
                <DATA>
                  <COLLECTION>
                    <LEDGER NAME="Cash">...</LEDGER>
                    <LEDGER NAME="Bank">...</LEDGER>
                  </COLLECTION>
                </DATA>
              </BODY>
            </ENVELOPE>

        This method navigates that tree and extracts the entity list.
        """
        # Navigate: ENVELOPE → BODY → DATA → COLLECTION
        body = response.get("BODY", response)
        if isinstance(body, dict):
            data = body.get("DATA", body)
        else:
            data = body

        if isinstance(data, dict):
            collection = data.get("COLLECTION", data)
        else:
            collection = data

        if isinstance(collection, dict):
            # Look for the entity tag (e.g., "LEDGER", "GROUP", "STOCKITEM")
            entities = collection.get(entity_tag, [])

            # Also check with ".LIST" suffix
            if not entities:
                entities = collection.get(f"{entity_tag}.LIST", [])

            # Also check common variants
            if not entities:
                for key in collection:
                    if key.upper() == entity_tag.upper():
                        entities = collection[key]
                        break

            # Ensure it's a list
            if isinstance(entities, dict):
                entities = [entities]
            elif not isinstance(entities, list):
                entities = []

            # If the entity has a @NAME attribute, hoist it to NAME
            for entity in entities:
                if isinstance(entity, dict) and "@NAME" in entity and "NAME" not in entity:
                    entity["NAME"] = entity["@NAME"]

            return entities

        # Fallback: try to find entities at any level
        if isinstance(collection, list):
            return collection

        return []

    # ── XML Envelope Builders ─────────────────────────────────────────

    def _build_collection_envelope(
        self,
        collection_name: str,
        entity_type: str,
        fetch_fields: list[str] | None = None,
        native_methods: list[str] | None = None,
        filters: dict[str, str] | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        company_name: str | None = None,
    ) -> str:
        """
        Build an XML envelope for exporting a Tally collection.

        Args:
            collection_name: Unique name for this collection (e.g., "LedgerList").
            entity_type: Tally object type (e.g., "Ledger", "Group", "Voucher").
            fetch_fields: List of nested fields to fetch (e.g., ["ALLLEDGERENTRIES.*"]).
            native_methods: List of top-level fields (e.g., ["Name", "GUID"]).
                            Defaults to ["*"] to fetch all fields.
            filters: Dict of filter_name → formula (e.g., {"GroupFilter": '$Parent = "Sundry Debtors"'}).
            from_date: Start date in YYYYMMDD format (for voucher date ranges).
            to_date: End date in YYYYMMDD format.
            company_name: Target company name (for SVCURRENTCOMPANY).
        """
        company_name = company_name or self.company_name

        if self.min_alterid is not None and entity_type != "Company":
            filters = dict(filters or {})
            filters["IncrementalAlterIdFilter"] = f"$AlterID > {int(self.min_alterid)}"

        # Static variables
        static_vars = "        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>\n"
        if from_date:
            static_vars += f'        <SVFROMDATE TYPE="Date">{from_date}</SVFROMDATE>\n'
        if to_date:
            static_vars += f'        <SVTODATE TYPE="Date">{to_date}</SVTODATE>\n'
        if company_name:
            static_vars += f"        <SVCURRENTCOMPANY>{xml_escape(company_name)}</SVCURRENTCOMPANY>\n"

        # Native methods (default: fetch everything)
        if native_methods is None:
            native_methods = ["*"]
        nm_xml = "\n".join(
            f"            <NATIVEMETHOD>{m}</NATIVEMETHOD>" for m in native_methods
        )

        # Fetch fields (for nested sub-objects)
        fetch_xml = ""
        if fetch_fields:
            fetch_xml = "\n" + "\n".join(
                f"            <FETCH>{f}</FETCH>" for f in fetch_fields
            )

        # Filters
        filter_refs = ""
        filter_defs = ""
        if filters:
            for filter_name, formula in filters.items():
                filter_refs += f"\n            <FILTER>{filter_name}</FILTER>"
                filter_defs += (
                    f'\n          <SYSTEM TYPE="Formulae" NAME="{filter_name}">'
                    f"{formula}</SYSTEM>"
                )

        return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>{collection_name}</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
{static_vars.rstrip()}
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="{collection_name}" ISINITIALIZE="YES">
            <TYPE>{entity_type}</TYPE>
{nm_xml}{fetch_xml}{filter_refs}
          </COLLECTION>{filter_defs}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""

    def _build_report_envelope(self, report_name: str) -> str:
        """
        Build an XML envelope for exporting a Tally report.
        Used for built-in reports like "List of Companies".
        """
        return f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>{report_name}</REPORTNAME>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>"""

    # ── Connectivity Check ────────────────────────────────────────────

    def ping(self) -> bool:
        """
        Test connectivity to Tally by attempting a simple XML request.

        Returns:
            True if Tally is reachable, False otherwise.
        """
        try:
            xml = self._build_report_envelope("List of Companies")
            response = requests.post(
                self.url,
                data=xml.encode("utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8"},
                timeout=10,
            )
            return response.status_code == 200
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            return False
