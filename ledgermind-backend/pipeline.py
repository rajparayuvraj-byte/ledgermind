"""
LedgerMind Pipeline — Interactive orchestrator.

Chains: Connect → Select Company → Extract → Load → Reconcile

Usage:
    python pipeline.py                          # Interactive mode
    python pipeline.py --company "Acme Corp"    # Skip company selection
    python pipeline.py --masters-only           # Only sync masters
    python pipeline.py --reconcile-only         # Only run checks
    python pipeline.py --force-full-sync        # Force wipe + reload
"""

import argparse
import logging
import sys
from datetime import date, datetime
from pathlib import Path

from config import settings
from extractors import CompanyExtractor, DiscoveryExtractor, MastersExtractor, VouchersExtractor
from loaders import MastersLoader, VouchersLoader
from reconciler import Reconciler


# ── Logging Setup ─────────────────────────────────────────────────────

def setup_logging() -> None:
    """Configure structured logging to console and file."""
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)

    log_file = log_dir / f"sync_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


logger = logging.getLogger("ledgermind.pipeline")


# ── Interactive Helpers ───────────────────────────────────────────────

def select_company(company_names: list[str]) -> str:
    """Prompt user to select a company from the list."""
    print()
    print(f"✅ Connected! Found {len(company_names)} companies:")
    print()
    for i, name in enumerate(company_names, 1):
        print(f"  {i}. {name}")
    print()

    while True:
        try:
            choice = input(f"Select company [1-{len(company_names)}]: ").strip()
            idx = int(choice) - 1
            if 0 <= idx < len(company_names):
                return company_names[idx]
        except (ValueError, EOFError):
            pass
        print(f"  Please enter a number between 1 and {len(company_names)}")


def select_sync_mode() -> tuple[str, date | None, date | None]:
    """
    Prompt user for sync mode on first sync.

    Returns:
        (mode, start_date, end_date)
        mode: "full" or "range"
        start_date/end_date: Only set for "range" mode
    """
    print()
    print("📅 How would you like to sync?")
    print("  1. Full Sync (all available data)")
    print("  2. Custom date range")
    print()

    while True:
        try:
            choice = input("Select [1-2]: ").strip()
            if choice == "1":
                return "full", None, None
            elif choice == "2":
                start = input("  Start date (YYYY-MM-DD): ").strip()
                end = input("  End date   (YYYY-MM-DD): ").strip()
                start_date = datetime.strptime(start, "%Y-%m-%d").date()
                end_date = datetime.strptime(end, "%Y-%m-%d").date()
                return "range", start_date, end_date
        except (ValueError, EOFError):
            pass
        print("  Please enter 1 or 2")


def current_financial_year(today: date | None = None) -> tuple[date, date]:
    """Indian financial year (1 April – 31 March) containing `today`."""
    today = today or date.today()
    start_year = today.year if today.month >= 4 else today.year - 1
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


# ── Pipeline ──────────────────────────────────────────────────────────

