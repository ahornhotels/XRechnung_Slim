"""Tests: Registernummer (BT-30) und weitere rechtliche Angaben (BT-33) des
Verkäufers. Beide Felder sind freiwillig und kommen nur aus der Konfiguration
(hotel.json 'seller_overrides'), nie aus Suite8."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lxml import etree

from modules import invoice_fetcher, xml_builder
from slim.api_slim import settings_api
from slim.core_slim import overrides, xml_ansicht
from tests_slim.test_creditnote_xsd import _CN_XSD, _INV_XSD, _assert_xsd_valid, _base_invoice
from tests_slim.test_deposit_allowances import _invoice, _line

NS = {
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
}
LEGAL = "cac:AccountingSupplierParty/cac:Party/cac:PartyLegalEntity/"
NR = "HRA 12345"
INFO = "Sitz Musterstadt, Amtsgericht Musterstadt; Komplementärin: Muster Verwaltungs GmbH, HRB 6789"


def _doc(role, **header):
    if role == 0:
        inv = _invoice([_line("Uebernachtung", 107.00, 100.00, 7)], gross=107.00, net=100.00, tax=7.00)
    else:
        inv = _base_invoice(3)
    inv["header"].update(header)
    return inv


def _root(inv):
    xml = xml_builder.render(inv)
    return xml, etree.fromstring(xml)


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "hotel.json").write_text(json.dumps({"hotel_code": "XYZ"}), encoding="utf-8")
    monkeypatch.setattr(settings_api, "CONFIG_DIR", cfg)
    monkeypatch.setattr(settings_api, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings_api, "_suite8_seller_values", lambda: {})
    app = FastAPI()
    app.include_router(settings_api.router)
    return TestClient(app), cfg


# --- XML -------------------------------------------------------------------

@pytest.mark.parametrize("role,xsd", [(0, _INV_XSD), (3, _CN_XSD)])
def test_beide_felder_stehen_in_der_xml(role, xsd):
    xml, doc = _root(_doc(role, supplierlegalid=NR, supplierlegalinfo=INFO))
    assert doc.findtext(LEGAL + "cbc:CompanyID", namespaces=NS) == NR
    assert doc.findtext(LEGAL + "cbc:CompanyLegalForm", namespaces=NS) == INFO
    _assert_xsd_valid(xml, xsd)


@pytest.mark.parametrize("role,xsd", [(0, _INV_XSD), (3, _CN_XSD)])
def test_ohne_angabe_fehlen_die_elemente(role, xsd):
    xml, doc = _root(_doc(role))
    assert doc.find(LEGAL + "cbc:CompanyID", NS) is None
    assert doc.find(LEGAL + "cbc:CompanyLegalForm", NS) is None
    _assert_xsd_valid(xml, xsd)


@pytest.mark.parametrize("role", [0, 3])
def test_leerer_wert_schreibt_kein_element(role):
    _, doc = _root(_doc(role, supplierlegalid="", supplierlegalinfo=None))
    assert doc.find(LEGAL + "cbc:CompanyID", NS) is None
    assert doc.find(LEGAL + "cbc:CompanyLegalForm", NS) is None


@pytest.mark.parametrize("role,xsd", [(0, _INV_XSD), (3, _CN_XSD)])
def test_nur_eines_der_beiden_felder(role, xsd):
    xml, doc = _root(_doc(role, supplierlegalinfo=INFO))
    assert doc.find(LEGAL + "cbc:CompanyID", NS) is None
    assert doc.findtext(LEGAL + "cbc:CompanyLegalForm", namespaces=NS) == INFO
    _assert_xsd_valid(xml, xsd)


@pytest.mark.parametrize("role,xsd", [(0, _INV_XSD), (3, _CN_XSD)])
def test_sonderzeichen_bleiben_wohlgeformt(role, xsd):
    info = "Müller & Söhne <Verwaltungs GmbH>"
    xml, doc = _root(_doc(role, supplierlegalid="HRA <1> & 2", supplierlegalinfo=info))
    assert doc.findtext(LEGAL + "cbc:CompanyID", namespaces=NS) == "HRA <1> & 2"
    assert doc.findtext(LEGAL + "cbc:CompanyLegalForm", namespaces=NS) == info
    _assert_xsd_valid(xml, xsd)


def test_umsatzsteuer_id_bleibt_unberuehrt():
    _, doc = _root(_doc(0, supplierlegalid=NR))
    steuer = doc.findtext("cac:AccountingSupplierParty/cac:Party/cac:PartyTaxScheme/cbc:CompanyID", namespaces=NS)
    assert steuer and steuer != NR


# --- Konfiguration ---------------------------------------------------------

def test_felder_stehen_in_den_verkaeuferdaten_ohne_suite8_quelle(env):
    client, _ = env
    rows = {r["key"]: r for r in client.get("/api/settings/seller").json()}
    for key, bt in (("supplierlegalid", "BT-30"), ("supplierlegalinfo", "BT-33")):
        assert bt in rows[key]["label"]
        assert rows[key]["nur_konfig"] is True and rows[key]["suite8"] == "" and rows[key]["wuss"] is None
    assert rows["suppliername"]["nur_konfig"] is False


def test_speichern_und_leeren(env):
    client, cfg = env
    assert client.put("/api/settings/seller",
                      json={"values": {"supplierlegalid": f" {NR} ", "supplierlegalinfo": INFO}}).status_code == 200
    saved = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))["seller_overrides"]
    assert saved == {"supplierlegalid": NR, "supplierlegalinfo": INFO}
    client.put("/api/settings/seller", json={"values": {"supplierlegalid": "", "supplierlegalinfo": ""}})
    assert json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))["seller_overrides"] == {}


def test_rechtliche_angaben_duerfen_laenger_sein_als_die_uebrigen_felder(env):
    client, _ = env
    assert client.put("/api/settings/seller", json={"values": {"supplierlegalinfo": "x" * 1000}}).status_code == 200
    assert client.put("/api/settings/seller", json={"values": {"supplierlegalinfo": "x" * 1001}}).status_code == 422
    assert client.put("/api/settings/seller", json={"values": {"supplierlegalid": "x" * 301}}).status_code == 422


def test_suite8_abfrage_fragt_die_beiden_felder_nicht_ab(monkeypatch):
    """Felder ohne Suite8-Quelle dürfen weder abgefragt werden noch die Abfrage stören."""
    gefragt = {}

    class Cur:
        def execute(self, sql, binds=None):
            gefragt.update(binds or {})

        def fetchall(self):
            return [("Hotelid", "Hotel Muster", 0)]

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return Cur()

    from core import db_connector
    monkeypatch.setattr(db_connector, "get_connection", lambda: Conn())
    monkeypatch.setattr(settings_api, "_suite8_land", lambda cur: "DE")
    werte = settings_api._suite8_seller_values()
    assert werte["suppliername"] == "Hotel Muster"
    assert not werte.get("supplierlegalid") and not werte.get("supplierlegalinfo")
    assert None not in gefragt.values() and all(isinstance(v, str) for v in gefragt.values())


def test_fetcher_uebernimmt_die_werte_aus_der_konfiguration(monkeypatch):
    monkeypatch.setattr(invoice_fetcher, "load_json", lambda p, default=None: {
        "seller_overrides": {"supplierlegalid": f" {NR} ", "supplierlegalinfo": INFO}})
    h = {"suppliername": "Hotel"}
    invoice_fetcher._apply_seller_overrides(h)
    assert h["supplierlegalid"] == NR and h["supplierlegalinfo"] == INFO


def test_ohne_konfiguration_bleibt_der_kopf_ohne_die_felder(monkeypatch):
    monkeypatch.setattr(invoice_fetcher, "load_json", lambda p, default=None: {})
    h = {"suppliername": "Hotel"}
    invoice_fetcher._apply_seller_overrides(h)
    assert "supplierlegalid" not in h and "supplierlegalinfo" not in h


def test_kopf_sql_liest_die_felder_nicht():
    sql = (invoice_fetcher.SQL_DIR / "invoice_header.sql").read_text(encoding="utf-8").lower()
    assert "supplierlegalid" not in sql and "supplierlegalinfo" not in sql


def test_nicht_je_rechnung_ueberschreibbar():
    assert "supplierlegalid" not in overrides.ALLOWED_KEYS
    assert "supplierlegalinfo" not in overrides.ALLOWED_KEYS


# --- Ansicht ---------------------------------------------------------------

def test_ansicht_zeigt_beide_angaben():
    xml, _ = _root(_doc(0, supplierlegalid=NR, supplierlegalinfo=INFO))
    v = xml_ansicht.lies(xml if isinstance(xml, bytes) else xml.encode("utf-8"))["verkaeufer"]
    assert v["register_nr"] == NR and v["rechtliches"] == INFO


def test_ansicht_ohne_angaben():
    xml, _ = _root(_doc(0))
    v = xml_ansicht.lies(xml if isinstance(xml, bytes) else xml.encode("utf-8"))["verkaeufer"]
    assert v["register_nr"] is None and v["rechtliches"] is None
