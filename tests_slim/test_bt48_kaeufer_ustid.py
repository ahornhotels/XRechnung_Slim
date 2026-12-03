"""Tests: BT-48 (USt-IdNr. des Rechnungsempfaengers) aus der Mitgliedschaft VAT."""
import pytest
from lxml import etree

from modules import invoice_fetcher, invoice_validator, xml_builder
from tests_slim.test_bt10_freitext import _Cur
from tests_slim.test_creditnote_xsd import _CN_XSD, _INV_XSD, _assert_xsd_valid
from tests_slim.test_guest_xml import NS, _doc

PFAD = "cac:AccountingCustomerParty/cac:Party/cac:PartyTaxScheme"


# --- Lesen aus Suite8 ---------------------------------------------------------

def test_wert_der_mitgliedschaft_vat():
    cur = _Cur(row=("DE123456789",))
    assert invoice_fetcher._kaeufer_ustid(cur, 7) == "DE123456789"
    sql, params = cur.calls[0]
    assert params == {"zinv_id": 7, "code": "VAT"}
    assert "upper(xmty_shortdesc) = upper(:code)" in sql
    assert "nvl(zwin_invoice_to_xcms_id, zinv_xcms_id)" in sql        # Rechnungsempfaenger, sonst Kartei


def test_wert_wird_nur_am_rand_getrimmt():
    assert invoice_fetcher._kaeufer_ustid(_Cur(row=("  DE123456789 ",)), 7) == "DE123456789"
    assert invoice_fetcher._kaeufer_ustid(_Cur(row=("DE 123 456 789",)), 7) == "DE 123 456 789"


@pytest.mark.parametrize("row", [None, (None,), ("   ",)])
def test_ohne_mitgliedschaft_kein_wert(row):
    assert invoice_fetcher._kaeufer_ustid(_Cur(row=row), 7) is None


def test_datenbankfehler_ist_kein_wert(caplog):
    assert invoice_fetcher._kaeufer_ustid(_Cur(error=RuntimeError("ORA-00942")), 7) is None
    assert "BT-48" in caplog.text


# --- XML --------------------------------------------------------------------------

@pytest.mark.parametrize("role,xsd", [(0, _INV_XSD), (3, _CN_XSD)])
def test_bt48_steht_im_kaeuferblock(role, xsd):
    xml = xml_builder.render(_doc(role, customercompanyid="DE123456789"))
    doc = etree.fromstring(xml)
    assert doc.findtext(PFAD + "/cbc:CompanyID", namespaces=NS) == "DE123456789"
    assert doc.findtext(PFAD + "/cac:TaxScheme/cbc:ID", namespaces=NS) == "VAT"
    _assert_xsd_valid(xml, xsd)                                       # Reihenfolge der Elemente


@pytest.mark.parametrize("role", [0, 3])
@pytest.mark.parametrize("wert", [None, ""])
def test_ohne_wert_kein_element(role, wert):
    doc = etree.fromstring(xml_builder.render(_doc(role, customercompanyid=wert)))
    assert doc.find(PFAD, NS) is None


# --- Pruefung: falsch gepflegte Werte werden gemeldet, nicht berichtigt ------------

def _meldungen(wert):
    inv = _doc(0, customercompanyid=wert)
    return [i for i in invoice_validator.validate(inv) if i["field"] == "customer.tax_id"]


@pytest.mark.parametrize("wert", [None, "", "DE123456789", "ATU12345678", "EL123456789", "FRXX999999999"])
def test_gueltig_oder_leer_meldet_nichts(wert):
    assert _meldungen(wert) == []


@pytest.mark.parametrize("wert", ["123456789", "de123456789", "DE 123 456 789", "D", "DE", "DE-123456789"])
def test_ungueltiger_wert_blockiert_mit_klarer_meldung(wert):
    (m,) = _meldungen(wert)
    assert m["severity"] == "error"
    assert wert in m["message"] and "VAT" in m["message"] and "DE123456789" in m["message"]
