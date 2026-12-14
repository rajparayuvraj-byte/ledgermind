"""
LedgerMind demo — the whole pipeline in one command, no Tally and no Docker.

Needs only PostgreSQL (and DB_* settings in .env). It:
  1. starts a mock TallyPrime server in the background with a synthetic company,
  2. runs a full sync into PostgreSQL (creating the database if needed),
  3. edits, adds and deletes a few vouchers "in Tally" and runs an incremental sync,
  4. prints a few queries over the resulting tables.

    python demo.py                 # 2,000 vouchers
    python demo.py --vouchers 20000
"""

import argparse
import logging
import sys
from argparse import Namespace

import psycopg2

from config import settings
from mock_tally import MockTally, build_company, serve
import pipeline

COMPANY = "Demo Traders Pvt Ltd"


def ensure_database() -> None:
    """Create the target database if it doesn't exist yet (like `createdb`)."""
    try:
        admin = psycopg2.connect(host=settings.db_host, port=settings.db_port, user=settings.db_user,
                                 password=settings.db_password, dbname="postgres")
    except psycopg2.OperationalError as e:
        print("❌ Could not connect to PostgreSQL with the DB_* settings in .env:")
        print(f"   {e}".rstrip())
        print("   Is PostgreSQL running, and is DB_PASSWORD the password you chose when installing it?")
        sys.exit(1)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (settings.db_name,))
        if not cur.fetchone():
            cur.execute(f'CREATE DATABASE "{settings.db_name}"')
            print(f"🆕 Created database '{settings.db_name}'")
    admin.close()


def run(**flags) -> int:
    args = Namespace(company=COMPANY, masters_only=False, reconcile_only=False,
                     full_sync=True, force_full_sync=False)
    vars(args).update(flags)
    return pipeline.run_pipeline(args)


def show(sql: str, title: str) -> None:
    conn = psycopg2.connect(settings.db_dsn)
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description]
    conn.close()
    print(f"\n── {title}")
    widths = [max(len(str(c)), *(len(f"{r[i]:,}" if isinstance(r[i], (int, float)) else str(r[i]))
                                 for r in rows)) for i, c in enumerate(cols)]
    print("   " + "  ".join(str(c).ljust(w) for c, w in zip(cols, widths)))
    for r in rows:
        print("   " + "  ".join((f"{v:,}" if isinstance(v, (int, float)) else str(v)).ljust(w)
                               for v, w in zip(r, widths)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vouchers", type=int, default=2000)
    a = ap.parse_args()

    settings.validate()
    ensure_database()

    start, _ = pipeline.current_financial_year()
    company = build_company(COMPANY, n_vouchers=a.vouchers, fy_start=start, seed=1)
    mock = MockTally([company])
    server, url = serve(mock)
    settings.tally_url = url
    print(f"🧪 Mock Tally running at {url} with {a.vouchers:,} vouchers for '{COMPANY}'")

    print("\n" + "█" * 60 + "\n  STEP 1 — first (full) sync\n" + "█" * 60)
    if run(force_full_sync=True) != 0:
        sys.exit("❌ Full sync failed — see the messages above.")

    print("\n" + "█" * 60 + "\n  STEP 2 — change things in 'Tally', then sync again\n" + "█" * 60)
    for v in company.vouchers[:5]:
        company.touch(v, narration="Edited after first sync")
    company.add_voucher_like(company.vouchers[10])
    company.delete_voucher(company.vouchers[20])
    print("   ✏️  edited 5 vouchers, ➕ added 1, 🗑️  deleted 1")
    if run() != 0:
        sys.exit("❌ Incremental sync failed — see the messages above.")

    show("""SELECT voucher_type, COUNT(*) AS vouchers, SUM(total_amount)::bigint AS total
            FROM vouchers GROUP BY 1 ORDER BY 2 DESC""", "Vouchers by type")
    show("""SELECT l.name AS ledger, g.name AS "group", ABS(l.closing_balance)::bigint AS balance,
                   CASE WHEN l.closing_balance < 0 THEN 'Dr' ELSE 'Cr' END AS dr_cr
            FROM ledgers l
            JOIN groups g ON g.id = l.group_id
            JOIN mv_group_ancestors a ON a.group_id = l.group_id
            WHERE a.ancestor_name = 'Sundry Debtors' ORDER BY l.name""",
         "Every customer under Sundry Debtors, including nested sub-groups (one join)")
    show("""SELECT entity_type, sync_type, rows_fetched, rows_inserted, rows_updated, max_alterid
            FROM sync_log ORDER BY id""", "Sync history (note the incremental run fetched only the changes)")
    server.shutdown()
    print(f"\n✅ Done. Explore the data yourself:  psql -U {settings.db_user} -d {settings.db_name}")


if __name__ == "__main__":
    logging.disable(logging.INFO)   # keep the demo output readable; pipeline still prints its summary
    main()
