"""
Render synthetic entities as TallyPrime-style XML.

Mirrors the quirks of Tally's collection export that the parser has to cope with:
  * leaf fields carry a TYPE attribute:  <OPENINGBALANCE TYPE="Amount">-500.00</OPENINGBALANCE>
  * numbers may carry leading spaces:    <ALTERID TYPE="Number"> 42</ALTERID>
  * entity names live in an attribute:   <LEDGER NAME="Cash" RESERVEDNAME="">
  * nested collections use .LIST tags:   <ALLLEDGERENTRIES.LIST>…</ALLLEDGERENTRIES.LIST>
  * cost centres sit two levels deep:    CATEGORYALLOCATIONS.LIST → COSTCENTREALLOCATIONS.LIST
  * rates carry a unit:                  <RATE>120.00/Mtr</RATE>
  * empty list tags on every voucher:    <ALLINVENTORYENTRIES.LIST>  </ALLINVENTORYENTRIES.LIST>
  * Profit & Loss A/c's closing balance is the running profit, posted by no voucher
  * primary groups' parent is invalid XML: <PARENT TYPE="String">&#4; Primary</PARENT>
"""

from __future__ import annotations

from decimal import Decimal
from xml.sax.saxutils import escape, quoteattr


def _f(tag: str, value, typ: str | None = "String") -> str:
    if value is None:
        value = ""
    if isinstance(value, bool):
        value = "Yes" if value else "No"
    if isinstance(value, Decimal):
        value = f"{value:.2f}"
    attr = f" TYPE={quoteattr(typ)}" if typ else ""
    text = escape(str(value))
    return f"<{tag}{attr}>{text}</{tag}>" if text else f"<{tag}{attr}/>"


def _name_list(name: str) -> str:
    return f'<NAME.LIST TYPE="String"><NAME>{escape(name)}</NAME></NAME.LIST>'


def envelope(inner: str) -> str:
    return ("<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER>"
            f"<BODY><DESC></DESC><DATA><COLLECTION>{inner}</COLLECTION></DATA></BODY></ENVELOPE>")


def group(g: dict) -> str:
    return (f"<GROUP NAME={quoteattr(g['name'])} RESERVEDNAME=\"\">"
            f"{_name_list(g['name'])}{_parent(g['parent'])}"
            f"{_f('GUID', g['guid'])}{_f('ALTERID', ' ' + str(g['alterid']), 'Number')}"
            f"{_f('ISREVENUE', g['name'] in ('Sales Accounts', 'Purchase Accounts', 'Indirect Expenses'), 'Logical')}"
            f"{_f('ISADDABLE', True, 'Logical')}</GROUP>")


def _parent(parent: str | None) -> str:
    # TallyPrime names the root of the group tree "&#4; Primary": a character
    # reference XML 1.0 forbids, which a strict parser rejects outright.
    if parent is None:
        return '<PARENT TYPE="String">&#4; Primary</PARENT>'
    return _f("PARENT", parent)


def ledger(l: dict) -> str:
    return (f"<LEDGER NAME={quoteattr(l['name'])} RESERVEDNAME={quoteattr(l.get('reserved', ''))}>"
            f"{_name_list(l['name'])}{_parent(l['parent'])}"
            f"{_f('OPENINGBALANCE', l['opening'], 'Amount')}"
            f"{_f('CLOSINGBALANCE', l['closing'], 'Amount')}"
            f"{_f('COUNTRYNAME', 'India')}{_f('LEDGERSTATE', 'Maharashtra')}"
            f"{_f('GSTIN', l.get('gstin'))}{_f('CREDITPERIOD', None, 'Due Date')}"
            f"{_f('GUID', l['guid'])}{_f('ALTERID', ' ' + str(l['alterid']), 'Number')}"
            "</LEDGER>")


def simple_master(tag: str, e: dict, extra: str = "") -> str:
    parent = _f("PARENT", e.get("parent")) if "parent" in e else ""
    return (f"<{tag} NAME={quoteattr(e['name'])} RESERVEDNAME=\"\">"
            f"{_name_list(e['name'])}{parent}{extra}"
            f"{_f('GUID', e['guid'])}{_f('ALTERID', ' ' + str(e['alterid']), 'Number')}</{tag}>")


def stock_item(s: dict) -> str:
    return simple_master("STOCKITEM", s, _f("BASEUNITS", s["unit"]))


