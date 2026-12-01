"""Tests: Einstellungen in der Oberflaeche (Schema, Lesen, Schreiben)."""
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slim.api_slim import settings_api
from slim.core_slim import settings_schema


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "hotel.json").write_text(json.dumps({"hotel_code": "XYZ", "eigener_schluessel": 1}), encoding="utf-8")
    (cfg / "app_settings.json").write_text(json.dumps({"port": 8022, "host": "127.0.0.1"}), encoding="utf-8")
    (cfg / "connection.json").write_text(json.dumps({"tns_alias": "V8", "password": "gAAAA-alt"}), encoding="utf-8")
    monkeypatch.setattr(settings_api, "CONFIG_DIR", cfg)
    monkeypatch.setattr(settings_api, "DATA_DIR", tmp_path)
    app = FastAPI()
    app.include_router(settings_api.router)
    app.include_router(settings_api.system_router)
    return TestClient(app), cfg, tmp_path


def _field(data, section, key):
    sec = next(s for s in data["sections"] if s["id"] == section)
    return next(f for f in sec["fields"] if f["key"] == key)


def test_jede_einstellung_hat_erklaertext():
    for sec in settings_schema.SECTIONS:
        for s in sec.settings:
            assert s.help.strip() and s.label.strip(), s.key


def test_geheimnisse_werden_nie_zurueckgegeben(env):
    client, _, _ = env
    data = client.get("/api/settings").json()
    pw = _field(data, "datenbank", "password")
    assert pw["gesetzt"] is True and "value" not in pw
    assert "gAAAA-alt" not in json.dumps(data)


def test_werte_und_standard(env):
    client, _, _ = env
    data = client.get("/api/settings").json()
    assert _field(data, "hotel", "hotel_code")["value"] == "XYZ"
    assert _field(data, "inhalt", "positionen_zusammenfassen")["value"] is True     # Standard
    assert _field(data, "server", "port")["restart"] is True


def test_speichern_sicherung_und_fremde_schluessel_bleiben(env):
    client, cfg, _ = env
    r = client.put("/api/settings/hotel", json={"values": {"hotel_code": "ABC", "default_payment_terms_days": "30"}})
    assert r.status_code == 200
    saved = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))
    assert saved["hotel_code"] == "ABC" and saved["default_payment_terms_days"] == 30
    assert saved["eigener_schluessel"] == 1
    assert list(cfg.glob("hotel.json.*.sicherung"))


def test_leeres_geheimnis_bleibt_unveraendert(env):
    client, cfg, _ = env
    r = client.put("/api/settings/datenbank", json={"values": {"tns_alias": "V8", "password": ""}})
    assert r.status_code == 200
    saved = json.loads((cfg / "connection.json").read_text(encoding="utf-8"))
    assert saved["password"] == "gAAAA-alt" and saved["tns_alias"] == "V8"


def test_neues_geheimnis_wird_verschluesselt(env):
    client, cfg, _ = env
    client.put("/api/settings/datenbank", json={"values": {"password": "neues-db-passwort"}})
    raw = (cfg / "connection.json").read_text(encoding="utf-8")
    assert "neues-db-passwort" not in raw
    from core.crypto import decrypt, load_key
    assert decrypt(json.loads(raw)["password"], load_key(cfg / "connection.key")) == "neues-db-passwort"


def test_ungueltige_eingabe_422_ohne_aenderung(env):
    client, cfg, _ = env
    before = (cfg / "app_settings.json").read_text(encoding="utf-8")
    r = client.put("/api/settings/server", json={"values": {"port": "abc", "allowed_ips": "10.0.0.0/8, kein-netz"}})
    assert r.status_code == 422
    errs = r.json()["detail"]
    assert {"port", "allowed_ips"} <= set(errs)
    assert (cfg / "app_settings.json").read_text(encoding="utf-8") == before
    assert not list(cfg.glob("app_settings.json.*.sicherung"))


def test_unbekannter_schluessel_abgelehnt(env):
    client, _, _ = env
    r = client.put("/api/settings/hotel", json={"values": {"port": 1}})
    assert r.status_code == 422


def test_audit_ohne_werte(env):
    client, _, data_dir = env
    client.put("/api/settings/datenbank", json={"values": {"password": "streng-geheim-123"}})
    text = "".join(p.read_text(encoding="utf-8") for p in data_dir.glob("audit-*.jsonl"))
    assert "settings_changed" in text and "password" in text and "streng-geheim-123" not in text


