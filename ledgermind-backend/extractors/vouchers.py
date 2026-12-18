"""
Vouchers Extractor — Chunked extraction of all transaction vouchers from Tally.

Uses Tally's native XML Collection export with SVFROMDATE/SVTODATE for date-range
chunking. Fetches nested ALLLEDGERENTRIES and ALLINVENTORYENTRIES in a single request.

Supports daily and monthly chunking to prevent Tally timeouts on large datasets.
"""

import logging
from datetime import date, timedelta
from calendar import monthrange
from typing import Any

from .base import TallyExtractor
from config import settings


logger = logging.getLogger("ledgermind.extractor.vouchers")


class VouchersExtractor(TallyExtractor):
    """Extracts transaction vouchers from Tally with configurable chunking."""

    # ── Public API ────────────────────────────────────────────────────

    def fetch_vouchers(
        self,
        start_date: date,
        end_date: date,
        voucher_type: str | None = None,
        chunked: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Fetch all vouchers within a date range, chunked by CHUNK_INTERVAL.

        With chunked=False the whole range goes in one request — used by
        incremental sync, where the ALTERID filter keeps the payload small.

        Raises:
            RuntimeError: if any chunk failed. A partial extraction must not be
            recorded as a successful sync, or incremental sync would advance its
            ALTERID watermark past the vouchers that were never fetched.

        Args:
            start_date: Start of the period (inclusive).
            end_date: End of the period (inclusive).
            voucher_type: Optional filter — "Payment", "Receipt", "Sales", "Purchase", etc.
                          If None, fetches all voucher types.

        Returns:
            Combined list of all voucher dicts across all chunks.
        """
        chunks = (self._generate_chunks(start_date, end_date) if chunked
                  else [(start_date, end_date)])
        all_vouchers: list[dict] = []
        failed_chunks: list[dict] = []

        type_label = voucher_type or "All"
        logger.info(
            f"Extracting {type_label} vouchers from {start_date} to {end_date} "
            f"({len(chunks)} {settings.chunk_interval} chunks)"
        )

        for i, (chunk_start, chunk_end) in enumerate(chunks, 1):
            try:
                chunk_vouchers = self._fetch_chunk(
                    chunk_start, chunk_end, voucher_type
                )
                all_vouchers.extend(chunk_vouchers)

                if chunk_vouchers:
                    logger.info(
                        f"  [{i}/{len(chunks)}] {chunk_start} → {chunk_end}: "
                        f"{len(chunk_vouchers)} vouchers"
                    )
                else:
                    logger.debug(
                        f"  [{i}/{len(chunks)}] {chunk_start} → {chunk_end}: empty"
                    )

            except Exception as e:
                # Per-chunk error handling — log and continue
                logger.error(
                    f"  [{i}/{len(chunks)}] {chunk_start} → {chunk_end}: "
                    f"FAILED — {e}"
                )
                failed_chunks.append({
                    "start": chunk_start,
                    "end": chunk_end,
                    "error": str(e),
                })

        # Summary
        logger.info(
            f"  ✅ {len(all_vouchers)} total vouchers extracted "
            f"({len(failed_chunks)} chunks failed)"
        )
        if failed_chunks:
            # Built outside the f-string: nested same-quote f-strings need Python 3.12+
            spans = [f"{c['start']}→{c['end']}" for c in failed_chunks]
            logger.warning(f"  ⚠️  Failed chunks: {spans}")
            self._failed_chunks = failed_chunks
            raise RuntimeError(f"{len(failed_chunks)} of {len(chunks)} voucher chunks failed: {spans}")

        self._failed_chunks = []
        return all_vouchers

    def fetch_voucher_guids(self, start_date: date, end_date: date) -> set[str]:
        """
        Return the GUIDs of every voucher Tally holds in a date range, in one
        lightweight request (GUID only, no line items, no ALTERID filter).
        Used to detect vouchers deleted in Tally and by the reconciler.
        """
        min_alterid, self.min_alterid = self.min_alterid, None
        try:
            xml = self._build_collection_envelope(
                collection_name="VoucherGuids",
                entity_type="Voucher",
                native_methods=["GUID", "Date"],
                from_date=start_date.strftime("%Y%m%d"),
                to_date=end_date.strftime("%Y%m%d"),
            )
            response = self._post_xml(xml)
        finally:
            self.min_alterid = min_alterid
        return {
            v.get("GUID")
            for v in _within(self._extract_collection(response, "VOUCHER"),
                             start_date, end_date)
            if v.get("GUID")
        }

    def fetch_vouchers_by_type(
        self,
        voucher_type: str,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[dict[str, Any]]:
        """
        Fetch vouchers of a specific type, optionally filtered by date range.
        """
        if start_date and end_date:
            return self.fetch_vouchers(start_date, end_date, voucher_type)

        # No date range — fetch all vouchers of this type
        filters = {"VTypeFilter": f'$VoucherTypeName = "{voucher_type}"'}

        xml = self._build_collection_envelope(
            collection_name="VouchersByType",
            entity_type="Voucher",
            native_methods=["*"],
            fetch_fields=[
                "ALLLEDGERENTRIES.*",
                "ALLINVENTORYENTRIES.*",
                "ALLLEDGERENTRIES.COSTCENTREALLOCATIONS.*",
                "ALLINVENTORYENTRIES.BATCHALLOCATIONS.*",
            ],
            filters=filters,
        )
        logger.info(f"Extracting all {voucher_type} vouchers (no date filter)...")

        response = self._post_xml(xml)
        vouchers = self._extract_collection(response, "VOUCHER")

        logger.info(f"  ✅ {len(vouchers)} {voucher_type} vouchers extracted")
        return vouchers

    @property
    def failed_chunks(self) -> list[dict]:
        """Return the list of failed chunks from the last extraction."""
        return getattr(self, "_failed_chunks", [])

    # ── Internal ──────────────────────────────────────────────────────

    def _fetch_chunk(
        self,
        chunk_start: date,
        chunk_end: date,
        voucher_type: str | None = None,
    ) -> list[dict]:
        """
        Fetch vouchers for a single date chunk via XML Collection export.

        Uses SVFROMDATE/SVTODATE in static variables for date filtering,
        and an optional TDL FILTER for voucher type.
        """
        filters = None
        if voucher_type:
            filters = {"VTypeFilter": f'$VoucherTypeName = "{voucher_type}"'}

        xml = self._build_collection_envelope(
            collection_name="VoucherChunk",
            entity_type="Voucher",
            native_methods=["*"],
            fetch_fields=[
                "ALLLEDGERENTRIES.*",
                "ALLINVENTORYENTRIES.*",
                "ALLLEDGERENTRIES.COSTCENTREALLOCATIONS.*",
                "ALLINVENTORYENTRIES.BATCHALLOCATIONS.*",
            ],
            filters=filters,
            from_date=chunk_start.strftime("%Y%m%d"),
            to_date=chunk_end.strftime("%Y%m%d"),
        )

        response = self._post_xml(xml)
        return _within(self._extract_collection(response, "VOUCHER"),
                       chunk_start, chunk_end)

    def _generate_chunks(
        self, start_date: date, end_date: date
    ) -> list[tuple[date, date]]:
        """
        Split a date range into chunks based on CHUNK_INTERVAL setting.

        Returns:
            List of (chunk_start, chunk_end) tuples.
        """
        chunks = []
        current = start_date

        if settings.chunk_interval == "daily":
            while current <= end_date:
                chunks.append((current, current))
                current += timedelta(days=1)

        elif settings.chunk_interval == "monthly":
            while current <= end_date:
                # End of current month or end_date, whichever is earlier
                _, last_day = monthrange(current.year, current.month)
                month_end = date(current.year, current.month, last_day)
                chunk_end = min(month_end, end_date)

                chunks.append((current, chunk_end))

                # Move to first day of next month
                if month_end.month == 12:
                    current = date(month_end.year + 1, 1, 1)
                else:
                    current = date(month_end.year, month_end.month + 1, 1)
        else:
            # Fallback: treat as daily
            logger.warning(
                f"Unknown chunk_interval '{settings.chunk_interval}', falling back to daily"
            )
            while current <= end_date:
                chunks.append((current, current))
                current += timedelta(days=1)

        return chunks


def _within(vouchers: list, start: date, end: date) -> list[dict]:
    """
    Keep only vouchers dated inside [start, end].

    Real TallyPrime does not reliably honour SVFROMDATE/SVTODATE on a Voucher
    collection: a one-month request can come back with later vouchers too, so
    chunked extraction would load the same voucher several times. Records with
    no parseable DATE are kept, so nothing is silently dropped.
    """
    lo, hi = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    kept = []
    for v in vouchers:
        if not isinstance(v, dict):
            continue
        d = str(v.get("DATE") or "").strip()
        if len(d) == 8 and d.isdigit() and not (lo <= d <= hi):
            continue
        kept.append(v)
    return kept
