-- =============================================================================
-- LedgerMind — Reconciliation Queries
-- =============================================================================
-- Pre-built queries for validating data integrity between Tally and PostgreSQL.
-- Used by reconciler.py to mathematically prove sync correctness.
-- =============================================================================

-- ─────────────────────────────────────────────────────────────────────────────
-- Master Row Counts (per company)
-- ─────────────────────────────────────────────────────────────────────────────

-- Groups count
-- SELECT COUNT(*) AS group_count FROM groups WHERE company_id = %(company_id)s;

-- Ledgers count
-- SELECT COUNT(*) AS ledger_count FROM ledgers WHERE company_id = %(company_id)s;

-- Stock Groups count
-- SELECT COUNT(*) AS stock_group_count FROM stock_groups WHERE company_id = %(company_id)s;

-- Stock Items count
-- SELECT COUNT(*) AS stock_item_count FROM stock_items WHERE company_id = %(company_id)s;

-- Units count
-- SELECT COUNT(*) AS unit_count FROM units WHERE company_id = %(company_id)s;

-- ─────────────────────────────────────────────────────────────────────────────
-- Voucher Row Counts
-- ─────────────────────────────────────────────────────────────────────────────

-- Total vouchers
-- SELECT COUNT(*) AS voucher_count FROM vouchers WHERE company_id = %(company_id)s;

-- Vouchers by type
-- SELECT voucher_type, COUNT(*) AS count
-- FROM vouchers
-- WHERE company_id = %(company_id)s
-- GROUP BY voucher_type
-- ORDER BY count DESC;

-- ─────────────────────────────────────────────────────────────────────────────
-- Trial Balance Check
-- ─────────────────────────────────────────────────────────────────────────────

-- Sum of closing balances (should match Tally's Trial Balance total)
-- SELECT
--     SUM(closing_balance) AS total_closing_balance,
--     SUM(CASE WHEN closing_balance > 0 THEN closing_balance ELSE 0 END) AS total_debit,
--     SUM(CASE WHEN closing_balance < 0 THEN ABS(closing_balance) ELSE 0 END) AS total_credit
-- FROM ledgers
-- WHERE company_id = %(company_id)s;

-- ─────────────────────────────────────────────────────────────────────────────
-- Daybook Totals Check
-- ─────────────────────────────────────────────────────────────────────────────

-- Sum of all debit/credit amounts from voucher ledger entries
-- SELECT
--     SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END) AS total_debits,
--     SUM(CASE WHEN amount < 0 THEN ABS(amount) ELSE 0 END) AS total_credits
-- FROM voucher_ledger_entries vle
-- JOIN vouchers v ON v.id = vle.voucher_id
-- WHERE v.company_id = %(company_id)s;

-- ─────────────────────────────────────────────────────────────────────────────
-- FK Integrity Checks (should return 0 rows each)
-- ─────────────────────────────────────────────────────────────────────────────

-- Ledgers with unresolved group FK
-- SELECT id, name, parent_name
-- FROM ledgers
-- WHERE company_id = %(company_id)s
--   AND group_id IS NULL
--   AND parent_name IS NOT NULL;

-- Stock Items with unresolved stock_group FK
-- SELECT id, name, parent_name
-- FROM stock_items
-- WHERE company_id = %(company_id)s
--   AND stock_group_id IS NULL
--   AND parent_name IS NOT NULL;

-- Voucher ledger entries with unresolved ledger FK
-- SELECT vle.id, vle.ledger_name
-- FROM voucher_ledger_entries vle
-- JOIN vouchers v ON v.id = vle.voucher_id
-- WHERE v.company_id = %(company_id)s
--   AND vle.ledger_id IS NULL;

-- ─────────────────────────────────────────────────────────────────────────────
-- Sync Log — Last sync status per entity
-- ─────────────────────────────────────────────────────────────────────────────

-- SELECT entity_type, sync_type, status, max_alterid,
--        rows_fetched, rows_inserted, rows_updated, rows_skipped,
--        started_at, completed_at
-- FROM sync_log
-- WHERE company_id = %(company_id)s
-- ORDER BY started_at DESC
-- LIMIT 20;
