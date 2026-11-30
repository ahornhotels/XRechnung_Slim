"""Tests: Slim liest den Trigger WMAI_XRECHNUNG_BLOCK aus Suite8 und meldet,
was nicht zum Standard passt (Warnung oben auf der Seite Konfiguration > XRechnung)."""
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slim.api_slim import trigger_sql as ts
from slim.core_slim import trigger_state

SUB = r"Rechnung\s+Nr\.?\s*(?P<zinv_number>\d+)"


def _standard(fn="", sub=SUB):
    """Rumpf, wie ihn Oracle in ALL_TRIGGERS.TRIGGER_BODY ablegt (ab DECLARE)."""
    sql = ts.build_block_trigger_sql(fn, sub)
    return sql[sql.index("DECLARE"):].rstrip().rstrip("/").rstrip()


HAUS = """DECLARE
  v_has_xml NUMBER := 0;
  v_is_company NUMBER := 0;
  v_tax NUMBER := 0;
BEGIN
    IF lower(:NEW.WMAI_SUBJECT) like '%rechnung%'
     AND REGEXP_LIKE(:NEW.WMAI_SUBJECT, '\\#\\s*(\\d+)', 'i') THEN
      -- schon eine XML an der Mail?
      SELECT COUNT(*) INTO v_has_xml
        FROM WMAA
       WHERE WMAA_WMAI_ID = :NEW.WMAI_ID AND LOWER(WMAA_FILENAME) LIKE '%.xml';
      select xcms_type into v_is_company
       from zinv, xcms
       where zinv_xcms_id=xcms_id
       and zinv_number=REGEXP_SUBSTR(:NEW.WMAI_SUBJECT, '\\#\\s*(\\d+)', 1, 1, 'i', 1);
      /* select sum(x) into v_tax from auskommentiert where 1=1; */
      select sum(zpos.ZPOS_QUANTITY*zpos_unitprice) into v_tax
       from zpil, zpos, zinv
       where zpos_id=zpil_zpos_id and zpos_cdt=2 and zpil_zinv_id=zinv_id;
      IF v_has_xml = 0 and v_is_company=1 and v_tax<>0 THEN
        :NEW.WMAI_BLOCKSEND := 1;
      END IF;
  END IF;
END;"""


# ───────────────────────── Vergleich ─────────────────────────

def test_standard_trigger_ohne_abweichung():
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _standard(), "", SUB) == []
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _standard(r"Folio_(?P<zinv_id>\d+)\.pdf$", ""),
                                   r"Folio_(?P<zinv_id>\d+)\.pdf$", "") == []


def test_schreibweise_und_kommentare_sind_keine_abweichung():
    body = _standard()
    anders = re.sub(r"--[^\n]*", "", body)                 # Kommentare weg
    anders = re.sub(r"[ \t]+", "  ", anders).replace("SELECT COUNT(*)", "select count(*)")
    assert anders != body
    assert ts.trigger_abweichungen("insert or update", anders, "", SUB) == []


def test_text_in_anfuehrungszeichen_wird_genau_verglichen():
    """Ein anderes Muster ist eine echte Abweichung, auch wenn sonst alles gleich ist."""
    ab = ts.trigger_abweichungen("INSERT OR UPDATE", _standard(), "", r"Invoice\s+(?P<zinv_number>\d+)")
    assert len(ab) == 1 and "Muster" in ab[0]


def test_haus_trigger_nennt_jede_abweichung():
    ab = ts.trigger_abweichungen("INSERT", HAUS, "", SUB)
    text = "\n".join(ab)
    assert "INSERT OR UPDATE" in text                                   # Ausloeser
    # zusaetzliche Tabellen; Kommentar und Standardtabelle WMAA zaehlen nicht
    assert "liest zusätzlich aus ZINV, XCMS, ZPIL, ZPOS." in text
    assert "AUSKOMMENTIERT" not in text
    assert "3 Abfragen" in text and "Fehlerbehandlung" in text
    assert "Muster" in text


def test_abfragen_mit_fehlerbehandlung_werden_nicht_als_abbruchgefahr_gemeldet():
    mit = HAUS.replace("END;", "EXCEPTION WHEN OTHERS THEN NULL;\nEND;")
    assert "Fehlerbehandlung" not in "\n".join(ts.trigger_abweichungen("INSERT", mit, "", SUB))


