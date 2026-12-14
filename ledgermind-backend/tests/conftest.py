"""
Shared fixtures.

Unit tests need nothing. Integration tests (marked `integration`) need a
PostgreSQL server; point them at one with TEST_DB_HOST / TEST_DB_PORT /
TEST_DB_USER / TEST_DB_PASSWORD (defaults: localhost:5432 postgres/postgres).
A throwaway database `ledgermind_test` is created and dropped per session.
Tally is replaced by the in-process MockTally HTTP server.
"""

import os
import sys
from argparse import Namespace
from datetime import date
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# Configure before `config.settings` is imported anywhere.
os.environ.update({
    "DB_HOST": os.getenv("TEST_DB_HOST", "localhost"),
    "DB_PORT": os.getenv("TEST_DB_PORT", "5432"),
    "DB_USER": os.getenv("TEST_DB_USER", "postgres"),
    "DB_PASSWORD": os.getenv("TEST_DB_PASSWORD", "postgres"),
    "DB_NAME": "ledgermind_test",
    "CHUNK_INTERVAL": "monthly",
    "MAX_RETRIES": "1",
    "REQUEST_TIMEOUT": "30",
})

import psycopg2  # noqa: E402

from config import settings  # noqa: E402
from mock_tally import MockTally, build_company, serve  # noqa: E402


def current_fy_start(today: date | None = None) -> date:
    t = today or date.today()
    return date(t.year if t.month >= 4 else t.year - 1, 4, 1)


TABLES = [
    "sync_log", "cost_centre_allocations", "godown_allocations",
    "voucher_inventory_entries", "voucher_ledger_entries", "vouchers", "batches",
    "stock_items", "stock_groups", "units", "godowns", "cost_centres", "ledgers",
    "groups", "company_feature_profiles", "companies",
]


def _admin_conn():
    conn = psycopg2.connect(host=settings.db_host, port=settings.db_port,
                            user=settings.db_user, password=settings.db_password,
                            dbname="postgres")
    conn.autocommit = True
    return conn


@pytest.fixture(scope="session")
def database():
    try:
        admin = _admin_conn()
    except psycopg2.OperationalError as e:
        pytest.skip(f"PostgreSQL not reachable for integration tests: {e}")
    with admin.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS ledgermind_test")
        cur.execute("CREATE DATABASE ledgermind_test")
    conn = psycopg2.connect(settings.db_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        for f in ("001_create_tables.sql", "003_materialized_views.sql", "004_fk_on_delete.sql"):
            cur.execute((BACKEND / "sql" / f).read_text(encoding="utf-8"))
    yield conn
    conn.close()
    with admin.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS ledgermind_test WITH (FORCE)")
    admin.close()


@pytest.fixture
def db(database):
    """A cursor on a freshly truncated database."""
    with database.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        yield cur


@pytest.fixture
def tally(monkeypatch):
    """Factory: start a MockTally serving the given companies; returns the mock."""
    servers = []

    def start(*companies, latency_ms=0.0):
        mock = MockTally(list(companies), latency_ms)
        srv, url = serve(mock)
        servers.append(srv)
        monkeypatch.setattr(settings, "tally_url", url)
        return mock

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.fixture
def company():
    """A small, fully-featured company whose vouchers fall in the current FY."""
    return build_company("Demo Traders Pvt Ltd", n_vouchers=60, fy_start=current_fy_start(), seed=7)


@pytest.fixture
def sync():
    """Run the real pipeline end-to-end (non-interactive) for one company."""
    import pipeline

    def run(company_name: str, **flags) -> int:
        args = Namespace(company=company_name, masters_only=False, reconcile_only=False,
                         full_sync=True, force_full_sync=False)
        for k, v in flags.items():
            setattr(args, k, v)
        return pipeline.run_pipeline(args)

    return run
