"""
slim/api_slim/settings_api.py
-----------------------------
Einstellungen in der Oberflaeche (nur Rolle 'verwalten', siehe auth_api).

- GET  /api/settings              alle Abschnitte laut settings_schema
- PUT  /api/settings/{abschnitt}  pruefen, sichern, atomar schreiben, auditieren
- GET  /api/settings/seller       Verkaeuferdaten: Suite8-Wert und Abweichung
- PUT  /api/settings/seller       Abweichungen speichern (hotel.json seller_overrides)
- POST /api/settings/db-test      gespeicherte Datenbankverbindung testen
- POST /api/system/restart        Dienst neu starten (NSSM)

Geheimnisse (DB-Passwort, Update-Token) werden nie zurueckgegeben und
verschluesselt gespeichert; ein leerer Wert bedeutet 'unveraendert'.
"""
import json
from typing import Optional
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from core.config_loader import CONFIG_DIR
from core.crypto import encrypt, generate_key_file, load_key
from slim.core_slim import audit_jsonl
from slim.core_slim import settings_schema as schema

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

router = APIRouter(prefix="/api/settings", tags=["settings"])
system_router = APIRouter(prefix="/api/system", tags=["system"])
# Fuer jede angemeldete Rolle: nur Beschreibungen und Standardwerte, keine Werte
handbuch_router = APIRouter(prefix="/api/handbuch", tags=["handbuch"])

# Verkaeuferdaten, die die XML aus Suite8-WUSS bezieht (sql/invoice_header.sql)
SELLER_FIELDS = (
    ("supplierregistrationname", "UDEF_XRECHNUNG_FIRMIERUNG", "Rechtlicher Name (BT-27)"),
    ("suppliername", "Hotelid", "Handelsname (BT-28)"),
    ("supplierstreetname", "HotelAddress", "Strasse (BT-35)"),
    ("suppliercityname", "Hotelcity", "Ort (BT-37)"),
    ("supplierpostalzone", "Hotelzipcode", "PLZ (BT-38)"),
    ("supplieridentificationcode", "Hotelcountry", "Land (BT-40), ISO-Code mit 2 Buchstaben, z. B. DE"),
    ("suppliercompanyid", "HotelTaxNumber", "USt-IdNr. (BT-31)"),
    ("payeefinancialaccountid", "HotelbankIBAN", "IBAN (BT-84)"),
    ("payeefinancialaccountbic", "HotelbankBIC", "BIC (BT-86)"),
    ("payeefinancialaccountname", "UDEF_XRECHNUNG_FIRMIERUNG", "Kontoinhaber/Firmierung (BT-85)"),
    ("suppliercontacttelephone", "Hoteltel", "Telefon (BT-42)"),
    ("suppliercontactelectronicmail", "Hotelemail", "E-Mail (BT-43)"),
    # Ohne Suite8-Quelle (None): freiwillig, nur hier einzutragen. Leer = nicht in der XML.
    ("supplierlegalid", None, "Registernummer (BT-30), z. B. HRA 12345"),
    ("supplierlegalinfo", None, "Weitere rechtliche Angaben (BT-33), z. B. Sitz, Registergericht, Komplementär"),
)
# Höchstlänge je Feld; alle übrigen 300 Zeichen
_SELLER_MAX = {"supplierlegalinfo": 1000}


class Values(BaseModel):
    values: dict


def _path(name: str) -> Path:
    return Path(CONFIG_DIR) / name


def _load(name: str) -> dict:
    p = _path(name)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as e:
        raise HTTPException(500, f"{name} nicht lesbar: {e}")


_WRITE_LOCK = threading.RLock()   # Lesen-Aendern-Schreiben je Speichervorgang
_KEEP_BACKUPS = 20


def _iban(v):
    return None if v is None else str(v).replace(" ", "").strip()


def _write(name: str, data: dict) -> None:
    """Sicherung der alten Datei, dann atomar schreiben. Es bleiben die
    letzten _KEEP_BACKUPS Sicherungen je Datei (nach Datum, nicht Name)."""
    from core.config_loader import atomic_write_json
    p = _path(name)
    if p.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = p.with_name(f"{p.name}.{stamp}.sicherung")
        backup.write_bytes(p.read_bytes())
        old = sorted(p.parent.glob(f"{p.name}.*.sicherung"), key=lambda q: q.stat().st_mtime_ns)
        for extra in old[:-_KEEP_BACKUPS]:
            try:
                extra.unlink()
            except OSError:
                pass
    atomic_write_json(p, data)