def test_unbekannte_abweichung_wird_allgemein_gemeldet():
    body = _standard().replace(":NEW.WMAI_BLOCKSEND := 1;", ":NEW.WMAI_BLOCKSEND := 1; :NEW.WMAI_ERROR := NULL;")
    ab = ts.trigger_abweichungen("INSERT OR UPDATE", body, "", SUB)
    assert len(ab) == 1 and "Standard" in ab[0]


# ───────────────────────── Lesen ─────────────────────────

def test_read_source_liest_ausloeser_und_rumpf():
    cur = MagicMock()
    cur.fetchone.return_value = ("INSERT OR UPDATE", "DECLARE x NUMBER; BEGIN NULL; END;")
    conn = MagicMock(cursor=MagicMock(return_value=cur))
    with patch.object(trigger_state, "read_state",
                      return_value={"state": "aktiv", "owner": "V8", "user": "V8", "error": None, "grant_sql": None}):
        q = trigger_state.read_source(conn)
    assert q["state"] == "aktiv" and q["event"] == "INSERT OR UPDATE" and q["body"].startswith("DECLARE")
    sql, binds = cur.execute.call_args[0]
    assert sql.lstrip().lower().startswith("select") and binds == {"n": "WMAI_XRECHNUNG_BLOCK", "o": "V8"}


def test_read_source_ohne_trigger_oder_bei_fehler():
    conn = MagicMock()
    with patch.object(trigger_state, "read_state",
                      return_value={"state": "fehlt", "owner": None, "user": "V8", "error": None, "grant_sql": None}):
        q = trigger_state.read_source(conn)
    assert q["state"] == "fehlt" and q["body"] is None
    conn.cursor.assert_not_called()
    cur = MagicMock()
    cur.execute.side_effect = RuntimeError("ORA-00942")
    conn = MagicMock(cursor=MagicMock(return_value=cur))
    with patch.object(trigger_state, "read_state",
                      return_value={"state": "aktiv", "owner": "DBA1", "user": "V8", "error": None, "grant_sql": None}):
        q = trigger_state.read_source(conn)
    assert q["state"] == "aktiv" and q["body"] is None and "ORA-00942" in q["error"]


# ───────────────────────── API ─────────────────────────

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(ts.router)
    return TestClient(app)


def _api(client, quelle):
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=MagicMock())
    cm.__exit__ = MagicMock(return_value=None)
    with patch.object(ts, "get_connection", return_value=cm), \
         patch.object(ts.trigger_state, "read_source", return_value=quelle), \
         patch.object(ts, "load_json", return_value={"suite8_recognize_subject_pattern": SUB}):
        return client.get("/api/trigger-pruefung").json()


def test_api_meldet_angepassten_trigger(client):
    r = _api(client, {"state": "aktiv", "event": "INSERT", "body": HAUS, "error": None})
    assert r["angepasst"] is True and len(r["abweichungen"]) >= 3 and r["quelltext"] == HAUS


def test_api_standard_und_nicht_lesbar(client):
    r = _api(client, {"state": "aktiv", "event": "INSERT OR UPDATE", "body": _standard(), "error": None})
    assert r["angepasst"] is False and r["abweichungen"] == []
    r = _api(client, {"state": "nicht_pruefbar", "event": None, "body": None, "error": "keine Sicht"})
    assert r["angepasst"] is None and r["abweichungen"] == [] and r["error"] == "keine Sicht"


def test_api_ohne_datenbank(client):
    with patch.object(ts, "get_connection", side_effect=RuntimeError("keine DB")):
        r = client.get("/api/trigger-pruefung").json()
    assert r["angepasst"] is None and "keine DB" in r["error"]


def test_einstellungsseite_warnt_oben():
    html = (Path(__file__).resolve().parent.parent / "slim" / "frontend" / "settings.html").read_text(encoding="utf-8")
    assert "/api/trigger-pruefung" in html and "angepasster Trigger" in html
    assert html.index('id="trigger-warnung"') < html.index('id="sections"')


def test_warnung_nennt_nur_die_tatsache_ohne_deutung():
    html = (Path(__file__).resolve().parent.parent / "slim" / "frontend" / "settings.html").read_text(encoding="utf-8")
    teil = html[html.index("if (!t.angepasst) return;"):html.index("// Karteitypen, wie sie jetzt")]
    assert "Achtung: angepasster Trigger in Suite8." in teil and "${quelle}" in teil
    assert "t.quelltext" in html
    assert "abweichungen" not in teil and "durchlässt" not in teil


