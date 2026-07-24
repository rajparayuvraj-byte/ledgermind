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

1. **Reconciler does not actually compare against Tally.** Despite its docstring and
   importing `MastersExtractor`, `reconciler.py` only checks PostgreSQL-internal
   consistency (row counts, trial-balance-nets-to-zero, orphan FKs). True Tally-vs-DB
   reconciliation is unimplemented. High-priority for the testing phase.
2. **Company scoping on extraction.** `discovery` sends `SVCURRENTCOMPANY`, but
   `MastersExtractor` / `VouchersExtractor` do **not** — they extract from whatever
   company is active in Tally. Verify/repair before trusting multi-company syncs.
3. **"Incremental" is re-fetch-then-skip.** `get_last_alterid()` exists but is unused;
   incremental mode still fetches the full FY of vouchers and relies on the ALTERID
   upsert guard to skip unchanged rows. Not true incremental extraction.
4. **`sql/002_reconciliation.sql` is never executed** by `pipeline.py` (only 001 & 003).
5. **Daily chunking = ~365 HTTP round-trips** for a full year. Correct but slow;
   `monthly` is faster where Tally won't time out.
6. **No tests exist yet.** Testing is the current milestone (see `roadmap.md`).

When you touch any of these, update this section and `roadmap.md`.
</content>
</invoke>