def _key() -> bytes:
    key_path = _path("connection.key")
    if not key_path.exists():
        generate_key_file(key_path)
    return load_key(key_path)


def _actor(request: Request) -> str:
    return getattr(request.state, "user", None) or "?"


def _field_view(s: schema.Setting, data: dict) -> dict:
    view = {"key": s.key, "label": s.label, "help": s.help, "type": s.type,
            "restart": s.restart, "choices": list(s.choices), "info": s.info}
    if s.labels or s.choices_from:
        labels = dict(s.labels)
        if s.choices_from:              # Auswahl aus der Datenbank, ohne DB leer
            try:
                dyn = list(s.choices_from())
            except Exception as e:
                logger.warning("Auswahl fuer %s nicht lesbar: %s", s.key, e)
                dyn = []
            view["choices"] += [v for v, _ in dyn if v not in view["choices"]]
            labels.update(dyn)
        view["labels"] = labels
    if s.type == "secret":
        view["gesetzt"] = bool(data.get(s.key))
    else:
        view["value"] = data.get(s.key, s.default)
        if s.type == "multi":
            view["value"] = [str(v) for v in (view["value"] or [])]
            view["choices"] += [v for v in view["value"] if v not in view["choices"]]
    return view


@router.get("")
def get_settings(page: Optional[str] = None):
    files = {}
    out = []
    for sec in schema.SECTIONS:
        if page and sec.page != page:
            continue
        fields = []
        for s in sec.settings:
            data = files.setdefault(s.file, _load(s.file))
            fields.append(_field_view(s, data))
        out.append({"id": sec.id, "label": sec.label, "page": sec.page, "fields": fields})
    return {"sections": out}


@handbuch_router.get("/einstellungen")
def handbuch_einstellungen():
    """Alle Einstellungen fuer das Handbuch: Beschriftung, Erklaerung,
    Standardwert. Liest bewusst keine Konfigdatei - aktuelle Werte und
    Geheimnisse sieht nur die Rolle 'verwalten' auf den Einstellungsseiten."""
    out = []
    for sec in schema.SECTIONS:
        fields = [{"key": x.key, "label": x.label, "help": x.help, "type": x.type,
                   "restart": x.restart, "choices": list(x.choices), "info": x.info,
                   "minimum": x.minimum, "maximum": x.maximum,
                   "default": None if x.type == "secret" else x.default}
                  for x in sec.settings]
        out.append({"id": sec.id, "label": sec.label, "page": sec.page, "fields": fields})
    return {"sections": out}


# --- Verkaeuferdaten (vor /{section}, damit 'seller' nicht als Abschnitt gilt) ---

def _suite8_seller_values() -> dict:
    """Aktuelle WUSS-Werte (nur SELECT), so gelesen wie in invoice_header.sql:
    Name ohne Gross-/Kleinschreibung, Hauswerte (xcms 0) bevorzugt, Firmierung
    faellt auf Hotelid zurueck, IBAN ohne Leerzeichen. Ohne DB: leeres Dict."""
    try:
        from core.db_connector import get_connection
        names = sorted({w.upper() for _, w, _ in SELLER_FIELDS if w} | {"HOTELID"})
        with get_connection() as conn:
            cur = conn.cursor()
            binds = ",".join(f":n{i}" for i in range(len(names)))
            cur.execute(f"select wuss_name, wuss_value, wuss_xcms_id from wuss "
                        f"where upper(wuss_name) in ({binds})",
                        {f"n{i}": n for i, n in enumerate(names)})
            rows = cur.fetchall()
            land = _suite8_land(cur)
        # Wie invoice_header.sql: Hausdaten exakt benannt mit wuss_xcms_id=0;
        # IBAN/BIC exakt benannt ohne xcms-Filter; Firmierung ohne Gross-/
        # Kleinschreibung - existiert die Zeile, gilt ihr Wert (auch leer),
        # sonst Hotelid.
        def exact(name, xcms0=True):
            for n, v, x in rows:
                if n == name and (not xcms0 or (x or 0) == 0):
                    return v
            return None
        firm_rows = [v for n, v, _ in rows if str(n).upper() == "UDEF_XRECHNUNG_FIRMIERUNG"]
        firm = firm_rows[0] if firm_rows else exact("Hotelid", xcms0=False)
        out = {k: exact(w) for k, w, _ in SELLER_FIELDS if w}
        out["payeefinancialaccountid"] = _iban(exact("HotelbankIBAN", xcms0=False))
        out["payeefinancialaccountbic"] = exact("HotelbankBIC", xcms0=False)
        out["supplierregistrationname"] = firm
        out["supplieridentificationcode"] = land     # aufgeloester ISO-Code, nicht der Rohwert
        out["payeefinancialaccountname"] = firm or exact("Hotelid", xcms0=False)
        return out
    except Exception as e:
        logger.warning("Suite8-Verkaeuferdaten nicht lesbar: %s", e)
        return {}


