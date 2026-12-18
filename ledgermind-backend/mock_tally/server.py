"""
MockTally — answers TallyPrime XML <ENVELOPE> requests from synthetic companies.

Like real Tally, collection exports without <SVCURRENTCOMPANY> are answered
from the *active* company (the first one loaded), which is what makes the
company-scoping bug reproducible.

Run standalone:
    python -m mock_tally.server --port 9000 --vouchers 5000
"""

from __future__ import annotations

import argparse
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import render
from .dataset import Company, build_company


class MockTally:
    def __init__(self, companies: list[Company], latency_ms: float = 0.0):
        self.companies = {c.name: c for c in companies}
        self.active = companies[0].name
        self.latency_ms = latency_ms
        self.requests: list[dict] = []   # request log, for assertions
        self._lock = threading.Lock()

    # ── request handling ──────────────────────────────────────────────
    def respond(self, body: str) -> str:
        if self.latency_ms:
            time.sleep(self.latency_ms / 1000)
        root = ET.fromstring(body)
        report = root.findtext(".//REPORTNAME")
        ctype = (root.findtext(".//COLLECTION/TYPE") or "").strip()
        company_name = (root.findtext(".//SVCURRENTCOMPANY") or "").strip() or self.active
        frm = root.findtext(".//SVFROMDATE")
        to = root.findtext(".//SVTODATE")
        formulae = " ".join(e.text or "" for e in root.iter("SYSTEM") if e.get("TYPE") == "Formulae")
        methods = {(e.text or "").strip().upper() for e in root.iter("NATIVEMETHOD")}
        m_alter = re.search(r"\$AlterID\s*>\s*(\d+)", formulae)
        min_alter = int(m_alter.group(1)) if m_alter else None
        with self._lock:
            self.requests.append({"report": report, "type": ctype, "company": company_name,
                                  "explicit_company": root.find(".//SVCURRENTCOMPANY") is not None,
                                  "from": frm, "to": to, "min_alterid": min_alter})

        if report == "List of Companies":
            # Tally.ERP 9 only: TallyPrime has no such report.
            return "<RESPONSE><LINEERROR>Could not find Report 'List of Companies'!</LINEERROR></RESPONSE>"
        if ctype.lower() == "company" and root.find(".//SVCURRENTCOMPANY") is None:
            # Like TallyPrime: an unscoped Company collection lists every loaded company.
            return render.company_list(list(self.companies))

        c = self.companies.get(company_name)
        if c is None:
            return "<RESPONSE>Could not find Company</RESPONSE>"

        def keep(objs):
            return [o for o in objs if min_alter is None or o["alterid"] > min_alter]

        master_tags = {"group": ("GROUP", c.groups), "ledger": ("LEDGER", c.ledgers),
                       "unit": ("UNIT", c.units), "stockgroup": ("STOCKGROUP", c.stock_groups),
                       "stockitem": ("STOCKITEM", c.stock_items), "godown": ("GODOWN", c.godowns),
                       "costcentre": ("COSTCENTRE", c.cost_centres)}
        if methods == {"GUID"} and ctype.lower() in master_tags:
            tag, objs = master_tags[ctype.lower()]
            return render.envelope("".join(render.master_guid(tag, o) for o in keep(objs)))

        t = ctype.lower()
        if t == "company":
            return render.envelope(render.company_features(c.name, c.features))
        if t == "group":
            return render.envelope("".join(render.group(g) for g in keep(c.groups)))
        if t == "ledger":
            return render.envelope("".join(render.ledger(l) for l in keep(c.ledgers)))
        if t == "unit":
            return render.envelope("".join(render.unit(u) for u in keep(c.units)))
        if t == "stockgroup":
            return render.envelope("".join(render.simple_master("STOCKGROUP", s) for s in keep(c.stock_groups)))
        if t == "stockitem":
            return render.envelope("".join(render.stock_item(s) for s in keep(c.stock_items)))
        if t == "godown":
            return render.envelope("".join(render.simple_master("GODOWN", g) for g in keep(c.godowns)))
        if t == "costcentre":
            return render.envelope("".join(render.simple_master("COSTCENTRE", x) for x in keep(c.cost_centres)))
        if t == "voucher":
            # Real TallyPrime honours SVFROMDATE but not reliably SVTODATE on a
            # Voucher collection: a one-month request can return later vouchers
            # too. Mirror the worst case so the extractor must filter by date.
            lo = _parse(frm) or date.min
            hi = date.max
            m = re.search(r'\$VoucherTypeName\s*=\s*"([^"]+)"', formulae)
            vs = [v for v in keep(c.vouchers)
                  if lo <= v["date"] <= hi and (not m or v["type"] == m.group(1))]
            if methods == {"GUID"}:   # lightweight GUID listing, like Tally honours NATIVEMETHOD
                return render.envelope("".join(render.voucher_guid(v) for v in vs))
            return render.envelope("".join(render.voucher(v) for v in vs))
        return render.envelope("")

    # ── HTTP plumbing ─────────────────────────────────────────────────
    def make_server(self, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                out = mock.respond(self.rfile.read(n).decode("utf-8")).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):  # keep test output quiet
                pass

        return ThreadingHTTPServer((host, port), Handler)


def _parse(s: str | None) -> date | None:
    return datetime.strptime(s.strip(), "%Y%m%d").date() if s and s.strip() else None


def serve(mock: MockTally, host: str = "127.0.0.1", port: int = 0):
    """Start the mock in a background thread. Returns (server, base_url)."""
    srv = mock.make_server(host, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://{host}:{srv.server_address[1]}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Mock TallyPrime XML server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--vouchers", type=int, default=2000)
    ap.add_argument("--fy-start", default=None, help="YYYY-MM-DD (default: current Indian FY)")
    ap.add_argument("--latency-ms", type=float, default=0.0)
    a = ap.parse_args()
    if a.fy_start:
        fy = datetime.strptime(a.fy_start, "%Y-%m-%d").date()
    else:
        t = date.today()
        fy = date(t.year if t.month >= 4 else t.year - 1, 4, 1)
    companies = [build_company("Demo Traders Pvt Ltd", a.vouchers, fy, seed=1),
                 build_company("Sunrise Services LLP", a.vouchers // 4, fy, seed=2,
                               inventory=False, cost_centres=False)]
    mock = MockTally(companies, a.latency_ms)
    print(f"Mock Tally on http://{a.host}:{a.port} — companies: {', '.join(mock.companies)}")
    mock.make_server(a.host, a.port).serve_forever()


if __name__ == "__main__":
    main()
