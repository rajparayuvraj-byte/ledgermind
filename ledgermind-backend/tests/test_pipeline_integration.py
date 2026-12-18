"""
End-to-end tests: MockTally (HTTP, Tally-style XML) → pipeline → PostgreSQL.

Each test runs the real `pipeline.run_pipeline` exactly as the CLI does, then
checks the relational result against the synthetic source of truth.
"""

from decimal import Decimal

import pytest

from conftest import current_fy_start
from mock_tally import build_company

pytestmark = pytest.mark.integration


def scalar(db, sql, *params):
    db.execute(sql, params)
    return db.fetchone()[0]


def table_counts(db):
    out = {}
    for t in ("groups", "ledgers", "vouchers", "voucher_ledger_entries",
              "voucher_inventory_entries", "cost_centre_allocations", "godown_allocations",
              "stock_items", "stock_groups", "units", "godowns", "cost_centres"):
        out[t] = scalar(db, f"SELECT COUNT(*) FROM {t}")
    return out


# ── Flattening: every nested XML element lands as a relational row ─────────

def test_full_sync_flattens_every_entity(db, tally, sync, company):
    tally(company)
    assert sync(company.name) == 0

    n_le = sum(len(v["ledger_entries"]) for v in company.vouchers)
    n_ie = sum(len(v["inventory_entries"]) for v in company.vouchers)
    n_cc = sum(len(e["cost_centres"]) for v in company.vouchers for e in v["ledger_entries"])
    assert table_counts(db) == {
        "groups": len(company.groups),
        "ledgers": len(company.ledgers),
        "vouchers": len(company.vouchers),
        "voucher_ledger_entries": n_le,
        "voucher_inventory_entries": n_ie,
        "cost_centre_allocations": n_cc,
        "godown_allocations": n_ie,          # one godown allocation per inventory line
        "stock_items": len(company.stock_items),
        "stock_groups": len(company.stock_groups),
        "units": len(company.units),
        "godowns": len(company.godowns),
        "cost_centres": len(company.cost_centres),
    }


def test_amounts_survive_to_the_paisa(db, tally, sync, company):
    tally(company)
    sync(company.name)

    db.execute("SELECT name, opening_balance, closing_balance FROM ledgers")
    stored = {n: (o, c) for n, o, c in db.fetchall()}
    for l in company.ledgers:
        assert stored[l["name"]] == (l["opening"], l["closing"]), l["name"]

    # Movement per ledger reconstructed from exploded line items == Tally's closing − opening
    db.execute("SELECT ledger_name, SUM(amount) FROM voucher_ledger_entries GROUP BY 1")
    movement = dict(db.fetchall())
    for l in company.ledgers:
        if l.get("reserved") == "Profit & Loss A/c":
            continue   # its closing balance is Tally's computed profit, not voucher lines
        assert movement.get(l["name"], Decimal(0)) == l["closing"] - l["opening"], l["name"]


def test_every_voucher_balances(db, tally, sync, company):
    tally(company)
    sync(company.name)
    unbalanced = scalar(db, """SELECT COUNT(*) FROM (
        SELECT voucher_id FROM voucher_ledger_entries GROUP BY 1 HAVING SUM(amount) <> 0) x""")
    assert unbalanced == 0


def test_debit_flag_follows_tally_sign_convention(db, tally, sync, company):
    """In Tally XML a debit is a negative AMOUNT with ISDEEMEDPOSITIVE=Yes."""
    tally(company)
    sync(company.name)
    wrong = scalar(db, """SELECT COUNT(*) FROM voucher_ledger_entries
                          WHERE is_debit <> ((raw_json->>'ISDEEMEDPOSITIVE') = 'Yes')""")
    assert wrong == 0


def test_inventory_rate_with_unit_suffix_is_parsed(db, tally, sync, company):
    tally(company)
    sync(company.name)
    assert scalar(db, "SELECT COUNT(*) FROM voucher_inventory_entries WHERE rate IS NULL") == 0


