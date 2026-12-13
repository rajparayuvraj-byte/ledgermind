"""Unit tests: value converters, dates, chunking, feature flags."""

from datetime import date

import pytest

from config import settings
from extractors.discovery import DiscoveryExtractor
from extractors.vouchers import VouchersExtractor
from loaders.base import BaseLoader
from loaders.vouchers import VouchersLoader


@pytest.mark.parametrize("raw,expected", [
    ("1,180.00", 1180.0), (" -500.50 ", -500.5), ("0", 0.0), (12, 12.0),
    ("120.00/Mtr", 120.0), ("-65.25/Kg", -65.25),
])
def test_safe_numeric(raw, expected):
    assert BaseLoader.safe_numeric(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "abc", {}])
def test_safe_numeric_falls_back_to_default(raw):
    assert BaseLoader.safe_numeric(raw, default=None) is None


@pytest.mark.parametrize("raw,expected", [(" 42", 42), ("7", 7), (None, 0), ("x", 0)])
def test_safe_int(raw, expected):
    assert BaseLoader.safe_int(raw) == expected


@pytest.mark.parametrize("raw", ["20260401", "2026-04-01", "01-04-2026", "01/04/2026"])
def test_parse_date_formats(raw):
    assert VouchersLoader._parse_date(raw) == date(2026, 4, 1)


def test_parse_date_rejects_garbage():
    assert VouchersLoader._parse_date("not a date") is None
    assert VouchersLoader._parse_date("") is None


class TestChunking:
    def chunks(self, monkeypatch, interval, start, end):
        monkeypatch.setattr(settings, "chunk_interval", interval)
        return VouchersExtractor()._generate_chunks(start, end)

    def test_daily_covers_every_day(self, monkeypatch):
        c = self.chunks(monkeypatch, "daily", date(2024, 2, 27), date(2024, 3, 2))
        assert len(c) == 5 and all(a == b for a, b in c)  # 2024 is a leap year

    def test_monthly_full_financial_year(self, monkeypatch):
        c = self.chunks(monkeypatch, "monthly", date(2025, 4, 1), date(2026, 3, 31))
        assert len(c) == 12
        assert c[0] == (date(2025, 4, 1), date(2025, 4, 30))
        assert c[8] == (date(2025, 12, 1), date(2025, 12, 31))
        assert c[9] == (date(2026, 1, 1), date(2026, 1, 31))   # year boundary

    def test_monthly_partial_months_are_clipped(self, monkeypatch):
        c = self.chunks(monkeypatch, "monthly", date(2025, 4, 15), date(2025, 6, 10))
        assert c == [(date(2025, 4, 15), date(2025, 4, 30)),
                     (date(2025, 5, 1), date(2025, 5, 31)),
                     (date(2025, 6, 1), date(2025, 6, 10))]

    def test_chunks_are_contiguous_and_non_overlapping(self, monkeypatch):
        c = self.chunks(monkeypatch, "monthly", date(2023, 11, 3), date(2025, 2, 17))
        for (_, end), (start, _) in zip(c, c[1:]):
            assert (start - end).days == 1


@pytest.mark.parametrize("raw,expected", [
    ("Yes", True), (" yes ", True), ("No", False), ("", False), (True, True), ("1", True),
])
def test_tally_booleans(raw, expected):
    assert DiscoveryExtractor._to_bool(raw) is expected
