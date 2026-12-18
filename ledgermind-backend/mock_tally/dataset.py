"""
Seeded synthetic Tally company generator.

Sign convention follows Tally's XML export: a DEBIT amount is negative
(with ISDEEMEDPOSITIVE=Yes) and a CREDIT amount is positive. Every voucher
balances to zero, and every ledger's closing balance equals its opening
balance plus the sum of its voucher entries, so the trial balance nets to 0.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal


@dataclass
class Company:
    name: str
    features: dict[str, bool]
    groups: list[dict] = field(default_factory=list)
    ledgers: list[dict] = field(default_factory=list)
    units: list[dict] = field(default_factory=list)
    stock_groups: list[dict] = field(default_factory=list)
    stock_items: list[dict] = field(default_factory=list)
    godowns: list[dict] = field(default_factory=list)
    cost_centres: list[dict] = field(default_factory=list)
    vouchers: list[dict] = field(default_factory=list)

    # ── helpers used by tests ─────────────────────────────────────────
    def ledger(self, name: str) -> dict:
        return next(l for l in self.ledgers if l["name"] == name)

    def touch(self, entity: dict, **changes) -> dict:
        """Simulate an edit in Tally: apply changes and bump ALTERID."""
        entity.update(changes)
        entity["alterid"] = self._next_alterid()
        self.recompute_closing_balances()   # like Tally: balances move, ledger ALTERID doesn't
        return entity

    def add_voucher_like(self, template: dict, **changes) -> dict:
        """Simulate entering a new voucher in Tally (new GUID, next ALTERID)."""
        import copy
        v = copy.deepcopy(template)
        v.update(changes)
        v["guid"] = str(uuid.uuid4())
        v["number"] = f"{v['number']}-NEW"
        v["alterid"] = self._next_alterid()
        self.vouchers.append(v)
        self.recompute_closing_balances()
        return v

    def delete_master(self, kind: str, name: str) -> dict:
        """Simulate deleting a master in Tally, e.g. delete_master("ledgers", "Travel")."""
        objs = getattr(self, kind)
        obj = next(o for o in objs if o["name"] == name)
        objs.remove(obj)
        return obj

    def delete_voucher(self, voucher: dict) -> None:
        """Simulate deleting a voucher in Tally (no ALTERID is bumped)."""
        self.vouchers.remove(voucher)
        self.recompute_closing_balances()

    def _next_alterid(self) -> int:
        everything = (self.groups + self.ledgers + self.units + self.stock_groups
                      + self.stock_items + self.godowns + self.cost_centres + self.vouchers)
        return max((e["alterid"] for e in everything), default=0) + 1

    def recompute_closing_balances(self) -> None:
        totals: dict[str, Decimal] = {}
        for v in self.vouchers:
            for e in v["ledger_entries"]:
                totals[e["ledger"]] = totals.get(e["ledger"], Decimal(0)) + e["amount"]
        for l in self.ledgers:
            l["closing"] = l["opening"] + totals.get(l["name"], Decimal(0))
        # Like Tally, the reserved Profit & Loss A/c carries the year's running
        # profit as its closing balance, though no voucher line ever posts it.
        revenue = {"Sales Accounts", "Purchase Accounts", "Indirect Expenses"}
        profit = sum((l["closing"] for l in self.ledgers if l["parent"] in revenue), Decimal(0))
        for l in self.ledgers:
            if l.get("reserved") == "Profit & Loss A/c":
                l["closing"] = l["opening"] + profit


# Tally's reserved accounting groups (subset). parent None = primary group.
_GROUPS = [
    ("Capital Account", None),
    ("Current Assets", None),
    ("Current Liabilities", None),
    ("Sales Accounts", None),
    ("Purchase Accounts", None),
    ("Indirect Expenses", None),
    ("Bank Accounts", "Current Assets"),
    ("Cash-in-Hand", "Current Assets"),
    ("Sundry Debtors", "Current Assets"),
    ("Sundry Creditors", "Current Liabilities"),
    ("Duties & Taxes", "Current Liabilities"),
    ("Reserves & Surplus", "Capital Account"),
    ("North Region Debtors", "Sundry Debtors"),  # 3-level hierarchy
]

_CUSTOMERS = ["Sharma Traders", "Gupta & Sons", "Mehta Exports", "Iyer Textiles",
              "Reddy Pharma", "Khan Electricals", "Das Agro", "Patel Hardware"]
_SUPPLIERS = ["Bharat Steel", "Navkar Paper", "Kaveri Chemicals", "Sai Logistics"]
_EXPENSES = ["Rent", "Electricity", "Office Supplies", "Travel"]
_ITEMS = [("Cotton Fabric", "Mtr", 120), ("Steel Rod 12mm", "Kg", 65),
          ("A4 Paper Ream", "Nos", 280), ("Copper Wire", "Kg", 720)]


def _d(x: float) -> Decimal:
    return Decimal(str(round(x, 2)))


def build_company(
    name: str = "Demo Traders Pvt Ltd",
    n_vouchers: int = 200,
    fy_start: date = date(2025, 4, 1),
    seed: int = 42,
    inventory: bool = True,
    cost_centres: bool = True,
    multi_godown: bool = True,
) -> Company:
    rng = random.Random(seed)
    ns = uuid.UUID(int=rng.getrandbits(128))
    alter = iter(range(1, 10**9))

    def guid(kind: str, key: str) -> str:
        return str(uuid.uuid5(ns, f"{name}|{kind}|{key}"))

    c = Company(name=name, features={
        "is_inventory_active": inventory,
        "is_multi_godown_active": inventory and multi_godown,
        "is_batches_active": False,
        "is_cost_centres_active": cost_centres,
    })

    for gname, parent in _GROUPS:
        c.groups.append({"name": gname, "parent": parent, "guid": guid("group", gname),
                         "alterid": next(alter)})

    def add_ledger(lname: str, parent: str, opening: Decimal = Decimal(0)):
        c.ledgers.append({"name": lname, "parent": parent, "guid": guid("ledger", lname),
                          "alterid": next(alter), "opening": opening, "closing": opening,
                          "gstin": None})

    # Opening balances that net to zero: assets (Dr, negative) vs capital (Cr, positive)
    add_ledger("Profit & Loss A/c", None)
    c.ledgers[-1]["reserved"] = "Profit & Loss A/c"
    add_ledger("Cash", "Cash-in-Hand", _d(-50000))
    add_ledger("HDFC Bank", "Bank Accounts", _d(-450000))
    add_ledger("Owner's Capital", "Capital Account", _d(500000))
    add_ledger("Sales", "Sales Accounts")
    add_ledger("Purchases", "Purchase Accounts")
    add_ledger("Output GST", "Duties & Taxes")
    add_ledger("Input GST", "Duties & Taxes")
    for i, cust in enumerate(_CUSTOMERS):
        add_ledger(cust, "North Region Debtors" if i % 3 == 0 else "Sundry Debtors")
    for sup in _SUPPLIERS:
        add_ledger(sup, "Sundry Creditors")
    for exp in _EXPENSES:
        add_ledger(exp, "Indirect Expenses")

    if cost_centres:
        for cc in ["Head Office", "Mumbai Branch", "Delhi Branch"]:
            c.cost_centres.append({"name": cc, "parent": None, "guid": guid("cc", cc),
                                   "alterid": next(alter)})
    if inventory:
        for sg, parent in [("Raw Materials", None), ("Textiles", "Raw Materials"),
                           ("Metals", "Raw Materials"), ("Stationery", None)]:
            c.stock_groups.append({"name": sg, "parent": parent, "guid": guid("sg", sg),
                                   "alterid": next(alter)})
        for u in sorted({u for _, u, _ in _ITEMS}):
            c.units.append({"name": u, "guid": guid("unit", u), "alterid": next(alter)})
        sg_of = {"Cotton Fabric": "Textiles", "Steel Rod 12mm": "Metals",
                 "A4 Paper Ream": "Stationery", "Copper Wire": "Metals"}
        for iname, unit, _ in _ITEMS:
            c.stock_items.append({"name": iname, "parent": sg_of[iname], "unit": unit,
                                  "guid": guid("item", iname), "alterid": next(alter)})
        if multi_godown:
            for g in ["Main Location", "Bhiwandi Warehouse"]:
                c.godowns.append({"name": g, "parent": None, "guid": guid("godown", g),
                                  "alterid": next(alter)})

    ccs = [x["name"] for x in c.cost_centres]
    godowns = [x["name"] for x in c.godowns] or ["Main Location"]
    counters: dict[str, int] = {}

    for i in range(n_vouchers):
        vdate = fy_start + timedelta(days=rng.randrange(365))
        vtype = rng.choices(["Sales", "Purchase", "Receipt", "Payment"], [4, 2, 3, 2])[0]
        counters[vtype] = counters.get(vtype, 0) + 1
        v = {"guid": guid("voucher", str(i)), "alterid": next(alter), "date": vdate,
             "type": vtype, "number": f"{vtype[:3].upper()}/{counters[vtype]:05d}",
             "party": None, "narration": None, "ledger_entries": [],
             "inventory_entries": []}

        if vtype in ("Sales", "Purchase"):
            party = rng.choice(_CUSTOMERS if vtype == "Sales" else _SUPPLIERS)
            lines = []
            if inventory:
                for iname, unit, base in rng.sample(_ITEMS, rng.randint(1, 3)):
                    qty = rng.randint(1, 50)
                    rate = _d(base * rng.uniform(0.9, 1.1))
                    amt = (rate * qty).quantize(Decimal("0.01"))
                    lines.append({"item": iname, "qty": f"{qty} {unit}", "rate": rate,
                                  "unit": unit, "amount": amt, "godown": rng.choice(godowns)})
                net = sum(l["amount"] for l in lines)
            else:
                net = _d(rng.uniform(1000, 90000))
            gst = (net * Decimal("0.18")).quantize(Decimal("0.01"))
            gross = net + gst
            sign = 1 if vtype == "Sales" else -1  # Sales: party Dr(-), Sales Cr(+)
            v["party"] = party
            v["narration"] = f"Being goods {'sold to' if sign > 0 else 'purchased from'} {party}"
            income_ledger = "Sales" if vtype == "Sales" else "Purchases"
            tax_ledger = "Output GST" if vtype == "Sales" else "Input GST"
            cc_split = []
            if cost_centres:
                cc_name = rng.choice(ccs)
                cc_split = [(cc_name, sign * net)]
            v["ledger_entries"] = [
                {"ledger": party, "amount": -sign * gross, "cost_centres": []},
                {"ledger": income_ledger, "amount": sign * net, "cost_centres": cc_split},
                {"ledger": tax_ledger, "amount": sign * gst, "cost_centres": []},
            ]
            # Inventory amounts follow the same sign as the income/expense line
            for l in lines:
                l["amount"] = sign * l["amount"]
            v["inventory_entries"] = lines
        else:
            amt = _d(rng.uniform(500, 60000 if vtype == "Payment" else 15000))
            bank = rng.choice(["HDFC Bank", "Cash"])
            if vtype == "Receipt":
                party = rng.choice(_CUSTOMERS)
                v["party"] = party
                v["narration"] = f"Received from {party}"
                v["ledger_entries"] = [
                    {"ledger": bank, "amount": -amt, "cost_centres": []},
                    {"ledger": party, "amount": amt, "cost_centres": []},
                ]
            else:
                exp = rng.choice(_EXPENSES + _SUPPLIERS)
                v["party"] = exp if exp in _SUPPLIERS else None
                v["narration"] = f"Paid towards {exp}"
                cc_split = [(rng.choice(ccs), -amt)] if cost_centres and exp in _EXPENSES else []
                v["ledger_entries"] = [
                    {"ledger": exp, "amount": -amt, "cost_centres": cc_split},
                    {"ledger": bank, "amount": amt, "cost_centres": []},
                ]
        assert sum(e["amount"] for e in v["ledger_entries"]) == 0, v
        c.vouchers.append(v)

    c.vouchers.sort(key=lambda v: (v["date"], v["number"]))
    c.recompute_closing_balances()
    return c
