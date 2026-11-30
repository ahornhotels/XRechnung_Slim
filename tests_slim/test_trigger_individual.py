"""Tests: Einstellung "Individualgäste nicht anhalten".

Eingeschaltet enthält der Trigger-SQL von Slim eine Prüfung der Kartei: Sind
alle Karteien der Rechnung Individualgäste (XCMS_TYPE = 2) ohne DXR- oder
Nur-XML-Mitgliedschaft, wird die Rechnungsmail nicht gesperrt. Ausgeschaltet
(Standard) bleibt der Trigger Zeichen für Zeichen wie bisher.
"""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slim.api_slim import trigger_sql as ts
from slim.core_slim import settings_schema

SUB = r"Rechnung\s+Nr\.?\s*(?P<zinv_number>\d+)"
FN_ID = r"Folio_(?P<zinv_id>\d+)\.pdf$"


def _rumpf(fn="", sub=SUB, **opt):
    sql = ts.build_block_trigger_sql(fn, sub, **opt)
    return sql[sql.index("DECLARE"):].rstrip().rstrip("/").rstrip()


# ───────────────────────── Nummer der Gruppe ─────────────────────────

def test_gruppen_nr_zaehlt_auch_umgewandelte_gruppen():
    assert ts.gruppen_nr(SUB) == ("zinv_number", 1)
    assert ts.gruppen_nr(FN_ID) == ("zinv_id", 1)
    # (?:...) wird fuer Oracle zu (...) und zaehlt deshalb mit
    assert ts.gruppen_nr(r"(?:Ihre\s+Rechnung|Invoice)\D{0,10}(?P<zinv_number>\d{3,})") == ("zinv_number", 2)
    # maskierte Klammer und Klammer in einer Zeichenklasse zaehlen nicht
    assert ts.gruppen_nr(r"\(Nr[(]\s*(?P<zinv_number>\d+)") == ("zinv_number", 1)


def test_gruppen_nr_ohne_brauchbare_gruppe():
    assert ts.gruppen_nr("") is None
    assert ts.gruppen_nr(r"Folio.*\.pdf$") is None
    assert ts.gruppen_nr(r"(?=x)(?P<zinv_number>\d+)") is None          # kennt Oracle nicht
    assert ts.gruppen_nr("(a)" * 9 + r"(?P<zinv_number>\d+)") is None    # Oracle: hoechstens 9


# ───────────────────────── Erzeugter Trigger ─────────────────────────

def test_ausgeschaltet_bleibt_der_trigger_unveraendert():
    assert ts.build_block_trigger_sql("", SUB, individual=False, nur_xml="PDF") == ts.build_block_trigger_sql("", SUB)
    assert "XCMS" not in ts.build_block_trigger_sql("", SUB)


def test_eingeschaltet_prueft_der_trigger_die_kartei():
    sql = ts.build_block_trigger_sql("", SUB, individual=True, nur_xml="pdf")
    assert "NVL(x.XCMS_TYPE, 0) <> 2" in sql
    assert r"ZINV_NUMBER = REGEXP_SUBSTR(:NEW.WMAI_SUBJECT, 'Rechnung\s+Nr\.?\s*(\d+)', 1, 1, 'i', 1)" in sql
    assert "SELECT MAX(ZINV_ID) FROM ZINV" in sql                       # doppelte Rechnungsnummern
    assert "IN ('DXR', 'PDF')" in sql                                   # Mitgliedschaft geht vor
    assert "w.ZWIN_INVOICE_TO_XCMS_ID" in sql                           # abweichender Rechnungsempfaenger
    assert "EXCEPTION" in sql and "WHEN OTHERS THEN" in sql             # Fehler = sperren
    # gesperrt wird, wenn die Rechnung nicht gefunden wurde oder ein Grund zum Halten besteht
    assert "IF v_kartei = 0 OR v_halten > 0 THEN" in sql
    assert sql.index("IF v_kartei = 0 OR v_halten > 0 THEN") < sql.index(":NEW.WMAI_BLOCKSEND := 1;")
    assert sql.index("IF v_has_xml = 0 THEN") < sql.index("NVL(x.XCMS_TYPE, 0) <> 2")


