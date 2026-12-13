# CLAUDE.md — LedgerMind Backend

Guidance for Claude (and humans) working in this repo. Read this first.

## What this project is

LedgerMind pulls a company's full accounting dataset out of **Tally** (a desktop
accounting product whose data lives in an XML tree), **flattens it into a
normalized PostgreSQL schema**, and — downstream — will expose **Python analytics
tools + an LLM agent + a chat/charts frontend** so an accountant can ask questions
in plain language and get correct numbers and beautiful graphs.

This repo (`ledgermind-backend`) is **only the ingestion pipeline** today: Tally →
PostgreSQL. The tools/agent/frontend layers do not exist yet — see `roadmap.md`.

## How it actually works (verified against the code)

```
Tally (XML HTTP API on :9000)
   │  POST XML envelopes, receive XML
   ▼
extractors/   ── ET.fromstring → dict (base.TallyExtractor._xml_to_dict)
   │
   ▼
loaders/      ── psycopg2 UPSERT ON CONFLICT (tally_guid), ALTERID guard
   │             then multi-pass name→id FK resolution (UPDATE ... FROM)
   ▼
PostgreSQL    ── 16 tables + 2 materialized views (closure tables)
   │
   ▼
reconciler.py ── post-sync integrity checks
```

- **Wire format is XML, not JSON — and this is intentional.** Tally's internal engine
  is built on XML, so LedgerMind stays native rather than fighting it. `base.TallyExtractor`
  builds XML `<ENVELOPE>` collection-export requests and parses XML responses with stdlib
  `xml.etree.ElementTree`, converting to dicts so the rest of the pipeline is wire-format
  agnostic. Do not reintroduce a "JSON API" path.
- **Discovery first.** `extractors/discovery.py` reads Tally F11 flags
  (`ISINVENTORYON`, `ISMULTIGODOWNON`, `ISBATCHWISEON`, `ISCOSTCENTRESON`) so the
  pipeline only extracts/loads the entities a company actually uses.
- **Idempotency.** Every master/voucher upsert is keyed on `tally_guid` and only
  overwrites when the incoming Tally `ALTERID` is greater (`WHERE EXCLUDED.tally_alterid
  > table.tally_alterid`). `RETURNING (xmax = 0)` distinguishes insert vs update;
  `None` return = skipped (guard blocked it).
- **FK resolution is name-based and deferred.** Tally references parents by *name*.
  Loaders insert `parent_name` text first, then run `UPDATE ... FROM` passes
  (`loaders/masters.py::_resolve_all_fks`, `loaders/vouchers.py::_resolve_voucher_fks`)
  to fill integer FKs. Entity load order matters (groups→ledgers, units→stock_groups→
  stock_items, godowns before batches).
- **Vouchers are exploded.** Header → `vouchers`; `ALLLEDGERENTRIES.LIST` →
  `voucher_ledger_entries` (+ `cost_centre_allocations`); `ALLINVENTORYENTRIES.LIST`
  → `voucher_inventory_entries` (+ `godown_allocations`, which come from Tally's
  `BATCHALLOCATIONS.LIST`). On re-sync the loader DELETEs child rows and re-inserts.
- **Hierarchies are pre-flattened.** `sql/003_materialized_views.sql` builds
  `mv_group_ancestors` / `mv_stock_group_ancestors` (recursive CTE → closure table)
  so "sum everything under Sundry Debtors" is a JOIN, not a recursive query. Refreshed
  `CONCURRENTLY` after every masters load.
- **`raw_json` everywhere.** Every table keeps the full original Tally record in a
  JSONB column, so nothing extracted is ever lost even if a column isn't mapped yet.

## Layout

| Path | Role |
|---|---|
| `pipeline.py` | Interactive/CLI orchestrator. Entry point. |
| `config/settings.py` | `.env`-driven singleton `settings`. Tally URL, DB DSN, chunking, retries. |
| `extractors/base.py` | HTTP + retry/backoff, XML envelope builders, XML→dict, collection extraction. |
| `extractors/{discovery,company,masters,vouchers}.py` | Per-domain extractors. |
| `loaders/base.py` | psycopg2 pool, `get_cursor()` ctx mgr, sync_log, safe casts. |
| `loaders/{masters,vouchers}.py` | Upserts + FK resolution. |
| `reconciler.py` | Post-sync checks (counts, trial balance, FK integrity). |
| `sql/001_create_tables.sql` | Full schema (run automatically on first sync). |
| `sql/002_reconciliation.sql` | **NOT auto-run** by the pipeline today. |
| `sql/003_materialized_views.sql` | Closure-table matviews (auto-run). |

