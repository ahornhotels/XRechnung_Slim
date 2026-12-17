"""
modules/invoice_fetcher.py
--------------------------
Laedt Rechnungs-Rohdaten aus Suite8 via Inline-SQL-Templates.
Joint Header/Lines/Tax/Totals zu einer einheitlichen Python-Datenstruktur.

Datenstruktur:
{
    "zinv_id": int,
    "header": {col_lowercase: value, ...},   # aus invoice_header.sql + Totals gemerged
    "lines":  [{col: val, ...}, ...],         # aus invoice_lines.sql
    "tax_breakdown": [{col: val, ...}, ...],  # aus invoice_tax.sql
    "totals": {col: val, ...},                # aus invoice_totals.sql
}
"""
import logging
import re
from pathlib import Path
from typing import Optional

from core.db_connector import get_connection
from core.config_loader import load_json, CONFIG_DIR
from modules import invoice_enrich

logger = logging.getLogger(__name__)
SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


def _default_currency() -> str:
    """Liefert die Default-Waehrung aus config/hotel.json (Default 'EUR')."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    return (hotel.get("currency") or "EUR").upper()


def _seller_contact_defaults() -> dict:
    """Optionale Overrides aus config/hotel.json fuer den Seller-Contact (BR-DE-5).
    Werden nur verwendet wenn WUSS-Felder leer sind.
    Felder: seller_contact_name, seller_contact_phone, seller_contact_email
    """
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    return {
        "name":  hotel.get("seller_contact_name"),
        "phone": hotel.get("seller_contact_phone"),
        "email": hotel.get("seller_contact_email"),
    }




_SELLER_OVERRIDE_KEYS = frozenset({
    "supplierregistrationname", "suppliername", "supplierstreetname", "suppliercityname", "supplierpostalzone",
    "supplieridentificationcode",
    "suppliercompanyid", "payeefinancialaccountid", "payeefinancialaccountbic",
    "payeefinancialaccountname", "suppliercontacttelephone", "suppliercontactelectronicmail",
    # BT-30 / BT-33: keine Suite8-Quelle, nur aus der Konfiguration
    "supplierlegalid", "supplierlegalinfo",
})


def _apply_seller_overrides(header: dict) -> None:
    """Abweichende Verkaeuferdaten aus der Oberflaeche (hotel.json
    'seller_overrides') haben Vorrang vor den Suite8-WUSS-Werten. Leere Werte
    bedeuten: Suite8 gilt. Geschrieben wird nie nach Suite8."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    overrides = hotel.get("seller_overrides") or {}
    if not isinstance(overrides, dict):
        return
    for k, v in overrides.items():
        if k in _SELLER_OVERRIDE_KEYS and v is not None and str(v).strip():
            v = str(v).strip()
            if k == "payeefinancialaccountid":
                v = v.replace(" ", "")          # wie Kopf-SQL
            elif k == "supplieridentificationcode":
                v = v.upper()                   # ISO-Laendercode (BT-40)
            header[k] = v


def _gastzeile_template() -> str:
    """Vorlage der Gastzeile aus config/hotel.json ('gastzeile'). Fehlt der
    Schluessel: Standard. Ein leerer String bedeutet 'keine Gastzeile'."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    if "gastzeile" not in hotel:
        return invoice_enrich.GASTZEILE_STANDARD
    value = hotel.get("gastzeile")
    return value if isinstance(value, str) else ""  # null/false/0 = aus


def _guest_info_available() -> bool:
    """Ohne ZPOS_ORIGINATED_YRES_ID waere die Herkunft die Folio-Reservierung:
    ein Gruppen-Master saehe dann wie EIN Gast aus. Dann keine Gastangaben."""
    return "ZPOS_ORIGINATED_YRES_ID" not in _missing_line_columns




def _auslagen_artikel() -> list[str]:
    """ZDCO-Kurznamen, die ohne Steuerbuchung als Auslage (Z 0 %) gelten
    (hotel.json 'auslagen_artikel', Standard AUS und DUR)."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    value = hotel.get("auslagen_artikel")
    if value is None:
        return list(invoice_enrich.AUSLAGEN_ARTIKEL_STANDARD)
    if isinstance(value, str):  # "AUS, DUR" ist auch erlaubt
        value = value.split(",")
    if not isinstance(value, list):
        logger.warning("hotel.json 'auslagen_artikel' ist weder Liste noch Text - keine Freigabe")
        return []
    return [str(v).strip() for v in value if str(v).strip()]



def _positionen_zusammenfassen() -> bool:
    """hotel.json 'positionen_zusammenfassen' (Standard an)."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    value = hotel.get("positionen_zusammenfassen", True)
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    if str(value).strip().lower() in ("0", "false", "nein", "no", "aus", "off"):
        return False
    if str(value).strip().lower() in ("1", "true", "ja", "yes", "an", "on"):
        return True
    logger.warning("hotel.json 'positionen_zusammenfassen'=%r unklar - zusammenfassen bleibt an", value)
    return True


def _rundungsausgleich() -> str:
    """hotel.json 'rundungsausgleich': aus | position | abschlag (Standard
    abschlag - die XRechnung muss fuer den Empfaenger auf den Cent stimmen;
    nur ein ausdrueckliches "aus" schaltet ab), siehe
    xml_builder._apply_rundungsausgleich."""
    from modules.xml_builder import RUNDUNGSAUSGLEICH_MODI
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    value = hotel.get("rundungsausgleich")
    if value is None:
        return "abschlag"
    mode = str(value).strip().lower() if isinstance(value, str) else ""
    if mode not in RUNDUNGSAUSGLEICH_MODI:
        logger.warning("hotel.json 'rundungsausgleich'=%r unbekannt - Standard abschlag", value)
        return "abschlag"
    return mode


def _bt10_freitexte() -> list[int]:
    """hotel.json 'bt10_freitext1'..'bt10_freitext4' (nur echtes true zaehlt):
    eingeschaltete Freitexte als Ersatz fuer BT-10, aufsteigend."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    return [n for n in (1, 2, 3, 4) if hotel.get(f"bt10_freitext{n}") is True]


