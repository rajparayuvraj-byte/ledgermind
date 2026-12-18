"""
Behaviour seen on a real TallyPrime (Edit Log, Educational Mode) that the
extractors must cope with. The mock reproduces each quirk; none of these
tests needs PostgreSQL.
"""

from datetime import date, timedelta

from extractors.base import _strip_invalid_xml_chars
from extractors.company import CompanyExtractor
from extractors.masters import MastersExtractor
from extractors.vouchers import VouchersExtractor, _within
from mock_tally import build_company

from conftest import current_fy_start


# ── &#4; Primary ─────────────────────────────────────────────────────

def test_primary_parent_marker_becomes_empty_parent():
    xml = '<GROUP><PARENT TYPE="String">&#4; Primary</PARENT></GROUP>'
    assert _strip_invalid_xml_chars(xml) == '<GROUP><PARENT TYPE="String"></PARENT></GROUP>'


def test_other_forbidden_characters_are_dropped_and_allowed_ones_kept():
    xml = "<A>x&#4;y&#x1F;z\x07&#9;&#10;&#13;&amp;&#38;&#x41;</A>"
    assert _strip_invalid_xml_chars(xml) == "<A>xyz&#9;&#10;&#13;&amp;&#38;&#x41;</A>"


def test_names_merely_containing_primary_are_untouched():
    xml = "<CATEGORY>Primary Cost Category</CATEGORY>"
    assert _strip_invalid_xml_chars(xml) == xml


def test_groups_parse_when_tally_sends_primary_marker(tally, company):
    tally(company)
    groups = MastersExtractor(company.name).fetch_groups()
    assert len(groups) == len(company.groups)
    primaries = [g for g in groups if not g.get("PARENT")]
    assert {g["NAME"] for g in primaries} == {g["name"] for g in company.groups if g["parent"] is None}


# ── List of Companies ────────────────────────────────────────────────

def test_company_list_uses_a_company_collection(tally, company):
    other = build_company("Second Co", n_vouchers=1, fy_start=current_fy_start(), seed=1)
    tally(company, other)
    assert sorted(CompanyExtractor().fetch_company_names()) == sorted([company.name, other.name])


# ── SVTODATE not honoured ────────────────────────────────────────────

def test_within_filters_by_date_and_keeps_undated():
    vs = [{"DATE": "20260401"}, {"DATE": "20260501"}, {"DATE": "20260430"}, {"GUID": "x"}, "junk"]
    assert _within(vs, date(2026, 4, 1), date(2026, 4, 30)) == [
        {"DATE": "20260401"}, {"DATE": "20260430"}, {"GUID": "x"}]


def test_monthly_chunks_do_not_duplicate_vouchers(tally, company, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "chunk_interval", "monthly")
    tally(company)
    start = current_fy_start()
    end = date(start.year + 1, start.month, 1) - timedelta(days=1)
    vs = VouchersExtractor(company.name).fetch_vouchers(start, end)
    guids = [v["GUID"] for v in vs]
    assert len(guids) == len(set(guids)) == len(company.vouchers)


def test_voucher_guids_respect_the_end_date(tally, company):
    tally(company)
    start = current_fy_start()
    first_month_end = date(start.year, start.month, 28)
    expected = {v["guid"] for v in company.vouchers if start <= v["date"] <= first_month_end}
    assert VouchersExtractor(company.name).fetch_voucher_guids(start, first_month_end) == expected
