# LedgerMind Backend — Implementation Plan

A resilient, enterprise-grade Tally-to-PostgreSQL pipeline with 100% data integrity guarantees.

## Project Structure

```
ledgermind-backend/
├── config/
│   └── settings.py          # All configuration (DB creds, Tally host, chunk size)
├── sql/
│   ├── 001_staging_schema.sql    # Step 1: Staging tables + sync log
│   ├── 002_materialized_views.sql # Step 4: Flattening views
│   └── 003_reconciliation.sql    # Step 5: Reconciliation queries
├── logs/                         # Runtime log output
├── extractor.py             # Step 2: Tally HTTP extraction (chunked)
├── loader.py                # Step 3: PostgreSQL upsert logic
├── reconciler.py            # Step 5: Tally vs Postgres audit
├── pipeline.py              # Orchestrator: ties extract → load → reconcile
├── requirements.txt         # Dependencies
└── README.md                # Usage guide
```

---

## Phase 1: Resilient Staging Schema

### [NEW] [001_staging_schema.sql](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/sql/001_staging_schema.sql)

Creates 3 core tables:

| Table | Purpose |
|---|---|
| `tally_masters` | Stores Ledgers, Groups, Cost Centres, Stock Items etc. |
| `tally_vouchers` | Stores all transaction vouchers (Sales, Purchase, Journal, etc.) |
| `sync_log` | Audit trail of every extraction run — timestamp, chunk range, row counts, status |

**Key design decisions:**
- `tally_guid TEXT PRIMARY KEY` — Tally's GUID is the universal dedup key
- `tally_alterid BIGINT` — used for version comparison during upserts
- `raw_json_data JSONB` — schema-resilient storage; won't break on custom fields
- `entity_type TEXT` — distinguishes Ledger vs Group vs Stock Item within `tally_masters`
- `GIN index` on `raw_json_data` for fast JSONB queries
- `synced_at TIMESTAMPTZ DEFAULT NOW()` — tracks when each record was last synced

---

## Phase 2: Intelligent Chunked Extraction

### [NEW] [extractor.py](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/extractor.py)

Handles all communication with Tally's Port 9000 HTTP server.

**Masters extraction:**
- Single request per entity type (Ledger, Group, Cost Centre, Stock Item, etc.)
- Uses Tally's native JSON export via `EXPORTFORMAT: JSON`
- Returns a list of parsed JSON objects with their GUIDs and AlterIDs

**Voucher extraction (chunked):**
- Iterates through the financial year in configurable chunks (daily/weekly/monthly)
- Uses `SVFROMDATE` and `SVTODATE` to slice the date range
- Each chunk is a separate HTTP POST to prevent Tally timeouts

**Resilience features:**
- Retry with exponential backoff (3 attempts, 2s → 4s → 8s)
- Per-chunk error handling — a failed chunk is logged but doesn't kill the run
- Request timeout of 120s per chunk
- Structured logging for every request/response

### [NEW] [config/settings.py](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/config/settings.py)

Centralized configuration:
- `TALLY_HOST`, `TALLY_PORT` (default: `localhost:9000`)
- `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`
- `CHUNK_INTERVAL` — `daily`, `weekly`, or `monthly`
- `FY_START`, `FY_END` — financial year boundaries
- `MAX_RETRIES`, `RETRY_BACKOFF`
- Loaded from environment variables with sensible defaults

---

## Phase 3: Secure Upsert Loading

### [NEW] [loader.py](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/loader.py)

Handles all PostgreSQL write operations.

**Core upsert logic:**
```sql
INSERT INTO tally_masters (tally_guid, tally_alterid, entity_type, raw_json_data)
VALUES (%s, %s, %s, %s)
ON CONFLICT (tally_guid) DO UPDATE
SET raw_json_data = EXCLUDED.raw_json_data,
    tally_alterid = EXCLUDED.tally_alterid,
    synced_at = NOW()
WHERE EXCLUDED.tally_alterid > tally_masters.tally_alterid;
```

**Key features:**
- `psycopg2` with connection pooling (`SimpleConnectionPool`)
- Parameterized queries — zero SQL injection risk
- Batch upserts using `executemany()` for throughput
- AlterID guard: only overwrites if incoming version is newer
- Returns count of inserted vs updated vs skipped rows
- Writes summary to `sync_log` table after each batch