def test_gastzeile_mit_unbekanntem_platzhalter(env):
    client, _, _ = env
    r = client.put("/api/settings/inhalt", json={"values": {"gastzeile": "Gast: {name}"}})
    assert r.status_code == 422 and "gastzeile" in r.json()["detail"]


def test_neustart_ruft_dienst_neustart(env, monkeypatch):
    client, _, _ = env
    called = []
    monkeypatch.setattr(settings_api, "_restart_service", lambda: called.append(1))
    assert client.post("/api/system/restart").status_code == 200 and called == [1]


# --- Verkaeuferdaten (Task 5) ---

def test_verkaeufer_suite8_wert_und_abweichung(env, monkeypatch):
    client, cfg, _ = env
    monkeypatch.setattr(settings_api, "_suite8_seller_values", lambda: {"suppliername": "Hotel aus Suite8"})
    data = client.get("/api/settings/seller").json()
    row = next(r for r in data if r["key"] == "suppliername")
    assert row["suite8"] == "Hotel aus Suite8" and row["abweichend"] == ""
    assert client.put("/api/settings/seller", json={"values": {"suppliername": "Hotel GmbH", "suppliercityname": ""}}).status_code == 200
    saved = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))
    assert saved["seller_overrides"] == {"suppliername": "Hotel GmbH"}


def test_verkaeufer_unbekanntes_feld_abgelehnt(env):
    client, _, _ = env
    assert client.put("/api/settings/seller", json={"values": {"customername": "x"}}).status_code == 422


def test_fetcher_wendet_verkaeufer_override_an(monkeypatch):
    from modules import invoice_fetcher
    monkeypatch.setattr(invoice_fetcher, "load_json",
                        lambda p, default=None: {"seller_overrides": {"suppliername": "Hotel GmbH", "suppliercityname": " "}})
    h = {"suppliername": "Suite8-Name", "suppliercityname": "Musterstadt"}
    invoice_fetcher._apply_seller_overrides(h)
    assert h == {"suppliername": "Hotel GmbH", "suppliercityname": "Musterstadt"}


# --- Security-Review Einstellungen ---

def test_neues_db_ziel_verlangt_passwort(env):
    client, cfg, _ = env
    r = client.put("/api/settings/datenbank", json={"values": {"tns_alias": "FREMD"}})
    assert r.status_code == 422 and "password" in r.json()["detail"]
    assert json.loads((cfg / "connection.json").read_text(encoding="utf-8"))["tns_alias"] == "V8"
    r = client.put("/api/settings/datenbank", json={"values": {"tns_alias": "FREMD", "password": "neues-db-passwort"}})
    assert r.status_code == 200


def test_unveraendertes_db_ziel_braucht_kein_passwort(env):
    client, _, _ = env
    assert client.put("/api/settings/datenbank", json={"values": {"tns_alias": "V8"}}).status_code == 200


@pytest.mark.parametrize("key,value", [("owner", "../evil"), ("repo", "a/b"), ("owner", "x" * 101)])
def test_update_quelle_streng_geprueft(env, key, value):
    client, _, _ = env
    assert client.put("/api/settings/update", json={"values": {key: value}}).status_code == 422


@pytest.mark.parametrize("value", [r"\server\share\client", "relativ\pfad", "//server/share"])
def test_client_pfade_nur_lokal_absolut(env, value):
    client, _, _ = env
    r = client.put("/api/settings/datenbank",
                   json={"values": {"oracle_client_lib_dir": value, "password": "neues-db-passwort"}})
    assert r.status_code == 422 and "oracle_client_lib_dir" in r.json()["detail"]


def test_leerer_client_pfad_erlaubt(env):
    client, _, _ = env
    r = client.put("/api/settings/datenbank", json={"values": {"oracle_client_lib_dir": "", "password": "neues-db-passwort"}})
    assert r.status_code == 200



# --- Review zur Einstellungs-API ---

def test_erkennung_braucht_ein_erkennungsmuster(env):
    client, _, _ = env
    r = client.put("/api/settings/erkennung", json={"values": {
        "suite8_recognize_subject_pattern": "", "suite8_recognize_filename_pattern": ""}})
    assert r.status_code == 422 and "suite8_recognize_subject_pattern" in r.json()["detail"]


def test_betreffmuster_standard_sichtbar_und_nicht_geleert(env):
    client, cfg, _ = env
    data = client.get("/api/settings").json()
    assert "zinv_number" in _field(data, "erkennung", "suite8_recognize_subject_pattern")["value"]
    assert client.put("/api/settings/erkennung", json={"values": {"xml_only_all": False}}).status_code == 200
    assert "suite8_recognize_subject_pattern" not in json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))


