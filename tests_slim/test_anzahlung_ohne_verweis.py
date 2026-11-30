"""Tests: zutreffende Fehlermeldung bei falsch gebuchter Anzahlung.

Befund 30.11.2026: Wird die Anzahlung auf der Schlussrechnung ohne Verweis
auf die Anzahlungsrechnung abgebucht, zaehlt die Zeile als normale
Minusposition. Bei gemischten Steuersaetzen wird die Netto-Summe um Cents
negativ, die Rechnung gilt als Gutschrift und scheiterte mit "Gutschrift
braucht Bezug ... Storno-Rechnung anlegen" - das fuehrte in die Irre.

Slim faengt den Fall nicht ab (die Buchung ist falsch), nennt aber den
wahren Grund.
"""
from modules import invoice_validator
from modules.invoice_fetcher import anzahlung_ohne_verweis
from tests_slim.test_deposit_allowances import _invoice, _line


class Cur:
    def __init__(self, zeilen=(), fehler=None):
        self.zeilen, self.fehler, self.binds = list(zeilen), fehler, None

    def execute(self, sql, binds=None):
        if self.fehler:
            raise self.fehler
        self.sql, self.binds = sql, binds

    def fetchall(self):
        return self.zeilen


def _fall(artikel=None):
    """Zahlen wie im Feld: 189,00 Anzahlung zu 7 %, Leistung mit 1,40 zu 19 %."""
    inv = _invoice([
        _line("Deposit Hotel 7%", -189.00, -176.64, 7),
        _line("Logis", 175.00, 163.55, 7),
        _line("Fruehstueck Speisen", 12.60, 11.78, 7),
        _line("Fruehstueck Getraenke", 1.40, 1.18, 19),
    ], gross=0, net=-0.13, tax=0.13)
    inv["header"]["invoicetypecode"] = "381"
    if artikel:
        inv["anzahlung_ohne_verweis"] = artikel
    return inv


def _meldungen(inv):
    return [i for i in invoice_validator.validate(inv) if i["field"] in ("deposit", "billing_reference")]


def test_falsch_gebuchte_anzahlung_wird_als_solche_gemeldet():
    m = _meldungen(_fall(["Deposit Hotel 7%"]))
    assert len(m) == 1 and m[0]["field"] == "deposit" and m[0]["severity"] == "error"
    text = m[0]["message"]
    assert text.startswith("Anzahlung falsch gebucht") and "Deposit Hotel 7%" in text
    assert "keinen Verweis auf die Anzahlungsrechnung" in text and "ohne XRechnung freigeben" in text
    assert "Storno" not in text and "Gutschrift braucht Bezug" not in text


def test_echte_gutschrift_ohne_bezug_behaelt_die_bisherige_meldung():
    m = _meldungen(_fall())
    assert len(m) == 1 and m[0]["field"] == "billing_reference"
    assert "Gutschrift braucht Bezug" in m[0]["message"]


def test_gutschrift_mit_bezug_wird_nicht_beanstandet():
    inv = _fall(["Deposit Hotel 7%"])
    inv["header"]["billingreferenceid"] = "100001"
    assert _meldungen(inv) == []


def test_abfrage_liefert_die_artikelnamen_einmal_und_sortiert():
    cur = Cur([("Deposit Hotel 7% ",), ("Deposit Hotel 7%",), ("Deposit F&B",), (None,)])
    assert anzahlung_ohne_verweis(cur, 42) == ["Deposit F&B", "Deposit Hotel 7%"]
    assert cur.binds == {"zinv_id": 42}
    sql = " ".join(cur.sql.split())
    assert "zdco_deposit = 1" in sql and "zpos_deposit_zinv_id is null" in sql
    assert "n.zpos_grossunitprice * n.zpos_quantity < 0" in sql


def test_abfragefehler_laesst_es_bei_der_bisherigen_meldung():
    assert anzahlung_ohne_verweis(Cur(fehler=RuntimeError("ORA-00904")), 42) == []
