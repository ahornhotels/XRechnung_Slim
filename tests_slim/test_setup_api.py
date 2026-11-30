"""Tests fuer slim/api_slim/setup_api — Setup-Wizard-Endpoints.

DB-abhaengige Endpoints (db/test, wuss/standard, wuss/udef) werden
gegen einen gemockten oracledb-Pool getestet.
"""
import importlib
import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Isoliertes SUITE8_CONFIG_DIR und ein hotel.json mit Minimaldaten."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    monkeypatch.setenv("SUITE8_CONFIG_DIR", str(cfg_dir))

    import core.config_loader as cl
    importlib.reload(cl)
    from slim.api_slim import setup_api
    importlib.reload(setup_api)

    app = FastAPI()
    app.include_router(setup_api.router)
    return TestClient(app), cfg_dir, setup_api


def _setup_done(cfg_dir):
    (cfg_dir / ".setup_done").write_text("done", encoding="utf-8")


def test_status_initial(client):
    c, _, _ = client
    j = c.get("/api/setup/status").json()
    assert j["setup_done"] is False
    assert j["has_db_config"] is False
    assert j["has_hotel"] is False


def test_status_when_done(client):
    c, cfg, _ = client
    _setup_done(cfg)
    j = c.get("/api/setup/status").json()
    assert j["setup_done"] is True


def test_db_test_blocked_when_setup_done(client):
    c, cfg, _ = client
    _setup_done(cfg)
    r = c.post("/api/setup/db/test", json={
        "tns_alias": "V8", "username": "u", "password": "p",
    })
    assert r.status_code == 403


def test_db_test_persists_and_reports_success(client):
    c, cfg, setup_api = client
    fake_info = {"db_name": "V8LIVE", "user": "V8Live"}
    with patch.object(setup_api, "db_connector") as dbc:
        dbc._pool = None
        dbc.test_connection.return_value = fake_info
        r = c.post("/api/setup/db/test", json={
            "tns_alias": "V8", "username": "V8Live", "password": "geheim",
            "tns_admin": "/path", "oracle_client_lib_dir": "",
        })
    j = r.json()
    assert j["ok"] is True and j["user"] == "V8Live"
    # connection.json wurde geschrieben mit verschluesseltem Passwort
    conn = json.loads((cfg / "connection.json").read_text(encoding="utf-8"))
    assert conn["username"] == "V8Live"
    assert conn["password"] != "geheim"  # encrypted


def test_db_test_reports_failure(client):
    c, _, setup_api = client
    with patch.object(setup_api, "db_connector") as dbc:
        dbc._pool = None
        dbc.test_connection.side_effect = RuntimeError("ORA-12154")
        r = c.post("/api/setup/db/test", json={
            "tns_alias": "BAD", "username": "u", "password": "p",
        })
    j = r.json()
    assert j["ok"] is False and "ORA-12154" in j["error"]


def test_wuss_standard_reports_missing(client):
    c, _, setup_api = client
    fake_conn = MagicMock()
    fake_cur = MagicMock()
    # 4 vorhanden, 8 fehlen (None oder leer)
    responses = [("TST",), ("Testhotel",), ("Teststrasse 1",), ("Teststadt",),
                 (None,), (None,), (None,), (None,),
                 (None,), (None,), (None,), (None,)]
    fake_cur.fetchone.side_effect = responses
    fake_conn.cursor.return_value = fake_cur
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=fake_conn)
    cm.__exit__ = MagicMock(return_value=None)
    with patch.object(setup_api.db_connector, "get_connection", return_value=cm):
        j = c.get("/api/setup/wuss/standard").json()
    assert j["missing_count"] == 8
    assert len(j["items"]) == 12


def test_wuss_udef_inserts_missing(client):
    c, _, setup_api = client
    fake_conn = MagicMock()
    fake_cur = MagicMock()
    # Pro UDEF-Key: 1x SELECT wuss_value (existence-check in /udef GET),
    # dann 1x SELECT 1 FROM wuss in POST/insert path.
    # Wir test nur POST hier - der ruft SELECT 1 fuer existence.
    # ALLE drei UDEFs fehlen -> SELECT liefert None
    fake_cur.fetchone.return_value = None
    fake_conn.cursor.return_value = fake_cur
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=fake_conn)
    cm.__exit__ = MagicMock(return_value=None)

    with patch.object(setup_api.db_connector, "get_connection", return_value=cm):
        r = c.post("/api/setup/wuss/udef", json={"values": {
            "UDEF_XRECHNUNG_DUEDAYS_AFTER_INVOICE": "14",
            "UDEF_XRECHNUNG_RESPONSIBLE_NAME": "Buchhaltung",
        }})
    j = r.json()
    assert set(j["inserted"]) == {
        "UDEF_XRECHNUNG_DUEDAYS_AFTER_INVOICE",
        "UDEF_XRECHNUNG_RESPONSIBLE_NAME",
    }
    assert j["blocked"] == []


