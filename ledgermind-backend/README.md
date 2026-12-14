# 🧠 LedgerMind Backend

> New here? The [root README](../README.md) has a 10-minute Windows walkthrough
> (`python demo.py`, no Tally needed), the architecture, schema, tests and benchmarks.
> This page is the reference for running against a **real TallyPrime**.

An enterprise-grade, resilient Tally-to-PostgreSQL data pipeline. LedgerMind doesn't just copy data; it intelligently understands a company's Tally configuration and dynamically adapts its relational schema to match.

## 🌟 Key Features

- **Dynamic Schema Intelligence** — Queries Tally's F11 configuration before syncing. Automatically scales the schema and pipeline logic based on active features (Inventory, Multi-Godown, Batches, Cost Centres). Zero overhead for simple companies.
- **Native XML API** — Tally's internal engine is built on XML, so LedgerMind speaks Tally's native tongue directly. It sends XML `<ENVELOPE>` collection-export requests and parses the XML responses with Python's stdlib `xml.etree.ElementTree` (zero extra dependencies), converting them to plain dicts so the rest of the pipeline is wire-format agnostic.
- **16 Normalized Tables** — A fully resolved relational database with proper foreign keys.
- **High-Performance Hierarchies** — Automatically maintains PostgreSQL Materialized Views (`mv_group_ancestors`, `mv_stock_group_ancestors`) that flatten recursive Tally hierarchies into flat closure tables. Queries that used to take seconds now take milliseconds.
- **Idempotent Incremental Sync** — Uses Tally's `ALTERID` to sync only changed records on subsequent runs.
- **Chunked Extraction** — Daily or monthly chunks to prevent Tally HTTP F11 timeouts on massive datasets.
- **Automated Reconciliation** — Post-sync integrity audit verifies trial balance, row counts, and foreign key stability.

---

## 🚀 Quick Start Instructions

Follow these instructions to configure and run the LedgerMind pipeline.

### 1. Environment Setup

```bash
cd ledgermind-backend

# Create and activate a Python virtual environment
python3 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### 2. Configure Settings (`.env`)

LedgerMind is configured via a `.env` file.

```bash
cp .env.example .env
```

Open `.env` and configure your settings:
```env
# ── Tally Connection ──
# If Tally is running locally on the same machine:
TALLY_URL=http://localhost:9000
# If Tally is running remotely, use an ngrok URL:
# TALLY_URL=https://abc1234.ngrok-free.app

# ── PostgreSQL Database ──
DB_HOST=localhost
DB_PORT=5432
DB_NAME=ledgermind
DB_USER=postgres
DB_PASSWORD=your_secure_password

# ── Sync Performance ──
CHUNK_INTERVAL=monthly  # default; use "daily" only if Tally times out on a month
```

### 3. Database Initialization

Ensure PostgreSQL is running, then create an empty database. The pipeline will automatically create all tables and materialized views on its first run.

```bash
createdb ledgermind
```

### 4. Running the Pipeline

You can run the pipeline interactively (it will prompt you for company selection and date ranges):

```bash
python pipeline.py
```

**CLI Automation Flags:**
You can bypass the interactive prompts using CLI flags:

```bash
# Sync a specific company completely
python pipeline.py --company "My Company Name" --full-sync

# Disaster Recovery: Wipe local data for a company and re-sync from scratch
python pipeline.py --company "My Company Name" --force-full-sync

# Sync only Master data (Ledgers, Groups, Items) without Vouchers
python pipeline.py --masters-only

# Skip syncing and only run the reconciliation audit
python pipeline.py --company "My Company Name" --reconcile-only
```

---

## 🏗️ Dynamic Database Schema

LedgerMind creates up to **16 Tables and 2 Materialized Views**. The engine conditionally populates inventory, godown, cost centre, and batch tables *only* if the company has those features enabled in Tally.

### Pipeline Control & Logging
| Table | Description |
|---|---|
| `companies` | Tracks synced Tally companies |
| `company_feature_profiles` | Tracks which F11 F1/F2 features are active per company |
| `sync_log` | Audit trail of every extraction and loading job |

### Core Accounting (Always Active)
| Table | Description |
|---|---|
| `groups` | Account groups (recursive hierarchy) |
| `ledgers` | Account ledgers (FK → groups) |

### Inventory (Conditional)
| Table | Description |
|---|---|
| `units` | Units of measurement |
| `stock_groups` | Stock groups (recursive hierarchy) |
| `stock_items` | Stock items (FK → stock_groups, units) |

### Advanced Features (Conditional)
| Table | Description |
|---|---|
| `godowns` | Warehouses/locations (recursive hierarchy) |
| `cost_centres` | Profit/cost tracking (recursive hierarchy) |
| `batches` | Lot/Batch tracking (FK → stock_items, godowns) |

### Transactions (Vouchers)
Vouchers are exploded into normalized line items.
| Table | Description |
|---|---|
| `vouchers` | Voucher headers (Payment, Receipt, Sales, etc.) |
| `voucher_ledger_entries` | Accounting line items (FK → ledgers) |
| `cost_centre_allocations` | CC breakdown for a ledger entry (FK → cost_centres) |
| `voucher_inventory_entries` | Inventory line items (FK → stock_items) |
| `godown_allocations` | Location breakdown for an inventory entry (FK → godowns) |

### Materialized Views (Performance Layer)
| View | Description |
|---|---|
| `mv_group_ancestors` | Flattens accounting groups. Instantly find all ledgers under "Sundry Debtors". |
| `mv_stock_group_ancestors` | Flattens inventory groups. Instantly query sales for a parent category. |

---

## ⚙️ Architecture

```
Tally F11 Discovery → Schema/Index Adaptation
                             ↓
Tally (Native XML API) → Extractors → Loaders → PostgreSQL
                                              ↓
                                 Materialized View Refresh
                                              ↓
                                      Reconciler Audit
```

1. **Discovery**: Queries Tally F11 to profile the company.
2. **Extractors**: Send XML `<ENVELOPE>` collection-export requests to Tally via Port 9000 (with retry + exponential backoff), then convert the XML responses to dicts.
3. **Loaders**: Consume the parsed records and perform PostgreSQL `UPSERT (ON CONFLICT DO UPDATE)` based on Tally `GUID`. Only updates records where Tally's `ALTERID` is greater than the local `tally_alterid`.
4. **FK Resolution**: Because Tally entities reference parents by *Name* (not ID), LedgerMind runs a multi-pass name-matching resolution step to establish integer Foreign Keys in PostgreSQL.
5. **Reconciliation**: Runs automatic integrity audits post-sync.