def test_special_characters_round_trip(db, tally, sync, company):
    tally(company)
    sync(company.name)
    assert scalar(db, "SELECT COUNT(*) FROM ledgers WHERE name = 'Gupta & Sons'") == 1
    assert scalar(db, "SELECT COUNT(*) FROM groups WHERE name = 'Duties & Taxes'") == 1


# ── Relational integrity ───────────────────────────────────────────────────

def test_no_orphan_foreign_keys(db, tally, sync, company):
    tally(company)
    sync(company.name)
    checks = {
        # Profit & Loss A/c sits directly under Primary in Tally, so it has no group.
        "ledger→group": "SELECT COUNT(*) FROM ledgers WHERE group_id IS NULL AND parent_name IS NOT NULL",
        "group→parent": "SELECT COUNT(*) FROM groups WHERE parent_id IS NULL AND parent_name IS NOT NULL",
        "entry→ledger": "SELECT COUNT(*) FROM voucher_ledger_entries WHERE ledger_id IS NULL",
        "inv→item": "SELECT COUNT(*) FROM voucher_inventory_entries WHERE stock_item_id IS NULL",
        "cc alloc→cc": "SELECT COUNT(*) FROM cost_centre_allocations WHERE cost_centre_id IS NULL",
        "godown alloc→godown": "SELECT COUNT(*) FROM godown_allocations WHERE godown_id IS NULL",
        "item→stock group": "SELECT COUNT(*) FROM stock_items WHERE stock_group_id IS NULL",
    }
    assert {k: scalar(db, q) for k, q in checks.items()} == {k: 0 for k in checks}


def test_primary_groups_have_no_parent(db, tally, sync, company):
    tally(company)
    sync(company.name)
    db.execute("SELECT name FROM groups WHERE parent_name IS NULL ORDER BY name")
    primaries = [r[0] for r in db.fetchall()]
    assert primaries == sorted(g["name"] for g in company.groups if g["parent"] is None)


def test_hierarchy_closure_view(db, tally, sync, company):
    """Ledgers three levels down (Current Assets → Sundry Debtors → North Region
    Debtors) roll up to every ancestor through mv_group_ancestors."""
    tally(company)
    sync(company.name)
    db.execute("""SELECT l.name FROM ledgers l
                  JOIN mv_group_ancestors ga ON ga.group_id = l.group_id
                  WHERE ga.ancestor_name = 'Sundry Debtors' ORDER BY 1""")
    under_debtors = [r[0] for r in db.fetchall()]
    expected = sorted(l["name"] for l in company.ledgers
                      if l["parent"] in ("Sundry Debtors", "North Region Debtors"))
    assert under_debtors == expected


def test_reconciler_passes(db, tally, sync, company):
    tally(company)
    assert sync(company.name) == 0   # exit code 1 would mean a reconciliation FAIL


# ── Re-sync behaviour ──────────────────────────────────────────────────────

def test_resync_is_idempotent(db, tally, sync, company):
    tally(company)
    sync(company.name)
    before = table_counts(db)
    sync(company.name)
    assert table_counts(db) == before
    db.execute("""SELECT rows_inserted, rows_updated FROM sync_log
                  WHERE entity_type = 'vouchers' ORDER BY id DESC LIMIT 1""")
    assert db.fetchone() == (0, 0)