def test_wuss_udef_skips_existing(client):
    c, _, setup_api = client
    fake_conn = MagicMock()
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = (1,)  # SELECT 1 → existiert
    fake_conn.cursor.return_value = fake_cur
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=fake_conn)
    cm.__exit__ = MagicMock(return_value=None)

    with patch.object(setup_api.db_connector, "get_connection", return_value=cm):
        r = c.post("/api/setup/wuss/udef", json={"values": {
            "UDEF_XRECHNUNG_DUEDAYS_AFTER_INVOICE": "14",
        }})
    assert r.json()["skipped_existing"] == ["UDEF_XRECHNUNG_DUEDAYS_AFTER_INVOICE"]


def test_wuss_udef_ignores_unknown_keys(client):
    c, _, setup_api = client
    fake_conn = MagicMock()
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = None
    fake_conn.cursor.return_value = fake_cur
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=fake_conn)
    cm.__exit__ = MagicMock(return_value=None)
    with patch.object(setup_api.db_connector, "get_connection", return_value=cm):
        r = c.post("/api/setup/wuss/udef", json={"values": {
            "EVIL_KEY": "boom",
            "UDEF_XRECHNUNG_DUEDAYS_AFTER_INVOICE": "14",
        }})
    j = r.json()
    assert j["inserted"] == ["UDEF_XRECHNUNG_DUEDAYS_AFTER_INVOICE"]
    # EVIL_KEY wird stillschweigend ignoriert (kein blocked-Eintrag,
    # kein insert)


def test_trigger_sql_uses_filename_pattern_when_set(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text(json.dumps({
        "suite8_recognize_filename_pattern": r"Folio.*\.pdf$",
        "suite8_recognize_subject_pattern": "",
    }), encoding="utf-8")
    j = c.get("/api/setup/trigger-sql").json()
    assert "WMAI_ATTACHMENT_FILE_NAME" in j["sql"]
    assert "WMAI_SUBJECT" not in j["sql"]


def test_trigger_sql_uses_subject_pattern_when_set(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text(json.dumps({
        "suite8_recognize_filename_pattern": "",
        "suite8_recognize_subject_pattern":
            r"Rechnung Nr\.?\s*(?P<zinv_number>\d+)",
    }), encoding="utf-8")
    j = c.get("/api/setup/trigger-sql").json()
    assert "WMAI_SUBJECT" in j["sql"]


def test_pattern_save_persists(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text("{}", encoding="utf-8")
    r = c.post("/api/setup/pattern", json={
        "subject_pattern": r"Invoice (?P<zinv_number>\d+)",
        "filename_pattern": "",
        "attachment_name_template": "{zinv_number}.xml",
    })
    assert r.status_code == 200
    saved = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))
    assert "zinv_number" in saved["suite8_recognize_subject_pattern"]


def test_hotel_save_persists_and_keeps_pattern(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text(json.dumps({
        "suite8_recognize_subject_pattern": r"X(?P<zinv_number>\d+)",
    }), encoding="utf-8")
    r = c.post("/api/setup/hotel", json={
        "hotel_code": "TST",
        "hotel_long_name": "Testhotel",
        "absender_email": "x@y.z",
        "default_payment_terms_days": 14,
        "currency": "EUR",
        "seller_contact_name": "Buchhaltung",
    })
    assert r.status_code == 200
    saved = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))
    assert saved["hotel_code"] == "TST"
    # Pattern blieb erhalten
    assert "zinv_number" in saved["suite8_recognize_subject_pattern"]