# Eigene kleine Abfrage statt invoice_header.sql: SQL-Overrides der Haeuser
# wuerden eine Aenderung am Kopf-SQL sonst still ueberschatten.
_BT10_SQL = """
select (select max(xmnr_value) from xmnr, xmty
         where xmnr_xmty_id = xmty_id and xmty_shortdesc = 'DXR'
           and xmnr_xcms_id = zwin_invoice_to_xcms_id) dxr,
       zwin_freetext1, zwin_freetext2, zwin_freetext3, zwin_freetext4
  from zinv, zwin
 where zinv_zwin_id = zwin_id and zinv_id = :zinv_id
"""


def _buyer_reference_aus_freitext(cur, zinv_id: int, aktiv: list[int]) -> Optional[str]:
    """BT-10 aus dem Rechnungsfenster: der erste gefuellte eingeschaltete
    Freitext 1 -> 4 hat Vorrang vor der DXR-Mitgliedschaft. Ist keiner
    gefuellt: None, der Kopf (DXR, sonst Profilname) bleibt."""
    if not aktiv:
        return None
    try:
        cur.execute(_BT10_SQL, {"zinv_id": zinv_id})
        row = cur.fetchone()
    except Exception as e:
        logger.warning("BT-10-Freitexte nicht lesbar (zinv_id=%s): %s", zinv_id, e)
        return None
    if not row:
        return None
    for n in aktiv:
        value = str(row[n] or "").strip()
        if value:
            return value
    return None


# --- USt-IdNr. des Rechnungsempfaengers (BT-48) aus der Mitgliedschaft VAT ---
# Gepflegt wie die Leitweg-ID (DXR): Mitgliedschaftstyp mit Kurzbezeichnung
# VAT am Profil des Rechnungsempfaengers, die Nummer ist die USt-IdNr.
# Eigene Abfrage statt invoice_header.sql, siehe _BT10_SQL.
_BT48_SQL = """
select max(xmnr_value)
  from zinv, zwin, xmnr, xmty
 where zinv_id = :zinv_id
   and zinv_zwin_id = zwin_id
   and xmnr_xmty_id = xmty_id
   and upper(xmty_shortdesc) = upper(:code)
   and xmnr_xcms_id = nvl(zwin_invoice_to_xcms_id, zinv_xcms_id)
"""


def _kaeufer_ustid(cur, zinv_id: int) -> Optional[str]:
    """BT-48. Der Wert wird nur am Rand getrimmt und sonst so uebernommen, wie
    er in Suite8 steht; ein falsch gepflegter Wert wird vom invoice_validator
    gemeldet, nicht berichtigt. Keine Mitgliedschaft oder Datenbankfehler: None."""
    try:
        cur.execute(_BT48_SQL, {"zinv_id": zinv_id, "code": "VAT"})
        row = cur.fetchone()
    except Exception as e:
        logger.warning("BT-48 (Mitgliedschaft VAT) nicht lesbar (zinv_id=%s): %s", zinv_id, e)
        return None
    return (str(row[0] or "").strip() or None) if row else None


# --- Zahlungen auf der Rechnung (fuer den Text in BT-20) ---------------------
# Je Buchungstag und Zahlart eine Summe; Stornopaare heben sich dabei auf.
# Debitor (ZDCO_PAYM_TYPE 2) ist keine Zahlung, sondern der offene Betrag.
# Auslagen (PAIDOUT 1) sind Positionen. Eigene Abfrage, siehe _BT10_SQL.
_ZAHLUNGEN_SQL = """
select to_char(trunc(z.zpos_postdate), 'YYYY-MM-DD'),
       max(d.zdco_longdesc),
       sum(round(z.zpos_unitprice * z.zpos_quantity, 2))
  from zpil p, zpos z, zdco d
 where p.zpil_zinv_id = :zinv_id
   and z.zpos_id = p.zpil_zpos_id
   and d.zdco_id = z.zpos_zdco_id
   and z.zpos_cdt = 5
   and nvl(z.zpos_paidout, 0) <> 1
   and nvl(z.zpos_zall_id, 0) = 0
   and nvl(z.zpos_hidden, 0) = 0
   and z.zpos_id = z.zpos_internalsplit_zpos_id
   and nvl(d.zdco_paym_type, 0) <> 2
 group by trunc(z.zpos_postdate), z.zpos_zdco_id
having sum(round(z.zpos_unitprice * z.zpos_quantity, 2)) <> 0
 order by 1, 2
"""


