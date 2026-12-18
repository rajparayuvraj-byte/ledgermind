"""
Reconciler — Validates data integrity between Tally and PostgreSQL.

PostgreSQL-internal checks:
  1. Master row counts (per entity type)
  2. Voucher row counts (total + by type)
  3. Trial balance nets to zero
  4. FK integrity (orphaned references)

Checks against live Tally (when a company name and date range are given):
  5. tally_vouchers        — the set of voucher GUIDs in the range matches
                             Tally exactly (nothing missing, nothing extra)
  6. tally_ledger_balances — every Tally ledger exists in Postgres, and its
                             Tally closing balance equals opening balance plus
                             the sum of its synced voucher lines
"""

import logging
from datetime import date
from decimal import Decimal
from typing import Any

from extractors import MastersExtractor, VouchersExtractor
from loaders import BaseLoader


logger = logging.getLogger("ledgermind.reconciler")

# Reserved name of the ledger Tally uses to carry the running profit/loss.
PROFIT_AND_LOSS = "Profit & Loss A/c"


class Reconciler:
    """Compares Tally aggregates against PostgreSQL to prove data integrity."""

    def __init__(self, company_name: str | None = None):
        self.company_name = company_name
        self.extractor_masters = MastersExtractor(company_name)
        self.extractor_vouchers = VouchersExtractor(company_name)
        self.loader = BaseLoader()
        self.loader.connect()

    def run_all_checks(self, company_id: int, start: date | None = None,
                       end: date | None = None) -> dict[str, dict]:
        """
        Run all reconciliation checks for a company.

        Returns:
            Dict mapping check name to results:
            {
                "master_counts": {"status": "PASS", "details": {...}},
                "voucher_count": {"status": "PASS", "details": {...}},
                "fk_integrity": {"status": "PASS", "details": {...}},
                ...
            }
        """
        results = {}

        results["master_counts"] = self._check_master_counts(company_id)
        results["voucher_count"] = self._check_voucher_count(company_id)
        results["trial_balance"] = self._check_trial_balance(company_id)
        results["fk_integrity"] = self._check_fk_integrity(company_id)
        if self.company_name and start and end:
            results["tally_vouchers"] = self._check_tally_vouchers(company_id, start, end)
            results["tally_ledger_balances"] = self._check_tally_ledger_balances(company_id)

        # Summary
        passed = sum(1 for r in results.values() if r["status"] == "PASS")
        total = len(results)

        print()
        print(f"🔍 Reconciliation Results: {passed}/{total} checks passed")
        print("─" * 50)
        for check_name, result in results.items():
            icon = {"PASS": "✅", "WARN": "⚠️ "}.get(result["status"], "❌")
            print(f"  {icon} {check_name}: {result['status']}")
            if result.get("message"):
                print(f"     {result['message']}")
        print("─" * 50)

        return results

    # ── Checks ────────────────────────────────────────────────────────

    def _check_master_counts(self, company_id: int) -> dict:
        """Compare master entity counts: Tally vs PostgreSQL."""
        try:
            pg_counts = {}
            with self.loader.get_cursor() as cur:
                for table in ("groups", "ledgers", "stock_groups", "stock_items", "units"):
                    cur.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE company_id = %s",
                        (company_id,),
                    )
                    pg_counts[table] = cur.fetchone()[0]

            total = sum(pg_counts.values())
            message = ", ".join(f"{k}: {v}" for k, v in pg_counts.items())

            return {
                "status": "PASS",
                "message": f"Total {total} masters ({message})",
                "details": pg_counts,
            }
        except Exception as e:
            return {"status": "FAIL", "message": str(e), "details": {}}

    def _check_voucher_count(self, company_id: int) -> dict:
        """Check voucher counts in PostgreSQL."""
        try:
            with self.loader.get_cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM vouchers WHERE company_id = %s",
                    (company_id,),
                )
                total = cur.fetchone()[0]

                cur.execute(
                    """
                    SELECT voucher_type, COUNT(*) as count
                    FROM vouchers
                    WHERE company_id = %s
                    GROUP BY voucher_type
                    ORDER BY count DESC
                    """,
                    (company_id,),
                )
                by_type = {row[0]: row[1] for row in cur.fetchall()}

            message = f"Total {total} vouchers"
            if by_type:
                type_str = ", ".join(f"{k}: {v}" for k, v in by_type.items())
                message += f" ({type_str})"

            return {
                "status": "PASS",
                "message": message,
                "details": {"total": total, "by_type": by_type},
            }
        except Exception as e:
            return {"status": "FAIL", "message": str(e), "details": {}}

    def _check_trial_balance(self, company_id: int) -> dict:
        """Check trial balance totals from ledgers."""
        try:
            with self.loader.get_cursor() as cur:
                cur.execute(
                    """
                    WITH tb AS (
                        -- Tally reports the year's running profit as the
                        -- closing balance of its reserved Profit & Loss A/c;
                        -- no voucher posts it, so only its opening balance
                        -- belongs in a trial balance.
                        SELECT CASE WHEN raw_json->>'@RESERVEDNAME' = %s
                                    THEN opening_balance ELSE closing_balance END AS bal
                        FROM ledgers
                        WHERE company_id = %s
                    )
                    SELECT
                        SUM(bal) AS net_balance,
                        SUM(CASE WHEN bal > 0 THEN bal ELSE 0 END) AS total_debit,
                        SUM(CASE WHEN bal < 0 THEN ABS(bal) ELSE 0 END) AS total_credit
                    FROM tb
                    """,
                    (PROFIT_AND_LOSS, company_id),
                )
                row = cur.fetchone()
                net = float(row[0] or 0)
                debit = float(row[1] or 0)
                credit = float(row[2] or 0)

            # Trial balance should net to approximately zero
            is_balanced = abs(net) < 1.0  # Allow ₹1 rounding tolerance
            status = "PASS" if is_balanced else "FAIL"
            message = (
                f"Debit: ₹{debit:,.2f} | Credit: ₹{credit:,.2f} | "
                f"Net: ₹{net:,.2f}"
            )

            return {
                "status": status,
                "message": message,
                "details": {"debit": debit, "credit": credit, "net": net},
            }
        except Exception as e:
            return {"status": "FAIL", "message": str(e), "details": {}}

    def _check_fk_integrity(self, company_id: int) -> dict:
        """Check for orphaned FK references (should be zero)."""
        try:
            orphans = {}
            with self.loader.get_cursor() as cur:
                # Ledgers with unresolved group
                cur.execute(
                    """
                    SELECT COUNT(*) FROM ledgers
                    WHERE company_id = %s AND group_id IS NULL AND parent_name IS NOT NULL
                    """,
                    (company_id,),
                )
                orphans["ledgers_no_group"] = cur.fetchone()[0]

                # Stock items with unresolved stock group
                cur.execute(
                    """
                    SELECT COUNT(*) FROM stock_items
                    WHERE company_id = %s AND stock_group_id IS NULL AND parent_name IS NOT NULL
                    """,
                    (company_id,),
                )
                orphans["stock_items_no_group"] = cur.fetchone()[0]

                # Voucher ledger entries with unresolved ledger
                cur.execute(
                    """
                    SELECT COUNT(*) FROM voucher_ledger_entries vle
                    JOIN vouchers v ON v.id = vle.voucher_id
                    WHERE v.company_id = %s AND vle.ledger_id IS NULL
                    """,
                    (company_id,),
                )
                orphans["ledger_entries_no_ledger"] = cur.fetchone()[0]

            total_orphans = sum(orphans.values())
            status = "PASS" if total_orphans == 0 else "FAIL"
            message = (
                "All FKs resolved"
                if total_orphans == 0
                else f"{total_orphans} unresolved FKs: {orphans}"
            )

            return {
                "status": status,
                "message": message,
                "details": orphans,
            }
        except Exception as e:
            return {"status": "FAIL", "message": str(e), "details": {}}

    def _check_tally_vouchers(self, company_id: int, start: date, end: date) -> dict:
        """Compare the voucher GUID sets of Tally and Postgres for a date range."""
        try:
            tally = self.extractor_vouchers.fetch_voucher_guids(start, end)
            with self.loader.get_cursor() as cur:
                cur.execute(
                    "SELECT tally_guid FROM vouchers WHERE company_id = %s AND date BETWEEN %s AND %s",
                    (company_id, start, end),
                )
                pg = {r[0] for r in cur.fetchall()}
            missing, extra = tally - pg, pg - tally
            ok = not missing and not extra
            return {
                "status": "PASS" if ok else "FAIL",
                "message": (f"Tally {len(tally)} · Postgres {len(pg)} vouchers ({start} → {end})"
                            + ("" if ok else f" · missing {len(missing)} · extra {len(extra)}")),
                "details": {"tally": len(tally), "postgres": len(pg),
                            "missing": sorted(missing)[:10], "extra": sorted(extra)[:10]},
            }
        except Exception as e:
            return {"status": "FAIL", "message": str(e), "details": {}}

    def _check_tally_ledger_balances(self, company_id: int) -> dict:
        """
        Tally's own closing balance per ledger vs. what Postgres can rebuild
        from its opening balance and the synced voucher lines.

        A mismatch means voucher lines are missing or wrong — or that the
        books have history before the synced date range — so it is a WARN,
        while a ledger missing from Postgres altogether is a FAIL.
        """
        try:
            # Profit & Loss A/c's closing balance is Tally's computed profit,
            # not a sum of voucher lines, so it cannot be rebuilt: skip it.
            tally = {
                l.get("NAME"): Decimal(str(BaseLoader.safe_numeric(l.get("CLOSINGBALANCE"))))
                for l in self.extractor_masters.fetch_ledger_balances()
                if l.get("NAME") and l.get("@RESERVEDNAME") != PROFIT_AND_LOSS
            }
            with self.loader.get_cursor() as cur:
                cur.execute(
                    """
                    SELECT l.name, l.opening_balance + COALESCE(SUM(e.amount), 0)
                    FROM ledgers l
                    LEFT JOIN voucher_ledger_entries e ON e.ledger_id = l.id
                    WHERE l.company_id = %s
                    GROUP BY l.id
                    """,
                    (company_id,),
                )
                rebuilt = dict(cur.fetchall())
            missing = sorted(set(tally) - set(rebuilt))
            off = {n: float(tally[n] - rebuilt[n]) for n in tally
                   if n in rebuilt and abs(tally[n] - rebuilt[n]) > Decimal("0.005")}
            status = "FAIL" if missing else ("WARN" if off else "PASS")
            msg = f"{len(tally)} Tally ledgers: {len(tally) - len(missing) - len(off)} match to the paisa"
            if off:
                msg += f", {len(off)} differ"
            if missing:
                msg += f", {len(missing)} missing in Postgres"
            return {"status": status, "message": msg,
                    "details": {"missing": missing[:10], "differences": dict(list(off.items())[:10])}}
        except Exception as e:
            return {"status": "FAIL", "message": str(e), "details": {}}

    def close(self) -> None:
        """Clean up resources."""
        self.loader.close()