def test_rechnung_aus_dem_dateinamen_und_aus_beiden_mustern():
    sql = ts.build_block_trigger_sql(FN_ID, "", individual=True)
    assert r"i.ZINV_ID = TO_NUMBER(REGEXP_SUBSTR(:NEW.WMAI_ATTACHMENT_FILE_NAME, 'Folio_(\d+)\.pdf$', 1, 1, 'i', 1))" in sql
    assert "IN ('DXR')" in sql                                          # ohne Nur-XML-Mitgliedschaft
    beide = ts.build_block_trigger_sql(FN_ID, SUB, individual=True)
    assert "i.ZINV_ID = NVL(TO_NUMBER(REGEXP_SUBSTR(:NEW.WMAI_ATTACHMENT_FILE_NAME" in beide
    assert "(SELECT MAX(ZINV_ID) FROM ZINV WHERE ZINV_NUMBER = REGEXP_SUBSTR(:NEW.WMAI_SUBJECT" in beide


def test_hochkomma_in_muster_und_mitgliedschaft_wird_maskiert():
    sql = ts.build_block_trigger_sql("", r"It's (?P<zinv_number>\d+)", individual=True, nur_xml="P'X")
    assert r"REGEXP_SUBSTR(:NEW.WMAI_SUBJECT, 'It''s (\d+)', 1, 1, 'i', 1)" in sql
    assert "'P''X'" in sql


def test_zeilenumbruch_in_einstellungen_verlaesst_keine_kommentarzeile():
    """Ein Wert mit Zeilenumbruch darf im erzeugten SQL nicht als eigene Zeile stehen."""
    boese = "PDF\nDROP TABLE WMAI;"
    sql = ts.build_block_trigger_sql("", SUB + "\r\nDROP TABLE ZINV;", individual=True, nur_xml=boese)
    ohne = ts.build_block_trigger_sql("", SUB + "\nDROP TABLE ZINV;")
    # Im Kopf steht jeder Wert einzeilig: nichts verlaesst die Kommentarzeile.
    # (Im Rumpf steht der Wert in Hochkommas, dort ist ein Umbruch nur Text.)
    kopf = sql[:sql.index("CREATE OR REPLACE")]
    assert all(z.startswith("--") for z in kopf.splitlines() if z.strip())
    assert all(z.startswith("--") for z in ohne[:ohne.index("CREATE OR REPLACE")].splitlines() if z.strip())


def test_ohne_lesbare_rechnungsnummer_bleibt_es_beim_standard():
    """Ohne Muster kennt der Trigger die Rechnung nicht - dann sperrt er alles wie bisher."""
    sql = ts.build_block_trigger_sql("", "", individual=True)
    assert "XCMS" not in sql.replace("-- ", "")[sql.index("CREATE"):]
    assert sql[sql.index("DECLARE"):] == ts.build_block_trigger_sql("", "")[ts.build_block_trigger_sql("", "").index("DECLARE"):]


# ───────────────────────── Vergleich mit Suite8 ─────────────────────────

def test_trigger_mit_filter_gilt_als_standard_wenn_eingeschaltet():
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(individual=True, nur_xml="PDF"), "", SUB,
                                   individual=True, nur_xml="PDF") == []
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(), "", SUB, individual=True, nur_xml="PDF") != []
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(individual=True, nur_xml="PDF"), "", SUB) != []