def unit(u: dict) -> str:
    return simple_master("UNIT", u, _f("ISSIMPLEUNIT", True, "Logical"))


def voucher(v: dict) -> str:
    parts = [
        f"<VOUCHER REMOTEID={quoteattr(v['guid'])} VCHTYPE={quoteattr(v['type'])} ACTION=\"Create\">",
        _f("DATE", v["date"].strftime("%Y%m%d"), "Date"),
        _f("GUID", v["guid"]),
        _f("VOUCHERTYPENAME", v["type"]),
        _f("VOUCHERNUMBER", v["number"]),
        _f("PARTYLEDGERNAME", v["party"]),
        _f("NARRATION", v["narration"]),
        _f("ISCANCELLED", False, "Logical"),
        _f("ISOPTIONAL", False, "Logical"),
        _f("ALTERID", " " + str(v["alterid"]), "Number"),
    ]
    for e in v["ledger_entries"]:
        deemed = "Yes" if e["amount"] < 0 else "No"
        cc = ""
        if e["cost_centres"]:
            allocs = "".join(
                f"<COSTCENTREALLOCATIONS.LIST><NAME>{escape(n)}</NAME>"
                f"<AMOUNT>{a:.2f}</AMOUNT></COSTCENTREALLOCATIONS.LIST>"
                for n, a in e["cost_centres"]
            )
            cc = (f"<CATEGORYALLOCATIONS.LIST><CATEGORY>Primary Cost Category</CATEGORY>"
                  f"<ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>{allocs}</CATEGORYALLOCATIONS.LIST>")
        parts.append(
            f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{escape(e['ledger'])}</LEDGERNAME>"
            f"<ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>"
            f"<AMOUNT>{e['amount']:.2f}</AMOUNT>{cc}</ALLLEDGERENTRIES.LIST>"
        )
    # Real Tally sends empty list tags on every voucher (e-way bill details,
    # and the inventory list on accounting vouchers): <X.LIST>      </X.LIST>
    parts.append("<EWAYBILLDETAILS.LIST>      </EWAYBILLDETAILS.LIST>")
    if not v["inventory_entries"]:
        parts.append("<ALLINVENTORYENTRIES.LIST>      </ALLINVENTORYENTRIES.LIST>")
    for i in v["inventory_entries"]:
        deemed = "Yes" if i["amount"] < 0 else "No"
        parts.append(
            f"<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>{escape(i['item'])}</STOCKITEMNAME>"
            f"<ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>"
            f"<RATE>{i['rate']:.2f}/{i['unit']}</RATE><AMOUNT>{i['amount']:.2f}</AMOUNT>"
            f"<ACTUALQTY> {i['qty']}</ACTUALQTY><BILLEDQTY> {i['qty']}</BILLEDQTY>"
            f"<BATCHALLOCATIONS.LIST><GODOWNNAME>{escape(i['godown'])}</GODOWNNAME>"
            f"<BATCHNAME>Primary Batch</BATCHNAME><AMOUNT>{i['amount']:.2f}</AMOUNT>"
            f"<ACTUALQTY> {i['qty']}</ACTUALQTY><BILLEDQTY> {i['qty']}</BILLEDQTY>"
            f"</BATCHALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>"
        )
    parts.append("</VOUCHER>")
    return "".join(parts)


def master_guid(tag: str, e: dict) -> str:
    return f"<{tag} NAME={quoteattr(e['name'])}>{_f('GUID', e['guid'])}</{tag}>"


def voucher_guid(v: dict) -> str:
    return f"<VOUCHER>{_f('GUID', v['guid'])}</VOUCHER>"


def company_features(name: str, f: dict) -> str:
    return (f"<COMPANY NAME={quoteattr(name)}>{_name_list(name)}"
            f"{_f('ISINVENTORYON', f['is_inventory_active'], 'Logical')}"
            f"{_f('ISMULTIGODOWNON', f['is_multi_godown_active'], 'Logical')}"
            f"{_f('ISBATCHWISEON', f['is_batches_active'], 'Logical')}"
            f"{_f('ISCOSTCENTRESON', f['is_cost_centres_active'], 'Logical')}</COMPANY>")


def company_list(names: list[str]) -> str:
    return envelope("".join(f"<COMPANY><NAME>{escape(n)}</NAME></COMPANY>" for n in names))
