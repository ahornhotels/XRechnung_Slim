"""
slim/api_slim/trigger_sql.py
----------------------------
Auch NACH dem Setup-Abschluss erreichbar: liefert das BLOCKSEND-Trigger-SQL
zum Kopieren an den DBA.

Hintergrund: der Wizard zeigt den Trigger einmal in Schritt 6, aber
viele Hotels brauchen das SQL spaeter nochmal (DBA war beim Setup
nicht erreichbar, Re-Deploy, andere Pattern-Konfig).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import BaseModel

from core.config_loader import CONFIG_DIR, load_json
from core.db_connector import get_connection
from modules.xrechnung_filter import typname
from slim.core_slim import audit_jsonl, trigger_state

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["trigger"])


def _python_to_oracle_regex(pattern: str) -> str:
    """Konvertiert Python-spezifische Regex-Syntax in Oracle-POSIX-Format.

    Oracle's REGEXP_LIKE versteht weder das Python-Named-Group-Format
    ``(?P<name>...)`` noch Non-Capturing-Groups ``(?:...)`` und matched
    dann gar nichts. Bei unseren Patterns sind beide nur fuer die
    Python-seitige Extraktion relevant - der Trigger braucht nur einen
    booleschen Match, normale Capture-Groups sind dafuer aequivalent.

    Konversion:
      ``(?P<zinv_number>\\d+)``            ->  ``(\\d+)``
      ``(?P<zinv_id>\\d+)``                ->  ``(\\d+)``
      ``(?:Ihre Rechnung|Invoice number)`` ->  ``(Ihre Rechnung|Invoice number)``
    """
    converted = re.sub(r"\(\?P<\w+>", "(", pattern)
    return converted.replace("(?:", "(")


def _einzeilig(text: str) -> str:
    """Fuer Kommentarzeilen im erzeugten SQL: Steuerzeichen (Zeilenumbruch!)
    werden zu Leerzeichen, sonst koennte ein eingestellter Wert die
    Kommentarzeile verlassen und als SQL ausgefuehrt werden."""
    return re.sub("[" + chr(0) + "-" + chr(31) + chr(127) + chr(0x85) + chr(0x2028) + chr(0x2029) + "]", " ", text or "")


def gruppen_nr(pattern: str, namen=("zinv_id", "zinv_number")):
    """(Name, Nummer) der benannten Gruppe im Muster, so wie Oracle sie nach
    der Umwandlung zaehlt - dort ist auch jedes ``(?:...)`` eine zaehlende
    Gruppe. None, wenn es keine solche Gruppe gibt, das Muster etwas enthaelt,
    das Oracle nicht kennt (``(?=``, ``(?i)`` ...), oder die Nummer ueber 9
    liegt (mehr kann REGEXP_SUBSTR nicht)."""
    nr, i, n, in_klasse = 0, 0, len(pattern or ""), False
    while i < n:
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if in_klasse:
            in_klasse = c != "]"
        elif c == "[":
            in_klasse = True
        elif c == "(":
            m = re.match(r"\(\?P<(\w+)>", pattern[i:])
            if not m and pattern[i + 1:i + 2] == "?" and pattern[i + 1:i + 3] != "?:":
                return None
            nr += 1
            if nr > 9:
                return None
            if m and m.group(1) in namen:
                return m.group(1), nr
        i += 1
    return None


def _rechnung_ausdruck(fn_pat: str, sub_pat: str):
    """SQL-Ausdruck fuer die ZINV_ID der Rechnung, gelesen aus Dateiname bzw.
    Betreff der Mail. None, wenn kein Muster die Rechnung benennt."""
    teile = []
    for spalte, pat in ((":NEW.WMAI_ATTACHMENT_FILE_NAME", fn_pat), (":NEW.WMAI_SUBJECT", sub_pat)):
        g = gruppen_nr(pat)
        if not g:
            continue
        safe = _python_to_oracle_regex(pat).replace("'", "''")
        wert = f"REGEXP_SUBSTR({spalte}, '{safe}', 1, 1, 'i', {g[1]})"
        # Rechnungsnummern koennen doppelt vorkommen: wie Slim die juengste nehmen.
        teile.append(f"TO_NUMBER({wert})" if g[0] == "zinv_id"
                     else f"(SELECT MAX(ZINV_ID) FROM ZINV WHERE ZINV_NUMBER = {wert})")
    if not teile:
        return None
    return teile[0] if len(teile) == 1 else f"NVL({teile[0]}, {teile[1]})"


FILTER_AUS = {"karteitypen": (), "nur_xml": "", "ohne_steuer": False, "umsatz_ohne_steuer": False}


def optionen(hotel: dict) -> dict:
    """Die Einstellungen, die ausser den Mustern im Trigger stehen."""
    hotel = hotel or {}
    typen = ()
    if hotel.get("trigger_karteitypen_pruefen") is True:
        typen = tuple(sorted({str(t).strip() for t in (hotel.get("xrechnung_karteitypen") or [])
                              if re.fullmatch(r"\d{1,6}", str(t).strip())}, key=int))
    code = hotel.get("xml_only_membership", "PDF")
    return {"karteitypen": typen,
            "nur_xml": code.strip() if isinstance(code, str) else "",
            "ohne_steuer": hotel.get("trigger_ohne_steuer_durchlassen") is True,
            "umsatz_ohne_steuer": hotel.get("trigger_umsatz_ohne_steuer_durchlassen") is True}


def _wert(text) -> str:
    """Ein Eintrag einer Kommaliste im Trigger: einzeilig, ohne Komma."""
    return _einzeilig(str(text)).replace(",", " ").strip()


def _mitgliedschaften(nur_xml: str) -> str:
    codes = ["DXR"]
    code = _wert(nur_xml or "").upper()
    if code and code not in codes:
        codes.append(code)
    return ",".join(codes)


def wirksam(fn_pat: str, sub_pat: str, karteitypen=(), nur_xml: str = "",
            ohne_steuer: bool = False, umsatz_ohne_steuer: bool = False) -> dict:
    """Was von den Optionen tatsaechlich im Trigger steht: Ohne Muster, das
    die Rechnung benennt, gibt es keinen Filter; die Mitgliedschaften zaehlen
    nur zusammen mit dem Karteityp."""
    typen = tuple(t for t in (_wert(x) for x in (karteitypen or ())) if t)
    if _rechnung_ausdruck(fn_pat, sub_pat) is None or not (typen or ohne_steuer or umsatz_ohne_steuer):
        return {"karteitypen": None, "mitgliedschaften": None, "ohne_steuer": False, "umsatz_ohne_steuer": False}
    return {"karteitypen": list(typen) or None,
            "mitgliedschaften": _mitgliedschaften(nur_xml) if typen else None,
            "ohne_steuer": bool(ohne_steuer), "umsatz_ohne_steuer": bool(umsatz_ohne_steuer)}


def build_block_trigger_sql(fn_pat: str, sub_pat: str, karteitypen=(), nur_xml: str = "",
                            ohne_steuer: bool = False, umsatz_ohne_steuer: bool = False) -> str:
    """Baut das vollstaendige BLOCKSEND-Trigger-SQL inkl. Idempotenz-Guard.

    Ohne Optionen sperrt der Trigger jede Rechnungsmail. Die Optionen lassen
    Mails durch, die keine XRechnung bekommen sollen:

    ``karteitypen``         Nur sperren, wenn eine Kartei der Rechnung
                            (Rechnungskartei, abweichender Rechnungsempfaenger
                            des Fensters) einen dieser Typen
                            (XCCA_INTERNALCATEGORY) hat, keinen Typ hat oder
                            die DXR- bzw. Nur-XML-Mitgliedschaft (``nur_xml``).
    ``ohne_steuer``         Nicht sperren, wenn die Steuerbuchungen der
                            Rechnung zusammen 0 ergeben.
    ``umsatz_ohne_steuer``  Nicht sperren, wenn die Rechnung eine
                            Umsatzbuchung ohne Steuerbuchung enthaelt.

    Im Zweifel wird gesperrt: Rechnung nicht gefunden oder Fehler in einer
    Abfrage = sperren, Slim entscheidet. Ohne Muster, das die Rechnung
    benennt, bleibt es beim Trigger ohne Filter.

    Gemeinsamer Generator fuer beide Endpunkte (Post-Setup ``trigger_sql.py``
    und Wizard ``setup_api.py``), damit das ausgespielte SQL identisch ist und
    nicht auseinanderdriftet.

    ``fn_pat`` / ``sub_pat`` sind die Python-Patterns aus ``hotel.json``; sie
    werden hier in Oracle-POSIX-Syntax umgewandelt (Named-Groups,
    Non-Capturing-Groups) und einfach-Quotes fuers Inline-SQL escaped.

    Idempotenz-Guard: der Trigger setzt ``BLOCKSEND`` nur, wenn an der Mail
    noch KEIN XRechnung-XML haengt. Das verhindert eine Re-Block-Endlosschleife,
    falls der Suite8-Mailspooler beim Versand zuerst ``WMAI_NO_OF_ATTEMPTS``
    erhoeht, waehrend ``WMAI_SENT`` noch 0 ist (der Betreff matcht dann
    weiterhin, aber das XML haengt bereits → kein erneuter Block).
    """
    fn_pat_ora = _python_to_oracle_regex(fn_pat)
    sub_pat_ora = _python_to_oracle_regex(sub_pat)

    safe_fn = fn_pat_ora.replace("'", "''")
    safe_sub = sub_pat_ora.replace("'", "''")

    if fn_pat and not sub_pat:
        check = (
            ":NEW.WMAI_ATTACHMENT_FILE_NAME IS NOT NULL\n"
            f"     AND REGEXP_LIKE(:NEW.WMAI_ATTACHMENT_FILE_NAME, '{safe_fn}', 'i')"
        )
    elif sub_pat and not fn_pat:
        check = (
            ":NEW.WMAI_SUBJECT IS NOT NULL\n"
            f"     AND REGEXP_LIKE(:NEW.WMAI_SUBJECT, '{safe_sub}', 'i')"
        )
    elif fn_pat and sub_pat:
        check = (
            "(\n"
            "        (:NEW.WMAI_ATTACHMENT_FILE_NAME IS NOT NULL\n"
            f"         AND REGEXP_LIKE(:NEW.WMAI_ATTACHMENT_FILE_NAME, '{safe_fn}', 'i'))\n"
            "     OR (:NEW.WMAI_SUBJECT IS NOT NULL\n"
            f"         AND REGEXP_LIKE(:NEW.WMAI_SUBJECT, '{safe_sub}', 'i'))\n"
            "   )"
        )
    else:
        check = (
            ":NEW.WMAI_ATTACHMENT_FILE_NAME IS NOT NULL\n"
            "     AND REGEXP_LIKE(:NEW.WMAI_ATTACHMENT_FILE_NAME, 'Folio.*\\.pdf$', 'i')"
        )

    kopf = f"""\
-- Suite8 XRechnung Slim - WMAI BLOCKSEND-Trigger
-- Bitte als V8LIVE oder Suite8-DBA EINMALIG ausfuehren.
-- Pattern aus aktueller hotel.json (Python-Named-Groups
-- in Oracle-POSIX-Syntax umgewandelt):
--   filename (Python): {_einzeilig(fn_pat) or '<leer>'}
--   subject  (Python): {_einzeilig(sub_pat) or '<leer>'}
--   filename (Oracle): {_einzeilig(fn_pat_ora) or '<leer>'}
--   subject  (Oracle): {_einzeilig(sub_pat_ora) or '<leer>'}
"""
    typen = [t for t in (_wert(x) for x in (karteitypen or ())) if t]
    gewuenscht = bool(typen or ohne_steuer or umsatz_ohne_steuer)
    rechnung = _rechnung_ausdruck(fn_pat, sub_pat) if gewuenscht else None
    if gewuenscht and rechnung is None:
        kopf += ("-- Filter im Trigger: eingestellt, aber kein Muster benennt die Rechnung -\n"
                 "-- der Trigger sperrt deshalb jede Rechnungsmail.\n")
    if rechnung is not None:
        bloecke = []
        if typen:
            kat = ("," + ",".join(typen) + ",").replace("'", "''")
            mit = ("," + _mitgliedschaften(nur_xml) + ",").replace("'", "''")
            kopf += (f"-- Filter Karteityp: gesperrt wird nur bei Typ {_einzeilig(', '.join(typen))}, ohne Typ\n"
                     f"--   oder mit Mitgliedschaft {_einzeilig(_mitgliedschaften(nur_xml))}.\n")
            bloecke.append(f"""\
            -- Karteityp: nur sperren, wenn eine Kartei der Rechnung
            -- (Rechnungskartei, abweichender Rechnungsempfaenger des
            -- Fensters) einen gewaehlten Typ, keinen Typ oder eine der
            -- Mitgliedschaften hat.
            SELECT COUNT(*),
                   NVL(SUM(CASE WHEN c.XCCA_INTERNALCATEGORY IS NULL
                                  OR INSTR('{kat}', ',' || TO_CHAR(c.XCCA_INTERNALCATEGORY) || ',') > 0
                                  OR EXISTS (SELECT 1 FROM XMNR m, XMTY t
                                              WHERE t.XMTY_ID = m.XMNR_XMTY_ID
                                                AND m.XMNR_XCMS_ID = x.XCMS_ID
                                                AND INSTR('{mit}', ',' || UPPER(t.XMTY_SHORTDESC) || ',') > 0)
                                THEN 1 ELSE 0 END), 0)
              INTO v_n, v_treffer
              FROM ZINV i, ZWIN w, XCMS x, XCCA c
             WHERE i.ZINV_ID = v_zinv
               AND w.ZWIN_ID(+) = i.ZINV_ZWIN_ID
               AND x.XCMS_ID IN (i.ZINV_XCMS_ID, w.ZWIN_INVOICE_TO_XCMS_ID)
               AND c.XCCA_ID(+) = x.XCMS_XCCA_ID;
            IF v_n > 0 AND v_treffer = 0 THEN
              v_sperren := 0;
            END IF;""")
        if ohne_steuer:
            kopf += "-- Filter Steuer: nicht gesperrt, wenn die Steuerbuchungen zusammen 0 ergeben.\n"
            bloecke.append("""\
            -- Steuer: nicht sperren, wenn die Steuerbuchungen der Rechnung
            -- zusammen 0 ergeben (oder es keine gibt).
            IF v_sperren = 1 THEN
              SELECT NVL(SUM(p.ZPOS_QUANTITY * p.ZPOS_UNITPRICE), 0) INTO v_n
                FROM ZPIL l, ZPOS p
               WHERE l.ZPIL_ZINV_ID = v_zinv
                 AND p.ZPOS_ID = l.ZPIL_ZPOS_ID
                 AND p.ZPOS_CDT = 2;
              IF v_n = 0 THEN
                v_sperren := 0;
              END IF;
            END IF;""")
        if umsatz_ohne_steuer:
            kopf += "-- Filter Umsatz ohne Steuer: nicht gesperrt bei Umsatzbuchung ohne Steuerbuchung.\n"
            bloecke.append("""\
            -- Umsatz ohne Steuer: nicht sperren, wenn eine Umsatzbuchung
            -- der Rechnung keine Steuerbuchung hat.
            IF v_sperren = 1 THEN
              SELECT COUNT(*) INTO v_n
                FROM ZPIL l, ZPOS p
               WHERE l.ZPIL_ZINV_ID = v_zinv
                 AND p.ZPOS_ID = l.ZPIL_ZPOS_ID
                 AND p.ZPOS_CDT = 1
                 AND NOT EXISTS (SELECT 1 FROM ZPOS s
                                  WHERE s.ZPOS_TAXLINK_ID = p.ZPOS_TAXLINK_ID
                                    AND s.ZPOS_CDT = 2);
              IF v_n > 0 THEN
                v_sperren := 0;
              END IF;
            END IF;""")
        filter_sql = "\n".join(bloecke)
        return kopf + f"""\
CREATE OR REPLACE TRIGGER WMAI_XRECHNUNG_BLOCK
BEFORE INSERT OR UPDATE OF WMAI_NO_OF_ATTEMPTS, WMAI_SENT
ON WMAI
FOR EACH ROW
DECLARE
  v_has_xml NUMBER := 0;
  v_zinv    NUMBER;
  v_n       NUMBER := 0;
  v_treffer NUMBER := 0;
  v_sperren NUMBER := 1;
BEGIN
  -- Robust gegen NULL: wenn WMAI_SENT NICHT explizit auf 1 steht,
  -- nehmen wir die Mail in den Block-Check. Das verhindert das stille
  -- Aussetzen, wenn Suite8 die Spalte beim INSERT mit NULL anlegt.
  IF NVL(:NEW.WMAI_SENT, 0) = 0 THEN
    IF {check} THEN
      -- Idempotenz-Guard: nicht erneut blocken, wenn bereits ein
      -- XRechnung-XML an der Mail haengt (schuetzt gegen Re-Block,
      -- falls der Mailspooler NO_OF_ATTEMPTS erhoeht waehrend SENT=0).
      SELECT COUNT(*) INTO v_has_xml
        FROM WMAA
       WHERE WMAA_WMAI_ID = :NEW.WMAI_ID
         AND LOWER(WMAA_FILENAME) LIKE '%.xml';
      IF v_has_xml = 0 THEN
        -- Filter aus den Einstellungen von Slim. Im Zweifel sperren:
        -- Findet der Trigger die Rechnung nicht oder scheitert eine
        -- Abfrage, bleibt die Mail gesperrt und Slim entscheidet.
        BEGIN
          SELECT {rechnung} INTO v_zinv FROM DUAL;
          SELECT COUNT(*) INTO v_n FROM ZINV WHERE ZINV_ID = v_zinv;
          IF v_n > 0 THEN
{filter_sql}
          END IF;
        EXCEPTION
          WHEN OTHERS THEN
            v_sperren := 1;
        END;
        IF v_sperren = 1 THEN
          :NEW.WMAI_BLOCKSEND := 1;
        END IF;
      END IF;
    END IF;
  END IF;
END;
/"""

    return kopf + f"""\
CREATE OR REPLACE TRIGGER WMAI_XRECHNUNG_BLOCK
BEFORE INSERT OR UPDATE OF WMAI_NO_OF_ATTEMPTS, WMAI_SENT
ON WMAI
FOR EACH ROW
DECLARE
  v_has_xml NUMBER := 0;
BEGIN
  -- Robust gegen NULL: wenn WMAI_SENT NICHT explizit auf 1 steht,
  -- nehmen wir die Mail in den Block-Check. Das verhindert das stille
  -- Aussetzen, wenn Suite8 die Spalte beim INSERT mit NULL anlegt.
  IF NVL(:NEW.WMAI_SENT, 0) = 0 THEN
    IF {check} THEN
      -- Idempotenz-Guard: nicht erneut blocken, wenn bereits ein
      -- XRechnung-XML an der Mail haengt (schuetzt gegen Re-Block,
      -- falls der Mailspooler NO_OF_ATTEMPTS erhoeht waehrend SENT=0).
      SELECT COUNT(*) INTO v_has_xml
        FROM WMAA
       WHERE WMAA_WMAI_ID = :NEW.WMAI_ID
         AND LOWER(WMAA_FILENAME) LIKE '%.xml';
      IF v_has_xml = 0 THEN
        :NEW.WMAI_BLOCKSEND := 1;
      END IF;
    END IF;
  END IF;
END;
/"""


# ─────────────────── Trigger in Suite8 gegen den Standard pruefen ───────────────────

def _zerlegen(sql: str) -> tuple[str, list]:
    """(Code ohne Kommentare, Textkonstanten). Die Konstanten stehen im Code
    als Platzhalter '?' - so veraendert ein Kommentarzeichen in einem Muster
    nichts, und Gross-/Kleinschreibung zaehlt nur dort, wo sie wirkt."""
    code, texte, i, n = [], [], 0, len(sql)
    while i < n:
        c, zwei = sql[i], sql[i:i + 2]
        if c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'" and sql[j + 1:j + 2] == "'":
                    j += 2
                    continue
                if sql[j] == "'":
                    break
                j += 1
            texte.append(sql[i + 1:j])
            code.append(" '?' ")
            i = j + 1
        elif zwei == "--":
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif zwei == "/*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            code.append(c)
            i += 1
    return "".join(code), texte


def _norm(sql: str) -> tuple[str, tuple]:
    code, texte = _zerlegen(sql or "")
    return re.sub(r"\s+", "", code).lower().rstrip("/"), tuple(texte)


def _standard_rumpf(fn_pat: str, sub_pat: str, **opt) -> str:
    sql = build_block_trigger_sql(fn_pat, sub_pat, **opt)
    return sql[sql.index("DECLARE"):]


def _tabellen(code: str) -> list:
    out = []
    for m in re.finditer(r"\bfrom\s+(.+?)(?=\bwhere\b|\bgroup\b|\border\b|;|\)|$)", code, re.S | re.I):
        for teil in m.group(1).split(","):
            name = (teil.split() or [""])[0].upper()
            if re.fullmatch(r"[A-Z][A-Z0-9_$#.]*", name) and name != "DUAL" and name not in out:
                out.append(name)
    return out


_PRUEFUNG_IM_STANDARD = re.compile(
    r"IF NVL\(:NEW\.WMAI_SENT, 0\) = 0 THEN\s+IF (.*?) THEN\s+-- Idempotenz", re.S)


def trigger_abweichungen(event: str, body: str, fn_pat: str, sub_pat: str, **opt) -> list:
    """Was am Trigger in Suite8 nicht zum Standard passt, als Klartext-Liste.
    Leer = entspricht dem Standard zu den eingestellten Mustern und Optionen."""
    standard = _standard_rumpf(fn_pat, sub_pat, **opt)
    if _norm(body) == _norm(standard) and set((event or "").upper().split()) - {"OR"} == {"INSERT", "UPDATE"}:
        return []
    out = []
    worte = set((event or "").upper().split()) - {"OR"}
    if worte and worte != {"INSERT", "UPDATE"}:
        out.append(f"Der Trigger läuft bei „{(event or '').upper()}“, der Standard bei INSERT OR UPDATE "
                   "(Anlegen der Mail und Änderung von Versuchszähler oder Gesendet-Kennzeichen).")

    code, _ = _zerlegen(body or "")
    # Massstab ist der Trigger ohne Filter: Er liest nur WMAA.
    tabellen = [t for t in _tabellen(code) if t != "WMAA"]
    if _norm(body)[0] == _norm(standard)[0] or _ohne_gruppennr(_norm(body)[0]) in {v[2] for v in _fassungen()}:
        tabellen = []                # Standard-Fassung von Slim, nur andere Muster/Optionen
    if tabellen:
        out.append("Der Trigger liest zusätzlich aus " + ", ".join(tabellen) + ". Der Standard prüft nur, "
                   "ob schon eine XML an der Mail hängt (WMAA). Der Trigger filtert also selbst, "
                   "welche Rechnungsmails gesperrt werden.")
    abfragen = len(re.findall(r"\bselect\b", code, re.I))
    if abfragen > 1 and not re.search(r"\bexception\b", code, re.I):
        out.append(f"Er enthält {abfragen} Abfragen ohne Fehlerbehandlung. Liefert eine davon keine oder "
                   "mehrere Zeilen, bricht Suite8 das Anlegen der Mail mit einem Oracle-Fehler ab.")
    m = _PRUEFUNG_IM_STANDARD.search(standard)
    if m:
        soll_code, soll_texte = _norm(m.group(1))
        ist_code, ist_texte = _norm(body)
        if soll_code not in ist_code or any(t not in ist_texte for t in soll_texte):
            out.append("Die Erkennung der Rechnungsmail im Trigger weicht von den in Slim eingestellten "
                       "Mustern ab. Sperrt der Trigger Mails, die Slim nicht als Rechnung erkennt, "
                       "bleiben sie hängen.")
    if not out:
        out.append("Der Text des Triggers weicht vom Standard ab.")
    return out


_FN, _SUB, _NX, _KAT = "@@DATEINAME@@", "@@BETREFF@@", "@@NURXML@@", "@@KARTEITYP@@"
_FN_ID, _FN_NR = _FN + "(?P<zinv_id>x)", _FN + "(?P<zinv_number>x)"
_SUB_NR = _SUB + "(?P<zinv_number>x)"


def _ohne_gruppennr(code: str) -> str:
    """Die Nummer der Gruppe in REGEXP_SUBSTR(..., 1, 1, 'i', n) haengt vom
    Muster ab und zaehlt beim Vergleich der Fassungen nicht."""
    return re.sub(r"(regexp_substr\([^()]*'\?',1,1,'\?',)\d\)", r"\1n)", code)


def _varianten():
    """Alle Fassungen des Standard-Triggers: (fn, sub, Optionen)."""
    for fn, sub in ((_FN, ""), ("", _SUB), (_FN, _SUB), ("", "")):
        yield fn, sub, dict(FILTER_AUS)
    for fn, sub in ((_FN_ID, ""), (_FN_NR, ""), ("", _SUB_NR), (_FN_ID, _SUB_NR), (_FN_NR, _SUB_NR),
                    (_FN_ID, _SUB), (_FN_NR, _SUB), (_FN, _SUB_NR)):
        for kat in ((_KAT,), ()):
            for steuer in (False, True):
                for umsatz in (False, True):
                    if kat or steuer or umsatz:
                        yield fn, sub, {"karteitypen": kat, "nur_xml": _NX,
                                        "ohne_steuer": steuer, "umsatz_ohne_steuer": umsatz}


_FASSUNGEN = None


def _fassungen() -> list:
    """Je Fassung: (fn, sub, Code ohne Gruppennummer, Textkonstanten, Optionen)."""
    global _FASSUNGEN
    if _FASSUNGEN is None:
        out = []
        for fn, sub, opt in _varianten():
            code, texte = _norm(_standard_rumpf(fn, sub, **opt))
            out.append((fn, sub, _ohne_gruppennr(code), texte, opt))
        _FASSUNGEN = out
    return _FASSUNGEN


def muster_im_trigger(event: str, body: str):
    """Ist der Trigger ein Standard-Trigger von Slim - gleich fuer welche
    Muster und Optionen -, liefert das, was in ihm steht (Muster in
    Oracle-Schreibweise): {"dateiname", "betreff", "karteitypen",
    "mitgliedschaften", "ohne_steuer", "umsatz_ohne_steuer"}; Muster,
    karteitypen (Liste) und mitgliedschaften ("DXR,PDF") je None, wenn nicht
    enthalten. Sonst None: Der Trigger wurde von Hand veraendert."""
    if set((event or "").upper().split()) - {"OR"} != {"INSERT", "UPDATE"}:
        return None
    ist_code, ist_texte = _norm(body)
    ist_code = _ohne_gruppennr(ist_code)
    for fn, sub, soll_code, soll_texte, opt in _fassungen():
        if soll_code != ist_code or len(soll_texte) != len(ist_texte):
            continue
        gefunden = {"dateiname": None, "betreff": None, "karteitypen": None, "mitgliedschaften": None,
                    "ohne_steuer": opt["ohne_steuer"], "umsatz_ohne_steuer": opt["umsatz_ohne_steuer"]}
        passt = True
        for soll, ist in zip(soll_texte, ist_texte):
            klar = ist.replace("''", "'")
            if soll.startswith(_FN) or soll.startswith(_SUB):
                feld = "dateiname" if soll.startswith(_FN) else "betreff"
                if gefunden[feld] not in (None, klar):      # Pruefung und Abfrage muessen dasselbe Muster haben
                    passt = False
                    break
                gefunden[feld] = klar
            elif _KAT in soll:
                if not re.fullmatch(r"(,[^,]+)+,", klar):
                    passt = False
                    break
                gefunden["karteitypen"] = klar.strip(",").split(",")
            elif _NX in soll:
                if not re.fullmatch(r",DXR(,[^,]+)?,", klar):
                    passt = False
                    break
                gefunden["mitgliedschaften"] = klar.strip(",")
            elif soll != ist:
                passt = False
                break
        if not passt:
            continue
        if not fn and not sub:          # Trigger ohne eingestelltes Muster: fester Vorgabewert
            gefunden["dateiname"] = "Folio.*\\.pdf$"
        return gefunden
    return None


def _muster_cfg(hotel: dict) -> tuple:
    return (hotel.get("suite8_recognize_filename_pattern", "") or "",
            hotel.get("suite8_recognize_subject_pattern", "") or "")


def _unterschiede(im: dict, soll: dict) -> list:
    """Zeilen fuer die Oberflaeche: was im Trigger steht und was eingestellt ist."""
    def typen(v):
        return ", ".join(typname(t) for t in v) if v else "alle (kein Filter)"

    def jn(v):
        return "ja" if v else "nein"
    zeilen = [("Erkennung im Betreff", im["betreff"] or "–", soll["betreff"] or "–"),
              ("Erkennung im Dateinamen", im["dateiname"] or "–", soll["dateiname"] or "–"),
              ("Angehaltene Karteitypen", typen(im["karteitypen"]), typen(soll["karteitypen"]))]
    if im["karteitypen"] or soll["karteitypen"]:
        zeilen.append(("Mitgliedschaften, die immer anhalten", im["mitgliedschaften"] or "–",
                       soll["mitgliedschaften"] or "–"))
    zeilen.append(("Rechnungen ohne Steuerbetrag nicht anhalten", jn(im["ohne_steuer"]), jn(soll["ohne_steuer"])))
    zeilen.append(("Rechnungen mit Umsatz ohne Steuerbuchung nicht anhalten",
                   jn(im["umsatz_ohne_steuer"]), jn(soll["umsatz_ohne_steuer"])))
    return [{"name": n, "im_trigger": a, "eingestellt": b, "gleich": a == b} for n, a, b in zeilen]


@router.get("/trigger-pruefung")
def get_trigger_pruefung() -> dict:
    """Liest den Trigger aus Suite8 (nur SELECT) und vergleicht ihn mit dem
    Standard zu den eingestellten Mustern und Optionen. angepasst: True/False,
    oder None, wenn der Trigger fehlt oder nicht lesbar ist. muster_veraltet:
    True, wenn es ein unveraenderter Trigger von Slim ist, aber mit anderen
    Mustern oder Optionen als den jetzt eingestellten."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    fn_pat, sub_pat = _muster_cfg(hotel)
    try:
        with get_connection() as conn:
            q = trigger_state.read_source(conn)
    except Exception as e:
        return {"state": "nicht_pruefbar", "angepasst": None, "muster_veraltet": None, "abweichungen": [],
                "quelltext": None, "error": str(e)[:500]}
    if not q.get("body"):
        return {"state": q["state"], "angepasst": None, "muster_veraltet": None, "abweichungen": [],
                "quelltext": None, "error": q.get("error")}
    opt = optionen(hotel)
    ab = trigger_abweichungen(q.get("event") or "", q["body"], fn_pat, sub_pat, **opt)
    im_trigger = muster_im_trigger(q.get("event") or "", q["body"]) if ab else None
    out = {"state": q["state"], "angepasst": bool(ab) and im_trigger is None,
           "muster_veraltet": im_trigger is not None, "abweichungen": ab,
           "quelltext": q["body"], "error": None}
    if im_trigger is not None:
        soll = {"dateiname": _python_to_oracle_regex(fn_pat) or None,
                "betreff": _python_to_oracle_regex(sub_pat) or None,
                **wirksam(fn_pat, sub_pat, **opt)}
        out["muster_im_trigger"] = {"dateiname": im_trigger["dateiname"], "betreff": im_trigger["betreff"]}
        out["muster_eingestellt"] = {"dateiname": soll["dateiname"], "betreff": soll["betreff"]}
        out["unterschiede"] = _unterschiede(im_trigger, soll)
    return out


def trigger_abgleichen(ueberschreiben: bool = False, actor: str = "?") -> dict:
    """Bringt den Trigger in Suite8 auf den Stand der Einstellungen.

    {"status", "meldung", ...} mit status:
      unveraendert   - Trigger entspricht schon den Einstellungen
      geschrieben    - Trigger neu angelegt bzw. ersetzt
      angepasst      - Trigger wurde von Hand veraendert und nicht angefasst
                       (nur mit ``ueberschreiben`` wird er ersetzt)
      nicht_pruefbar - Trigger nicht sichtbar bzw. Datenbank nicht erreichbar
      fehler         - Schreiben gescheitert; "sql" ist der Befehl fuer den DBA
    """
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    fn_pat, sub_pat = _muster_cfg(hotel)
    opt = optionen(hotel)
    sql = build_block_trigger_sql(fn_pat, sub_pat, **opt)
    rumpf = sql[sql.index("DECLARE"):]
    try:
        with get_connection() as conn:
            q = trigger_state.read_source(conn)
            if q["state"] not in ("aktiv", "inaktiv", "fehlt") or (q["state"] != "fehlt" and not q.get("body")):
                return {"status": "nicht_pruefbar", "sql": sql,
                        "meldung": "Der Trigger in Suite8 ist nicht prüfbar und wurde nicht geändert"
                                   + (f" ({q['error']})" if q.get("error") else "") + "."}
            if q.get("body"):
                if not trigger_abweichungen(q.get("event") or "", q["body"], fn_pat, sub_pat, **opt):
                    return {"status": "unveraendert", "meldung": "Der Trigger in Suite8 entspricht den Einstellungen."}
                if muster_im_trigger(q.get("event") or "", q["body"]) is None and not ueberschreiben:
                    return {"status": "angepasst",
                            "meldung": "Der Trigger in Suite8 wurde von Hand angepasst und deshalb nicht überschrieben."}
            res = trigger_state.write_trigger(conn, rumpf)
    except trigger_state.TriggerSchaltFehler as e:
        audit_jsonl.record_safe(DATA_DIR, "trigger_schreiben_fehler", details={"by": actor, "error": str(e)[:500]})
        return {"status": "fehler", "sql": sql, "grant_sql": getattr(e, "grant_sql", None),
                "meldung": f"Der Trigger konnte nicht geschrieben werden: {e}"}
    except Exception as e:
        logger.exception("Trigger nicht geschrieben")
        return {"status": "nicht_pruefbar", "sql": sql,
                "meldung": f"Der Trigger in Suite8 wurde nicht geändert: {str(e)[:300]}"}
    sicherung = None
    if res.get("vorher"):
        try:
            ordner = DATA_DIR / "trigger_sicherung"
            ordner.mkdir(parents=True, exist_ok=True)
            sicherung = ordner / f"WMAI_XRECHNUNG_BLOCK.{datetime.now().strftime('%Y%m%d-%H%M%S')}.sql"
            sicherung.write_text(res["vorher"].rstrip() + "\n/\n", encoding="utf-8")
        except OSError as e:
            logger.warning("Alter Trigger nicht gesichert: %s", e)
            sicherung = None
    audit_jsonl.record_safe(DATA_DIR, "trigger_geschrieben",
                            details={"by": actor, "zustand": res.get("state"), "ueberschrieben": bool(ueberschreiben),
                                     "sicherung": sicherung.name if sicherung else None,
                                     **{k: v for k, v in wirksam(fn_pat, sub_pat, **opt).items()}})
    zustand = "ausgeschaltet (XRechnung ist aus)" if res.get("state") == "inaktiv" else "aktiv"
    return {"status": "geschrieben", "zustand": res.get("state"),
            "sicherung": sicherung.name if sicherung else None,
            "meldung": f"Der Trigger in Suite8 wurde geschrieben und ist {zustand}."}


class Schreiben(BaseModel):
    ueberschreiben: bool = False


@router.post("/trigger-schreiben")
def post_trigger_schreiben(payload: Schreiben, request: Request) -> dict:
    """Schreibt den Trigger zu den aktuellen Einstellungen nach Suite8 (nur
    Rolle 'verwalten', siehe auth_api). Ein von Hand angepasster Trigger wird
    nur mit ``ueberschreiben`` ersetzt; der alte Stand wird gesichert."""
    return trigger_abgleichen(payload.ueberschreiben, getattr(request.state, "user", None) or "?")


@router.get("/trigger-sql")
def get_trigger_sql() -> dict:
    """Liefert das BLOCKSEND-Trigger-SQL basierend auf dem aktuell
    konfigurierten Pattern. Auch nach Setup-Abschluss erreichbar.

    Hat KEINE Auth (Slim-Konvention: bind 127.0.0.1).
    """
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    fn_pat, sub_pat = _muster_cfg(hotel)

    sql = build_block_trigger_sql(fn_pat, sub_pat, **optionen(hotel))
    return {
        "sql": sql,
        "has_filename_pattern": bool(fn_pat),
        "has_subject_pattern": bool(sub_pat),
        "filename_pattern": fn_pat,
        "subject_pattern": sub_pat,
    }