def test_edited_voucher_is_updated_and_others_skipped(db, tally, sync, company):
    tally(company)
    sync(company.name)

    v = company.vouchers[0]
    new_entries = [dict(e, amount=e["amount"] * 2, cost_centres=[(n, a * 2) for n, a in e["cost_centres"]])
                   for e in v["ledger_entries"]]
    company.touch(v, ledger_entries=new_entries, narration="Edited in Tally")
    sync(company.name)

    db.execute("""SELECT rows_fetched, rows_inserted, rows_updated FROM sync_log
                  WHERE entity_type = 'vouchers' ORDER BY id DESC LIMIT 1""")
    assert db.fetchone() == (1, 0, 1)   # incremental: only the edited voucher is fetched
    db.execute("""SELECT v.narration, SUM(ABS(e.amount)), COUNT(*) FROM vouchers v
                  JOIN voucher_ledger_entries e ON e.voucher_id = v.id
                  WHERE v.tally_guid = %s GROUP BY 1""", (v["guid"],))
    narration, abs_total, n = db.fetchone()
    assert narration == "Edited in Tally"
    assert n == len(new_entries)                       # old lines replaced, not appended
    assert abs_total == sum(abs(e["amount"]) for e in new_entries)


def test_moved_ledger_follows_new_parent(db, tally, sync, company):
    tally(company)
    sync(company.name)
    company.touch(company.ledger("Sharma Traders"), parent="Sundry Creditors")
    sync(company.name)
    group = scalar(db, """SELECT g.name FROM ledgers l JOIN groups g ON g.id = l.group_id
                          WHERE l.name = 'Sharma Traders'""")
    assert group == "Sundry Creditors"


# ── Multi-company & feature gating ─────────────────────────────────────────

def test_sync_targets_the_requested_company_not_the_active_one(db, tally, sync, company):
    other = build_company("Sunrise Services LLP", n_vouchers=10, fy_start=current_fy_start(),
                          seed=99, inventory=False, cost_centres=False)
    other.ledgers[0]["name"] = "Sunrise Petty Cash"
    mock = tally(company, other)            # `company` is the active one in Tally
    sync(other.name)

    assert scalar(db, "SELECT COUNT(*) FROM ledgers WHERE name = 'Sunrise Petty Cash'") == 1
    assert scalar(db, "SELECT COUNT(*) FROM vouchers") == len(other.vouchers)
    data_requests = [r for r in mock.requests if r["type"] in ("Group", "Ledger", "Voucher")]
    assert all(r["company"] == other.name for r in data_requests)


def test_accounting_only_company_leaves_inventory_tables_empty(db, tally, sync):
    c = build_company("Sunrise Services LLP", n_vouchers=20, fy_start=current_fy_start(),
                      seed=3, inventory=False, cost_centres=False)
    tally(c)
    assert sync(c.name) == 0
    counts = table_counts(db)
    assert counts["vouchers"] == 20
    for t in ("stock_items", "units", "voucher_inventory_entries", "godown_allocations",
              "cost_centre_allocations"):
        assert counts[t] == 0, t


def test_stock_group_closure_view(db, tally, sync, company):
    tally(company)
    sync(company.name)
    db.execute("""SELECT si.name FROM stock_items si
                  JOIN mv_stock_group_ancestors a ON a.stock_group_id = si.stock_group_id
                  WHERE a.ancestor_name = 'Raw Materials' ORDER BY 1""")
    assert [r[0] for r in db.fetchall()] == ["Copper Wire", "Cotton Fabric", "Steel Rod 12mm"]


def test_closure_view_depths(db, tally, sync, company):
    tally(company)
    sync(company.name)
    db.execute("""SELECT ancestor_name, depth FROM mv_group_ancestors
                  WHERE group_name = 'North Region Debtors' ORDER BY depth""")
    assert db.fetchall() == [("North Region Debtors", 0), ("Sundry Debtors", 1), ("Current Assets", 2)]


def test_voucher_party_change_relinks_party_ledger(db, tally, sync, company):
    tally(company)
    sync(company.name)
    v = next(x for x in company.vouchers if x["type"] == "Receipt")
    old = v["party"]
    new = next(c for c in ("Sharma Traders", "Mehta Exports") if c != old)
    entries = [dict(e, ledger=new if e["ledger"] == old else e["ledger"]) for e in v["ledger_entries"]]
    company.touch(v, party=new, ledger_entries=entries)
    sync(company.name)
    linked = scalar(db, """SELECT l.name FROM vouchers v JOIN ledgers l ON l.id = v.party_ledger_id
                           WHERE v.tally_guid = %s""", v["guid"])
    assert linked == new