def _zahlungen(cur, zinv_id: int) -> list[dict]:
    """Zahlungen der Rechnung als [{datum, zahlart, betrag}]. Bei einem
    Datenbankfehler leer - dann entfaellt nur der Text in BT-20."""
    try:
        cur.execute(_ZAHLUNGEN_SQL, {"zinv_id": zinv_id})
        rows = cur.fetchall()
    except Exception as e:
        logger.warning("BT-20 (Zahlungen) nicht lesbar (zinv_id=%s): %s", zinv_id, e)
        return []
    return [{"datum": str(d or "")[:10], "zahlart": str(z or "").strip(), "betrag": f"{float(b or 0):.2f}"}
            for d, z, b in rows]


# --- Bestellnummer des Kaeufers (BT-13) aus einem waehlbaren Suite8-Feld -----
# Der Installer waehlt unter Konfiguration XRechnung -> Bestellnummer (BT-13)
# ein Feld der Reservierung (YRES) oder ihrer Zusatzfelder (YRCF), z. B. die
# Voucher-Nummer eines Reiseveranstalters. Gespeichert als "TABELLE.SPALTE",
# leer = aus.
# Kanal AHORN: Die Voucher-Nummer der Reservierung ist vorbelegt.
BT13_FELD_STANDARD = "YRCF.YRCF_VOUCHERNO"

# Tabelle -> Spalte, die auf die Reservierung zeigt
_BT13_TABELLEN = {"YRES": "YRES_ID", "YRCF": "YRCF_YRES_ID"}
_BT13_SPALTE = re.compile(r"[A-Z][A-Z0-9_]{0,29}")
_BT13_TYPEN = {"VARCHAR2": "Text", "NVARCHAR2": "Text", "CHAR": "Text", "NUMBER": "Zahl"}


def bt13_feld_pruefen(wert) -> Optional[tuple[str, str]]:
    """'TABELLE.SPALTE' -> (Tabelle, Spalte). None fuer leer. ValueError, wenn
    es keine der erlaubten Tabellen oder kein sauberer Spaltenname ist - der
    Wert landet im SQL, deshalb gilt hier eine feste Positivliste."""
    if wert is None or wert == "":
        return None
    tabelle, _, spalte = str(wert).partition(".")
    if tabelle not in _BT13_TABELLEN or not _BT13_SPALTE.fullmatch(spalte):
        raise ValueError("erwartet wird ein Feld der Tabellen YRES oder YRCF, z. B. YRCF.YRCF_VOUCHERNO")
    return tabelle, spalte


def _bt13_feld() -> Optional[tuple[str, str]]:
    """Gewaehltes Feld aus hotel.json 'bt13_feld'; None = kein BT-13. Ein
    ungueltiger Eintrag (von Hand geaendert) gilt als aus."""
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    wert = hotel.get("bt13_feld", BT13_FELD_STANDARD)
    if not isinstance(wert, str):
        return None
    try:
        return bt13_feld_pruefen(wert.strip().upper())
    except ValueError:
        logger.warning("bt13_feld %r ist kein Feld aus YRES/YRCF - BT-13 bleibt leer", wert)
        return None


def bt13_feldauswahl() -> list[tuple[str, str]]:
    """Text- und Zahlenfelder von YRES und YRCF, so wie sie diese Suite8 gerade
    hat: [(Wert, Beschriftung)]. Nur SELECT auf den Datenkatalog. Ohne
    Datenbank eine leere Liste."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "select table_name, column_name, data_type, data_length from user_tab_columns "
                "where table_name in ('YRES', 'YRCF') order by table_name, column_name")
            rows = cur.fetchall()
    except Exception as e:
        logger.warning("Felder fuer BT-13 nicht lesbar: %s", e)
        return []
    out = []
    for tabelle, spalte, typ, laenge in rows:
        art = _BT13_TYPEN.get(str(typ))
        if not art or tabelle not in _BT13_TABELLEN or not _BT13_SPALTE.fullmatch(str(spalte)):
            continue
        out.append((f"{tabelle}.{spalte}", f"{tabelle}.{spalte} – {art}" + (f" ({laenge})" if art == "Text" else "")))
    return sorted(out)


# Der Weg von der Rechnung zur Reservierung laeuft ueber die Buchungen
# (ZPIL -> ZPOS_ORIGINATED_YRES_ID), damit eine Sammelrechnung alle
# Reservierungen erfasst.
_BT13_SQL = """
select distinct c.{spalte}
  from zpil p, zpos z, {tabelle} c
 where p.zpil_zinv_id = :zinv_id
   and z.zpos_id = p.zpil_zpos_id
   and z.zpos_cdt = 1
   and c.{schluessel} = z.zpos_originated_yres_id
   and c.{spalte} is not null
"""


def _bt13_text(wert) -> str:
    if wert is None:
        return ""
    if isinstance(wert, float) and wert.is_integer():
        wert = int(wert)
    return str(wert).strip()


def _bt13_werte(cur, zinv_id: int, tabelle: str, spalte: str) -> Optional[str]:
    """Werte des Feldes fuer alle Reservierungen der Rechnung, ohne Doppelte,
    sortiert und durch Komma getrennt. None, wenn es keine gibt.

    Fehlt Tabelle oder Spalte in dieser Suite8, bleibt die Rechnung ohne
    BT-13, statt zu haengen. Andere Datenbankfehler werden gemeldet."""
    if bt13_feld_pruefen(f"{tabelle}.{spalte}") is None:
        raise ValueError("kein Feld angegeben")
    sql = _BT13_SQL.format(tabelle=tabelle, spalte=spalte, schluessel=_BT13_TABELLEN[tabelle])
    try:
        cur.execute(sql, {"zinv_id": zinv_id})
        rows = cur.fetchall()
    except Exception as e:
        msg = str(e).upper()
        if "ORA-00904" in msg or "ORA-00942" in msg:
            logger.warning("BT-13-Feld %s.%s nicht lesbar (zinv_id=%s): %s", tabelle, spalte, zinv_id, e)
            return None
        raise
    werte = sorted({t for t in (_bt13_text(r[0]) for r in rows) if t})
    return ", ".join(werte) or None


_warned_xml_only_query = False
_XML_ONLY_SQL = """
select 1 from zinv, zwin, xmnr, xmty
 where zinv_id = :zinv_id
   and zinv_zwin_id = zwin_id
   and xmnr_xmty_id = xmty_id
   and upper(xmty_shortdesc)=upper(:code)
   and xmnr_xcms_id = nvl(zwin_invoice_to_xcms_id, zinv_xcms_id)
   and rownum = 1