def _suite8_land(cur) -> Optional[str]:
    """Hotel-Land so aufgeloest wie im Kopf-SQL (Spalte SupplierIdentificationCode
    aus sql/invoice_header.sql, damit Anzeige und Rechnung nie auseinanderlaufen)."""
    from modules.invoice_fetcher import SQL_DIR
    zeile = next((z for z in (SQL_DIR / "invoice_header.sql").read_text(encoding="utf-8").splitlines()
                  if z.rstrip().rstrip(",").endswith("SupplierIdentificationCode")), None)
    if not zeile:
        return None
    ausdruck = zeile.rstrip().rstrip(",")[: -len("SupplierIdentificationCode")]
    cur.execute(f"select {ausdruck} from dual")
    row = cur.fetchone()
    return row[0] if row else None


@router.get("/karteitypen")
def get_karteitypen() -> dict:
    """Kartei-Kategorien aus Suite8, bei jedem Aufruf neu gelesen (nur SELECT)."""
    from modules import xrechnung_filter
    return xrechnung_filter.karteitypen_liste()


@router.get("/seller")
def get_seller():
    suite8 = _suite8_seller_values()
    overrides = _load("hotel.json").get("seller_overrides") or {}
    return [{"key": k, "label": label, "wuss": w, "suite8": suite8.get(k) or "",
             "abweichend": overrides.get(k, ""), "nur_konfig": w is None} for k, w, label in SELLER_FIELDS]


@router.put("/seller")
def put_seller(payload: Values, request: Request):
    allowed = {k for k, _, _ in SELLER_FIELDS}
    unknown = set(payload.values) - allowed
    if unknown:
        raise HTTPException(422, {k: "unbekanntes Feld" for k in unknown})
    with _WRITE_LOCK:
        hotel = _load("hotel.json")
        current = dict(hotel.get("seller_overrides") or {})
        for k, v in payload.values.items():
            v = "" if v is None else str(v).strip()
            if k == "payeefinancialaccountid":
                v = _iban(v)                # wie das Kopf-SQL
            if k == "supplieridentificationcode":
                v = v.upper()
                if v and not re.fullmatch(r"[A-Z]{2}", v):
                    raise HTTPException(422, {k: "ISO-Ländercode mit 2 Buchstaben, z. B. DE"})
            grenze = _SELLER_MAX.get(k, 300)
            if len(v) > grenze:
                raise HTTPException(422, {k: f"höchstens {grenze} Zeichen"})
            if v:
                current[k] = v
            else:
                current.pop(k, None)
        hotel["seller_overrides"] = current
        _write("hotel.json", hotel)
    audit_jsonl.record_safe(DATA_DIR, "settings_changed",
                            details={"by": _actor(request), "file": "hotel.json",
                                     "keys": sorted(payload.values), "section": "seller"})
    return {"ok": True}


@router.post("/db-test")
def db_test():
    try:
        from core import db_connector
        db_connector.close_pool()          # alte Sitzungen sauber schliessen
        info = db_connector.test_connection()
        return {"ok": True, **info}
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}


@router.post("/ad-test")
def ad_test():
    """Kanal AHORN: gespeicherte Angaben zum Domänencontroller prüfen."""
    from slim.core_slim import ad_login
    try:
        return ad_login.verbindung_testen(ad_login.einstellungen())
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}


@router.put("/{section_id}")
def put_section(section_id: str, payload: Values, request: Request):
    # Pruefen und Schreiben unter einer Sperre: zwei gleichzeitige Speicher-
    # vorgaenge koennen sich weder ueberschreiben noch Regeln umgehen.
    with _WRITE_LOCK:
        return _put_section(section_id, payload, request)


