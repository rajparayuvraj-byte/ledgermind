"""
LedgerMind Configuration — loaded from .env file.

Supports both localhost and ngrok URLs for Tally connectivity.
All secrets live in .env (git-ignored), never hardcoded.
"""

import os
import sys
from pathlib import Path
from dataclasses import dataclass, field

from dotenv import load_dotenv


# Windows terminals (cmd, PowerShell, Git Bash) can default to a legacy code
# page; make sure the pipeline's emoji/₹ output can never crash it.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# Load .env from the project root (ledgermind-backend/)
_env_path = Path(__file__).resolve().parent.parent / ".env"
if _env_path.exists():
    load_dotenv(_env_path)
else:
    print(f"⚠️  No .env file found at {_env_path}")
    print(f"   Copy .env.example to .env and fill in your values:")
    print(f"   cp .env.example .env")


@dataclass
class Settings:
    """Centralized configuration for the LedgerMind pipeline."""

    # ── Tally Connection ──────────────────────────────────────────────
    # Paste either http://localhost:9000 or an ngrok URL
    tally_url: str = field(
        default_factory=lambda: os.getenv("TALLY_URL", "http://localhost:9000").rstrip("/")
    )

    # ── PostgreSQL ────────────────────────────────────────────────────
    db_host: str = field(default_factory=lambda: os.getenv("DB_HOST", "localhost"))
    db_port: int = field(default_factory=lambda: int(os.getenv("DB_PORT", "5432")))
    db_name: str = field(default_factory=lambda: os.getenv("DB_NAME", "ledgermind"))
    db_user: str = field(default_factory=lambda: os.getenv("DB_USER", "postgres"))
    db_password: str = field(default_factory=lambda: os.getenv("DB_PASSWORD", ""))

    # ── Sync Settings ─────────────────────────────────────────────────
    # "daily" or "monthly" — controls voucher extraction chunk size
    chunk_interval: str = field(
        default_factory=lambda: os.getenv("CHUNK_INTERVAL", "monthly").lower()
    )

    # ── Retry / Timeout ──────────────────────────────────────────────
    max_retries: int = field(default_factory=lambda: int(os.getenv("MAX_RETRIES", "3")))
    retry_backoff: int = field(default_factory=lambda: int(os.getenv("RETRY_BACKOFF", "2")))
    request_timeout: int = field(
        default_factory=lambda: int(os.getenv("REQUEST_TIMEOUT", "120"))
    )

    # ── Derived ───────────────────────────────────────────────────────
    @property
    def db_dsn(self) -> str:
        """PostgreSQL connection string."""
        return (
            f"host={self.db_host} port={self.db_port} dbname={self.db_name} "
            f"user={self.db_user} password={self.db_password}"
        )

    @property
    def db_url(self) -> str:
        """PostgreSQL URL format."""
        return (
            f"postgresql://{self.db_user}:{self.db_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    def validate(self) -> None:
        """Validate critical settings on startup."""
        errors = []

        if not self.tally_url:
            errors.append("TALLY_URL is not set")

        if not self.db_password:
            errors.append("DB_PASSWORD is not set")

        if self.chunk_interval not in ("daily", "monthly"):
            errors.append(
                f"CHUNK_INTERVAL must be 'daily' or 'monthly', got '{self.chunk_interval}'"
            )

        if errors:
            print("❌ Configuration errors:")
            for e in errors:
                print(f"   • {e}")
            sys.exit(1)

    def print_summary(self) -> None:
        """Print a startup config summary (masks password)."""
        masked_pw = "***" if self.db_password else "(empty)"
        print(f"   Tally URL:       {self.tally_url}")
        print(f"   PostgreSQL:      {self.db_host}:{self.db_port}/{self.db_name}")
        print(f"   DB User:         {self.db_user}")
        print(f"   DB Password:     {masked_pw}")
        print(f"   Chunk Interval:  {self.chunk_interval}")
        print(f"   Max Retries:     {self.max_retries}")
        print(f"   Request Timeout: {self.request_timeout}s")


# Singleton instance — import this everywhere
settings = Settings()