# ───────────────────────── Muster geaendert, Trigger nicht neu ausgefuehrt ─────────────────────────

NEU = r"Invoice\s+(?P<zinv_number>\d+)"
OHNE = {"karteitypen": None, "mitgliedschaften": None,      # Trigger ohne Filter
        "ohne_steuer": False, "umsatz_ohne_steuer": False}


def test_muster_im_trigger_liest_die_muster_aus_dem_standard_trigger():
    assert ts.muster_im_trigger("INSERT OR UPDATE", _standard()) == \
        {"dateiname": None, "betreff": r"Rechnung\s+Nr\.?\s*(\d+)", **OHNE}
    assert ts.muster_im_trigger("INSERT OR UPDATE", _standard(r"Folio_(?P<zinv_id>\d+)\.pdf$", SUB)) == \
        {"dateiname": r"Folio_(\d+)\.pdf$", "betreff": r"Rechnung\s+Nr\.?\s*(\d+)", **OHNE}
    assert ts.muster_im_trigger("INSERT OR UPDATE", _standard("", "")) == \
        {"dateiname": r"Folio.*\.pdf$", "betreff": None, **OHNE}
    assert ts.muster_im_trigger("INSERT OR UPDATE", _standard("", "It's (?P<zinv_number>\\d+)"))["betreff"] == "It's (\\d+)"


def test_von_hand_veraenderter_trigger_ist_kein_standard():
    assert ts.muster_im_trigger("INSERT OR UPDATE", HAUS) is None
    assert ts.muster_im_trigger("INSERT", _standard()) is None                       # anderer Ausloeser
    assert ts.muster_im_trigger("INSERT OR UPDATE", _standard().replace("'%.xml'", "'%.zip'")) is None
    assert ts.muster_im_trigger("INSERT OR UPDATE", _standard().replace(
        ":NEW.WMAI_BLOCKSEND := 1;", ":NEW.WMAI_BLOCKSEND := 1; :NEW.WMAI_ERROR := NULL;")) is None


def _api_mit(client, quelle, cfg):
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=MagicMock())
    cm.__exit__ = MagicMock(return_value=None)
    with patch.object(ts, "get_connection", return_value=cm), \
         patch.object(ts.trigger_state, "read_source", return_value=quelle), \
         patch.object(ts, "load_json", return_value=cfg):
        return client.get("/api/trigger-pruefung").json()


def test_api_meldet_veraltetes_muster_getrennt(client):
    quelle = {"state": "aktiv", "event": "INSERT OR UPDATE", "body": _standard(), "error": None}
    r = _api_mit(client, quelle, {"suite8_recognize_subject_pattern": NEU})
    assert r["muster_veraltet"] is True and r["angepasst"] is False
    assert r["muster_im_trigger"] == {"dateiname": None, "betreff": r"Rechnung\s+Nr\.?\s*(\d+)"}
    assert r["muster_eingestellt"] == {"dateiname": None, "betreff": r"Invoice\s+(\d+)"}
    # Muster passt: weder das eine noch das andere
    r = _api_mit(client, quelle, {"suite8_recognize_subject_pattern": SUB})
    assert r["muster_veraltet"] is False and r["angepasst"] is False and "muster_im_trigger" not in r
    # von Hand veraendert: bleibt "angepasst"
    r = _api_mit(client, {"state": "aktiv", "event": "INSERT", "body": HAUS, "error": None},
                 {"suite8_recognize_subject_pattern": SUB})
    assert r["angepasst"] is True and r["muster_veraltet"] is False


def test_seite_meldet_veraltetes_muster_mit_beiden_mustern():
    html = (Path(__file__).resolve().parent.parent / "slim" / "frontend" / "settings.html").read_text(encoding="utf-8")
    teil = html[html.index("async function triggerWarnung"):html.index("if (!t.angepasst) return;")]
    assert "t.muster_veraltet" in teil and "passt nicht mehr zu den Einstellungen" in teil
    assert "Im Trigger" in teil and "In Slim eingestellt" in teil and "trigger-schreiben" in teil