## Running it

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then set TALLY_URL, DB_*, CHUNK_INTERVAL
createdb ledgermind       # schema auto-creates on first run
python pipeline.py                                  # interactive
python pipeline.py --company "Acme" --full-sync     # non-interactive
python pipeline.py --company "Acme" --reconcile-only
```
Requires: Tally running with its HTTP API enabled on port 9000 (or an ngrok tunnel),
and a reachable PostgreSQL. Exit codes: `0` ok, `1` reconciliation FAIL, `2` extraction failure.

## Conventions to follow when editing

- **No new dependencies without reason.** Stack is deliberately tiny: `requests`,
  `psycopg2-binary`, `python-dotenv`. Extraction uses stdlib `xml.etree`.
- **All SQL is parameterized** (`%s` + tuple). Never string-format user/Tally data
  into SQL. Table names in reconciler f-strings are hardcoded literals only.
- **Use `settings` singleton** for config; never read `os.getenv` outside `config/`.
- **Tally fields come in ALLCAPS and vary**; loaders read with fallbacks
  (`record.get("NAME", record.get("name", ""))`) and cast via `safe_int` /
  `safe_numeric`. Keep that defensiveness.
- **Feature gating is load-bearing**: respect the `features` dict everywhere so
  simple companies stay cheap (no unused tables/indexes touched).
- Logging is via `logging.getLogger("ledgermind.<area>")`; keep the emoji/status
  print style in user-facing pipeline output.

## Known gaps / gotchas (confirm before relying on these)

1. ~~Reconciler does not compare against Tally~~ — **fixed**: `tally_vouchers` (GUID set
   equality for the range) and `tally_ledger_balances` (Tally closing = opening + synced
   lines; WARN if the range doesn't cover book history). Uses `Reconciler(company_name)`.
2. ~~Company scoping on extraction~~ — **fixed**: extractors carry `company_name` and
   every collection request sends `SVCURRENTCOMPANY` (test:
   `test_sync_targets_the_requested_company_not_the_active_one`).
3. ~~"Incremental" is re-fetch-then-skip~~ — **fixed**: `$AlterID > watermark` TDL filter
   (`extractor.min_alterid`), single request; watermark only advances on success;
   ledger closing balances refreshed every run (they change without an ALTERID bump).
4. `sql/002_reconciliation.sql` contains only commented reference queries; nothing to run.
5. **Daily chunking = ~365 HTTP round-trips** a year. Benchmark (`benchmarks/`): 5k vouchers
   at 100 ms Tally latency take 42 s daily vs 4.8 s monthly. Prefer `monthly`.
6. ~~No tests~~ — `pytest` suite (unit + end-to-end via `mock_tally/` + Postgres), CI in
   `.github/workflows/ci.yml`. Run: `TEST_DB_HOST=localhost TEST_DB_PASSWORD=… pytest`.
7. Deleted **vouchers** are removed (GUID-set diff per range). Deleted **masters** are not yet.
8. `mock_tally/` follows Tally's documented XML (TYPE attributes, `.LIST` nesting,
   `CATEGORYALLOCATIONS` → `COSTCENTREALLOCATIONS`, `rate/unit`). Confirm field-level
   details against a live TallyPrime export and add a captured fixture when possible.

When you touch any of these, update this section and `roadmap.md`.

---

## Testing & verification — START HERE if you're picking this up to test

Goal of this milestone: **prove a full extraction lands in local Postgres with the
financial data intact and correct**, then push the fixes to `main` so the tools/agent
work can begin. Nothing above the pipeline can be trusted until this is green.

### 0. One-time setup (fresh clone)

```bash
cd ledgermind-backend
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # .env is git-ignored — you must create your own
# edit .env: TALLY_URL (http://localhost:9000 or an ngrok URL), DB_* creds,
#            CHUNK_INTERVAL (start with "monthly" — far fewer HTTP calls than daily)

createdb ledgermind       # schema + matviews auto-create on first run
```
You also need: **Tally running with its XML/HTTP API enabled on port 9000**, with the
company you want to test loaded. Sanity-check connectivity before syncing:
```bash
curl -s -X POST http://localhost:9000 \
  -H "Content-Type: text/xml" \
  -d '<ENVELOPE><HEADER><TALLYREQUEST>Export Data</TALLYREQUEST></HEADER><BODY><EXPORTDATA><REQUESTDESC><REPORTNAME>List of Companies</REPORTNAME></REQUESTDESC></EXPORTDATA></BODY></ENVELOPE>'
# should return an XML list of companies, not a connection error
```

### 1. Run a sync

```bash
python pipeline.py --company "Your Company Name" --full-sync
```
Watch the console + `logs/sync_*.log`. Exit code `0` = ok, `1` = reconciliation FAIL,
`2` = extraction failure. **Exit 0 alone does NOT mean the data is correct** — see §3.

### 2. Verify the data actually landed (`psql -d ledgermind`)

```sql
-- (a) Did the sync log succeed with no errors?
SELECT entity_type, status, rows_fetched, rows_inserted, rows_updated,
       rows_skipped, error_message, completed_at
FROM sync_log ORDER BY started_at DESC LIMIT 10;

-- (b) Which features did discovery detect? (drives what SHOULD be populated)
SELECT * FROM company_feature_profiles;

