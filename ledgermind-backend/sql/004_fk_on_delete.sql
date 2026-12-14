-- =============================================================================
-- LedgerMind — name-resolved foreign keys become ON DELETE SET NULL
-- =============================================================================
-- Masters deleted in Tally are deleted here too. Rows that pointed at them keep
-- their *_name column and lose only the resolved id, so the reconciler's orphan
-- check reports them instead of the DELETE failing. Idempotent: safe to run on
-- every pipeline start and on databases created before this file existed.
-- =============================================================================

DO $$
DECLARE
    fk RECORD;
BEGIN
    FOR fk IN SELECT * FROM (VALUES
        ('groups',                    'parent_id',       'groups'),
        ('ledgers',                   'group_id',        'groups'),
        ('stock_groups',              'parent_id',       'stock_groups'),
        ('stock_items',               'stock_group_id',  'stock_groups'),
        ('stock_items',               'unit_id',         'units'),
        ('vouchers',                  'party_ledger_id', 'ledgers'),
        ('voucher_ledger_entries',    'ledger_id',       'ledgers'),
        ('voucher_inventory_entries', 'stock_item_id',   'stock_items'),
        ('godowns',                   'parent_id',       'godowns'),
        ('godown_allocations',        'godown_id',       'godowns'),
        ('cost_centres',              'parent_id',       'cost_centres'),
        ('cost_centre_allocations',   'cost_centre_id',  'cost_centres'),
        ('batches',                   'stock_item_id',   'stock_items'),
        ('batches',                   'godown_id',       'godowns')
    ) AS t(tbl, col, ref)
    LOOP
        EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I', fk.tbl, fk.tbl || '_' || fk.col || '_fkey');
        EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I FOREIGN KEY (%I) REFERENCES %I(id) ON DELETE SET NULL',
                       fk.tbl, fk.tbl || '_' || fk.col || '_fkey', fk.col, fk.ref);
    END LOOP;
END $$;
