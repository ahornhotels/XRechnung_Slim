"""Tests: Bedingungen des Suite8-Triggers als Einstellungen.

Ohne Optionen sperrt der Trigger jede Rechnungsmail und bleibt Zeichen für
Zeichen wie bisher. Mit Optionen prüft er Karteityp bzw. Steuerbuchungen der
Rechnung selbst. Ändert sich beim Speichern etwas, das im Trigger steht,
schreibt Slim den Trigger nach Suite8.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slim.api_slim import settings_api
from slim.api_slim import trigger_sql as ts
from slim.core_slim import settings_schema, trigger_state

SUB = r"Rechnung\s+Nr\.?\s*(?P<zinv_number>\d+)"
FN_ID = r"Folio_(?P<zinv_id>\d+)\.pdf$"
KARTEI = {"karteitypen": ("1", "2", "3"), "nur_xml": "PDF"}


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


# ───────────────────────── Einstellungen -> Optionen ─────────────────────────

def test_optionen_aus_den_einstellungen():
    assert ts.optionen({}) == {"karteitypen": (), "nur_xml": "PDF", "ohne_steuer": False, "umsatz_ohne_steuer": False}
    # Karteitypen zaehlen nur, wenn die Pruefung im Trigger eingeschaltet ist
    assert ts.optionen({"xrechnung_karteitypen": ["3", "1"]})["karteitypen"] == ()
    o = ts.optionen({"xrechnung_karteitypen": ["3", "1", "x'"], "trigger_karteitypen_pruefen": True,
                     "xml_only_membership": " xml ", "trigger_ohne_steuer_durchlassen": True,
                     "trigger_umsatz_ohne_steuer_durchlassen": True})
    assert o == {"karteitypen": ("1", "3"), "nur_xml": "xml", "ohne_steuer": True, "umsatz_ohne_steuer": True}


def test_wirksam_ohne_lesbare_rechnung_gibt_es_keinen_filter():
    aus = {"karteitypen": None, "mitgliedschaften": None, "ohne_steuer": False, "umsatz_ohne_steuer": False}
    assert ts.wirksam("", "", **KARTEI, ohne_steuer=True) == aus
    assert ts.wirksam("", SUB) == aus
    assert ts.wirksam("", SUB, **KARTEI) == {**aus, "karteitypen": ["1", "2", "3"], "mitgliedschaften": "DXR,PDF"}
    # Mitgliedschaften stehen nur zusammen mit dem Karteityp im Trigger
    assert ts.wirksam("", SUB, nur_xml="PDF", ohne_steuer=True) == {**aus, "ohne_steuer": True}


# ───────────────────────── Erzeugter Trigger ─────────────────────────

def test_ohne_optionen_bleibt_der_trigger_unveraendert():
    ohne = ts.build_block_trigger_sql("", SUB)
    assert ts.build_block_trigger_sql("", SUB, karteitypen=(), nur_xml="PDF") == ohne
    assert "XCMS" not in ohne and "ZPOS" not in ohne and "v_sperren" not in ohne
    assert "IF v_has_xml = 0 THEN\n        :NEW.WMAI_BLOCKSEND := 1;" in ohne


def test_karteityp_im_trigger():
    sql = ts.build_block_trigger_sql("", SUB, karteitypen=("1", "2", "3"), nur_xml="pdf")
    assert "INSTR(',1,2,3,', ',' || TO_CHAR(c.XCCA_INTERNALCATEGORY) || ',') > 0" in sql
    assert "c.XCCA_INTERNALCATEGORY IS NULL" in sql                     # Kartei ohne Typ: sperren
    assert "INSTR(',DXR,PDF,', ',' || UPPER(t.XMTY_SHORTDESC) || ',') > 0" in sql   # Mitgliedschaft geht vor
    assert "w.ZWIN_INVOICE_TO_XCMS_ID" in sql                           # abweichender Rechnungsempfaenger
    assert r"ZINV_NUMBER = REGEXP_SUBSTR(:NEW.WMAI_SUBJECT, 'Rechnung\s+Nr\.?\s*(\d+)', 1, 1, 'i', 1)" in sql
    assert "SELECT MAX(ZINV_ID) FROM ZINV" in sql                       # doppelte Rechnungsnummern
    assert "IF v_n > 0 AND v_treffer = 0 THEN" in sql
    assert "ZPOS" not in sql
    assert ts.build_block_trigger_sql("", SUB, karteitypen=("4",), nur_xml="").count(",DXR,") == 1


def test_im_zweifel_wird_gesperrt():
    sql = ts.build_block_trigger_sql("", SUB, **KARTEI, ohne_steuer=True, umsatz_ohne_steuer=True)
    assert "v_sperren NUMBER := 1;" in sql                              # Ausgangslage: sperren
    assert "SELECT COUNT(*) INTO v_n FROM ZINV WHERE ZINV_ID = v_zinv;" in sql   # Rechnung muss es geben
    ausnahme = sql.index("WHEN OTHERS THEN")
    assert "v_sperren := 1;" in sql[ausnahme:ausnahme + 60]             # Fehler in einer Abfrage: sperren
    assert sql.index("IF v_has_xml = 0 THEN") < sql.index("INTO v_zinv FROM DUAL")
    assert sql.rstrip().endswith("END;\n/")
    assert sql.index("IF v_sperren = 1 THEN\n          :NEW.WMAI_BLOCKSEND := 1;") > ausnahme


def test_steuer_optionen_im_trigger():
    steuer = ts.build_block_trigger_sql("", SUB, ohne_steuer=True)
    assert "NVL(SUM(p.ZPOS_QUANTITY * p.ZPOS_UNITPRICE), 0) INTO v_n" in steuer and "p.ZPOS_CDT = 2" in steuer
    assert "XCMS" not in steuer and "ZPOS_TAXLINK_ID" not in steuer
    umsatz = ts.build_block_trigger_sql("", SUB, umsatz_ohne_steuer=True)
    assert "p.ZPOS_CDT = 1" in umsatz and "s.ZPOS_TAXLINK_ID = p.ZPOS_TAXLINK_ID" in umsatz
    assert "ZPOS_QUANTITY" not in umsatz


def test_rechnung_aus_dem_dateinamen_und_aus_beiden_mustern():
    sql = ts.build_block_trigger_sql(FN_ID, "", **KARTEI)
    assert r"SELECT TO_NUMBER(REGEXP_SUBSTR(:NEW.WMAI_ATTACHMENT_FILE_NAME, 'Folio_(\d+)\.pdf$', 1, 1, 'i', 1)) INTO v_zinv" in sql
    beide = ts.build_block_trigger_sql(FN_ID, SUB, **KARTEI)
    assert "SELECT NVL(TO_NUMBER(REGEXP_SUBSTR(:NEW.WMAI_ATTACHMENT_FILE_NAME" in beide
    assert "(SELECT MAX(ZINV_ID) FROM ZINV WHERE ZINV_NUMBER = REGEXP_SUBSTR(:NEW.WMAI_SUBJECT" in beide


def test_hochkomma_und_komma_in_werten_werden_entschaerft():
    sql = ts.build_block_trigger_sql("", r"It's (?P<zinv_number>\d+)", karteitypen=("1",), nur_xml="P'X,Y")
    assert r"REGEXP_SUBSTR(:NEW.WMAI_SUBJECT, 'It''s (\d+)', 1, 1, 'i', 1)" in sql
    assert "',DXR,P''X Y,'" in sql


def test_zeilenumbruch_in_einstellungen_verlaesst_keine_kommentarzeile():
    """Ein Wert mit Zeilenumbruch darf im erzeugten SQL nicht als eigene Zeile stehen."""
    sql = ts.build_block_trigger_sql("", SUB + "\r\nDROP TABLE ZINV;", karteitypen=("1\nDROP TABLE XCMS;",),
                                     nur_xml="PDF\nDROP TABLE WMAI;", ohne_steuer=True, umsatz_ohne_steuer=True)
    ohne = ts.build_block_trigger_sql("", SUB + "\nDROP TABLE ZINV;")
    for erzeugt in (sql, ohne):
        kopf = erzeugt[:erzeugt.index("CREATE OR REPLACE")]
        assert all(z.startswith("--") for z in kopf.splitlines() if z.strip())
    # die Listen im Rumpf stehen einzeilig in Hochkommas
    assert "',1 DROP TABLE XCMS;,'" in sql and "',DXR,PDF DROP TABLE WMAI;,'" in sql


def test_ohne_lesbare_rechnungsnummer_bleibt_es_beim_trigger_ohne_filter():
    sql = ts.build_block_trigger_sql("", "", **KARTEI, ohne_steuer=True)
    ohne = ts.build_block_trigger_sql("", "")
    assert sql[sql.index("DECLARE"):] == ohne[ohne.index("DECLARE"):]
    assert "kein Muster benennt die Rechnung" in sql


# ───────────────────────── Vergleich mit Suite8 ─────────────────────────

def test_trigger_mit_filter_gilt_als_standard_wenn_so_eingestellt():
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(**KARTEI), "", SUB, **KARTEI) == []
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(), "", SUB, **KARTEI) != []
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(**KARTEI), "", SUB) != []
    assert ts.trigger_abweichungen("INSERT OR UPDATE", _rumpf(**KARTEI), "", SUB,
                                   karteitypen=("1", "2"), nur_xml="PDF") != []


def test_muster_im_trigger_erkennt_jede_fassung():
    ohne = ts.muster_im_trigger("INSERT OR UPDATE", _rumpf())
    assert ohne["karteitypen"] is None and ohne["betreff"] == r"Rechnung\s+Nr\.?\s*(\d+)"
    assert ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(**KARTEI)) == {
        "dateiname": None, "betreff": r"Rechnung\s+Nr\.?\s*(\d+)", "karteitypen": ["1", "2", "3"],
        "mitgliedschaften": "DXR,PDF", "ohne_steuer": False, "umsatz_ohne_steuer": False}
    m = ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(
        FN_ID, r"(?:Ihre\s+Rechnung|Invoice)\D{0,10}(?P<zinv_number>\d{3,})", karteitypen=("4",),
        ohne_steuer=True, umsatz_ohne_steuer=True))
    assert m["karteitypen"] == ["4"] and m["mitgliedschaften"] == "DXR"
    assert m["ohne_steuer"] is True and m["umsatz_ohne_steuer"] is True
    assert m["dateiname"] == r"Folio_(\d+)\.pdf$" and m["betreff"].startswith("(Ihre")
    nur_steuer = ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(ohne_steuer=True))
    assert nur_steuer["ohne_steuer"] is True and nur_steuer["karteitypen"] is None
    assert nur_steuer["umsatz_ohne_steuer"] is False
    # von Hand veraendert bleibt "kein Standard"
    assert ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(**KARTEI).replace("v_treffer = 0", "v_treffer = 1")) is None
    assert ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(**KARTEI).replace(",DXR,PDF,", ",ABC,")) is None
    assert ts.muster_im_trigger("INSERT OR UPDATE", _rumpf(ohne_steuer=True).replace("ZPOS_CDT = 2", "ZPOS_CDT = 5")) is None


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(ts.router)
    return TestClient(app)


def _verbindung():
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=MagicMock())
    cm.__exit__ = MagicMock(return_value=None)
    return cm


def _api(client, body, cfg, pfad="/api/trigger-pruefung"):
    quelle = {"state": "aktiv", "event": "INSERT OR UPDATE", "body": body, "error": None}
    with patch.object(ts, "get_connection", return_value=_verbindung()), \
         patch.object(ts.trigger_state, "read_source", return_value=quelle), \
         patch.object(ts, "load_json", return_value=cfg):
        return client.get(pfad).json()


EIN = {"suite8_recognize_subject_pattern": SUB, "trigger_karteitypen_pruefen": True,
       "xrechnung_karteitypen": ["1", "2", "3"], "xml_only_membership": "PDF"}
AUS = {"suite8_recognize_subject_pattern": SUB, "xrechnung_karteitypen": ["1", "2", "3"]}


def test_api_meldet_wenn_einstellung_und_trigger_nicht_zusammenpassen(client):
    r = _api(client, _rumpf(), EIN)                     # eingeschaltet, Trigger noch der alte
    assert r["muster_veraltet"] is True and r["angepasst"] is False
    zeile = next(u for u in r["unterschiede"] if u["name"] == "Angehaltene Karteitypen")
    assert zeile == {"name": "Angehaltene Karteitypen", "im_trigger": "alle (kein Filter)",
                     "eingestellt": "Firma, Reisebüro/Agentur, Reservierungsstelle", "gleich": False}
    assert next(u for u in r["unterschiede"] if u["name"] == "Erkennung im Betreff")["gleich"] is True
    r = _api(client, _rumpf(**KARTEI), AUS)             # ausgeschaltet, Trigger filtert noch
    assert r["muster_veraltet"] is True
    r = _api(client, _rumpf(**KARTEI), EIN)             # passt zusammen
    assert r["muster_veraltet"] is False and r["angepasst"] is False and r["abweichungen"] == []
    r = _api(client, _rumpf(**KARTEI), {**EIN, "xml_only_membership": "XML"})
    zeile = next(u for u in r["unterschiede"] if u["name"].startswith("Mitgliedschaften"))
    assert (zeile["im_trigger"], zeile["eingestellt"]) == ("DXR,PDF", "DXR,XML")


def test_trigger_sql_der_oberflaeche_folgt_den_einstellungen(client):
    with patch.object(ts, "load_json", return_value=EIN):
        assert "XCCA_INTERNALCATEGORY" in client.get("/api/trigger-sql").json()["sql"]
    with patch.object(ts, "load_json", return_value=AUS):
        assert "XCMS" not in client.get("/api/trigger-sql").json()["sql"]


# ───────────────────────── Trigger nach Suite8 schreiben ─────────────────────────

class _Cur:
    """Kleine Suite8: merkt sich Befehle, antwortet auf die Abfragen von trigger_state."""

    def __init__(self, status="ENABLED", user="V8LIVE", owner="V8LIVE", pruef="VALID", echt="VALID",
                 fehler_bei=None):
        self.status, self.user, self.owner, self.pruef, self.echt = status, user, owner, pruef, echt
        self.fehler_bei = fehler_bei
        self.befehle, self._rows = [], []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        k = s.lower()
        if self.fehler_bei and self.fehler_bei in s:
            raise RuntimeError("ORA-01031: insufficient privileges")
        if s.split()[0] in ("CREATE", "DROP", "ALTER"):
            self.befehle.append(s)
            if s.startswith("CREATE") and trigger_state.PRUEF_NAME not in s and not self.status:
                self.status = "ENABLED"
            self._rows = []
        elif "from dual" in k:
            self._rows = [(self.user,)]
        elif "all_tables" in k:
            self._rows = [(self.owner,)]
        elif "all_synonyms" in k:
            self._rows = []
        elif "all_objects" in k:
            wert = self.pruef if params["n"] == trigger_state.PRUEF_NAME else self.echt
            self._rows = [(wert,)] if wert else []
        elif "all_errors" in k:
            self._rows = [(7, "PL/SQL: ORA-00942: table or view does not exist")]
        elif "description, when_clause" in k:
            self._rows = [("WMAI_XRECHNUNG_BLOCK\nBEFORE INSERT ON WMAI\nFOR EACH ROW\n", None, "BEGIN NULL; END;")] \
                if self.status else []
        elif "all_triggers" in k or "dba_triggers" in k:
            self._rows = [(self.owner, self.status)] if self.status else []
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur


def test_schreiben_uebersetzt_erst_zur_probe_und_ersetzt_dann():
    cur = _Cur()
    res = trigger_state.write_trigger(_Conn(cur), _rumpf(**KARTEI) + "\n/")
    probe, weg, echt = cur.befehle
    assert probe.startswith('CREATE OR REPLACE TRIGGER "V8LIVE"."WMAI_XRECHNUNG_PRUEF" BEFORE INSERT OR UPDATE OF '
                            'WMAI_NO_OF_ATTEMPTS, WMAI_SENT ON "V8LIVE"."WMAI" FOR EACH ROW DISABLE DECLARE')
    assert weg == 'DROP TRIGGER "V8LIVE"."WMAI_XRECHNUNG_PRUEF"'
    assert echt.startswith('CREATE OR REPLACE TRIGGER "V8LIVE"."WMAI_XRECHNUNG_BLOCK" BEFORE INSERT OR UPDATE OF '
                           'WMAI_NO_OF_ATTEMPTS, WMAI_SENT ON "V8LIVE"."WMAI" FOR EACH ROW DECLARE')
    assert echt.endswith("END;") and "XCCA_INTERNALCATEGORY" in echt
    assert res["state"] == "aktiv" and res["vorher"].startswith("CREATE OR REPLACE TRIGGER WMAI_XRECHNUNG_BLOCK")


def test_ausgeschalteter_trigger_bleibt_ausgeschaltet():
    cur = _Cur(status="DISABLED")
    trigger_state.write_trigger(_Conn(cur), _rumpf())
    assert "FOR EACH ROW DISABLE DECLARE" in cur.befehle[-1] and "WMAI_XRECHNUNG_BLOCK" in cur.befehle[-1]


def test_fehlender_trigger_wird_angelegt():
    cur = _Cur(status=None)
    res = trigger_state.write_trigger(_Conn(cur), _rumpf())
    assert res["vorher"] is None and res["state"] == "aktiv"
    assert 'TRIGGER "V8LIVE"."WMAI_XRECHNUNG_BLOCK"' in cur.befehle[-1]


def test_fehlerhafte_probe_laesst_den_echten_trigger_unberuehrt():
    cur = _Cur(pruef="INVALID")
    with pytest.raises(trigger_state.TriggerSchaltFehler) as e:
        trigger_state.write_trigger(_Conn(cur), _rumpf())
    assert "nichts geändert" in str(e.value) and "ORA-00942" in str(e.value)
    assert not any("WMAI_XRECHNUNG_BLOCK" in b for b in cur.befehle)
    assert cur.befehle[-1] == 'DROP TRIGGER "V8LIVE"."WMAI_XRECHNUNG_PRUEF"'       # Probe wieder entfernt
    cur = _Cur(pruef=None)                                                       # Ergebnis nicht sichtbar
    with pytest.raises(trigger_state.TriggerSchaltFehler):
        trigger_state.write_trigger(_Conn(cur), _rumpf())
    assert not any("WMAI_XRECHNUNG_BLOCK" in b for b in cur.befehle)


def test_fehlerhafter_echter_trigger_wird_zurueckgesetzt():
    cur = _Cur(status="DISABLED", echt="INVALID")
    with pytest.raises(trigger_state.TriggerSchaltFehler) as e:
        trigger_state.write_trigger(_Conn(cur), _rumpf())
    assert "wiederhergestellt" in str(e.value)
    schema, alt, aus, zurueck = cur.befehle[-4:]
    assert schema == 'ALTER SESSION SET CURRENT_SCHEMA = "V8LIVE"'
    assert alt == "CREATE OR REPLACE TRIGGER WMAI_XRECHNUNG_BLOCK BEFORE INSERT ON WMAI FOR EACH ROW BEGIN NULL; END;"
    assert aus == 'ALTER TRIGGER "V8LIVE"."WMAI_XRECHNUNG_BLOCK" DISABLE'
    assert zurueck == 'ALTER SESSION SET CURRENT_SCHEMA = "V8LIVE"'


def test_fehlendes_recht_nennt_den_grant():
    cur = _Cur(user="SLIM", fehler_bei="CREATE OR REPLACE TRIGGER")
    cur.execute = _fremde_tabelle(cur)
    with pytest.raises(trigger_state.TriggerSchaltFehler) as e:
        trigger_state.write_trigger(_Conn(cur), _rumpf())
    assert e.value.grant_sql == "GRANT CREATE ANY TRIGGER TO SLIM;"


def _fremde_tabelle(cur):
    """WMAI und Trigger gehoeren V8LIVE, angemeldet ist ein anderer Benutzer."""
    original = cur.execute

    def execute(sql, params=None):
        if "all_synonyms" in sql.lower():
            cur._rows = [("V8LIVE",)]
            return
        original(sql, params)
    return execute


def test_unvollstaendiger_rumpf_wird_abgelehnt():
    with pytest.raises(trigger_state.TriggerSchaltFehler):
        trigger_state.write_trigger(_Conn(_Cur()), "DROP TABLE WMAI")


# ───────────────────────── Abgleich: wann wird geschrieben ─────────────────────────

def _abgleich(body, cfg, state="aktiv", ueberschreiben=False, tmp=None, schreiben=None):
    quelle = {"state": state, "event": "INSERT OR UPDATE" if body else None, "body": body, "error": None}
    schreiben = schreiben or MagicMock(return_value={"state": "aktiv", "vorher": "CREATE OR REPLACE TRIGGER ALT"})
    with patch.object(ts, "get_connection", return_value=_verbindung()), \
         patch.object(ts.trigger_state, "read_source", return_value=quelle), \
         patch.object(ts.trigger_state, "write_trigger", schreiben), \
         patch.object(ts, "load_json", return_value=cfg), \
         patch.object(ts, "DATA_DIR", tmp or Path("nicht-da")), \
         patch.object(ts.audit_jsonl, "record_safe") as audit:
        return ts.trigger_abgleichen(ueberschreiben, "tester"), schreiben, audit


def test_abgleich_schreibt_nur_wenn_noetig(tmp_path):
    r, schreiben, _ = _abgleich(_rumpf(**KARTEI), EIN)
    assert r["status"] == "unveraendert" and not schreiben.called
    r, schreiben, audit = _abgleich(_rumpf(), EIN, tmp=tmp_path)
    assert r["status"] == "geschrieben" and "aktiv" in r["meldung"]
    assert schreiben.call_args[0][1].startswith("DECLARE") and "XCCA_INTERNALCATEGORY" in schreiben.call_args[0][1]
    assert (tmp_path / "trigger_sicherung" / r["sicherung"]).read_text(encoding="utf-8").startswith("CREATE OR REPLACE TRIGGER ALT")
    assert audit.call_args[0][1] == "trigger_geschrieben" and audit.call_args[1]["details"]["by"] == "tester"
    r, schreiben, _ = _abgleich(None, EIN, state="fehlt", tmp=tmp_path)      # Trigger fehlt: anlegen
    assert r["status"] == "geschrieben" and schreiben.called


def test_abgleich_ueberschreibt_keinen_von_hand_angepassten_trigger(tmp_path):
    haus = "DECLARE v NUMBER; BEGIN SELECT xcms_type INTO v FROM xcms WHERE rownum = 1; :NEW.WMAI_BLOCKSEND := 1; END;"
    r, schreiben, _ = _abgleich(haus, EIN)
    assert r["status"] == "angepasst" and not schreiben.called
    r, schreiben, audit = _abgleich(haus, EIN, ueberschreiben=True, tmp=tmp_path)
    assert r["status"] == "geschrieben" and schreiben.called
    assert audit.call_args[1]["details"]["ueberschrieben"] is True


def test_abgleich_meldet_fehler_und_nicht_pruefbar():
    kaputt = MagicMock(side_effect=trigger_state.TriggerSchaltFehler("ORA-01031: insufficient privileges"))
    r, _, audit = _abgleich(_rumpf(), EIN, schreiben=kaputt)
    assert r["status"] == "fehler" and "ORA-01031" in r["meldung"] and "CREATE OR REPLACE TRIGGER" in r["sql"]
    assert audit.call_args[0][1] == "trigger_schreiben_fehler"
    r, schreiben, _ = _abgleich(None, EIN, state="nicht_pruefbar")
    assert r["status"] == "nicht_pruefbar" and not schreiben.called
    r, schreiben, _ = _abgleich(None, EIN, state="aktiv")                    # vorhanden, aber nicht lesbar
    assert r["status"] == "nicht_pruefbar" and not schreiben.called
    assert ts.trigger_abgleichen()["status"] == "nicht_pruefbar"             # keine Datenbank (conftest)


def test_api_trigger_schreiben(client):
    with patch.object(ts, "trigger_abgleichen", return_value={"status": "geschrieben"}) as ab:
        assert client.post("/api/trigger-schreiben", json={"ueberschreiben": True}).json() == {"status": "geschrieben"}
    assert ab.call_args[0][0] is True


def test_trigger_schreiben_nur_fuer_rolle_verwalten():
    from slim.api_slim import auth_api
    assert auth_api._needs_admin("POST", "/api/trigger-schreiben")


# ───────────────────────── Speichern der Einstellungen ─────────────────────────

@pytest.fixture
def einstellungen(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "hotel.json").write_text(json.dumps({"suite8_recognize_subject_pattern": SUB,
                                                "xrechnung_karteitypen": ["1", "2", "3"]}), encoding="utf-8")
    monkeypatch.setattr(settings_api, "CONFIG_DIR", cfg)
    monkeypatch.setattr(settings_api, "DATA_DIR", tmp_path / "data")
    app = FastAPI()
    app.include_router(settings_api.router)
    return TestClient(app)


def test_speichern_schreibt_den_trigger_wenn_sich_etwas_im_trigger_aendert(einstellungen):
    with patch.object(ts, "trigger_abgleichen", return_value={"status": "geschrieben", "meldung": "ok"}) as ab:
        r = einstellungen.put("/api/settings/trigger", json={"values": {"trigger_karteitypen_pruefen": True}}).json()
        assert r["trigger"] == {"status": "geschrieben", "meldung": "ok"} and ab.call_count == 1
        assert ab.call_args[0][0] is False                       # nie stillschweigend ueberschreiben
        # dieselben Werte noch einmal: nichts im Trigger geaendert, kein Schreiben
        r = einstellungen.put("/api/settings/trigger", json={"values": {"trigger_karteitypen_pruefen": True}}).json()
        assert "trigger" not in r and ab.call_count == 1
        # Einstellung ohne Bezug zum Trigger
        r = einstellungen.put("/api/settings/erkennung", json={"values": {"freigabe_nach_tagen": 3}}).json()
        assert "trigger" not in r and ab.call_count == 1
        # Muster geaendert: Trigger folgt
        r = einstellungen.put("/api/settings/erkennung", json={"values": {
            "suite8_recognize_subject_pattern": r"Invoice\s+(?P<zinv_number>\d+)"}}).json()
        assert r["trigger"]["status"] == "geschrieben" and ab.call_count == 2


def test_speichern_gelingt_auch_wenn_der_trigger_nicht_geschrieben_wird(einstellungen):
    r = einstellungen.put("/api/settings/trigger", json={"values": {"trigger_ohne_steuer_durchlassen": True}})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["trigger"]["status"] == "nicht_pruefbar"                # keine Datenbank (conftest)
    gespeichert = json.loads((settings_api.CONFIG_DIR / "hotel.json").read_text(encoding="utf-8"))
    assert gespeichert["trigger_ohne_steuer_durchlassen"] is True


# ───────────────────────── Einstellungen und Oberfläche ─────────────────────────

def test_abschnitt_trigger_mit_empfehlungen():
    sec = next(s for s in settings_schema.SECTIONS if s.id == "trigger")
    assert [x.key for x in sec.settings] == ["trigger_karteitypen_pruefen", "trigger_ohne_steuer_durchlassen",
                                              "trigger_umsatz_ohne_steuer_durchlassen"]
    for f in sec.settings:
        assert f.type == "bool" and f.default is False and f.restart is False
        assert "Empfehlung:" in f.help and "Speichern schreibt den Trigger" in f.help and f.info
    assert "Empfehlung: ein" in sec.settings[0].help
    assert "Empfehlung: aus" in sec.settings[1].help and "Empfehlung: aus" in sec.settings[2].help


def test_seite_bietet_das_schreiben_an_und_zeigt_das_ergebnis():
    html = (Path(__file__).resolve().parent.parent / "slim" / "frontend" / "settings.html").read_text(encoding="utf-8")
    teil = html[html.index("async function triggerWarnung"):html.index("if (!t.angepasst) return;")]
    assert "t.unterschiede" in teil and "passt nicht mehr zu den Einstellungen" in teil
    assert 'id="trigger-schreiben"' in teil and "fehlt in Suite8" in teil
    assert "/api/trigger-schreiben" in html and "r.trigger" in html
    # ein angepasster Trigger wird nur nach Rueckfrage ersetzt
    assert 'data-ueberschreiben="1"' in html and "Der alte Trigger wird gesichert" in html
