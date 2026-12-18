"""
Throughput benchmark: MockTally → pipeline → PostgreSQL.

Runs a full sync for synthetic companies of increasing size and reports
vouchers/second and rows/second (headers + ledger lines + inventory lines +
allocations). Uses a throwaway database `ledgermind_bench`.

    DB_HOST=localhost DB_PASSWORD=postgres python benchmarks/bench_pipeline.py 1000 5000 20000
    # simulate a slow Tally (per HTTP request) and compare chunk sizes:
    python benchmarks/bench_pipeline.py --latency-ms 200 --chunks daily,monthly 2000
"""

import argparse
import io
import logging
import os
import sys
import time
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))
os.environ["DB_NAME"] = "ledgermind_bench"
os.environ.setdefault("DB_PASSWORD", "postgres")

import psycopg2  # noqa: E402

import pipeline  # noqa: E402
from config import settings  # noqa: E402
from mock_tally import MockTally, build_company, serve  # noqa: E402


def reset_db():
    admin = psycopg2.connect(host=settings.db_host, port=settings.db_port, user=settings.db_user,
                             password=settings.db_password, dbname="postgres")
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS ledgermind_bench WITH (FORCE)")
        cur.execute("CREATE DATABASE ledgermind_bench")
    admin.close()


def row_total():
    conn = psycopg2.connect(settings.db_dsn)
    with conn.cursor() as cur:
        cur.execute("""SELECT (SELECT COUNT(*) FROM vouchers) + (SELECT COUNT(*) FROM voucher_ledger_entries)
                            + (SELECT COUNT(*) FROM voucher_inventory_entries)
                            + (SELECT COUNT(*) FROM godown_allocations)
                            + (SELECT COUNT(*) FROM cost_centre_allocations)""")
        n = cur.fetchone()[0]
    conn.close()
    return n


def run(n_vouchers: int, chunk: str, latency_ms: float) -> dict:
    t = date.today()
    fy = date(t.year if t.month >= 4 else t.year - 1, 4, 1)
    company = build_company("Bench Co", n_vouchers=n_vouchers, fy_start=fy, seed=1)
    mock = MockTally([company], latency_ms)
    srv, url = serve(mock)
    settings.tally_url = url
    settings.chunk_interval = chunk
    reset_db()
    args = Namespace(company="Bench Co", masters_only=False, reconcile_only=False,
                     full_sync=True, force_full_sync=False)
    start = time.perf_counter()
    with redirect_stdout(io.StringIO()):
        code = pipeline.run_pipeline(args)
    elapsed = time.perf_counter() - start
    srv.shutdown()
    rows = row_total()
    return {"vouchers": n_vouchers, "chunk": chunk, "latency_ms": latency_ms, "exit": code,
            "seconds": elapsed, "requests": len(mock.requests), "rows": rows,
            "vps": n_vouchers / elapsed, "rps": rows / elapsed}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sizes", nargs="*", type=int, default=[1000, 5000, 20000])
    ap.add_argument("--chunks", default="monthly")
    ap.add_argument("--latency-ms", type=float, default=0.0)
    a = ap.parse_args()
    logging.disable(logging.CRITICAL)
    print("| vouchers | chunking | Tally latency | HTTP requests | rows written | time (s) | vouchers/s | rows/s |")
    print("|---:|---|---:|---:|---:|---:|---:|---:|")
    for n in a.sizes:
        for chunk in a.chunks.split(","):
            r = run(n, chunk, a.latency_ms)
            assert r["exit"] == 0, r
            print(f"| {r['vouchers']:,} | {r['chunk']} | {r['latency_ms']:.0f} ms | {r['requests']} | "
                  f"{r['rows']:,} | {r['seconds']:.1f} | {r['vps']:,.0f} | {r['rps']:,.0f} |", flush=True)


if __name__ == "__main__":
    main()