-- (c) Master row counts — should be > 0 for groups/ledgers at minimum
SELECT 'groups' t, COUNT(*) FROM groups
UNION ALL SELECT 'ledgers', COUNT(*) FROM ledgers
UNION ALL SELECT 'stock_items', COUNT(*) FROM stock_items
UNION ALL SELECT 'vouchers', COUNT(*) FROM vouchers
UNION ALL SELECT 'voucher_ledger_entries', COUNT(*) FROM voucher_ledger_entries
UNION ALL SELECT 'voucher_inventory_entries', COUNT(*) FROM voucher_inventory_entries;

-- (d) Vouchers by type — sanity-check the mix (Sales/Purchase/Payment/Receipt/…)
SELECT voucher_type, COUNT(*) FROM vouchers GROUP BY voucher_type ORDER BY 2 DESC;

-- (e) FK resolution — every one of these MUST return 0
SELECT COUNT(*) AS ledgers_without_group
  FROM ledgers WHERE group_id IS NULL AND parent_name IS NOT NULL;
SELECT COUNT(*) AS stockitems_without_group
  FROM stock_items WHERE stock_group_id IS NULL AND parent_name IS NOT NULL;
SELECT COUNT(*) AS ledger_entries_without_ledger
  FROM voucher_ledger_entries WHERE ledger_id IS NULL;

-- (f) Hierarchy matviews populated?
SELECT COUNT(*) FROM mv_group_ancestors;
SELECT COUNT(*) FROM mv_stock_group_ancestors;

-- (g) raw_json preserved (nothing should be NULL)
SELECT COUNT(*) FROM ledgers WHERE raw_json IS NULL;
```

### 3. Cross-check the NUMBERS against Tally (this is the real test)

**Critical:** `reconciler.py` currently only checks Postgres-internal consistency — it
does **not** compare against Tally (see Known gaps #1). So a green reconciliation is
**not** proof of correctness. You must manually verify a handful of numbers against
Tally's own screens/reports:

- **Voucher count**: total vouchers in Postgres vs the same date range in Tally's Day Book.
- **A ledger's closing balance**: pick 2–3 ledgers, compare `ledgers.closing_balance`
  to the balance Tally shows for that ledger.
- **Trial balance total**: Tally's Trial Balance grand total vs Postgres.
- **One full voucher**: open a specific voucher in Tally, then
  `SELECT raw_json FROM vouchers WHERE voucher_number = '...'` and confirm the ledger
  entries + amounts + inventory lines all match, line for line.

If these match, the extraction is faithful. If not, that's the bug to chase.

### 4. Hammer the known-risky behaviours

- **Idempotency** — run the same `--full-sync` a second time. Row counts must **not**
  grow; `sync_log` should show updates/skips, not a fresh pile of inserts.
- **ALTERID versioning** — change one voucher (or ledger) in Tally, re-sync, and
  confirm the change appears in Postgres (and that *unchanged* rows were skipped).
- **Company scoping** (only if Tally has >1 company) — sync a specific `--company` and
  confirm the stored data belongs to *that* company, not whichever one is active in
  Tally. This is Known gap #2 — treat a mismatch here as a real bug, not test error.
- **Feature gating** — for a company with inventory OFF, confirm `stock_*` tables stay
  empty and no errors are thrown.

### 5. Debugging tips

- **See the wire traffic**: logging is INFO by default; temporarily set `level=logging.DEBUG`
  in `pipeline.py::setup_logging()` to log the actual XML payloads and responses.
- **Empty results / parse errors**: usually a Tally-side issue — wrong company active,
  API not enabled, or an unexpected XML shape. Inspect the raw response (DEBUG logs).
- **FK not resolving (§2e ≠ 0)**: almost always a name mismatch between child
  `parent_name` and parent `name` (trailing spaces, casing, renamed group). Query both
  sides and compare the exact strings.
- **Date parse warnings**: check `_parse_date` formats in `loaders/vouchers.py` against
  what Tally actually sent (in `raw_json`).
- Full-reset a company to re-test from scratch: `python pipeline.py --company "X" --force-full-sync`.

### 6. Definition of done (before merging to `main`)

- [ ] Full sync completes with exit code `0`.
- [ ] All FK-orphan checks in §2e return `0`.
- [ ] The manual Tally cross-checks in §3 match (voucher count, ≥2 ledger balances,
      trial-balance total, one full voucher line-for-line).
- [ ] Re-running the sync is idempotent (§4) and an ALTERID edit propagates.
- [ ] Any bug found is either fixed, or written up (repro steps + which file) in the PR.

### 7. Git workflow

Work on a branch, not `main`:
```bash
git checkout -b testing/pipeline-verification
# ... make fixes, commit with clear messages ...
git push -u origin testing/pipeline-verification
# open a PR into main; note what was tested and what was fixed
```
When you fix a Known gap above, update the "Known gaps / gotchas" section so it stays
honest for the next person.
</content>
</invoke>
