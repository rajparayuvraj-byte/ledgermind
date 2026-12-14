# LedgerMind — Roadmap

Goal: **an accountant chats in plain English → correct accounting answers and
beautiful graphs**, backed by trustworthy Tally data.

The path has four layers. We finish and *harden* each before leaning on the next,
because every layer above only ever works if the numbers underneath are correct.

```
 Tally ──▶ [1] Ingestion pipeline ──▶ Postgres ──▶ [2] Python tools ──▶ [3] Agent ──▶ [4] Frontend
            (built, tested)            (schema)      (query layer)       (LLM)        (chat + charts)
```

---

## Phase 1 — Trust the pipeline ✅ DONE

Delivered: pytest suite + mock Tally, CI (Linux + Windows), Tally-side reconciliation,
company scoping, true ALTERID incremental sync, voucher and master deletion handling.
Remaining nice-to-have: capture a real TallyPrime export as a test fixture.

The pipeline is written but unverified. Nothing above it is worth building until a
sync is provably correct. Everything here is about **proving the data is right**.

**1.1 Test scaffolding**
- Add `pytest`; create `tests/` with fixtures of captured Tally XML responses
  (save real `_post_xml` payloads to `tests/fixtures/*.xml`).
- Unit tests, no Tally/DB needed:
  - `base._xml_to_dict` / `_extract_collection` (repeated tags, `.LIST`, attrs, empty).
  - `safe_int` / `safe_numeric` (commas, blanks, None), date parsers.
  - chunk generation (`_generate_chunks` daily/monthly, month/year boundaries).
- Integration tests against a **disposable test Postgres** (Docker):
  - idempotency — sync the same fixture twice, assert 0 net changes on the 2nd run;
  - ALTERID guard — bump ALTERID, assert update; keep it, assert skip;
  - FK resolution — assert 0 orphans after load; voucher explosion counts.

**1.2 Fix the correctness gaps flagged in `CLAUDE.md`**
- **Real reconciliation**: pull Tally's own aggregates (Trial Balance report, voucher
  counts) and diff against Postgres — that's the actual proof of a good sync.
- **Company scoping**: pass `SVCURRENTCOMPANY` in masters/vouchers extraction, or
  otherwise pin the target company; add a multi-company test.
- Wire `sql/002_reconciliation.sql` into the run (or delete it if superseded).
- Decide incremental strategy: either implement true `ALTERID`-filtered extraction
  or document "full re-fetch + guard" as intentional.

**1.3 One clean end-to-end run** against a real Tally company, reconciliation green.
Fix the README's stale "JSON API" wording while here.

**Exit criteria:** a full sync of a real company reconciles to zero material variance
vs Tally, is idempotent on re-run, and CI runs the unit suite on every change.

---

## Phase 2 — Python analytics tools (the query layer)

A small library of **typed, parameterized functions** over Postgres — one function per
accounting question. These are the vocabulary the agent will speak; they must be
correct, read-only, and safe.

- New package, e.g. `analytics/` (or a `ledgermind-tools` module). Each tool:
  - takes structured args (company_id, date range, group/ledger filters);
  - returns **structured data** (records + a small metadata header), never prose;
  - runs one reviewed, parameterized SQL query using the closure-table matviews.
- Starter tool set (accountant's real questions):
  - `trial_balance`, `profit_and_loss`, `balance_sheet`
  - `ledger_statement(ledger)`, `outstanding_receivables` / `payables` (ageing)
  - `sales_trend(period)`, `top_parties(by=sales|purchase)`
  - `cash_and_bank_position`, `voucher_search(filters)`
  - inventory: `stock_summary`, `stock_movement(item)`, `inventory_ageing`
- Ship each with a docstring + JSON schema (this doubles as the agent tool spec) and a
  golden-number test asserting the query against a known fixture dataset.
- **Security posture now**: create a Postgres role with `SELECT`-only grants; all
  tools run as that role. Decide open-ended querying policy (see Phase 3).

**Exit criteria:** every tool returns correct numbers on the fixture company and is
callable as a plain Python function with a stable schema.

---

## Phase 3 — The agent

Wrap the Phase-2 tools in an LLM that does tool-calling. Use the latest Claude
(**Opus 4.8** for the hard reasoning path, **Sonnet** for cheaper/faster turns).

- **Recommended shape — curated tools + guarded SQL fallback:**
  1. Claude gets the Phase-2 functions as tools (deterministic, safe, cover ~80% of
     questions) — this keeps common answers exact and auditable.
  2. Add one `run_readonly_sql(query)` tool executed as the SELECT-only role, inside a
     transaction with a statement timeout and row cap, for the long tail. The schema +
     matview docs go in the system prompt so Claude writes valid SQL.
- **Output contract for charts:** when a question is visual, the agent returns a
  structured **chart spec** (type, series, axes, encodings) alongside the data — the
  frontend renders it. The agent never draws pixels; it emits data + intent.
- **Grounding & honesty:** answers cite which tool/query produced them; the agent must
  say "no data" rather than invent numbers. Log every tool call for audit.
- Packaging: expose the tools via an **MCP server** (reusable by Claude Code / desktop /
  the app) and/or the Claude Agent SDK. A thin `FastAPI` service hosts the chat endpoint
  with streaming.

**Exit criteria:** a set of ~30 benchmark accountant questions answer correctly, every
number traceable to a tool call, open-ended queries sandboxed to read-only.

---

## Phase 4 — Frontend (chat + charts)

- Stack: Next.js/React + TypeScript, streaming chat, a charting lib (Recharts/Visx).
  Render charts from the agent's structured chart spec, not from model-drawn images.
- **Design the charts deliberately** — load the `dataviz` skill before writing any
  chart code so the visuals are consistent, accessible, and good in light/dark.
- Features: company switcher, date-range control, chat with inline charts + data
  tables, "show me the numbers / the SQL" drill-down for trust, export (PNG/CSV/PDF).
- AuthN/AuthZ + per-company data isolation before anything leaves localhost.

**Exit criteria:** an accountant selects a company, asks in plain English, and gets a
correct answer with a clean chart they can trust and export.

---

## Cross-cutting (start early, carry throughout)

- **Security:** SELECT-only DB role for tools/agent; secrets only in `.env`; never
  expose raw SQL execution to end users; audit-log all agent tool calls.
- **CI:** run the unit suite on every push; integration suite against Dockerized PG.
- **Scheduling:** once trusted, run syncs on a cron/scheduled agent (incremental).
- **Docs discipline:** keep `CLAUDE.md` (how it works + gaps) and this file in sync as
  reality changes.

## Immediate next actions

1. Stand up `pytest` + `tests/fixtures/` from captured Tally XML.
2. Write the idempotency + FK-resolution integration tests (Dockerized Postgres).
3. Implement real Tally-vs-Postgres reconciliation and fix company scoping.
4. Do one clean, reconciled end-to-end sync of a real company.
</content>