def test_muster_mit_zwei_gruppen_abgelehnt(env):
    client, _, _ = env
    r = client.put("/api/settings/erkennung", json={"values": {
        "suite8_recognize_subject_pattern": r"(?P<zinv_id>\d+)-(?P<zinv_number>\d+)"}})
    assert r.status_code == 422


def test_sicherungen_begrenzt(env, monkeypatch):
    client, cfg, _ = env
    monkeypatch.setattr(settings_api, "_KEEP_BACKUPS", 3)
    for i in range(6):
        client.put("/api/settings/hotel", json={"values": {"hotel_code": f"H{i}"}})
    assert len(list(cfg.glob("hotel.json.*.sicherung"))) == 3


def test_verkaeufer_rechtlicher_name_und_iban(env, monkeypatch):
    client, cfg, _ = env
    monkeypatch.setattr(settings_api, "_suite8_seller_values", lambda: {})
    keys = [r["key"] for r in client.get("/api/settings/seller").json()]
    assert "supplierregistrationname" in keys
    client.put("/api/settings/seller", json={"values": {"payeefinancialaccountid": "DE89 3704 0044 0532 0130 00"}})
    saved = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))
    assert saved["seller_overrides"]["payeefinancialaccountid"] == "DE89370400440532013000"


def test_fetcher_override_rechtlicher_name(monkeypatch):
    from modules import invoice_fetcher
    monkeypatch.setattr(invoice_fetcher, "load_json",
                        lambda p, default=None: {"seller_overrides": {"supplierregistrationname": "Hotel GmbH"}})
    h = {"supplierregistrationname": "Alt"}
    invoice_fetcher._apply_seller_overrides(h)
    assert h["supplierregistrationname"] == "Hotel GmbH"


def test_save_json_atomar(tmp_path):
    from core.config_loader import save_json
    p = tmp_path / "x.json"
    save_json(p, {"a": 1})
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 1}
    assert not list(tmp_path.glob("*.tmp"))



# --- letztes Review ---

def test_tnsnames_auf_netzlaufwerk_erlaubt(env):
    client, _, _ = env
    r = client.put("/api/settings/datenbank",
                   json={"values": {"tns_admin": r"\\fidelio\oracle\network\admin", "password": "neues-db-passwort"}})
    assert r.status_code == 200


def test_unveraenderter_altwert_blockiert_speichern_nicht(env):
    client, cfg, _ = env
    (cfg / "connection.json").write_text(json.dumps({"tns_alias": "V8 ", "tns_admin": None,
        "oracle_client_lib_dir": "relativ", "password": "gAAAA-alt"}), encoding="utf-8")
    r = client.put("/api/settings/datenbank", json={"values": {
        "tns_alias": "V8", "tns_admin": "", "oracle_client_lib_dir": "relativ", "username": ""}})
    assert r.status_code == 200, r.text


def test_atomares_schreiben_versucht_erneut_bei_windows_sperre(tmp_path, monkeypatch):
    import os as _os
    from core import config_loader
    real = _os.replace
    tries = []

    def flaky(src, dst):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("[WinError 32] in Benutzung")
        return real(src, dst)
    monkeypatch.setattr(_os, "replace", flaky)
    monkeypatch.setattr("time.sleep", lambda s: None)
    config_loader.atomic_write_json(tmp_path / "a.json", {"x": 1})
    assert json.loads((tmp_path / "a.json").read_text(encoding="utf-8")) == {"x": 1}
    assert len(tries) == 3 and not list(tmp_path.glob("*.tmp"))


# ───────────── Vollstaendigkeit und Erklaerung (Info-Knopf) ─────────────

_NICHT_IM_SCHEMA = {"seller_overrides",     # eigene Karte "Verkaeuferdaten"
                    "mail_strategy"}        # ersetzt durch den XRechnung-Schalter (Trigger)


def test_jeder_json_schluessel_in_der_oberflaeche():
    """Alle Einstellungen aus den *.json.example sind in der Oberflaeche."""
    cfg = Path(settings_schema.__file__).resolve().parent.parent / "config"
    im_schema = {(s.file, s.key) for sec in settings_schema.SECTIONS for s in sec.settings}
    fehlend = []
    for ex in sorted(cfg.glob("*.json.example")):
        name = ex.name[:-len(".example")]
        for key in json.loads(ex.read_text(encoding="utf-8")):
            if key.startswith("_") or key in _NICHT_IM_SCHEMA:
                continue
            if (name, key) not in im_schema:
                fehlend.append(f"{name}:{key}")
    assert fehlend == []