def test_company_name_is_xml_escaped_in_requests(db, tally, sync):
    c = build_company("Gupta & Sons Pvt Ltd", n_vouchers=5, fy_start=current_fy_start(), seed=5,
                      inventory=False, cost_centres=False)
    tally(c)
    assert sync(c.name) == 0
    assert scalar(db, "SELECT COUNT(*) FROM vouchers") == 5


# ── Batch loader edge cases (loader called directly) ───────────────────────

def _voucher(guid, alterid, date="20250401", amount="100.00"):
    return {"GUID": guid, "ALTERID": str(alterid), "DATE": date, "VOUCHERTYPENAME": "Journal",
            "ALLLEDGERENTRIES.LIST": [{"LEDGERNAME": "A", "AMOUNT": f"-{amount}"},
                                      {"LEDGERNAME": "B", "AMOUNT": amount}]}


def test_one_bad_voucher_does_not_sink_its_batch(db):
    from loaders import VouchersLoader, MastersLoader
    cid = MastersLoader().get_or_create_company("X")
    loader = VouchersLoader()
    stats = loader.load_vouchers(cid, [_voucher("g1", 1), _voucher("bad", 1, date="not-a-date"),
                                       _voucher("g2", 1)])
    assert (stats["inserted"], stats["skipped"], stats["failed"]) == (2, 0, 1)
    assert scalar(db, "SELECT COUNT(*) FROM voucher_ledger_entries") == 4


def test_duplicate_guid_in_one_response_keeps_newest(db):
    from loaders import VouchersLoader, MastersLoader
    cid = MastersLoader().get_or_create_company("X")
    stats = VouchersLoader().load_vouchers(cid, [_voucher("g1", 5, amount="999.00"),
                                                 _voucher("g1", 3, amount="1.00")])
    assert stats["inserted"] == 1
    assert scalar(db, "SELECT MAX(amount) FROM voucher_ledger_entries") == Decimal("999.00")


def test_failed_voucher_fails_the_sync_and_is_retried(db, tally, sync, company, monkeypatch):
    """A voucher that fails to load must not be skipped forever by incremental sync."""
    from loaders import VouchersLoader
    tally(company)
    bad = company.vouchers[0]["guid"]
    real = VouchersLoader._upsert_voucher_with_entries

    def flaky(self, company_id, guid, record, features):
        if guid == bad:
            raise ValueError("simulated bad voucher")
        return real(self, company_id, guid, record, features)

    def no_batch(*args, **kwargs):
        raise ValueError("force the one-by-one path")

    real_batch = VouchersLoader._load_batch
    monkeypatch.setattr(VouchersLoader, "_load_batch", no_batch)
    monkeypatch.setattr(VouchersLoader, "_upsert_voucher_with_entries", flaky)
    assert sync(company.name) == 2
    assert scalar(db, "SELECT COUNT(*) FROM vouchers WHERE tally_guid = %s", bad) == 0

    monkeypatch.setattr(VouchersLoader, "_load_batch", real_batch)
    monkeypatch.setattr(VouchersLoader, "_upsert_voucher_with_entries", real)
    assert sync(company.name) == 0
    assert scalar(db, "SELECT COUNT(*) FROM vouchers") == len(company.vouchers)


def test_profit_and_loss_ledger_does_not_break_reconciliation(db, tally, sync, company):
    pl = next(l for l in company.ledgers if l.get("reserved") == "Profit & Loss A/c")
    assert pl["closing"] != pl["opening"]   # the mock carries a running profit, like Tally
    tally(company)
    assert sync(company.name) == 0
