"""
Incremental sync and Tally-side reconciliation.

After a first full sync, later runs ask Tally only for objects whose ALTERID
is above the last successful sync's watermark, detect deletions by GUID, and
the reconciler checks the result against live Tally.
"""

from decimal import Decimal

import pytest

pytestmark = pytest.mark.integration


def scalar(db, sql, *params):
    db.execute(sql, params)
    return db.fetchone()[0]


def last_log(db, entity):
    db.execute("""SELECT rows_fetched, rows_inserted, rows_updated, rows_skipped, max_alterid
                  FROM sync_log WHERE entity_type = %s ORDER BY id DESC LIMIT 1""", (entity,))
    return dict(zip(("fetched", "inserted", "updated", "skipped", "max_alterid"), db.fetchone()))


def voucher_requests(mock):
    return [r for r in mock.requests if r["type"] == "Voucher"]


def test_second_run_only_fetches_changed_vouchers(db, tally, sync, company):
    mock = tally(company)
    sync(company.name)
    first_watermark = last_log(db, "vouchers")["max_alterid"]
    assert first_watermark == max(v["alterid"] for v in company.vouchers)

    edited = company.touch(company.vouchers[3], narration="edited")
    added = company.add_voucher_like(company.vouchers[10])
    mock.requests.clear()
    assert sync(company.name) == 0

    log = last_log(db, "vouchers")
    assert (log["fetched"], log["inserted"], log["updated"]) == (2, 1, 1)
    assert log["max_alterid"] == added["alterid"]
    data_reqs = [r for r in voucher_requests(mock) if r["min_alterid"] is not None]
    assert len(data_reqs) == 1 and data_reqs[0]["min_alterid"] == first_watermark
    assert scalar(db, "SELECT narration FROM vouchers WHERE tally_guid = %s", edited["guid"]) == "edited"
    assert scalar(db, "SELECT COUNT(*) FROM vouchers") == len(company.vouchers)


def test_unchanged_company_fetches_nothing(db, tally, sync, company):
    tally(company)
    sync(company.name)
    wm = last_log(db, "vouchers")["max_alterid"]
    sync(company.name)
    log = last_log(db, "vouchers")
    assert log["fetched"] == 0
    assert log["max_alterid"] == wm          # watermark never moves backwards
    assert last_log(db, "masters")["fetched"] == 0


def test_incremental_masters_pick_up_edits(db, tally, sync, company):
    mock = tally(company)
    sync(company.name)
    company.touch(company.ledger("Rent"), parent="Duties & Taxes")
    mock.requests.clear()
    sync(company.name)
    assert last_log(db, "masters")["fetched"] == 1
    assert scalar(db, """SELECT g.name FROM ledgers l JOIN groups g ON g.id = l.group_id
                         WHERE l.name = 'Rent'""") == "Duties & Taxes"


def test_ledger_closing_balance_follows_voucher_edits(db, tally, sync, company):
    """Editing a voucher moves a ledger's balance without bumping its ALTERID."""
    tally(company)
    sync(company.name)
    v = next(x for x in company.vouchers if x["type"] == "Receipt")
    company.touch(v, ledger_entries=[dict(e, amount=e["amount"] * 3) for e in v["ledger_entries"]])
    sync(company.name)
    for name in {e["ledger"] for e in v["ledger_entries"]}:
        expected = company.ledger(name)["closing"]
        assert scalar(db, "SELECT closing_balance FROM ledgers WHERE name = %s", name) == expected


@pytest.mark.parametrize("second_run", ["incremental", "full"])
def test_voucher_deleted_in_tally_is_removed(db, tally, sync, company, second_run):
    tally(company)
    sync(company.name)
    gone = company.vouchers[5]
    company.delete_voucher(gone)
    flags = {"force_full_sync": True} if second_run == "full" else {}
    assert sync(company.name, **flags) == 0
    assert scalar(db, "SELECT COUNT(*) FROM vouchers WHERE tally_guid = %s", gone["guid"]) == 0
    assert scalar(db, "SELECT COUNT(*) FROM vouchers") == len(company.vouchers)


def test_force_full_sync_wipes_and_reloads(db, tally, sync, company):
    tally(company)
    sync(company.name)
    db.execute("UPDATE vouchers SET narration = 'tampered'")
    assert sync(company.name, force_full_sync=True) == 0
    assert scalar(db, "SELECT COUNT(*) FROM vouchers WHERE narration = 'tampered'") == 0
    assert scalar(db, "SELECT COUNT(*) FROM vouchers") == len(company.vouchers)


def test_failed_chunk_fails_the_sync_and_keeps_the_watermark(db, tally, sync, company):
    mock = tally(company)
    sync(company.name)
    wm = last_log(db, "vouchers")["max_alterid"]
    company.touch(company.vouchers[0], narration="edited")

    original = mock.respond
    mock.respond = lambda body: (_ for _ in ()).throw(RuntimeError("Tally hung")) \
        if "<TYPE>Voucher</TYPE>" in body and "IncrementalAlterIdFilter" in body else original(body)
    assert sync(company.name) == 2
    assert scalar(db, """SELECT max_alterid FROM sync_log WHERE entity_type = 'vouchers'
                         AND status = 'success' ORDER BY id DESC LIMIT 1""") == wm

    mock.respond = original                   # Tally recovers: the edit is still picked up
    assert sync(company.name) == 0
    assert last_log(db, "vouchers")["updated"] == 1


# ── Reconciliation against live Tally ──────────────────────────────────────

