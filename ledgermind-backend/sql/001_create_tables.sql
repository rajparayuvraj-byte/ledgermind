-- =============================================================================
-- LedgerMind — Database Schema
-- =============================================================================
-- Creates all tables with proper foreign keys and indexes.
-- Run this once against your PostgreSQL database:
--   psql -U postgres -d ledgermind -f sql/001_create_tables.sql
-- =============================================================================

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────────
-- 1. companies — Sync anchor, tracks which Tally companies have been synced
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS companies (
    id                  SERIAL PRIMARY KEY,
    tally_company_name  TEXT UNIQUE NOT NULL,
    last_full_sync      TIMESTAMPTZ,             -- NULL = never synced
    created_at          TIMESTAMPTZ DEFAULT NOW()
);

-- ─────────────────────────────────────────────────────────────────────────────
-- 2. groups — Accounting Groups (self-referencing parent-child hierarchy)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS groups (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    parent_name     TEXT,                        -- raw name from Tally
    parent_id       INT REFERENCES groups(id) ON DELETE SET NULL,   -- resolved FK
    is_revenue      BOOLEAN DEFAULT FALSE,
    is_addable      BOOLEAN DEFAULT TRUE,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_groups_company ON groups(company_id);
CREATE INDEX IF NOT EXISTS idx_groups_parent ON groups(parent_id);
CREATE INDEX IF NOT EXISTS idx_groups_name ON groups(company_id, name);

-- ─────────────────────────────────────────────────────────────────────────────
-- 3. ledgers — Accounting Ledgers (FK → groups)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ledgers (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    parent_name     TEXT,                        -- Group name from Tally
    group_id        INT REFERENCES groups(id) ON DELETE SET NULL,   -- resolved FK
    opening_balance NUMERIC(18,2) DEFAULT 0,
    closing_balance NUMERIC(18,2) DEFAULT 0,
    country_name    TEXT,
    ledger_state    TEXT,
    gst_in          TEXT,
    credit_period   INT,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ledgers_company ON ledgers(company_id);
CREATE INDEX IF NOT EXISTS idx_ledgers_group ON ledgers(group_id);
CREATE INDEX IF NOT EXISTS idx_ledgers_name ON ledgers(company_id, name);

-- ─────────────────────────────────────────────────────────────────────────────
-- 4. stock_groups — Inventory Groups (self-referencing parent-child)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS stock_groups (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    parent_name     TEXT,
    parent_id       INT REFERENCES stock_groups(id) ON DELETE SET NULL,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_stock_groups_company ON stock_groups(company_id);
CREATE INDEX IF NOT EXISTS idx_stock_groups_parent ON stock_groups(parent_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 5. units — Inventory Units of Measurement
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS units (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    formal_name     TEXT,
    is_compound     BOOLEAN DEFAULT FALSE,
    first_unit      TEXT,
    conversion      NUMERIC(18,4),
    second_unit     TEXT,
    decimal_places  INT DEFAULT 0,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_units_company ON units(company_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_units_name ON units(company_id, name);

-- ─────────────────────────────────────────────────────────────────────────────
-- 6. stock_items — Inventory Stock Items (FK → stock_groups, units)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS stock_items (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    parent_name     TEXT,
    stock_group_id  INT REFERENCES stock_groups(id) ON DELETE SET NULL,
    base_units      TEXT,
    unit_id         INT REFERENCES units(id) ON DELETE SET NULL,
    opening_balance NUMERIC(18,4) DEFAULT 0,
    opening_rate    NUMERIC(18,4) DEFAULT 0,
    opening_value   NUMERIC(18,2) DEFAULT 0,
    gst_applicable  TEXT,
    hsn_code        TEXT,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_stock_items_company ON stock_items(company_id);
CREATE INDEX IF NOT EXISTS idx_stock_items_group ON stock_items(stock_group_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 7. vouchers — All Transaction Voucher Headers
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS vouchers (
    id                  SERIAL PRIMARY KEY,
    company_id          INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid          TEXT UNIQUE NOT NULL,
    tally_alterid       BIGINT,
    voucher_number      TEXT,
    voucher_type        TEXT NOT NULL,
    date                DATE NOT NULL,
    party_ledger_name   TEXT,
    party_ledger_id     INT REFERENCES ledgers(id) ON DELETE SET NULL,
    narration           TEXT,
    reference           TEXT,
    is_cancelled        BOOLEAN DEFAULT FALSE,
    is_optional         BOOLEAN DEFAULT FALSE,
    total_amount        NUMERIC(18,2),
    raw_json            JSONB NOT NULL,
    synced_at           TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_vouchers_company ON vouchers(company_id);
CREATE INDEX IF NOT EXISTS idx_vouchers_type ON vouchers(voucher_type);
CREATE INDEX IF NOT EXISTS idx_vouchers_date ON vouchers(date);
CREATE INDEX IF NOT EXISTS idx_vouchers_party ON vouchers(party_ledger_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 8. voucher_ledger_entries — Exploded ALLLEDGERENTRIES_LIST
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS voucher_ledger_entries (
    id              SERIAL PRIMARY KEY,
    voucher_id      INT NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    ledger_name     TEXT NOT NULL,
    ledger_id       INT REFERENCES ledgers(id) ON DELETE SET NULL,
    amount          NUMERIC(18,2) NOT NULL,
    -- Tally XML exports debits as negative amounts (ISDEEMEDPOSITIVE=Yes)
    is_debit        BOOLEAN GENERATED ALWAYS AS (amount < 0) STORED,
    raw_json        JSONB
);

CREATE INDEX IF NOT EXISTS idx_vle_voucher ON voucher_ledger_entries(voucher_id);
CREATE INDEX IF NOT EXISTS idx_vle_ledger ON voucher_ledger_entries(ledger_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 9. voucher_inventory_entries — Exploded ALLINVENTORYENTRIES_LIST
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS voucher_inventory_entries (
    id              SERIAL PRIMARY KEY,
    voucher_id      INT NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    stock_item_name TEXT NOT NULL,
    stock_item_id   INT REFERENCES stock_items(id) ON DELETE SET NULL,
    rate            NUMERIC(18,4),
    actual_qty      TEXT,
    billed_qty      TEXT,
    amount          NUMERIC(18,2),
    raw_json        JSONB
);

CREATE INDEX IF NOT EXISTS idx_vie_voucher ON voucher_inventory_entries(voucher_id);
CREATE INDEX IF NOT EXISTS idx_vie_stock ON voucher_inventory_entries(stock_item_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 10. company_feature_profiles — Tally F11 feature flags per company
-- ─────────────────────────────────────────────────────────────────────────────
-- Populated during the discovery phase by querying Tally's F11 config.
-- Used by the pipeline to conditionally skip extractors for unused features.
CREATE TABLE IF NOT EXISTS company_feature_profiles (
    company_id              INT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    is_inventory_active     BOOLEAN DEFAULT FALSE,
    is_multi_godown_active  BOOLEAN DEFAULT FALSE,
    is_batches_active       BOOLEAN DEFAULT FALSE,
    is_cost_centres_active  BOOLEAN DEFAULT FALSE,
    discovered_at           TIMESTAMPTZ DEFAULT NOW()
);

-- ─────────────────────────────────────────────────────────────────────────────
-- 11. godowns — Warehouse / Storage Locations (self-referencing hierarchy)
-- ─────────────────────────────────────────────────────────────────────────────
-- Only populated when is_multi_godown_active = TRUE
CREATE TABLE IF NOT EXISTS godowns (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    parent_name     TEXT,
    parent_id       INT REFERENCES godowns(id) ON DELETE SET NULL,
    has_sub_godowns BOOLEAN DEFAULT FALSE,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_godowns_company ON godowns(company_id);
CREATE INDEX IF NOT EXISTS idx_godowns_parent ON godowns(parent_id);
CREATE INDEX IF NOT EXISTS idx_godowns_name ON godowns(company_id, name);

-- ─────────────────────────────────────────────────────────────────────────────
-- 12. godown_allocations — Per-voucher inventory entry godown breakdown
-- ─────────────────────────────────────────────────────────────────────────────
-- Only populated when is_multi_godown_active = TRUE
-- Each inventory entry can be split across multiple godowns
CREATE TABLE IF NOT EXISTS godown_allocations (
    id                      SERIAL PRIMARY KEY,
    inventory_entry_id      INT NOT NULL REFERENCES voucher_inventory_entries(id) ON DELETE CASCADE,
    godown_name             TEXT NOT NULL,
    godown_id               INT REFERENCES godowns(id) ON DELETE SET NULL,
    rate                    NUMERIC(18,4),
    amount                  NUMERIC(18,2),
    actual_qty              TEXT,
    billed_qty              TEXT,
    raw_json                JSONB
);

CREATE INDEX IF NOT EXISTS idx_ga_entry ON godown_allocations(inventory_entry_id);
CREATE INDEX IF NOT EXISTS idx_ga_godown ON godown_allocations(godown_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 13. cost_centres — Cost/Profit Centres (self-referencing hierarchy)
-- ─────────────────────────────────────────────────────────────────────────────
-- Only populated when is_cost_centres_active = TRUE
CREATE TABLE IF NOT EXISTS cost_centres (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    parent_name     TEXT,
    parent_id       INT REFERENCES cost_centres(id) ON DELETE SET NULL,
    category        TEXT,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cc_company ON cost_centres(company_id);
CREATE INDEX IF NOT EXISTS idx_cc_parent ON cost_centres(parent_id);
CREATE INDEX IF NOT EXISTS idx_cc_name ON cost_centres(company_id, name);

-- ─────────────────────────────────────────────────────────────────────────────
-- 14. cost_centre_allocations — Per-voucher ledger entry cost centre breakdown
-- ─────────────────────────────────────────────────────────────────────────────
-- Only populated when is_cost_centres_active = TRUE
-- Each ledger entry can be allocated across multiple cost centres
CREATE TABLE IF NOT EXISTS cost_centre_allocations (
    id                  SERIAL PRIMARY KEY,
    ledger_entry_id     INT NOT NULL REFERENCES voucher_ledger_entries(id) ON DELETE CASCADE,
    cost_centre_name    TEXT NOT NULL,
    cost_centre_id      INT REFERENCES cost_centres(id) ON DELETE SET NULL,
    amount              NUMERIC(18,2),
    raw_json            JSONB
);

CREATE INDEX IF NOT EXISTS idx_cca_entry ON cost_centre_allocations(ledger_entry_id);
CREATE INDEX IF NOT EXISTS idx_cca_cc ON cost_centre_allocations(cost_centre_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 15. batches — Batch/Lot tracking for stock items
-- ─────────────────────────────────────────────────────────────────────────────
-- Only populated when is_batches_active = TRUE
CREATE TABLE IF NOT EXISTS batches (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    tally_guid      TEXT UNIQUE NOT NULL,
    tally_alterid   BIGINT,
    name            TEXT NOT NULL,
    stock_item_name TEXT,
    stock_item_id   INT REFERENCES stock_items(id) ON DELETE SET NULL,
    godown_name     TEXT,
    godown_id       INT REFERENCES godowns(id) ON DELETE SET NULL,
    mfg_date        DATE,
    expiry_date     DATE,
    opening_balance NUMERIC(18,4) DEFAULT 0,
    opening_rate    NUMERIC(18,4) DEFAULT 0,
    opening_value   NUMERIC(18,2) DEFAULT 0,
    raw_json        JSONB NOT NULL,
    synced_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_batches_company ON batches(company_id);
CREATE INDEX IF NOT EXISTS idx_batches_stock ON batches(stock_item_id);
CREATE INDEX IF NOT EXISTS idx_batches_godown ON batches(godown_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- 16. sync_log — Audit trail of every extraction run
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sync_log (
    id              SERIAL PRIMARY KEY,
    company_id      INT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    sync_type       TEXT NOT NULL,
    entity_type     TEXT,
    chunk_start     DATE,
    chunk_end       DATE,
    rows_fetched    INT DEFAULT 0,
    rows_inserted   INT DEFAULT 0,
    rows_updated    INT DEFAULT 0,
    rows_skipped    INT DEFAULT 0,
    max_alterid     BIGINT,                      -- track for incremental sync
    status          TEXT DEFAULT 'running',
    error_message   TEXT,
    started_at      TIMESTAMPTZ DEFAULT NOW(),
    completed_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_sync_log_company ON sync_log(company_id);
CREATE INDEX IF NOT EXISTS idx_sync_log_entity ON sync_log(company_id, entity_type);

COMMIT;