---

## Phase 4: High-Performance Flattening

### [NEW] [002_materialized_views.sql](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/sql/002_materialized_views.sql)

Creates materialized views that transform JSONB blobs into clean relational rows.

**`mv_ledgers`** — Flattened ledger master data:
- `guid`, `name`, `parent`, `opening_balance`, `closing_balance`, etc.
- Extracted via `raw_json_data->>'LEDGERNAME'` operators

**`mv_vouchers`** — Flattened voucher data with exploded ledger entries:
- Uses `jsonb_array_elements()` to unroll `ALLLEDGERENTRIES.LIST`
- Each ledger entry in a voucher gets its own row
- Fields: `voucher_guid`, `voucher_number`, `date`, `voucher_type`, `ledger_name`, `amount`, `is_debit`

**`mv_voucher_inventory`** — Inventory allocation entries (if applicable):
- Unrolls `INVENTORYENTRIES.LIST` for stock items within vouchers

**Unique indexes** on all views to enable `REFRESH MATERIALIZED VIEW CONCURRENTLY`.

---

## Phase 5: Automated Reconciliation

### [NEW] [reconciler.py](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/reconciler.py)

Mathematically proves data integrity by comparing Tally aggregates against PostgreSQL aggregates.

**Reconciliation checks:**
1. **Row count check** — Total masters/vouchers in Tally vs rows in Postgres
2. **Trial Balance check** — Sum of closing balances from Tally's Trial Balance API vs `SUM(closing_balance)` on `mv_ledgers`
3. **Daybook totals check** — Sum of debit/credit amounts from Tally vs `SUM(amount)` on `mv_vouchers`

**Output:**
- Logs pass/fail for each check with exact numbers
- Returns a structured reconciliation report (dict) for the orchestrator

### [NEW] [003_reconciliation.sql](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/sql/003_reconciliation.sql)

Pre-built SQL queries for:
- `SELECT SUM(closing_balance) FROM mv_ledgers`
- `SELECT SUM(amount) FROM mv_vouchers WHERE is_debit = true`
- `SELECT COUNT(*) FROM tally_masters / tally_vouchers`

---

## Phase 6: Pipeline Orchestrator

### [NEW] [pipeline.py](file:///Users/naitikkx/Programming/tally22psql/ledgermind-backend/pipeline.py)

Single entry point that chains all phases:

```
1. Extract Masters from Tally → Load into tally_masters
2. Extract Vouchers (chunked) from Tally → Load into tally_vouchers
3. Refresh Materialized Views (CONCURRENTLY)
4. Run Reconciliation checks
5. Log final summary to sync_log
```

**Features:**
- CLI arguments for selective runs (e.g., `--masters-only`, `--reconcile-only`, `--date-range`)
- Structured logging to both console and `logs/` directory
- Exit codes: 0 = success, 1 = reconciliation mismatch, 2 = extraction failure

---

## Open Questions

> [!IMPORTANT]
> **PostgreSQL connection details** — Do you already have a PostgreSQL instance running? Should I set up config to read from a `.env` file, or do you prefer `settings.py` with env vars?

> [!IMPORTANT]
> **Tally company details** — Is your Tally running on the same machine (`localhost:9000`), or a remote server? Do you need multi-company support (extracting from multiple Tally companies)?

> [!IMPORTANT]
> **Financial year range** — What FY should we default to? (e.g., April 2024 – March 2025)

> [!IMPORTANT]
> **Chunk granularity for vouchers** — For your data volume, would daily chunks work, or do you need monthly? (Daily is safer for large companies with 10K+ vouchers/day)

---

## Verification Plan

### Automated Tests
```bash
# Run the full pipeline against a test Tally instance
python pipeline.py --full-sync

# Run reconciliation only
python pipeline.py --reconcile-only
```

### Manual Verification
1. Compare row counts in `tally_masters` and `tally_vouchers` against Tally's data
2. Run the reconciliation module and verify all checks pass
3. Query `mv_ledgers` and `mv_vouchers` to confirm clean, queryable data
4. Test idempotency by running the pipeline twice and confirming zero duplicates
5. Test AlterID versioning by modifying a voucher in Tally and re-syncing