def test_toter_schluessel_profil_id_entfernt():
    cfg = Path(settings_schema.__file__).resolve().parent.parent / "config"
    assert "xrechnung_profile_id" not in json.loads((cfg / "hotel.json.example").read_text(encoding="utf-8"))
    from slim.api_slim import setup_api
    assert "xrechnung_profile_id" not in Path(setup_api.__file__).read_text(encoding="utf-8")


def test_mail_strategy_nicht_mehr_in_oberflaeche():
    assert all(s.key != "mail_strategy" for sec in settings_schema.SECTIONS for s in sec.settings)


def test_seiten_aufteilung():
    pages = {s.id: s.page for s in settings_schema.SECTIONS}
    assert pages == {"erkennung": "xrechnung", "inhalt": "xrechnung", "kaeuferreferenz": "xrechnung",
                     "empfaenger": "xrechnung", "trigger": "xrechnung", "bestellnummer": "xrechnung",
                     "pruefung": "xrechnung", "hotel": "hotel", "ansprechpartner": "hotel",
                     "datenbank": "system", "abruf": "system", "abrechnung": "system",
                     "server": "system", "update": "system"}
    keys = lambda sid: [x.key for x in settings_schema.section(sid).settings]
    assert keys("erkennung") == ["suite8_recognize_subject_pattern", "suite8_recognize_filename_pattern",
                                 "suite8_attachment_name_template", "xml_only_all", "xml_only_membership",
                                 "freigabe_nach_tagen"]
    assert keys("ansprechpartner") == ["seller_contact_name", "seller_contact_phone",
                                       "seller_contact_email", "absender_email"]
    assert keys("abruf") == ["suite8_poll_interval_seconds"]
    assert keys("kaeuferreferenz") == ["bt10_freitext1", "bt10_freitext2", "bt10_freitext3", "bt10_freitext4"]


def test_api_filtert_nach_seite(env):
    client, _, _ = env
    data = client.get("/api/settings?page=hotel").json()
    assert [s["id"] for s in data["sections"]] == ["hotel", "ansprechpartner"]
    assert all(s["page"] == "hotel" for s in data["sections"])
    alle = client.get("/api/settings").json()
    assert len(alle["sections"]) == len(settings_schema.SECTIONS)


def test_bt10_freitexte_standard_aus_und_erklaert(env):
    client, _, _ = env
    data = client.get("/api/settings?page=xrechnung").json()
    for n in (1, 2, 3, 4):
        f = _field(data, "kaeuferreferenz", f"bt10_freitext{n}")
        assert f["type"] == "bool" and f["value"] is False and f["label"] == f"Freitext {n}"
        for wort in ("DXR", "Leitweg-ID bzw. Käuferreferenz", "Vorrang vor der DXR-Mitgliedschaft", "1 → 4", "Bearbeite gewähltes Fenster", "Text", "Name des Profils"):
            assert wort in f["info"], wort


def test_freitext_hinweistexte():
    sec = settings_schema.section("kaeuferreferenz")
    by = {s.key: s for s in sec.settings}
    vorrang = ("Eingeschaltet und gefüllt hat der Freitext Vorrang vor der DXR-Mitgliedschaft "
               "(Leitweg-ID bzw. Käuferreferenz); ist er leer, gilt die DXR-Mitgliedschaft. ")
    assert by["bt10_freitext1"].help == (vorrang + "Erscheint immer als Hinweis (BT-22) in der XRechnung, "
                                         "eingeschaltet zusätzlich als Käuferreferenz.")
    for n in (2, 3, 4):
        assert by[f"bt10_freitext{n}"].help == (vorrang + "Erscheint nur in der XRechnung, wenn hier eingeschaltet "
                                                "– dann als Käuferreferenz.")


def test_bt10_speichern(env):
    client, cfg, _ = env
    assert client.put("/api/settings/kaeuferreferenz", json={"values": {"bt10_freitext2": True}}).status_code == 200
    assert json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))["bt10_freitext2"] is True


def test_rundungsausgleich_hat_erklaerung(env):
    client, _, _ = env
    f = _field(client.get("/api/settings").json(), "inhalt", "rundungsausgleich")
    info = f["info"]
    for wort in ("Suite8", "PDF", "XML", "Datenbank", "position", "abschlag", "Endbetrag", "SAP"):
        assert wort in info, wort
    # Felder ohne Erklaerung liefern einen leeren Text
    assert _field(client.get("/api/settings").json(), "hotel", "hotel_code")["info"] == ""