def test_finish_blocked_without_password(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text(json.dumps({"hotel_code": "X"}), encoding="utf-8")
    (cfg / "connection.json").write_text("{}", encoding="utf-8")
    r = c.post("/api/setup/finish")
    assert r.status_code == 400
    assert "Oracle" in r.json()["detail"]


def test_finish_blocked_without_pattern(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text(json.dumps({"hotel_code": "X"}), encoding="utf-8")
    (cfg / "connection.json").write_text(json.dumps({
        "password": "gAAAA..."
    }), encoding="utf-8")
    r = c.post("/api/setup/finish")
    assert r.status_code == 400
    assert "Pattern" in r.json()["detail"]


def _write_valid_setup(cfg):
    (cfg / "hotel.json").write_text(json.dumps({
        "hotel_code": "X",
        "suite8_recognize_subject_pattern": r"Y(?P<zinv_number>\d+)",
    }), encoding="utf-8")
    (cfg / "connection.json").write_text(json.dumps({
        "password": "gAAAA..."
    }), encoding="utf-8")
    # install_slim.cmd muss existieren, damit /finish die (gemockte)
    # Service-Installation ueberhaupt versucht und 'installed' setzen kann.
    install_dir = cfg.parent / "install"
    install_dir.mkdir(parents=True, exist_ok=True)
    (install_dir / "install_slim.cmd").write_text("@echo off\n", encoding="utf-8")


def test_finish_writes_marker_and_attempts_service(client, monkeypatch):
    c, cfg, setup_api = client
    _write_valid_setup(cfg)
    # Wizard-Kontext simulieren: nur dann darf sich der Prozess beenden.
    monkeypatch.setenv("SUITE8_SETUP_WIZARD", "1")

    fake_proc = MagicMock(returncode=0, stdout="ok", stderr="")
    with patch.object(setup_api.subprocess, "run", return_value=fake_proc), \
         patch.object(setup_api, "_schedule_self_shutdown") as shutdown:
        r = c.post("/api/setup/finish")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True
    assert (cfg / ".setup_done").exists()
    # Wizard-Server beendet sich selbst (Wizard-Kontext + Install erfolgreich).
    shutdown.assert_called_once()
    # Signal fuer setup_slim.cmd, den Dienst danach anzustossen.
    assert (cfg / ".restart_after_setup").exists()


def test_finish_kein_shutdown_ohne_wizard_kontext(client, monkeypatch):
    """Im laufenden NSSM-Dienst (kein SUITE8_SETUP_WIZARD) darf /finish den
    Prozess NICHT per os._exit killen — sonst stirbt der Produktionsdienst."""
    c, cfg, setup_api = client
    _write_valid_setup(cfg)
    monkeypatch.delenv("SUITE8_SETUP_WIZARD", raising=False)
    fake_proc = MagicMock(returncode=0, stdout="ok", stderr="")
    with patch.object(setup_api.subprocess, "run", return_value=fake_proc), \
         patch.object(setup_api, "_schedule_self_shutdown") as shutdown:
        r = c.post("/api/setup/finish")
    assert r.status_code == 200
    shutdown.assert_not_called()
    assert not (cfg / ".restart_after_setup").exists()


def test_finish_kein_shutdown_bei_install_fehler(client, monkeypatch):
    """Schlaegt die Service-Installation fehl, bleibt der Wizard erreichbar
    (kein Self-Shutdown), damit die Fehler-Anleitung sichtbar bleibt."""
    c, cfg, setup_api = client
    _write_valid_setup(cfg)
    monkeypatch.setenv("SUITE8_SETUP_WIZARD", "1")
    fake_proc = MagicMock(returncode=1, stdout="", stderr="kein Admin")
    with patch.object(setup_api.subprocess, "run", return_value=fake_proc), \
         patch.object(setup_api, "_schedule_self_shutdown") as shutdown:
        r = c.post("/api/setup/finish")
    assert r.status_code == 200
    assert r.json()["service"]["installed"] is False
    shutdown.assert_not_called()


def test_should_self_shutdown_logik(client, monkeypatch):
    _, _, setup_api = client
    monkeypatch.setenv("SUITE8_SETUP_WIZARD", "1")
    assert setup_api._should_self_shutdown({"installed": True}) is True
    assert setup_api._should_self_shutdown({"installed": False}) is False
    monkeypatch.delenv("SUITE8_SETUP_WIZARD", raising=False)
    assert setup_api._should_self_shutdown({"installed": True}) is False


def test_finish_blocked_schedules_no_shutdown(client):
    c, cfg, setup_api = client
    (cfg / "hotel.json").write_text(json.dumps({"hotel_code": "X"}), encoding="utf-8")
    (cfg / "connection.json").write_text("{}", encoding="utf-8")
    with patch.object(setup_api, "_schedule_self_shutdown") as shutdown:
        r = c.post("/api/setup/finish")
    assert r.status_code == 400
    shutdown.assert_not_called()


def test_schedule_self_shutdown_beendet_prozess(client):
    """_schedule_self_shutdown ruft (verzoegert) os._exit(0) auf."""
    import threading
    _, _, setup_api = client
    fired = threading.Event()
    with patch.object(setup_api.os, "_exit",
                      side_effect=lambda code: fired.set()) as ex:
        setup_api._schedule_self_shutdown(delay=0.01)
        assert fired.wait(timeout=2.0), "os._exit wurde nicht aufgerufen"
    ex.assert_called_once_with(0)


# ───────────────────────── Schritt "Trigger" ─────────────────────────

def test_trigger_optionen_schlagen_bei_neuer_einrichtung_die_empfehlung_vor(client):
    c, cfg, setup_api = client
    liste = {"fehler": None, "zeilen": [
        {"typ": "1", "name": "Firma", "bezeichnung": "Company", "anzahl": 5, "inaktiv": False},
        {"typ": "1", "name": "Firma", "bezeichnung": "Alt", "anzahl": 1, "inaktiv": True},
        {"typ": "2", "name": "Reisebüro/Agentur", "bezeichnung": "TA", "anzahl": 2, "inaktiv": False},
        {"typ": "4", "name": "Individuell", "bezeichnung": "Guest", "anzahl": 9, "inaktiv": False}]}
    with patch("modules.xrechnung_filter.karteitypen_liste", return_value=liste):
        j = c.get("/api/setup/trigger-optionen").json()
        assert [t["typ"] for t in j["typen"]] == ["1", "2", "4"]
        assert j["empfehlung"] is True and j["karteitypen"] == ["1", "2"] and j["karteitypen_pruefen"] is True
        assert j["ohne_steuer"] is False and j["umsatz_ohne_steuer"] is False
        # schon gespeicherte Werte gehen vor
        (cfg / "hotel.json").write_text(json.dumps({"xrechnung_karteitypen": [], "trigger_ohne_steuer_durchlassen": True}),
                                        encoding="utf-8")
        j = c.get("/api/setup/trigger-optionen").json()
        assert j["empfehlung"] is False and j["karteitypen"] == [] and j["karteitypen_pruefen"] is False
        assert j["ohne_steuer"] is True


def test_trigger_anlegen_speichert_die_auswahl_und_schreibt_den_trigger(client):
    c, cfg, _ = client
    (cfg / "hotel.json").write_text(json.dumps({
        "suite8_recognize_subject_pattern": r"Rechnung Nr\.?\s*(?P<zinv_number>\d+)", "hotel_code": "X"}), encoding="utf-8")
    from slim.api_slim import trigger_sql as ts
    with patch.object(ts, "trigger_abgleichen", return_value={"status": "geschrieben", "meldung": "ok"}) as ab:
        j = c.post("/api/setup/trigger", json={"karteitypen": ["1", "2", "3"], "karteitypen_pruefen": True}).json()
    assert ab.call_args[0] == (False, "setup")
    assert j["status"] == "geschrieben" and "XCCA_INTERNALCATEGORY" in j["sql"]
    hotel = json.loads((cfg / "hotel.json").read_text(encoding="utf-8"))
    assert hotel["xrechnung_karteitypen"] == ["1", "2", "3"] and hotel["trigger_karteitypen_pruefen"] is True
    assert hotel["trigger_ohne_steuer_durchlassen"] is False and hotel["hotel_code"] == "X"


def test_trigger_anlegen_ohne_datenbank_meldet_den_grund_und_liefert_den_befehl(client):
    c, cfg, _ = client
    j = c.post("/api/setup/trigger", json={"karteitypen": [], "ueberschreiben": False}).json()
    assert j["status"] == "nicht_pruefbar" and "CREATE OR REPLACE TRIGGER" in j["sql"]    # keine Datenbank (conftest)
    assert c.post("/api/setup/trigger", json={"karteitypen": ["1; DROP"]}).status_code == 422


def test_trigger_schritt_nach_abgeschlossener_einrichtung_gesperrt(client):
    c, cfg, _ = client
    _setup_done(cfg)
    assert c.get("/api/setup/trigger-optionen").status_code == 403
    assert c.post("/api/setup/trigger", json={}).status_code == 403


def test_assistent_erklaert_den_trigger_und_legt_ihn_selbst_an():
    html = (Path(__file__).resolve().parent.parent / "slim" / "frontend" / "setup.html").read_text(encoding="utf-8")
    teil = html[html.index("async function renderTrigger"):html.index("// ──────── 7. Hotel")]
    for txt in ("Was ist ein Trigger?", "/api/setup/trigger-optionen", "/api/setup/trigger",
                "Speichern und Trigger in Suite8 anlegen", "Sie müssen nichts kopieren",
                "1. Wer bekommt eine XRechnung?", "2. Sollen die übrigen Mails gar nicht erst angehalten werden?",
                "3. Rechnungen ohne Steuerbetrag", "4. Rechnungen mit Umsatz ohne Steuerbuchung",
                "Befehl für den Datenbank-Administrator", "Vorhandenen Trigger ersetzen"):
        assert txt in teil, txt
    assert teil.count("<b>Beispiel") >= 5 and teil.count("Empfehlung</span>") == 4