"""


def _hat_kaeuferreferenz_mitgliedschaft(cur, zinv_id: int) -> bool:
    """Hat der Rechnungsempfaenger die DXR-Mitgliedschaft (Leitweg-ID bzw.
    Kaeuferreferenz)? Dann will er die XRechnung - der Filter nach Karteityp
    und Mindestbetrag (xrechnung_filter) greift nicht. Datenbankfehler = nein."""
    try:
        cur.execute(_XML_ONLY_SQL, {"zinv_id": zinv_id, "code": "DXR"})
        return bool(cur.fetchone())
    except Exception as e:
        logger.warning("DXR-Mitgliedschaft fuer ZINV %s nicht pruefbar: %s", zinv_id, e)
        return False


def _xml_only_reason(cur, zinv_id: int) -> Optional[str]:
    """Nur-XML-Versand? 'global' (hotel.json xml_only_all), 'membership'
    (Rechnungsempfaenger hat das Membership mit Kurzbezeichnung
    xml_only_membership, Standard 'PDF') oder None (PDF und XML wie bisher).
    Ein DB-Fehler fuehrt zu None: lieber PDF mitsenden als blockieren."""
    global _warned_xml_only_query
    hotel = load_json(CONFIG_DIR / "hotel.json", default={}) or {}
    if hotel.get("xml_only_all") is True:
        return "global"
    code = hotel.get("xml_only_membership", "PDF")
    if not isinstance(code, str) or not code.strip():
        return None
    try:
        cur.execute(_XML_ONLY_SQL, {"zinv_id": zinv_id, "code": code.strip()})
        return "membership" if cur.fetchone() else None
    except Exception as e:
        # Fehlende Tabelle/Spalte: einmal warnen. Alles andere (Netz, Rechte)
        # jedes Mal, sonst bliebe ein XML-only-Kunde unbemerkt mit PDF.
        structural = any(c in str(e) for c in ("ORA-00942", "ORA-00904"))
        if not structural or not _warned_xml_only_query:
            if structural:
                _warned_xml_only_query = True
            logger.warning("Nur-XML-Pruefung (Membership %s) fuer ZINV %s nicht moeglich - "
                           "PDF wird mitgesendet (%s)", code, zinv_id, e)
        return None


# Marker, die im aktuellen Repo-Template vorkommen. Fehlen sie in einem
# Operator-Override, ist der Override vor den zugehoerigen Fixes gespeichert
# worden und ueberschattet sie still — bei Aenderung der Templates pflegen.
_EXPECTED_OVERRIDE_MARKERS = {
    "invoice_header.sql": ("PaymentRefComment", "xadr_primary", "CustomerAdrStreet2", "xcou_iso3"),
    "invoice_tax.sql": ("ClassifiedTaxCategoryZtcdId", "decode(z.zpos_cdt,5,-1,1)"),
    "invoice_totals.sql": ("LineExtensionAmountVat_number", "decode(z.zpos_cdt,5,-1,1)"),
    "invoice_lines.sql": ("DepositZinvId", "OriginYresId", "decode(z.zpos_cdt,5,-1,1)", "ItemShortDesc", "GrossUnitPrice"),
}
_warned_stale_overrides: set[str] = set()


def _stale_override_markers(name: str, sql_text: str) -> list[str]:
    """Erwartete Marker, die im Override-SQL fehlen (Hinweis auf einen
    veralteten Override, der neuere Repo-Fixes ueberschattet)."""
    return [m for m in _EXPECTED_OVERRIDE_MARKERS.get(name, ()) if m not in sql_text]


def _read_sql(name: str) -> str:
    """Liest ein SQL-Template. Bevorzugt einen Operator-Override unter
    ``<data_dir>/sql_overrides/<name>`` — wenn vorhanden, sonst die Repo-
    Vorlage in ``sql/``.

    Der ``data_dir`` wird relativ zu ``CONFIG_DIR`` ermittelt: das ist
    das selbe Pfad-Schema, das Slim und Big-App ohnehin nutzen
    (``slim/data`` neben ``slim/config`` bzw. ``data`` neben ``config``).
    """
    override = (CONFIG_DIR.parent / "data" / "sql_overrides" / name)
    if override.exists():
        try:
            content = override.read_text(encoding="utf-8")
            if content.strip():
                missing = _stale_override_markers(name, content)
                if missing and name not in _warned_stale_overrides:
                    _warned_stale_overrides.add(name)
                    logger.warning(
                        "SQL-Override %s wirkt veraltet — fehlende Marker: %s. Er "
                        "ueberschattet neuere Repo-Fixes; im SQL-Editor neu "
                        "speichern oder loeschen.", name, ", ".join(missing))
                return content
        except OSError:
            logger.exception("SQL-Override nicht lesbar: %s — fallback auf Repo", override)
    return (SQL_DIR / name).read_text(encoding="utf-8")


def _rows_to_dicts(cursor) -> list[dict]:
    """Konvertiert Oracle-Cursor-Resultset zu Liste von Dicts mit lowercase Keys."""
    if cursor.description is None:
        return []
    cols = [c[0].lower() for c in cursor.description]
    rows = cursor.fetchall()
    result = []
    for row in rows:
        d = {}
        for col, val in zip(cols, row):
            # Oracle LOB-Typen lesen falls noetig
            if hasattr(val, "read"):
                val = val.read()
            d[col] = val
        result.append(d)
    return result


# Optionale ZPOS-Spalten, die aeltere Suite8-Versionen evtl. nicht kennen.
# Fehlt eine (ORA-00904), laeuft die Positions-SQL ohne sie weiter (Spalte ->
# NULL), statt fuer ALLE Rechnungen zu scheitern. Merkt sich das pro Prozess.
_OPTIONAL_LINE_COLUMNS: tuple[str, ...] = (
    "ZPOS_DEPOSIT_ZINV_ID",
    "ZPOS_ORIGINATED_YRES_ID",
    "ZPOS_ORIGINATED_XCMS_ID",
    "ZPOS_ORIGINATED_ZFAC_ID",
)
_missing_line_columns: set[str] = set()


def _lines_sql_without(sql: str, columns: set[str]) -> str:
    for col in tuple(columns):  # Schnappschuss: Set kann parallel wachsen
        sql = re.sub(rf"z\.{col}\b", "to_number(null)", sql, flags=re.IGNORECASE)
    return sql


def _fetch_lines(cur, zinv_id: int) -> list[dict]:
    base = _read_sql("invoice_lines.sql")
    for _ in range(len(_OPTIONAL_LINE_COLUMNS) + 1):
        try:
            cur.execute(_lines_sql_without(base, _missing_line_columns), {"zinv_id": zinv_id})
            return _rows_to_dicts(cur)
        except Exception as e:
            msg = str(e).upper()
            col = next((c for c in _OPTIONAL_LINE_COLUMNS
                        if c in msg and c not in _missing_line_columns), None)
            if col is None:
                raise
            _missing_line_columns.add(col)
            logger.warning("Spalte ZPOS.%s fehlt in dieser Suite8-Version - "
                           "Positionen ohne diese Angabe (%s)", col, e)
    raise RuntimeError("invoice_lines.sql: Rueckfall ohne optionale Spalten erschoepft")


def is_deposit_line(line: dict) -> bool:
    """True fuer die Anzahlungsabbuchung beim Check-in: Position mit Verweis
    auf die Anzahlungsrechnung (ZPOS_DEPOSIT_ZINV_ID)."""
    try:
        return int(line.get("depositzinvid") or 0) > 0
    except (TypeError, ValueError):
        return False


def apply_deposit_refund(invoice: dict) -> dict:
    """Rueckbuchung einer Anzahlung -> Gutschrift zur Anzahlungsrechnung.

    Wird eine Anzahlung storniert und erstattet, bucht Suite8 das negative
    Paar aus Anzahlungsartikel und Steuer mit Verweis auf die
    Anzahlungsrechnung (wie beim Check-in), aber ohne jede Leistung, und
    checkt auf Debitor aus. Ein Abschlag ist das nicht - es gibt nichts,
    wovon abzuziehen waere. Es ist die Korrektur der Anzahlungsrechnung.

    Erkannt wird nur der eindeutige Fall: ausschliesslich negative
    Anzahlungszeilen, jede mit Nummer und Datum ihrer Anzahlungsrechnung,
    kein VOID-Storno. Dann verlieren die Zeilen ihre Kennzeichnung als
    Anzahlungsabbuchung (sie sind jetzt die Positionen der Gutschrift), jede
    Position nennt ihre Anzahlungsrechnung, und die Gutschrift bekommt je
    Anzahlungsrechnung einen Bezug (BG-3) - auch mehrere. Alles andere
    bleibt, wie es ist, und wird vom Validator geblockt.

    Der Empfaenger wird nicht mit dem der Anzahlungsrechnung verglichen
    (Entscheidung 26.11.2026: auch bei abweichender Kartei erzeugen).
    Veraendert ``invoice`` und gibt es zurueck."""
    header = invoice.get("header") or {}
    lines = invoice.get("lines") or []
    if not lines or is_void_storno(invoice):
        return invoice
    if not all(is_deposit_line(ln) for ln in lines):
        return invoice
    # Wurde die Abbuchung erst storniert und dann erneut gebucht, stehen auch
    # Paare +x / -x auf der Rechnung. Sie heben sich auf und gehoeren nicht in
    # die Gutschrift - massgeblich ist, was danach uebrig bleibt.
    from modules.xml_builder import ohne_storno_paare
    rest = ohne_storno_paare(lines)
    try:
        # Anzahlungszeilen ueber 0,00 tragen nichts bei und waeren in der
        # Gutschrift eine leere Position.
        rest = [ln for ln in rest if abs(float(ln.get("lineextensionamountnet") or 0)) >= 0.005]
    except (TypeError, ValueError):
        return invoice
    if not rest:
        return invoice
    try:
        if not all(float(ln.get("lineextensionamountnet") or 0) < 0 for ln in rest):
            return invoice
    except (TypeError, ValueError):
        return invoice
    if len(rest) != len(lines):
        lines[:] = rest
    refs = set()
    for ln in lines:
        nr = str(ln.get("depositinvoicenumber") or "").strip()
        datum = str(ln.get("depositinvoicedate") or "").strip()[:10]
        if not nr or not datum:
            return invoice
        refs.add((datum, nr))
    refs = sorted(refs)

    for ln in lines:
        nr = str(ln["depositinvoicenumber"]).strip()
        j, m, t = str(ln["depositinvoicedate"])[:10].split("-")
        ln["itemname"] = f"{ln.get('itemname') or 'Anzahlung'} (Anzahlungsrechnung Nr. {nr} vom {t}.{m}.{j})"
        ln["depositzinvid"] = None
        # Suite8 bucht je nach Weg "1 x -Preis" oder "-1 x +Preis". Die
        # Gutschrift dreht spaeter das Vorzeichen der Menge um und nimmt den
        # Preis als Betrag - dafuer muss die MENGE das Minus tragen, sonst
        # steht dort -1 x Preis = +Betrag (PEPPOL-EN16931-R120).
        try:
            menge, preis = float(ln.get("invoicedquantity") or 1), float(ln.get("priceamount") or 0)
            if preis < 0 < menge:
                ln["invoicedquantity"] = f"{-menge:g}"
                ln["priceamount"] = f"{-preis:.2f}"
        except (TypeError, ValueError):
            pass
    header["billingreferenceid"] = refs[0][1]
    header["billingreferenceissuedate"] = refs[0][0]
    header["invoicetypecode"] = "381"
    invoice["billing_references"] = [{"id": nr, "issuedate": datum} for datum, nr in refs]
    invoice["deposit_refund"] = True
    logger.info("Rueckbuchung von Anzahlungsrechnung(en) %s -> Gutschrift",
                ", ".join(nr for _, nr in refs))
    return invoice


from modules import xrechnung_filter  # noqa: E402


def fetch_invoice(zinv_id: int) -> Optional[dict]:
    """Holt alle Daten zu einer Rechnung. Gibt None zurueck wenn Header leer (Rechnung nicht gefunden)."""
    with get_connection() as conn:
        cur = conn.cursor()

        cur.execute(_read_sql("invoice_header.sql"), {"zinv_id": zinv_id})
        header_rows = _rows_to_dicts(cur)
        if not header_rows:
            return None
        header = header_rows[0]
        # Verkaeuferdaten aus der Oberflaeche ueberschreiben Suite8 (WUSS)
        _apply_seller_overrides(header)
        # BT-10: ein gefuellter eingeschalteter Freitext geht vor DXR
        ref = _buyer_reference_aus_freitext(cur, zinv_id, _bt10_freitexte())
        if ref:
            header["buyerreference"] = ref

        # BT-48: USt-IdNr. des Rechnungsempfaengers aus der Mitgliedschaft VAT
        header["customercompanyid"] = _kaeufer_ustid(cur, zinv_id)

        # BT-13: Bestellnummer aus dem gewaehlten Reservierungsfeld
        feld = _bt13_feld()
        if feld:
            bestellnummer = _bt13_werte(cur, zinv_id, *feld)
            if bestellnummer:
                header["orderreferenceid"] = bestellnummer

        zahlungen = _zahlungen(cur, zinv_id)

        lines = _fetch_lines(cur, zinv_id)
        # 0 % ohne Steuerbuchung nur fuer freigegebene Auslage-Artikel
        invoice_enrich.apply_auslagen_freigabe(lines, _auslagen_artikel())
        # Gleiche Buchungen zusammenfassen (Menge), Gruppenrechnung je Gast/Zimmer
        lines = invoice_enrich.group_lines(lines, _positionen_zusammenfassen())

        cur.execute(_read_sql("invoice_tax.sql"), {"zinv_id": zinv_id})
        tax_breakdown = _rows_to_dicts(cur)

        cur.execute(_read_sql("invoice_totals.sql"), {"zinv_id": zinv_id})
        totals_rows = _rows_to_dicts(cur)
        totals = totals_rows[0] if totals_rows else {}

        # Header NULL-Felder mit Totals fuellen (per Spec sind die in HEA absichtlich NULL).
        # TBH_EEI_FOLIO_TOT liefert: invoicegross, invoicenet, invoicetaxtotal, spay_cl.
        # Mapping folgt der ORIGINAL-View TBH_LR_DE_PEPPOL_XML_FOL_HEA:
        #   PayableAmount = SPAY_CL  (vom System verbuchter Payable-Betrag)
        #   PrepaidAmount = Gross - SPAY_CL  (Rest, der als bereits beglichen gilt)
        for src, dst in [
            ("invoicenet",       "lineextensionamount"),
            ("invoicenet",       "taxexclusiveamount"),
            ("invoicegross",     "taxinclusiveamount"),
        ]:
            if totals.get(src) is not None:
                header[dst] = f"{float(totals[src]):.2f}"
        gross = totals.get("invoicegross")
        spay_cl = totals.get("spay_cl")
        if gross is not None:
            spay_cl_val = float(spay_cl) if spay_cl is not None else 0.0
            gross_val = float(gross)
            header["payableamount"] = f"{spay_cl_val:.2f}"
            header["prepaidamount"] = f"{gross_val - spay_cl_val:.2f}"

        # Strasse 1/2/3 -> BT-50/51/163 (leere Zeilen ueberspringen)
        invoice_enrich.apply_customer_address(header)
        # Gastzeile BT-22 / Lieferempfaenger BT-70 (nur bei genau einem Gast)
        if _guest_info_available():
            invoice_enrich.apply_guest_info({"header": header, "lines": lines},
                                            _gastzeile_template())
        invoice_enrich.set_invoice_period(header, lines)

        # Waehrung: wenn Suite8 nichts liefert (WUSS.BaseCurrency nicht gepflegt),
        # nimm Default aus config/hotel.json (Default 'EUR'). XRechnung braucht
        # zwingend eine 3-stellige ISO-Waehrung.
        if not header.get("documentcurrencycode"):
            currency = _default_currency()
            header["documentcurrencycode"] = currency
            logger.debug("documentcurrencycode aus Hotel-Default gesetzt: %s", currency)

        # BR-DE-5: Seller contact point (cac:Contact mit cbc:Name) ist Pflicht.
        # WUSS-Reihenfolge: 1) UDEF_XRECHNUNG_RESPONSIBLE_NAME / Hoteltel / Hotelemail
        #                   2) hotel.json Overrides (seller_contact_*)
        #                   3) Hotel-Name als Fallback fuer Name (garantiert nicht leer)
        defaults = _seller_contact_defaults()
        if not (header.get("suppliercontactname") or "").strip():
            header["suppliercontactname"] = defaults["name"] or header.get("suppliername")
        if not (header.get("suppliercontacttelephone") or "").strip():
            header["suppliercontacttelephone"] = defaults["phone"]
        if not (header.get("suppliercontactelectronicmail") or "").strip():
            header["suppliercontactelectronicmail"] = defaults["email"]

        # CreditNote-Override: wenn die Heuristik zuschlaegt aber das SQL noch
        # '380' geliefert hat (Hotel nutzt ROLE=0 mit Sum<0), korrigiere auf '381'.
        _provisional = {
            "header": header, "lines": lines,
            "tax_breakdown": tax_breakdown, "totals": totals,
        }
        # Reine Rueckbuchung einer Anzahlung: Gutschrift zur Anzahlungsrechnung
        deposit_refund = bool(apply_deposit_refund(_provisional).get("deposit_refund"))
        if is_credit_note(_provisional):
            header["invoicetypecode"] = "381"

        _resolve_billing_reference_from_payment(cur, header)

        # Gutschrift ohne Bezug: Liegt es an einer Anzahlung, die ohne Verweis
        # auf ihre Anzahlungsrechnung abgebucht wurde? Dann nennt der
        # Validator diesen Grund statt "Storno mit Bezug anlegen".
        ohne_verweis = []
        if (header.get("invoicetypecode") == "381"
                and not str(header.get("billingreferenceid") or "").strip()
                and not deposit_refund and not is_void_storno(_provisional)):
            ohne_verweis = anzahlung_ohne_verweis(cur, zinv_id)

        return {
            "zinv_id": zinv_id,
            "header": header,
            "lines": lines,
            "tax_breakdown": tax_breakdown,
            "totals": totals,
            "zahlungen": zahlungen,
            "xml_only": _xml_only_reason(cur, zinv_id),
            "karteityp": xrechnung_filter.karteityp_der_rechnung(cur, zinv_id),
            "kaeuferreferenz_mitglied": _hat_kaeuferreferenz_mitgliedschaft(cur, zinv_id),
            **({"deposit_refund": True,
                "billing_references": _provisional["billing_references"]} if deposit_refund else {}),
            "rundungsausgleich": _rundungsausgleich(),
            **({"anzahlung_ohne_verweis": ohne_verweis} if ohne_verweis else {}),
        }


def list_recent_invoices(days: int = 7) -> list[dict]:
    """Listet Rechnungen der letzten <days> Tage."""
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(_read_sql("invoice_list.sql"), {"days": days})
        return _rows_to_dicts(cur)


def find_zinv_id_by_number(zinv_number: str) -> Optional[int]:
    """Suche nach Rechnungsnummer (zinv_number) in Suite8 und gib die interne
    zinv_id zurueck. Trimmt Whitespace, exact match (case-sensitive im ZINV).

    Returns None wenn nicht gefunden.
    Falls mehrere Treffer (sollte nicht passieren, ZINV_NUMBER ist eindeutig),
    wird die hoechste zinv_id (neueste) zurueckgegeben.
    """
    nr = (zinv_number or "").strip()
    if not nr:
        return None
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT MAX(zinv_id) FROM zinv WHERE zinv_number = :nr",
            {"nr": nr},
        )
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None


def _extract_number_candidates(comment) -> list[str]:
    """Alle zusammenhaengenden Ziffernfolgen aus einem Freitext, laengste zuerst
    (Tie-Break gegen Streuzahlen wie Jahreszahlen); bei gleicher Laenge bleibt
    die Originalreihenfolge erhalten."""
    if not comment or not str(comment).strip():
        return []
    return sorted(re.findall(r"\d+", str(comment)), key=len, reverse=True)


def _resolve_billing_reference_from_payment(cur, header: dict) -> None:
    """BG-3-Fallback fuer Gutschriften (InvoiceTypeCode 381) ohne
    ZINV_VOID_ZINV_ID-Bezug: In der Hotel-Praxis traegt der Operator die
    Original-Rechnungsnummer als Freitext in den Kommentar der Zahlungszeile
    ein (Header-Feld ``paymentrefcomment`` aus invoice_header.sql).

    Jeder Ziffern-Kandidat wird gegen ZINV validiert; der erste Treffer setzt
    ``billingreferenceid`` und ``billingreferenceissuedate``. Kein Treffer ->
    Feld bleibt leer, der Validator meldet weiterhin BG-3 (kein Fake-Bezug).
    """
    if (header.get("invoicetypecode") or "") != "381":
        return
    if (str(header.get("billingreferenceid") or "")).strip():
        return
    # Die eigene Rechnungsnummer der Gutschrift darf nie als (Selbst-)Bezug
    # gewinnen — sie existiert per Definition in ZINV.
    own = (str(header.get("id") or "")).strip()
    for nr in _extract_number_candidates(header.get("paymentrefcomment")):
        if nr == own:
            continue
        # Bei doppelten Nummern die neueste Rechnung (hoechste zinv_id) nehmen —
        # konsistent zu find_zinv_id_by_number.
        cur.execute(
            "SELECT zinv_number, TO_CHAR(zinv_date, 'YYYY-MM-DD') FROM zinv "
            "WHERE zinv_id = (SELECT MAX(zinv_id) FROM zinv WHERE zinv_number = :nr)",
            {"nr": nr},
        )
        row = cur.fetchone()
        if row:
            header["billingreferenceid"] = row[0]
            header["billingreferenceissuedate"] = row[1]
            logger.info(
                "BillingReference aus Zahlungs-Kommentar aufgeloest: %s", row[0])
            return


# Abbuchung einer Anzahlung OHNE Verweis auf die Anzahlungsrechnung: negativer
# Anzahlungsartikel (ZDCO_DEPOSIT=1), ZPOS_DEPOSIT_ZINV_ID leer. So gebucht
# kann Slim die Anzahlung nicht abziehen; die Zeile zaehlt als normale
# Minusposition.
_ANZAHLUNG_OHNE_VERWEIS_SQL = """
select distinct n.zpos_descript
  from zpil p, zpos n, zdco d
 where p.zpil_zinv_id = :zinv_id and n.zpos_id = p.zpil_zpos_id
   and d.zdco_id = n.zpos_zdco_id and d.zdco_deposit = 1
   and n.zpos_cdt = 1 and n.zpos_grossunitprice * n.zpos_quantity < 0
   and n.zpos_deposit_zinv_id is null"""


def anzahlung_ohne_verweis(cur, zinv_id: int) -> list[str]:
    """Namen der Anzahlungsartikel, die auf dieser Rechnung negativ und ohne
    Verweis auf eine Anzahlungsrechnung gebucht sind. Dient nur der
    Fehlermeldung; scheitert die Abfrage (aeltere Suite8 ohne die Spalten),
    kommt eine leere Liste und es bleibt bei der bisherigen Meldung."""
    try:
        cur.execute(_ANZAHLUNG_OHNE_VERWEIS_SQL, {"zinv_id": zinv_id})
        return sorted({str(r[0]).strip() for r in cur.fetchall() if r[0] and str(r[0]).strip()})
    except Exception as e:
        logger.warning("Anzahlung ohne Verweis nicht pruefbar (ZINV %s): %s", zinv_id, e)
        return []


def is_void_storno(invoice: dict) -> bool:
    """True wenn die Rechnung eine Suite8-Stornorechnung ist
    (ZINV_VOID_ZINV_ID verweist auf die stornierte Original-Rechnung)."""
    void_id = (invoice.get("header") or {}).get("zinv_void_zinv_id")
    try:
        return int(void_id or 0) > 0
    except (TypeError, ValueError):
        return False


def is_credit_note(invoice: dict) -> bool:
    """True wenn die Rechnung als XRechnung CreditNote (InvoiceTypeCode=381)
    gerendert werden soll. Heuristik:
    - ZINV_ROLE in (3, 31)  -> offizielle Suite8-Credit-Note
    - Summe der Line-Netto-Betraege < 0  -> de-facto Gutschrift, in der
      Hotel-Praxis die haeufige Form (Suite8-ROLE=0 mit negativen Lines).
      Anzahlungsabbuchungen (is_deposit_line) zaehlen dabei nicht mit.
    - ZINV_VOID_ZINV_ID gesetzt  -> Suite8-Stornorechnung. Sie traegt per ZPIL
      dieselben ZPOS wie das Original mit POSITIVEN Betraegen; ohne diese
      Pruefung ginge sie als zweite Rechnung (380) hinaus.

    Sum exakt 0 zaehlt NICHT als CreditNote (das ist Pfand-Aufhebung,
    wird vom Netto=0-Validator-Check abgefangen).
    """
    header = invoice.get("header") or {}
    role = header.get("zinvrole") or header.get("zinv_role") or 0
    try:
        role_int = int(role)
    except (TypeError, ValueError):
        role_int = 0
    if role_int in (3, 31) or is_void_storno(invoice):
        return True
    # Anzahlungsabbuchungen zaehlen nicht: ein Anzahlungsueberhang auf der
    # Schlussrechnung ist keine Gutschrift.
    lines = [ln for ln in (invoice.get("lines") or []) if not is_deposit_line(ln)]
    try:
        net_sum = sum(float(ln.get("lineextensionamountnet") or 0) for ln in lines)
    except (TypeError, ValueError):
        net_sum = 0.0
    return net_sum < 0
