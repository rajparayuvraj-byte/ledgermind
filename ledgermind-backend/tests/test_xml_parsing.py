"""Unit tests: Tally XML → Python dict flattening."""

import xml.etree.ElementTree as ET

from extractors.base import TallyExtractor as T


def parse(xml: str):
    return T._xml_to_dict(ET.fromstring(xml))


def test_leaf_and_nested_elements():
    d = parse("<A><NAME>Cash</NAME><PARENT><NAME>X</NAME></PARENT></A>")
    assert d == {"NAME": "Cash", "PARENT": {"NAME": "X"}}


def test_repeated_tags_become_a_list():
    d = parse("<C><LEDGER><NAME>a</NAME></LEDGER><LEDGER><NAME>b</NAME></LEDGER></C>")
    assert [x["NAME"] for x in d["LEDGER"]] == ["a", "b"]


def test_single_dot_list_is_still_a_list():
    d = parse("<V><ALLLEDGERENTRIES.LIST><AMOUNT>1</AMOUNT></ALLLEDGERENTRIES.LIST></V>")
    assert d["ALLLEDGERENTRIES.LIST"] == [{"AMOUNT": "1"}]


def test_empty_tag_is_empty_string():
    assert parse("<A><NARRATION/></A>") == {"NARRATION": ""}


def test_type_attribute_on_leaf_yields_plain_value():
    # Tally's collection export tags every field with its data type.
    d = parse('<L><OPENINGBALANCE TYPE="Amount"> -5000.00 </OPENINGBALANCE>'
              '<ALTERID TYPE="Number"> 42</ALTERID><GUID TYPE="String">abc</GUID></L>')
    assert d == {"OPENINGBALANCE": "-5000.00", "ALTERID": "42", "GUID": "abc"}


def test_meaningful_attributes_are_kept():
    d = parse('<C><COMPANY NAME="Acme"><X>1</X></COMPANY></C>')
    assert d["COMPANY"]["@NAME"] == "Acme"


def test_xml_entities_are_decoded():
    assert parse("<A><NAME>Gupta &amp; Sons</NAME></A>") == {"NAME": "Gupta & Sons"}


def test_nested_cost_centre_allocations_survive_flattening():
    d = parse(
        "<V><ALLLEDGERENTRIES.LIST><LEDGERNAME>Sales</LEDGERNAME>"
        "<CATEGORYALLOCATIONS.LIST><COSTCENTREALLOCATIONS.LIST><NAME>HO</NAME>"
        "<AMOUNT>100</AMOUNT></COSTCENTREALLOCATIONS.LIST></CATEGORYALLOCATIONS.LIST>"
        "</ALLLEDGERENTRIES.LIST></V>")
    entry = d["ALLLEDGERENTRIES.LIST"][0]
    cc = entry["CATEGORYALLOCATIONS.LIST"][0]["COSTCENTREALLOCATIONS.LIST"]
    assert cc == [{"NAME": "HO", "AMOUNT": "100"}]


class TestExtractCollection:
    def envelope(self, inner):
        return parse(f"<ENVELOPE><BODY><DATA><COLLECTION>{inner}</COLLECTION></DATA></BODY></ENVELOPE>")

    def test_hoists_name_attribute(self):
        r = self.envelope('<LEDGER NAME="Cash"><GUID>1</GUID></LEDGER>')
        assert T._extract_collection(r, "LEDGER") == [{"@NAME": "Cash", "GUID": "1", "NAME": "Cash"}]

    def test_single_entity_is_wrapped_in_list(self):
        r = self.envelope("<GROUP><NAME>A</NAME></GROUP>")
        assert T._extract_collection(r, "GROUP") == [{"NAME": "A"}]

    def test_many_entities(self):
        r = self.envelope("".join(f"<VOUCHER><GUID>{i}</GUID></VOUCHER>" for i in range(5)))
        assert [v["GUID"] for v in T._extract_collection(r, "VOUCHER")] == list("01234")

    def test_empty_collection(self):
        assert T._extract_collection(self.envelope(""), "LEDGER") == []