def test_muster_im_trigger_erkennt_beide_fassungen():
    ohne = ts.muster_im_trigger("INSERT OR UPDATE", _rumpf())
    assert ohne["individual"] is False and ohne["betreff"] == r"Rechnung\s+Nr\.?\s*(\d+)"
    mit = ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(individual=True, nur_xml="PDF"))
    assert mit == {"dateiname": None, "betreff": r"Rechnung\s+Nr\.?\s*(\d+)", "individual": True, "nur_xml": "PDF"}
    # andere Gruppennummer, Dateiname mit zinv_id, ohne Nur-XML-Mitgliedschaft
    m = ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(
        FN_ID, r"(?:Ihre\s+Rechnung|Invoice)\D{0,10}(?P<zinv_number>\d{3,})", individual=True))
    assert m["individual"] is True and m["nur_xml"] is None
    assert m["dateiname"] == r"Folio_(\d+)\.pdf$" and m["betreff"].startswith("(Ihre")
    # von Hand veraendert bleibt "kein Standard"
    assert ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(individual=True).replace("<> 2", "<> 3")) is None
    assert ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(individual=True).replace("'DXR'", "'ABC'")) is None


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(ts.router)
    return TestClient(app)


def _api(client, body, cfg, pfad="/api/trigger-pruefung"):
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=MagicMock())
    cm.__exit__ = MagicMock(return_value=None)
    quelle = {"state": "aktiv", "event": "INSERT OR UPDATE", "body": body, "error": None}
    with patch.object(ts, "get_connection", return_value=cm), \
         patch.object(ts.trigger_state, "read_source", return_value=quelle), \
         patch.object(ts, "load_json", return_value=cfg):
        return client.get(pfad).json()


EIN = {"suite8_recognize_subject_pattern": SUB, "trigger_individual_durchlassen": True, "xml_only_membership": "PDF"}
AUS = {"suite8_recognize_subject_pattern": SUB}


def test_api_meldet_wenn_einstellung_und_trigger_nicht_zusammenpassen(client):
    # eingeschaltet, Trigger noch der alte: neu ausfuehren
    r = _api(client, _rumpf(), EIN)
    assert r["muster_veraltet"] is True and r["angepasst"] is False
    assert r["individual_im_trigger"] is False and r["individual_eingestellt"] is True
    # ausgeschaltet, Trigger filtert noch
    r = _api(client, _rumpf(individual=True, nur_xml="PDF"), AUS)
    assert r["muster_veraltet"] is True and r["individual_im_trigger"] is True and r["individual_eingestellt"] is False
    # passt zusammen
    r = _api(client, _rumpf(individual=True, nur_xml="PDF"), EIN)
    assert r["muster_veraltet"] is False and r["angepasst"] is False and r["abweichungen"] == []
    # Nur-XML-Mitgliedschaft geaendert: Trigger neu ausfuehren
    r = _api(client, _rumpf(individual=True, nur_xml="PDF"), {**EIN, "xml_only_membership": "XML"})
    assert r["muster_veraltet"] is True and r["nur_xml_im_trigger"] == "PDF" and r["nur_xml_eingestellt"] == "XML"


def test_trigger_sql_der_oberflaeche_folgt_der_einstellung(client):
    with patch.object(ts, "load_json", return_value=EIN):
        assert "NVL(x.XCMS_TYPE, 0) <> 2" in client.get("/api/trigger-sql").json()["sql"]
    with patch.object(ts, "load_json", return_value=AUS):
        assert "XCMS" not in client.get("/api/trigger-sql").json()["sql"]


# ───────────────────────── Einstellung und Oberfläche ─────────────────────────

def test_einstellung_steht_bei_wer_bekommt_eine_xrechnung_und_ist_aus():
    sec = next(s for s in settings_schema.SECTIONS if s.id == "empfaenger")
    f = next(x for x in sec.settings if x.key == "trigger_individual_durchlassen")
    assert f.type == "bool" and f.default is False and f.restart is False
    assert "Trigger" in f.help and "neu ausführen" in f.help and "Protokoll" in f.help


def test_seite_zeigt_den_unterschied_zur_einstellung():
    html = (Path(__file__).resolve().parent.parent / "slim" / "frontend" / "settings.html").read_text(encoding="utf-8")
    teil = html[html.index("async function triggerWarnung"):html.index("if (!t.angepasst) return;")]
    assert "individual_im_trigger" in teil and "Individualgäste nicht anhalten" in teil
    assert "passt nicht mehr zu den Einstellungen" in teil
