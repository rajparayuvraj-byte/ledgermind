"""
Base Loader — PostgreSQL connection pool and upsert primitives.

Uses psycopg2 with SimpleConnectionPool for connection reuse.
All queries are parameterized — zero SQL injection risk.
"""

import json
import logging
from contextlib import contextmanager
from typing import Any, Generator

import psycopg2
from psycopg2.pool import SimpleConnectionPool
from psycopg2.extras import Json

from config import settings


logger = logging.getLogger("ledgermind.loader")


class BaseLoader:
    """Base class for all PostgreSQL loaders."""

    def __init__(self):
        self._pool: SimpleConnectionPool | None = None

    # ── Connection Pool ───────────────────────────────────────────────

    def connect(self) -> None:
        """Initialize the connection pool."""
        if self._pool is not None:
            return

        try:
            self._pool = SimpleConnectionPool(
                minconn=1,
                maxconn=5,
                dsn=settings.db_dsn,
            )
            logger.info("PostgreSQL connection pool initialized")
        except psycopg2.Error as e:
            logger.error(f"Failed to create connection pool: {e}")
            raise

    def close(self) -> None:
        """Close all connections in the pool."""
        if self._pool:
            self._pool.closeall()
            self._pool = None
            logger.info("PostgreSQL connection pool closed")

    @contextmanager
    def get_cursor(self) -> Generator:
        """
        Context manager that yields a cursor with auto-commit/rollback.

        Usage:
            with self.get_cursor() as cur:
                cur.execute("SELECT 1")
        """
        if self._pool is None:
            self.connect()

        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._pool.putconn(conn)

    # ── Schema Setup ──────────────────────────────────────────────────

    def run_sql_file(self, filepath: str) -> None:
        """Execute a SQL file against the database."""
        with open(filepath, "r", encoding="utf-8") as f:
            sql = f.read()

        with self.get_cursor() as cur:
            cur.execute(sql)

        logger.info(f"Executed SQL file: {filepath}")

    # ── Company Management ────────────────────────────────────────────

    def get_or_create_company(self, company_name: str) -> int:
        """
        Get or create a company record. Returns the company_id.
        """
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO companies (tally_company_name)
                VALUES (%s)
                ON CONFLICT (tally_company_name) DO UPDATE
                    SET tally_company_name = EXCLUDED.tally_company_name
                RETURNING id
                """,
                (company_name,),
            )
            return cur.fetchone()[0]

    def get_company(self, company_name: str) -> dict | None:
        """Fetch company record by name. Returns None if not found."""
        with self.get_cursor() as cur:
            cur.execute(
                "SELECT id, tally_company_name, last_full_sync FROM companies WHERE tally_company_name = %s",
                (company_name,),
            )
            row = cur.fetchone()
            if row:
                return {
                    "id": row[0],
                    "name": row[1],
                    "last_full_sync": row[2],
                }
            return None

    def update_company_sync(self, company_id: int) -> None:
        """Mark a company as synced (set last_full_sync to now)."""
        with self.get_cursor() as cur:
            cur.execute(
                "UPDATE companies SET last_full_sync = NOW() WHERE id = %s",
                (company_id,),
            )

    # ── Sync Log ──────────────────────────────────────────────────────

    def log_sync_start(
        self,
        company_id: int,
        sync_type: str,
        entity_type: str,
        chunk_start: Any = None,
        chunk_end: Any = None,
    ) -> int:
        """Create a sync_log entry and return its id."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO sync_log (company_id, sync_type, entity_type, chunk_start, chunk_end)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (company_id, sync_type, entity_type, chunk_start, chunk_end),
            )
            return cur.fetchone()[0]

    def log_sync_complete(
        self,
        log_id: int,
        rows_fetched: int = 0,
        rows_inserted: int = 0,
        rows_updated: int = 0,
        rows_skipped: int = 0,
        max_alterid: int | None = None,
        status: str = "success",
        error_message: str | None = None,
    ) -> None:
        """Update a sync_log entry with results."""
        with self.get_cursor() as cur:
            cur.execute(
                """
                UPDATE sync_log
                SET rows_fetched = %s, rows_inserted = %s, rows_updated = %s,
                    rows_skipped = %s, max_alterid = %s, status = %s,
                    error_message = %s, completed_at = NOW()
                WHERE id = %s
                """,
                (
                    rows_fetched, rows_inserted, rows_updated,
                    rows_skipped, max_alterid, status,
                    error_message, log_id,
                ),
            )

    def wipe_company_data(self, company_id: int) -> None:
        """Delete every synced row for a company (keeps the company row)."""
        with self.get_cursor() as cur:
            cur.execute("DELETE FROM vouchers WHERE company_id = %s", (company_id,))
            for table in ("batches", "stock_items", "stock_groups", "units", "godowns",
                          "cost_centres", "ledgers", "groups", "sync_log"):
                cur.execute(f"DELETE FROM {table} WHERE company_id = %s", (company_id,))
            cur.execute("UPDATE companies SET last_full_sync = NULL WHERE id = %s", (company_id,))

    def get_last_alterid(self, company_id: int, entity_type: str) -> int | None:
        """
        Get the max ALTERID from the last successful sync for incremental syncing.
        """
        with self.get_cursor() as cur:
            cur.execute(
                """
                SELECT max_alterid FROM sync_log
                WHERE company_id = %s AND entity_type = %s AND status = 'success'
                ORDER BY completed_at DESC
                LIMIT 1
                """,
                (company_id, entity_type),
            )
            row = cur.fetchone()
            return row[0] if row else None

    # ── Utility ───────────────────────────────────────────────────────

    @staticmethod
    def to_jsonb(data: Any) -> Json:
        """Wrap a Python object for psycopg2 JSONB insertion."""
        return Json(data)

    @staticmethod
    def safe_int(value: Any, default: int = 0) -> int:
        """Safely convert a value to int."""
        try:
            return int(value) if value is not None else default
        except (ValueError, TypeError):
            return default

    @staticmethod
    def clean_name(value: Any) -> str | None:
        """Normalise a name reference: Tally sends blank PARENT for primary groups."""
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    @staticmethod
    def safe_numeric(value: Any, default: float = 0.0) -> float:
        """Safely convert a value to float."""
        try:
            if isinstance(value, str):
                # Tally formats: "1,180.00", " -500.00 ", rates as "120.00/Nos"
                value = value.replace(",", "").split("/", 1)[0].strip()
            return float(value) if value is not None else default
        except (ValueError, TypeError):
            return default