def recon(company_name, company_id=1):
    from conftest import current_fy_start
    from datetime import date
    from reconciler import Reconciler
    start = current_fy_start()
    r = Reconciler(company_name)
    out = r.run_all_checks(company_id, start, date(start.year + 1, 3, 31))
    r.close()
    return out


def test_reconciler_matches_tally_after_clean_sync(db, tally, sync, company):
    tally(company)
    sync(company.name)
    res = recon(company.name)
    assert res["tally_vouchers"]["status"] == "PASS"
    assert res["tally_ledger_balances"]["status"] == "PASS"
    assert res["tally_vouchers"]["details"]["tally"] == len(company.vouchers)


def test_reconciler_flags_voucher_missing_from_postgres(db, tally, sync, company):
    tally(company)
    sync(company.name)
    lost = company.vouchers[7]["guid"]
    db.execute("DELETE FROM vouchers WHERE tally_guid = %s", (lost,))
    res = recon(company.name)
    assert res["tally_vouchers"]["status"] == "FAIL"
    assert res["tally_vouchers"]["details"]["missing"] == [lost]
    assert res["tally_ledger_balances"]["status"] == "WARN"   # its lines are gone too


def test_reconciler_flags_tampered_amount(db, tally, sync, company):
    tally(company)
    sync(company.name)
    db.execute("""UPDATE voucher_ledger_entries SET amount = amount + 1
                  WHERE id = (SELECT MIN(id) FROM voucher_ledger_entries)""")
    db.execute("SELECT ledger_name FROM voucher_ledger_entries WHERE id = (SELECT MIN(id) FROM voucher_ledger_entries)")
    name = db.fetchone()[0]
    res = recon(company.name)
    assert res["tally_ledger_balances"]["status"] == "WARN"
    assert res["tally_ledger_balances"]["details"]["differences"] == {name: -1.0}


def test_reconciler_flags_ledger_missing_from_postgres(db, tally, sync, company):
    tally(company)
    sync(company.name)
    db.execute("""DELETE FROM ledgers WHERE name = 'Travel'
                  AND NOT EXISTS (SELECT 1 FROM voucher_ledger_entries e
                                  JOIN ledgers l ON l.id = e.ledger_id WHERE l.name = 'Travel')""")
    if db.rowcount == 0:
        pytest.skip("Travel has vouchers in this dataset")
    res = recon(company.name)
    assert res["tally_ledger_balances"]["status"] == "FAIL"
    assert res["tally_ledger_balances"]["details"]["missing"] == ["Travel"]


# ── Masters deleted in Tally ───────────────────────────────────────────────

@pytest.mark.parametrize("second_run", ["incremental", "full"])
def test_master_deleted_in_tally_is_removed(db, tally, sync, company, second_run):
    company.ledgers.append({"name": "Old Suspense", "parent": "Current Liabilities",
                            "guid": "suspense-guid", "alterid": 10**6,
                            "opening": Decimal(0), "closing": Decimal(0), "gstin": None})
    company.cost_centres.append({"name": "Closed Branch", "parent": None,
                                 "guid": "closed-guid", "alterid": 10**6 + 1})
    tally(company)
    sync(company.name)
    assert scalar(db, "SELECT COUNT(*) FROM ledgers WHERE name = 'Old Suspense'") == 1

    company.delete_master("ledgers", "Old Suspense")
    company.delete_master("cost_centres", "Closed Branch")
    flags = {"force_full_sync": True} if second_run == "full" else {}
    assert sync(company.name, **flags) == 0
    assert scalar(db, "SELECT COUNT(*) FROM ledgers WHERE name = 'Old Suspense'") == 0
    assert scalar(db, "SELECT COUNT(*) FROM ledgers") == len(company.ledgers)
    assert scalar(db, "SELECT COUNT(*) FROM cost_centres") == len(company.cost_centres)


def test_deleting_a_referenced_master_orphans_instead_of_crashing(db, tally, sync, company):
    """Tally normally refuses to delete a ledger with vouchers; if data ever
    disagrees, the delete still succeeds and the reconciler reports the orphans."""
    tally(company)
    sync(company.name)
    from loaders import MastersLoader
    keep = {l["guid"] for l in company.ledgers if l["name"] != "Sales"}
    n = MastersLoader().delete_missing_masters(1, "ledgers", keep)
    assert n == 1
    assert scalar(db, """SELECT COUNT(*) FROM voucher_ledger_entries
                         WHERE ledger_name = 'Sales' AND ledger_id IS NULL""") > 0


def test_empty_guid_list_never_wipes_a_table(db, tally, sync, company):
    tally(company)
    sync(company.name)
    from loaders import MastersLoader
    assert MastersLoader().delete_missing_masters(1, "ledgers", set()) == 0
    assert scalar(db, "SELECT COUNT(*) FROM ledgers") == len(company.ledgers)


def test_feature_switched_on_triggers_full_pass(db, tally, sync):
    from conftest import current_fy_start
    from mock_tally import build_company
    c = build_company("Growing Co", n_vouchers=30, fy_start=current_fy_start(), seed=11)
    real = dict(c.features)
    c.features["is_cost_centres_active"] = False        # first sync: cost centres off
    tally(c)
    sync(c.name)
    assert scalar(db, "SELECT COUNT(*) FROM cost_centres") == 0

    c.features.update(real)                             # switched on in Tally — no ALTERID bumps
    assert sync(c.name) == 0
    assert scalar(db, "SELECT COUNT(*) FROM cost_centres") == len(c.cost_centres)
    n_cc = sum(len(e["cost_centres"]) for v in c.vouchers for e in v["ledger_entries"])
    assert scalar(db, "SELECT COUNT(*) FROM cost_centre_allocations") == n_cc
