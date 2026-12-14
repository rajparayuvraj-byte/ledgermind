# LedgerMind: Tally Prime XML → PostgreSQL pipeline

[![CI](https://github.com/rajparayuvraj-byte/ledgermind/actions/workflows/ci.yml/badge.svg)](https://github.com/rajparayuvraj-byte/ledgermind/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791)

LedgerMind is a privacy-first prototype for Chartered Accountants. Its core is a
data pipeline that pulls a company's books out of **TallyPrime** over Tally's XML
HTTP API. Tally returns deeply nested XML, with vouchers that contain ledger
lines, which contain cost-category allocations, which contain cost-centre
splits. The pipeline **flattens that XML into 16 normalised PostgreSQL tables**
with real foreign keys, so the data can be queried with plain SQL.

- **Nested XML → relational.** Every `*.LIST` level becomes its own table, linked by foreign keys.
- **Truly incremental and idempotent.** After the first sync, Tally is asked only for objects whose `ALTERID` is above the last successful sync. Deletions are found by comparing GUID sets. Re-running a sync changes nothing.
- **Hierarchies flattened.** Recursive group trees become closure tables (materialized views), so a question like "all ledgers under Sundry Debtors" is a single join.
- **Feature-aware.** The pipeline reads the company's settings and skips inventory, godown and cost-centre work when those features are off in Tally.
- **Tested without Tally.** A mock Tally server speaks the same XML protocol. 79 tests and the CI run against it, so no Tally licence is needed.

## Try it yourself in about 10 minutes (Windows + Git Bash)

You don't need Tally or Docker. A built-in **mock Tally** stands in for TallyPrime, so all you need is Python and PostgreSQL. Do steps 1–3 once. After that, step 4 is a single command.

**1. Install the tools.** Use the default options unless a step below says otherwise.

| Tool | Where to get it | Note |
|---|---|---|
| Git for Windows (includes **Git Bash**) | https://git-scm.com/download/win | |
| Python 3.11 or newer | https://www.python.org/downloads/ | Tick **"Add python.exe to PATH"** on the first screen |
| PostgreSQL 16 | https://www.postgresql.org/download/windows/ (EDB installer) | **Write down the password** you choose for the `postgres` user. Keep port `5432`. You can skip Stack Builder at the end |

**2. Get the code.** Open **Git Bash** (Start menu → "Git Bash") and run:

```bash
git clone https://github.com/rajparayuvraj-byte/ledgermind.git
cd ledgermind/ledgermind-backend
python -m venv venv                  # creates an isolated Python environment
source venv/Scripts/activate         # your prompt now starts with (venv)
pip install -r requirements.txt
```

**3. Tell it your PostgreSQL password.**

```bash
cp .env.example .env
notepad .env                         # change DB_PASSWORD=your_password_here to your password, then save
```

**4. Run the demo.**

```bash
python demo.py
```

The demo creates the `ledgermind` database, runs a full sync of 2,000 synthetic vouchers, then edits, adds and deletes a few of them "in Tally" and runs an incremental sync. It finishes with a reconciliation report and a few sample queries. For a bigger run, use `python demo.py --vouchers 20000`.

To look at the tables yourself, open **SQL Shell (psql)** from the Start menu (press Enter to accept each default, then type your password) and try:

```sql
\c ledgermind
\dt
SELECT voucher_type, COUNT(*) FROM vouchers GROUP BY 1;
```

**Next time** you only need to open Git Bash and run `cd ledgermind/ledgermind-backend`, then `source venv/Scripts/activate`, then `python demo.py`.

<details>
<summary>Troubleshooting</summary>

- **`python: command not found`.** Re-run the Python installer, choose *Modify*, and tick *Add Python to environment variables*. Then close and reopen Git Bash.
- **`Could not connect to PostgreSQL`.** Check that `DB_PASSWORD` in `.env` matches the password you chose when installing PostgreSQL. Also check that the *postgresql-x64-16* service is running: press Win+R, type `services.msc`, and look for it in the list.
- **macOS or Linux.** The steps are the same, except you activate the environment with `source venv/bin/activate`.

This exact sequence runs on a fresh Windows machine in CI on every push (the `windows-quickstart` job).
</details>

### Other ways to run it

- **With Docker:** `docker compose up --build pipeline` starts PostgreSQL, the mock Tally and a full sync.
- **Against a real TallyPrime:** enable Tally's HTTP server (port 9000) and set `TALLY_URL` in `.env`. Then run `python pipeline.py`, which asks you to pick a company, or `python pipeline.py --company "Name" --full-sync`. See [`ledgermind-backend/README.md`](ledgermind-backend/README.md) for every flag.

---

## Architecture

```mermaid
flowchart LR
    T[(TallyPrime<br/>XML over HTTP :9000)] -->|ENVELOPE requests<br/>chunked by month| X[Extractors<br/>retry + backoff]
    X -->|XML → dict<br/>TYPE attrs unwrapped| L[Loaders]
    L -->|batched UPSERT<br/>GUID + ALTERID guard| P[(PostgreSQL)]
    P --> F[FK resolution<br/>name → id]
    F --> M[Closure views<br/>mv_group_ancestors]
    M --> R[Reconciler<br/>counts · trial balance · orphans]
    D[Discovery<br/>company features] -.decides what to sync.-> X
```

| Stage | Code | What it does |
|---|---|---|
| Discovery | `extractors/discovery.py` | Reads the company's Tally settings (inventory, godowns, batches, cost centres) |
| Extract | `extractors/` | Builds TDL collection requests pinned to the company (`SVCURRENTCOMPANY`), splits the voucher date range into chunks, and retries with exponential backoff |
| Flatten | `extractors/base.py::_xml_to_dict` | Turns repeated tags and `.LIST` tags into lists, unwraps `TYPE="…"` metadata, and keeps meaningful attributes |
| Load | `loaders/` | Batched `INSERT … ON CONFLICT … WHERE alterid >` upserts. Edited vouchers have their line items replaced; the raw JSON is kept on every row |
| Link | `loaders/*::_resolve_*_fks` | Tally refers to parents by **name**, so set-based UPDATEs turn names into integer foreign keys, and re-link them when something moves |
| Verify | `reconciler.py` | Checks **against live Tally**: the voucher GUID sets match exactly, and every ledger's Tally closing balance equals its opening balance plus the synced lines, to the paisa. Also checks row counts, that the trial balance nets to zero, and that no foreign keys are orphaned |

## From nested XML to rows: a worked example

Here is one sales voucher as Tally sends it (trimmed):

```xml
<VOUCHER VCHTYPE="Sales">
  <DATE TYPE="Date">20260412</DATE>
  <GUID TYPE="String">7abe…</GUID>
  <ALTERID TYPE="Number"> 812</ALTERID>
  <ALLLEDGERENTRIES.LIST>
    <LEDGERNAME>Gupta &amp; Sons</LEDGERNAME>
    <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-11800.00</AMOUNT>
  </ALLLEDGERENTRIES.LIST>
  <ALLLEDGERENTRIES.LIST>
    <LEDGERNAME>Sales</LEDGERNAME><AMOUNT>10000.00</AMOUNT>
    <CATEGORYALLOCATIONS.LIST>
      <COSTCENTREALLOCATIONS.LIST><NAME>Mumbai Branch</NAME><AMOUNT>10000.00</AMOUNT></COSTCENTREALLOCATIONS.LIST>
    </CATEGORYALLOCATIONS.LIST>
  </ALLLEDGERENTRIES.LIST>
  <ALLLEDGERENTRIES.LIST><LEDGERNAME>Output GST</LEDGERNAME><AMOUNT>1800.00</AMOUNT></ALLLEDGERENTRIES.LIST>
  <ALLINVENTORYENTRIES.LIST>
    <STOCKITEMNAME>Cotton Fabric</STOCKITEMNAME><RATE>125.00/Mtr</RATE><AMOUNT>10000.00</AMOUNT>
    <BATCHALLOCATIONS.LIST><GODOWNNAME>Bhiwandi Warehouse</GODOWNNAME>…</BATCHALLOCATIONS.LIST>
  </ALLINVENTORYENTRIES.LIST>
</VOUCHER>
```

It becomes:

| table | rows | linked to |
|---|---|---|
| `vouchers` | 1 | `party_ledger_id → ledgers` |
| `voucher_ledger_entries` | 3 (debit −11,800 · credit 10,000 · credit 1,800) | `ledger_id → ledgers`, `voucher_id → vouchers` |
| `cost_centre_allocations` | 1 (Mumbai Branch 10,000) | `ledger_entry_id → voucher_ledger_entries`, `cost_centre_id → cost_centres` |
| `voucher_inventory_entries` | 1 (rate 125.00) | `stock_item_id → stock_items` |
| `godown_allocations` | 1 | `inventory_entry_id`, `godown_id → godowns` |

## Schema

```mermaid
erDiagram
    companies ||--o{ groups : has
    companies ||--o{ ledgers : has
    companies ||--o{ vouchers : has
    companies ||--o{ stock_items : has
    companies ||--|| company_feature_profiles : has
    groups ||--o{ groups : "parent_id"
    groups ||--o{ ledgers : "group_id"
    ledgers ||--o{ voucher_ledger_entries : "ledger_id"
    ledgers ||--o{ vouchers : "party_ledger_id"
    vouchers ||--o{ voucher_ledger_entries : contains
    vouchers ||--o{ voucher_inventory_entries : contains
    voucher_ledger_entries ||--o{ cost_centre_allocations : splits
    cost_centres ||--o{ cost_centre_allocations : "cost_centre_id"
    cost_centres ||--o{ cost_centres : "parent_id"
    stock_groups ||--o{ stock_groups : "parent_id"
    stock_groups ||--o{ stock_items : "stock_group_id"
    units ||--o{ stock_items : "unit_id"
    stock_items ||--o{ voucher_inventory_entries : "stock_item_id"
    stock_items ||--o{ batches : has
    voucher_inventory_entries ||--o{ godown_allocations : splits
    godowns ||--o{ godown_allocations : "godown_id"
    godowns ||--o{ godowns : "parent_id"
```

There are also `sync_log` (an audit row per run) and two closure views:
`mv_group_ancestors` and `mv_stock_group_ancestors`, which hold
`(descendant, ancestor, depth)`. Full DDL is in [`ledgermind-backend/sql/`](ledgermind-backend/sql/).

```sql
-- Receivables across every nested debtor group, one join instead of a recursive CTE
SELECT SUM(l.closing_balance)
FROM ledgers l JOIN mv_group_ancestors a ON a.group_id = l.group_id
WHERE a.ancestor_name = 'Sundry Debtors';
```

## Testing

```bash
cd ledgermind-backend
pip install -r requirements.txt -r requirements-dev.txt
TEST_DB_HOST=localhost TEST_DB_PASSWORD=postgres pytest      # needs a Postgres; unit tests run without one
```

- **Incremental tests** (`tests/test_incremental_sync.py`) cover:
  - the second run fetching only edited and new vouchers;
  - the watermark never moving backwards, and a failed chunk not advancing it;
  - vouchers and masters deleted in Tally being removed, in both modes;
  - closing balances following voucher edits;
  - a feature switched on in Tally triggering a full pass;
  - the reconciler catching a missing voucher, a tampered amount, and a missing ledger.
- **Unit tests** cover XML flattening, Tally number, date and boolean formats, and month and year boundaries when chunking.
- **End-to-end tests** run the real CLI entry point against [`mock_tally/`](ledgermind-backend/mock_tally/), an HTTP server that imitates Tally's XML quirks: `TYPE` attributes, padded numbers, `NAME` attributes, `&amp;`, two-level cost-centre nesting, and `rate/unit` strings. They assert:
  - every nested element lands as a row, and every amount matches to the paisa;
  - every voucher balances, and the trial balance nets to zero;
  - no foreign keys are orphaned, and the closure views give the right depths;
  - re-running is idempotent, and an edited voucher replaces its old lines;
  - a ledger moved in Tally is re-linked;
  - a multi-company Tally syncs only the requested company;
  - a company without inventory leaves the inventory tables empty;
  - one bad voucher is isolated without losing the rest of its batch.
- **CI** runs the suite on Python 3.11, 3.12 and 3.13 with PostgreSQL 16 on Linux, runs the Docker demo end to end, and follows the Windows quick-start above step by step on `windows-latest`.

### Bugs the test suite caught

| # | Bug | Impact |
|---|---|---|
| 1 | Tally's `TYPE="Number"` attributes turned every field into a dict | Every sync crashed on the first master record |
| 2 | The voucher FK `UPDATE … FROM … JOIN` referenced its own target table | Every voucher load aborted on PostgreSQL |
| 3 | The closure views walked the tree **downward** | Hierarchy roll-ups missed all nested sub-groups |
| 4 | Masters and vouchers ignored the selected company | Data was stored under the wrong company |
| 5 | A ledger's FK was only filled when it was NULL | Ledgers moved in Tally kept their old group |
| 6 | `is_debit` was `amount > 0` | Debit and credit were inverted (Tally debits are negative) |
| 7 | Cost centres nested under `CATEGORYALLOCATIONS.LIST` were ignored | No cost-centre allocations were loaded |
| 8 | Rates like `120.00/Mtr` parsed as 0 | Every inventory rate was NULL |
| 9 | Blank parent on primary groups was stored as `''` | False orphan FKs |
| 10 | A PEP 701 f-string | Import failed on Python 3.11 |

## Performance

`ledgermind-backend/benchmarks/bench_pipeline.py` measures a full sync with
mock Tally and a local PostgreSQL 16, chunking by month. "Rows" counts voucher
headers, ledger lines, inventory lines and allocations.

| vouchers | rows written | before: per-row inserts | after: batched `execute_values` |
|---:|---:|---:|---:|
| 1,000 | 6,246 | 3,292 rows/s | **10,071 rows/s** |
| 5,000 | 31,363 | 3,534 rows/s | **12,352 rows/s** |
| 20,000 | 126,565 | 3,638 rows/s (34.8 s) | **11,747 rows/s (10.8 s)** |

Chunk size matters more than anything else when Tally is slow. With 100 ms of
latency per request and 5,000 vouchers:

| chunking | HTTP requests | time |
|---|---:|---:|
| daily | 374 | 42.1 s |
| monthly | 21 | **4.8 s** |

## Incremental sync

| run | what is requested from Tally |
|---|---|
| first sync / `--force-full-sync` | everything, chunked by month (`--force-full-sync` wipes the company's local rows first) |
| later runs | masters and vouchers with `$AlterID > watermark` (a TDL filter, one request), GUID-only lists of vouchers and masters to detect deletions, and ledger closing balances |

The watermark is the highest `ALTERID` recorded by the last **successful** run
in `sync_log`. If any chunk fails, the run fails and the watermark stays put, so
nothing is skipped on the next run. Ledger closing balances are always
refreshed, because editing a voucher moves a balance without bumping the
ledger's `ALTERID`.

Measured with 100 ms of Tally latency and 50 vouchers edited between runs:

| vouchers | full sync | incremental sync |
|---:|---:|---:|
| 5,000 | 5.6 s | **1.7 s** |
| 20,000 | 15.7 s | **2.3 s** (6.9x faster) |

## Design decisions

- **Deletions.** Deleting something in Tally bumps no `ALTERID`, so every run also fetches lightweight GUID-only lists and removes vouchers and masters that Tally no longer has. If Tally returns an empty list, nothing is deleted, so a failed response can never wipe a table. Foreign keys are `ON DELETE SET NULL`: a row that pointed at a deleted master keeps its name, and the orphan check reports it.
- **Features switched on later.** If inventory, godowns or cost centres are switched on in Tally between runs, the existing objects never got an `ALTERID` bump. The next run notices the change in the company's settings and does one full pass.
- **Ledger-balance check.** This check compares Tally's closing balance with the opening balance plus the synced lines. It is exact when the synced range covers the company's whole book history, which is the case for a company created in the current financial year. For older companies, it reports differences as WARN rather than FAIL.
- **Batches** are sub-objects of stock items in Tally and have no GUID of their own, so they are upserted but not checked for deletion.
- **Mock vs real Tally.** The mock reproduces TallyPrime's documented XML export format. If a real export ever disagrees, capture it into `tests/` as a fixture.

This repository is the data layer of LedgerMind. The roadmap's later phases (an analytics query layer, an LLM agent over it, and a chat frontend) build on these tables. See [`ledgermind-backend/roadmap.md`](ledgermind-backend/roadmap.md).

## Authors

Naitik Verma (original pipeline) · Yuvraj Rajpara (pipeline, test suite, mock Tally, bug fixes, batching, CI)