def _put_section(section_id: str, payload: Values, request: Request):
    try:
        sec = schema.section(section_id)
    except KeyError:
        raise HTTPException(404, "Unbekannter Abschnitt")
    by_key = {s.key: s for s in sec.settings}
    errors, changes = {}, {}
    for key, value in payload.values.items():
        s = by_key.get(key)
        if s is None:
            errors[key] = "unbekannte Einstellung in diesem Abschnitt"
            continue
        if s.type == "secret":
            if value in (None, ""):
                continue          # leer = unveraendert
            if not isinstance(value, str) or len(value) > 500:
                errors[key] = "ungueltig"
                continue
            changes[key] = ("secret", value)
            continue
        try:
            changes[key] = ("plain", schema.coerce(s, value))
        except schema.SettingError as e:
            # Ein unveraenderter Altwert (z. B. aus dem Wizard) blockiert das
            # Speichern anderer Felder nicht.
            stored = _load(s.file).get(key)
            if stored is not None and str(stored).strip() == str(value or "").strip():
                continue
            errors[key] = str(e)
    # Neues Datenbankziel nur mit neu eingegebenem Passwort - sonst koennte ein
    # Verbindungstest das gespeicherte Passwort an einen fremden Server senden.
    if section_id == "datenbank" and "password" not in changes and not errors:
        stored = _load("connection.json")
        target = ("tns_alias", "username", "tns_admin", "oracle_client_lib_dir")
        def _norm(v):
            return "" if v is None else str(v).strip()
        if any(k in changes and _norm(changes[k][1]) != _norm(stored.get(k, by_key[k].default))
               for k in target):
            errors["password"] = "bei geaendertem Datenbankziel bitte das Passwort neu eingeben"
    # Mindestens ein Erkennungsmuster muss bleiben, sonst erkennt der Poller
    # keine Rechnungsmail mehr (gleiche Regel wie die Pattern-Seite).
    if section_id == "erkennung" and not errors:
        hotel = _load("hotel.json")
        def _eff(k):
            if k in changes:
                return changes[k][1]
            return hotel.get(k, by_key[k].default)
        if not (_eff("suite8_recognize_subject_pattern") or _eff("suite8_recognize_filename_pattern")):
            errors["suite8_recognize_subject_pattern"] = "mindestens ein Erkennungsmuster (Betreff oder Dateiname) noetig"
    if errors:
        raise HTTPException(422, errors)
    if not changes:
        return {"ok": True, "restart": False}
    with _WRITE_LOCK:
        trigger_vorher = _trigger_rumpf()
        files: dict[str, dict] = {}
        for key, (kind, value) in changes.items():
            s = by_key[key]
            data = files.setdefault(s.file, _load(s.file))
            data[key] = encrypt(value, _key()) if kind == "secret" else value
        for name, data in files.items():
            _write(name, data)
    restart = any(by_key[k].restart for k in changes)
    for name in files:
        audit_jsonl.record_safe(DATA_DIR, "settings_changed",
                                details={"by": _actor(request), "file": name, "section": section_id,
                                         "keys": sorted(k for k in changes if by_key[k].file == name)})
    out = {"ok": True, "restart": restart}
    # Hat sich etwas geaendert, das im Suite8-Trigger steht (Muster, Filter)?
    # Dann den Trigger sofort nachziehen. Ein von Hand angepasster Trigger
    # wird dabei nicht ueberschrieben.
    if "hotel.json" in files and trigger_vorher is not None and _trigger_rumpf() != trigger_vorher:
        try:
            from slim.api_slim import trigger_sql
            out["trigger"] = trigger_sql.trigger_abgleichen(False, _actor(request))
        except Exception as e:      # Einstellungen sind gespeichert - das Ergebnis nur melden
            logger.exception("Trigger nach dem Speichern nicht abgeglichen")
            out["trigger"] = {"status": "fehler", "meldung": f"Der Trigger wurde nicht geschrieben: {str(e)[:300]}"}
    return out


def _trigger_rumpf() -> Optional[str]:
    """Rumpf des Triggers zu den gespeicherten Einstellungen; None, wenn nicht ermittelbar."""
    try:
        from slim.api_slim import trigger_sql
        hotel = _load("hotel.json")
        sql = trigger_sql.build_block_trigger_sql(*trigger_sql._muster_cfg(hotel), **trigger_sql.optionen(hotel))
        return sql[sql.index("DECLARE"):]
    except Exception:
        return None


def _restart_service() -> None:
    from slim.core_slim import updater
    updater.restart_service_detached()


@system_router.post("/restart")
def restart(request: Request):
    audit_jsonl.record_safe(DATA_DIR, "service_restart", details={"by": _actor(request)})
    _restart_service()
    return {"ok": True}