def run_pipeline(args: argparse.Namespace) -> int:
    """
    Main pipeline orchestrator.

    Returns:
        Exit code: 0 = success, 1 = reconciliation mismatch, 2 = extraction failure
    """
    setup_logging()

    # Validate config
    settings.validate()

    print()
    print("═" * 55)
    print("  🧠 LedgerMind — Tally-to-PostgreSQL Sync Pipeline")
    print("═" * 55)
    print()
    settings.print_summary()

    # ── Connect to Tally ──────────────────────────────────────────
    company_extractor = CompanyExtractor()
    discovery_extractor = DiscoveryExtractor()
    masters_extractor = MastersExtractor()
    vouchers_extractor = VouchersExtractor()
    masters_loader = MastersLoader()
    vouchers_loader = VouchersLoader()

    print()
    print(f"🔗 Connecting to Tally at {settings.tally_url}...")

    if not company_extractor.ping():
        print(f"❌ Cannot reach Tally at {settings.tally_url}")
        print("   Is Tally running with API server enabled?")
        return 2

    # ── Setup Database ────────────────────────────────────────────
    masters_loader.connect()
    vouchers_loader.connect()

    schema_file = Path(__file__).parent / "sql" / "001_create_tables.sql"
    if schema_file.exists():
        masters_loader.run_sql_file(str(schema_file))
        logger.info("Database schema initialized")

    for migration in ("003_materialized_views.sql", "004_fk_on_delete.sql"):
        masters_loader.run_sql_file(str(Path(__file__).parent / "sql" / migration))
    logger.info("Database schema initialized")

    # ── Reconcile Only Mode ───────────────────────────────────────
    if args.reconcile_only:
        if not args.company:
            print("❌ --reconcile-only requires --company")
            return 2

        company = masters_loader.get_company(args.company)
        if not company:
            print(f"❌ Company '{args.company}' not found in database")
            return 2

        reconciler = Reconciler(args.company)
        results = reconciler.run_all_checks(company["id"], *current_financial_year())
        reconciler.close()

        has_failure = any(r["status"] == "FAIL" for r in results.values())
        return 1 if has_failure else 0

    # ── Select Company ────────────────────────────────────────────
    if args.company:
        company_name = args.company
        print(f"📋 Using company: {company_name}")
    else:
        company_names = company_extractor.fetch_company_names()
        if not company_names:
            print("❌ No companies found in Tally")
            return 2
        company_name = select_company(company_names)

    print(f"\n📋 Selected: {company_name}")
    # Pin every extraction request to the selected company
    masters_extractor.company_name = company_name
    vouchers_extractor.company_name = company_name
    company_id = masters_loader.get_or_create_company(company_name)

    # ── Determine Sync Mode ───────────────────────────────────────
    company_record = masters_loader.get_company(company_name)
    is_first_sync = company_record["last_full_sync"] is None

    if args.force_full_sync:
        sync_mode = "full"
        start_date = end_date = None
        print("\n⚡ Force full sync requested — wiping local data for this company")
        masters_loader.wipe_company_data(company_id)
    elif is_first_sync:
        print("\n🔍 Checking sync history...")
        print("  → First sync for this company.")

        if args.full_sync:
            sync_mode = "full"
            start_date = end_date = None
        else:
            sync_mode, start_date, end_date = select_sync_mode()
    else:
        # Incremental sync
        sync_mode = "incremental"
        start_date = end_date = None
        print(f"\n🔍 Last sync: {company_record['last_full_sync']}")
        print("  → Running incremental sync (ALTERID-based)...")

    print(f"\n⚙️  Chunk interval: {settings.chunk_interval} (from .env)")

    # ── Discovery Phase ───────────────────────────────────────────
    # Query Tally F11 features to determine which entities to sync
    print("\n🔎 Running feature discovery...")
    features = discovery_extractor.discover_features(company_name)
    previous_features = masters_loader.get_feature_profile(company_id) or {}
    masters_loader.save_feature_profile(company_id, features)
    print("  ✅ Feature profile saved")

    switched_on = [k for k, on in features.items() if on and not previous_features.get(k, False)]
    if sync_mode == "incremental" and previous_features and switched_on:
        # Existing inventory/cost-centre data never got an ALTERID bump, so an
        # ALTERID-filtered run would miss it. Do one full pass instead.
        print(f"  ↻ Feature(s) switched on in Tally since last sync: {', '.join(switched_on)}"
              " — reloading vouchers in full this time")
        sync_mode = "full"
        # Unchanged vouchers would be skipped by the ALTERID guard and never get
        # their new allocations, so drop and reload them (line items cascade).
        vouchers_loader.delete_all_vouchers(company_id)

    active_features = [
        label for name, label in [
            ("is_inventory_active", "Inventory"),
            ("is_multi_godown_active", "Multi-Godown"),
            ("is_batches_active", "Batches"),
            ("is_cost_centres_active", "Cost Centres"),
        ] if features.get(name, False)
    ]
    if active_features:
        print(f"  Active: {', '.join(active_features)}")
    else:
        print("  Basic accounting mode (no inventory features)")

    # ── Extract & Load Masters ────────────────────────────────────
    print("\n🚀 Starting sync...")

    # Always sync masters (they're small and fast)
    master_log_id = masters_loader.log_sync_start(
        company_id, sync_mode, "masters"
    )

    last_master_alterid = (
        masters_loader.get_last_alterid(company_id, "masters")
        if sync_mode == "incremental" else None
    )
    if last_master_alterid is not None:
        print(f"  ⚡ Incremental: masters with ALTERID > {last_master_alterid}")
        masters_extractor.min_alterid = last_master_alterid

    try:
        masters_data = masters_extractor.fetch_all_masters(features)
        masters_extractor.min_alterid = None
        masters_loader.refresh_ledger_balances(company_id, masters_extractor.fetch_ledger_balances())

        # Masters deleted in Tally: compare GUID sets per entity type.
        removed = {}
        for table, guids in masters_extractor.fetch_master_guids(features).items():
            n = masters_loader.delete_missing_masters(company_id, table, guids)
            if n:
                removed[table] = n
        if removed:
            masters_loader._refresh_hierarchy_views()
            print("  🗑️  Removed masters deleted in Tally: "
                  + ", ".join(f"{n} {t}" for t, n in removed.items()))
        master_stats = masters_loader.load_all_masters(
            company_id, masters_data, features
        )

        total_masters = sum(
            s.get("inserted", 0) + s.get("updated", 0)
            for s in master_stats.values()
        )
        max_alterid = max(
            (
                max(
                    (
                        int(r.get("ALTERID", r.get("alterid", 0)) or 0)
                        for r in records
                    ),
                    default=0,
                )
                for records in masters_data.values()
            ),
            default=0,
        )

        masters_loader.log_sync_complete(
            master_log_id,
            rows_fetched=sum(len(v) for v in masters_data.values()),
            rows_inserted=sum(s.get("inserted", 0) for s in master_stats.values()),
            rows_updated=sum(s.get("updated", 0) for s in master_stats.values()),
            rows_skipped=sum(s.get("skipped", 0) for s in master_stats.values()),
            max_alterid=max(max_alterid, last_master_alterid or 0),
            status="success",
        )
        print(f"  ✅ Masters loaded ({total_masters} records, FK resolution done)")

    except Exception as e:
        logger.error(f"Master extraction/load failed: {e}")
        masters_loader.log_sync_complete(
            master_log_id, status="failed", error_message=str(e)
        )
        print(f"  ❌ Masters failed: {e}")
        return 2

    # ── Extract & Load Vouchers ───────────────────────────────────
    if sync_mode == "range":
        v_start, v_end = start_date, end_date
    else:
        v_start, v_end = current_financial_year()

    if not args.masters_only:
        voucher_log_id = vouchers_loader.log_sync_start(
            company_id, sync_mode, "vouchers"
        )

        try:
            print(f"  📅 Voucher range: {v_start} → {v_end}")

            last_voucher_alterid = (
                vouchers_loader.get_last_alterid(company_id, "vouchers")
                if sync_mode == "incremental" else None
            )
            if last_voucher_alterid is not None:
                # True incremental: ask Tally only for vouchers created/edited
                # since the last successful sync, in a single request.
                print(f"  ⚡ Incremental: vouchers with ALTERID > {last_voucher_alterid}")
                vouchers_extractor.min_alterid = last_voucher_alterid
                vouchers_data = vouchers_extractor.fetch_vouchers(v_start, v_end, chunked=False)
                vouchers_extractor.min_alterid = None
                # Deletions don't bump any ALTERID, so compare GUID sets instead.
                tally_guids = vouchers_extractor.fetch_voucher_guids(v_start, v_end)
            else:
                vouchers_data = vouchers_extractor.fetch_vouchers(v_start, v_end)
                tally_guids = {v.get("GUID") for v in vouchers_data if v.get("GUID")}

            voucher_stats = vouchers_loader.load_vouchers(
                company_id, vouchers_data, features
            )
            if voucher_stats.get("failed"):
                # Recording this as a success would advance the ALTERID
                # watermark past the failed vouchers, and incremental syncs
                # would never fetch them again.
                raise RuntimeError(
                    f"{voucher_stats['failed']} of {len(vouchers_data)} vouchers failed to load"
                )

            # Remove vouchers Tally no longer has. Skipped when Tally returned
            # nothing at all, so an empty/failed response can never wipe a ledger.
            deleted = 0
            if tally_guids:
                deleted = vouchers_loader.delete_missing(company_id, v_start, v_end, tally_guids)
            elif vouchers_data:
                logger.warning("No voucher GUIDs returned; skipping deletion check")

            fetched_max = max((vouchers_loader.safe_int(v.get("ALTERID")) for v in vouchers_data),
                              default=0)
            vouchers_loader.log_sync_complete(
                voucher_log_id,
                rows_fetched=len(vouchers_data),
                rows_inserted=voucher_stats.get("inserted", 0),
                rows_updated=voucher_stats.get("updated", 0),
                rows_skipped=voucher_stats.get("skipped", 0),
                max_alterid=max(fetched_max, last_voucher_alterid or 0),
                status="success",
            )
            if deleted:
                print(f"  🗑️  Removed {deleted} vouchers deleted in Tally")
            print(
                f"  ✅ Vouchers loaded ({voucher_stats.get('inserted', 0) + voucher_stats.get('updated', 0)} records, "
                f"{voucher_stats.get('ledger_entries', 0)} ledger entries, "
                f"{voucher_stats.get('inventory_entries', 0)} inventory entries)"
            )

        except Exception as e:
            logger.error(f"Voucher extraction/load failed: {e}")
            vouchers_loader.log_sync_complete(
                voucher_log_id, status="failed", error_message=str(e)
            )
            print(f"  ❌ Vouchers failed: {e}")
            return 2

    # ── Update Company Sync Status ────────────────────────────────
    masters_loader.update_company_sync(company_id)

    # ── Reconciliation ────────────────────────────────────────────
    print("\n🔍 Running reconciliation...")
    reconciler = Reconciler(company_name)
    results = reconciler.run_all_checks(company_id, v_start, v_end)
    reconciler.close()

    has_failure = any(r["status"] == "FAIL" for r in results.values())

    # ── Final Summary ─────────────────────────────────────────────
    print()
    if has_failure:
        print("⚠️  Sync complete with reconciliation warnings.")
        exit_code = 1
    else:
        print("✅ Sync complete! All checks passed.")
        exit_code = 0

    # Cleanup
    masters_loader.close()
    vouchers_loader.close()

    return exit_code


# ── CLI ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="LedgerMind — Tally-to-PostgreSQL Sync Pipeline"
    )
    parser.add_argument(
        "--company",
        type=str,
        help="Company name (skip interactive selection)",
    )
    parser.add_argument(
        "--masters-only",
        action="store_true",
        help="Only sync master data (skip vouchers)",
    )
    parser.add_argument(
        "--reconcile-only",
        action="store_true",
        help="Only run reconciliation checks (no extraction)",
    )
    parser.add_argument(
        "--full-sync",
        action="store_true",
        help="Do a full sync (all data, no date range prompt)",
    )
    parser.add_argument(
        "--force-full-sync",
        action="store_true",
        help="Force a full wipe + reload (disaster recovery)",
    )

    args = parser.parse_args()
    sys.exit(run_pipeline(args))


if __name__ == "__main__":
    main()
