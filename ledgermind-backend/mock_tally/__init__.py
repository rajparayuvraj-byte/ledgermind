"""
Mock Tally — a stand-in for TallyPrime's XML-over-HTTP API.

Lets the pipeline be tested, benchmarked and demoed without a Tally licence:

    dataset.py  — seeded synthetic company generator (groups, ledgers, vouchers…)
    render.py   — renders entities as Tally-style XML (TYPE attributes, .LIST tags)
    server.py   — HTTP server answering the same <ENVELOPE> requests Tally does
"""

from .dataset import build_company, Company
from .server import MockTally, serve

__all__ = ["build_company", "Company", "MockTally", "serve"]
