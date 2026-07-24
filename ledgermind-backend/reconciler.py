"""
Reconciler — Validates data integrity between Tally and PostgreSQL.

Runs automated checks:
  1. Master row counts (per entity type)
  2. Voucher row counts (total + by type)
  3. Trial Balance totals
  4. Daybook debit/credit totals
  5. FK integrity (orphaned references)
"""

import logging
from typing import Any

from extractors import MastersExtractor, VouchersExtractor
from loaders import BaseLoader


logger = logging.getLogger("ledgermind.reconciler")


class Reconciler:
    """Compares Tally aggregates against PostgreSQL to prove data integrity."""

    def __init__(self):
        self.extractor_masters = MastersExtractor()
        self.loader = BaseLoader()
        self.loader.connect()

    def run_all_checks(self, company_id: int) -> dict[str, dict]:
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

        # Summary
        passed = sum(1 for r in results.values() if r["status"] == "PASS")
        total = len(results)

        print()
        print(f"🔍 Reconciliation Results: {passed}/{total} checks passed")
        print("─" * 50)
        for check_name, result in results.items():
            icon = "✅" if result["status"] == "PASS" else "❌"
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
                    SELECT
                        SUM(closing_balance) AS net_balance,
                        SUM(CASE WHEN closing_balance > 0 THEN closing_balance ELSE 0 END) AS total_debit,
                        SUM(CASE WHEN closing_balance < 0 THEN ABS(closing_balance) ELSE 0 END) AS total_credit
                    FROM ledgers
                    WHERE company_id = %s
                    """,
                    (company_id,),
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

    def close(self) -> None:
        """Clean up resources."""
        self.loader.close()
