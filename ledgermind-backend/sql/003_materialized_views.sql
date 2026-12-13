-- =============================================================================
-- LedgerMind — Materialized Views for Flattened Group Hierarchies
-- =============================================================================
-- Pre-computes the recursive parent-child tree for groups and stock_groups
-- into flat (descendant, ancestor, depth) tuples.
--
-- Refresh after every masters sync:
--   REFRESH MATERIALIZED VIEW CONCURRENTLY mv_group_ancestors;
--   REFRESH MATERIALIZED VIEW CONCURRENTLY mv_stock_group_ancestors;
-- =============================================================================

-- ─────────────────────────────────────────────────────────────────────────────
-- mv_group_ancestors — Flattened accounting group hierarchy
-- ─────────────────────────────────────────────────────────────────────────────
-- Each row says: "group X is a descendant of ancestor Y at depth N"
-- A group is also its own ancestor at depth 0 (for self-joins).
--
-- Example rows for: Capital Account → Reserves & Surplus → General Reserve
--   (General Reserve, General Reserve, 0)
--   (General Reserve, Reserves & Surplus, 1)
--   (General Reserve, Capital Account, 2)
--
-- Usage:
--   SELECT SUM(l.closing_balance)
--   FROM ledgers l
--   JOIN mv_group_ancestors ga ON l.group_id = ga.group_id
--   WHERE ga.ancestor_name = 'Sundry Debtors';
-- ─────────────────────────────────────────────────────────────────────────────

DROP MATERIALIZED VIEW IF EXISTS mv_group_ancestors;

CREATE MATERIALIZED VIEW mv_group_ancestors AS
WITH RECURSIVE ancestors AS (
    -- Base: every group is its own ancestor at depth 0
    SELECT
        id AS group_id,
        company_id,
        name AS group_name,
        id AS ancestor_id,
        name AS ancestor_name,
        0 AS depth
    FROM groups

    UNION ALL

    -- Recursive: walk up the parent chain
    SELECT
        a.group_id,
        a.company_id,
        a.group_name,
        g.id AS ancestor_id,
        g.name AS ancestor_name,
        a.depth + 1 AS depth
    FROM ancestors a
    JOIN groups cur ON cur.id = a.ancestor_id
    JOIN groups g   ON g.id = cur.parent_id
    -- Safety: avoid infinite loops from bad data
    WHERE a.depth < 20
)
SELECT
    group_id,
    company_id,
    group_name,
    ancestor_id,
    ancestor_name,
    depth
FROM ancestors;

-- Unique index required for REFRESH MATERIALIZED VIEW CONCURRENTLY
CREATE UNIQUE INDEX idx_mv_group_ancestors_pk
    ON mv_group_ancestors (group_id, ancestor_id);

CREATE INDEX idx_mv_group_ancestors_ancestor
    ON mv_group_ancestors (ancestor_name);

CREATE INDEX idx_mv_group_ancestors_company
    ON mv_group_ancestors (company_id);


-- ─────────────────────────────────────────────────────────────────────────────
-- mv_stock_group_ancestors — Flattened inventory stock group hierarchy
-- ─────────────────────────────────────────────────────────────────────────────
-- Same pattern as above, but for stock_groups.
--
-- Usage:
--   SELECT SUM(si.opening_value)
--   FROM stock_items si
--   JOIN mv_stock_group_ancestors sga ON si.stock_group_id = sga.stock_group_id
--   WHERE sga.ancestor_name = 'Electronics';
-- ─────────────────────────────────────────────────────────────────────────────

DROP MATERIALIZED VIEW IF EXISTS mv_stock_group_ancestors;

CREATE MATERIALIZED VIEW mv_stock_group_ancestors AS
WITH RECURSIVE ancestors AS (
    -- Base: every stock group is its own ancestor at depth 0
    SELECT
        id AS stock_group_id,
        company_id,
        name AS stock_group_name,
        id AS ancestor_id,
        name AS ancestor_name,
        0 AS depth
    FROM stock_groups

    UNION ALL

    -- Recursive: walk up the parent chain
    SELECT
        a.stock_group_id,
        a.company_id,
        a.stock_group_name,
        sg.id AS ancestor_id,
        sg.name AS ancestor_name,
        a.depth + 1 AS depth
    FROM ancestors a
    JOIN stock_groups cur ON cur.id = a.ancestor_id
    JOIN stock_groups sg  ON sg.id = cur.parent_id
    WHERE a.depth < 20
)
SELECT
    stock_group_id,
    company_id,
    stock_group_name,
    ancestor_id,
    ancestor_name,
    depth
FROM ancestors;

-- Unique index required for REFRESH MATERIALIZED VIEW CONCURRENTLY
CREATE UNIQUE INDEX idx_mv_stock_group_ancestors_pk
    ON mv_stock_group_ancestors (stock_group_id, ancestor_id);

CREATE INDEX idx_mv_stock_group_ancestors_ancestor
    ON mv_stock_group_ancestors (ancestor_name);

CREATE INDEX idx_mv_stock_group_ancestors_company
    ON mv_stock_group_ancestors (company_id);
