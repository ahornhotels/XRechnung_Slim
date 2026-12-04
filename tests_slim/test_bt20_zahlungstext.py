"""Tests: BT-20 (Zahlungsbedingungen) nennt bei vollständig beglichenen
Rechnungen, wann und womit bezahlt wurde bzw. die Anzahlungsrechnung."""
import pytest
from lxml import etree

from modules import invoice_fetcher, xml_builder
from tests_slim.test_creditnote_xsd import _CN_XSD, _INV_XSD, _assert_xsd_valid, _base_invoice
from tests_slim.test_deposit_allowances import ANZ_1, ANZ_2, NS, _invoice, _line, _voll_angezahlt

PFAD = "cac:PaymentTerms/cbc:Note"


def _bezahlt(*zahlungen, gross=107.00, net=100.00, tax=7.00, lines=None):
    inv = _invoice(lines or [_line("Uebernachtung", 107.00, 100.00, 7)], gross=gross, net=net, tax=tax)
    inv["header"].update(prepaidamount=f"{gross:.2f}", payableamount="0.00")
    inv["zahlungen"] = [{"datum": d, "zahlart": z, "betrag": b} for d, z, b in zahlungen]
    return inv


def _text(inv):
    xml = xml_builder.render(inv)
    return xml, etree.fromstring(xml).findtext(PFAD, namespaces=NS)


# --- Text -----------------------------------------------------------------

def test_eine_zahlung():
    xml, text = _text(_bezahlt(("2026-12-03", "Visa", "107.00")))
    assert text == "Rechnung bereits beglichen am 03.12.2026 mit 107,00 EUR Visa"
    _assert_xsd_valid(xml, _INV_XSD)                       # Reihenfolge der Elemente


def test_mehrere_zahlungen_mit_sowie():
    _, text = _text(_bezahlt(("2026-12-03", "Visa", "1100.00"), ("2026-12-04", "Bar", "50.50"),
                             ("2026-12-04", "EC-Karte", "49.50"),
                             gross=1200.00, net=1121.50, tax=78.50,
                             lines=[_line("Uebernachtung", 1200.00, 1121.50, 7)]))
    assert text == ("Rechnung bereits beglichen am 03.12.2026 mit 1.100,00 EUR Visa"
                    " sowie am 04.12.2026 mit 50,50 EUR Bar sowie am 04.12.2026 mit 49,50 EUR EC-Karte")


def test_nur_anzahlung():
    xml, text = _text(_voll_angezahlt())
    assert text == "Rechnung per Vorauszahlung beglichen # 100001 sowie # 100002"
    _assert_xsd_valid(xml, _INV_XSD)


def test_anzahlung_reicht_nicht_rest_bezahlt():
    inv = _bezahlt(("2026-12-03", "Visa", "183.04"), gross=183.04, net=171.07, tax=11.97,
                   lines=[_line("Uebernachtung", 322.08, 301.01, 7),
                          _line("Deposit 7%", -139.04, -129.94, 7, ANZ_1)])
    _, text = _text(inv)
    assert text == "Rechnung per Vorauszahlung beglichen # 100001 sowie am 03.12.2026 mit 183,04 EUR Visa"


# --- Kein Text ------------------------------------------------------------

def test_offene_rechnung_ohne_text():
    inv = _invoice([_line("Uebernachtung", 107.00, 100.00, 7)], gross=107.00, net=100.00, tax=7.00)
    inv["totals"]["spay_cl"] = 107.00
    inv["header"].update(prepaidamount="0.00", payableamount="107.00")
    assert _text(inv)[1] is None


def test_teilweise_bezahlt_ohne_text():
    inv = _bezahlt(("2026-12-03", "Visa", "50.00"))
    inv["header"].update(prepaidamount="50.00", payableamount="57.00")
    assert _text(inv)[1] is None


def test_bezahlt_aber_zahlungen_unbekannt_ohne_text():
    assert _text(_bezahlt())[1] is None


def test_zahlungen_passen_nicht_zum_bezahlten_betrag_ohne_text():
    assert _text(_bezahlt(("2026-12-03", "Visa", "90.00")))[1] is None


def test_rueckzahlung_ohne_text():
    assert _text(_bezahlt(("2026-12-03", "Visa", "157.00"), ("2026-12-04", "Bar", "-50.00")))[1] is None


def test_gutschrift_ohne_text():
    inv = _base_invoice(3)
    inv["zahlungen"] = [{"datum": "2026-12-03", "zahlart": "Visa", "betrag": "107.00"}]
    xml = xml_builder.render(inv)
    assert etree.fromstring(xml).find("cac:PaymentTerms", NS) is None
    _assert_xsd_valid(xml, _CN_XSD)


def test_vorhandene_zahlungsbedingung_bleibt():
    inv = _bezahlt(("2026-12-03", "Visa", "107.00"))
    inv["header"]["paymentterms"] = "Zahlbar sofort"
    assert _text(inv)[1] == "Zahlbar sofort"


def test_zahlart_wird_maskiert():
    _, text = _text(_bezahlt(("2026-12-03", "Visa & <Master>", "107.00")))
    assert text.endswith("EUR Visa & <Master>")


# --- Lesen aus Suite8 -----------------------------------------------------

class _Cur:
    def __init__(self, rows=(), error=None):
        self.rows, self.error, self.calls = list(rows), error, []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))
        if self.error:
            raise self.error

    def fetchall(self):
        return self.rows


def test_zahlungen_lesen():
    cur = _Cur([("2026-12-03", " Visa ", 100), ("2026-12-04", "Bar", 7.5)])
    assert invoice_fetcher._zahlungen(cur, 7) == [
        {"datum": "2026-12-03", "zahlart": "Visa", "betrag": "100.00"},
        {"datum": "2026-12-04", "zahlart": "Bar", "betrag": "7.50"}]
    sql, params = cur.calls[0]
    assert params == {"zinv_id": 7}
    assert "z.zpos_cdt = 5" in sql and "nvl(z.zpos_paidout, 0) <> 1" in sql      # Zahlungen, keine Auslagen
    assert "nvl(d.zdco_paym_type, 0) <> 2" in sql                                # Debitor ist keine Zahlung
    assert "group by trunc(z.zpos_postdate), z.zpos_zdco_id" in sql               # je Tag und Zahlart


def test_zahlungen_datenbankfehler(caplog):
    assert invoice_fetcher._zahlungen(_Cur(error=RuntimeError("ORA-00942")), 7) == []
    assert "BT-20" in caplog.text
