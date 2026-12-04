"""
modules/xml_builder.py
----------------------
Rendert XRechnung-XML aus Rohdaten via Jinja2.
Validiert gegen UBL-XSD (wenn vorhanden) - KoSIT-Validierung erfolgt in separater Modul-Datei.
"""
from pathlib import Path
from typing import Optional
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from jinja2 import Environment, FileSystemLoader, select_autoescape
from lxml import etree

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
VALIDATION_DIR = Path(__file__).resolve().parent.parent / "validation"


_env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=select_autoescape(["xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def _fmt(value) -> str:
    """Formatiert Number/Decimal/String mit Punkt und 2 Nachkommastellen."""
    if value is None:
        return "0.00"
    try:
        return f"{Decimal(str(value)):.2f}"
    except (InvalidOperation, ValueError):
        return "0.00"


_env.filters["fmt"] = _fmt


def _price4(value) -> str:
    """Einzelpreis (BT-146) mit 2 bis 4 Nachkommastellen: zusammengefasste
    Positionen brauchen ihn genauer, damit Menge x Preis = Betrag (R120)."""
    if value is None:
        return "0.00"
    try:
        s = f"{Decimal(str(value)).quantize(Decimal('0.0001')):.4f}"
    except (InvalidOperation, ValueError):
        return "0.00"
    while s.endswith("0") and len(s.split(".")[1]) > 2:
        s = s[:-1]
    return s


_env.filters["price4"] = _price4


class XmlBuildError(Exception):
    pass


from modules.invoice_enrich import de_date as _de_date  # noqa: E402


def ohne_storno_paare(deps: list) -> list:
    """Anzahlungszeilen ohne die Paare, die sich aufheben (+x / -x, gleiche
    Kategorie und gleicher Satz): Suite8 bucht den Storno einer Anzahlungs-
    abbuchung als Plus-Zeile mit gleichem Betrag dazu."""
    def _net(ln) -> Decimal:
        try:
            return Decimal(str(ln.get("lineextensionamountnet") or 0)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return Decimal(0)

    remaining = list(deps)
    for pos in [ln for ln in deps if _net(ln) > 0]:
        if not any(pos is r for r in remaining):
            continue
        key = _cat_key(pos.get("classifiedtaxcategoryid"), pos.get("classifiedtaxcategorypercent"))
        kandidaten = [neg for neg in remaining
                      if _net(neg) == -_net(pos)
                      and _cat_key(neg.get("classifiedtaxcategoryid"),
                                   neg.get("classifiedtaxcategorypercent")) == key]
        if not kandidaten:
            continue
        # Die Plus-Zeile nimmt eine Erstattung zurueck. Die Erstattung kann nur
        # eine Anzahlung betreffen, die VOR ihr berechnet wurde - also gehoert
        # die juengste Abbuchung dazu, deren Anzahlungsrechnung nicht juenger
        # ist. Sonst bliebe der Bezug auf die falsche Anzahlungsrechnung stehen.
        d_pos = str(pos.get("depositinvoicedate") or "")[:10]
        frueher = [n for n in kandidaten
                   if d_pos and str(n.get("depositinvoicedate") or "")[:10]
                   and str(n.get("depositinvoicedate"))[:10] <= d_pos]
        neg = (max(frueher, key=lambda n: str(n.get("depositinvoicedate"))[:10])
               if frueher else kandidaten[0])
        remaining = [r for r in remaining if r is not pos and r is not neg]
    return remaining


def deposit_allowances(lines: list) -> tuple[list, list, list]:
    """Anzahlungsabbuchungen der Schlussrechnung -> Abschlaege (OPERA-Muster).

    Suite8 bucht beim Check-in je Anzahlung ein negatives Paar aus
    Anzahlungsartikel und Steuer mit Verweis auf die Anzahlungsrechnung
    (``depositzinvid``). Nach § 14 Abs. 5 Satz 2 UStG werden Entgelt UND
    Steuer der Anzahlung abgesetzt: je Steuersatz EIN Abschlag
    "Abzueglich Anzahlungsrechnung Nr. ... vom ..." plus BG-3 je Beleg.

    Wird eine Anzahlung storniert, bucht Suite8 den Storno-Beleg als
    Plus-Zeile mit gleichem Betrag dazu — solche Paare heben sich auf und
    tauchen weder im Abschlag noch in BG-3 auf.

    Returns:
        (allowances, billing_references, problems) — ``problems`` sind
        Klartext-Gruende, warum die Verrechnung nicht eindeutig ist (dann
        blockt der Validator; hier wird nichts geraten).
    """
    from modules.invoice_fetcher import is_deposit_line

    def _net(ln) -> Decimal:
        try:
            return Decimal(str(ln.get("lineextensionamountnet") or 0)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return Decimal(0)

    deps = [ln for ln in lines or [] if is_deposit_line(ln)]
    if not deps:
        return [], [], []

    # Storno-Paare (+x / -x, gleiche Kategorie/Satz) aufheben.
    remaining = ohne_storno_paare(deps)

    problems = []
    if any(_net(ln) > 0 for ln in remaining):
        problems.append("Anzahlung wird auf der Rechnung zurueckgebucht, ohne dass eine "
                        "gleich hohe Anzahlungsabbuchung gegenuebersteht")
    if any(not (str(ln.get("depositinvoicenumber") or "").strip()
                and ln.get("depositinvoicedate")) for ln in remaining):
        problems.append("Anzahlungsrechnung ohne Nummer oder Datum")

    groups: dict = {}
    for ln in remaining:
        key = _cat_key(ln.get("classifiedtaxcategoryid"), ln.get("classifiedtaxcategorypercent"))
        g = groups.setdefault(key, {"net": Decimal(0), "refs": [], "vat": Decimal(0)})
        g["net"] += _net(ln)
        # Abgesetzte Steuer = was Suite8 je Anzahlung gebucht hat (Brutto - Netto).
        # Netto x Satz auf die Summe weicht davon um Cents ab (Endbetrag).
        try:
            g["vat"] = (None if g["vat"] is None or ln.get("lineextensionamount") in (None, "")
                        else g["vat"] + Decimal(str(ln["lineextensionamount"])) - _net(ln))
        except (InvalidOperation, ValueError):
            g["vat"] = None
        ref = (str(ln.get("depositinvoicenumber") or "").strip(), ln.get("depositinvoicedate"))
        if ref not in g["refs"]:
            g["refs"].append(ref)

    allowances, refs = [], []
    for (cat, pct), g in groups.items():
        if g["net"] >= 0:
            continue
        g_refs = sorted(g["refs"], key=lambda r: (str(r[1] or ""), r[0]))
        plural = "en" if len(g_refs) > 1 else ""
        reason = (f"Abzüglich Anzahlungsrechnung{plural} "
                  + ", ".join(f"Nr. {nr} vom {_de_date(d)}" for nr, d in g_refs))
        allowances.append({"amount": str(-g["net"]), "category": cat,
                           "percent": pct, "reason": reason,
                           **({} if g["vat"] is None or str(cat).upper() != "S"
                              else {"vatparts": str(g["vat"].quantize(Decimal("0.01")))})})
        for nr, d in g_refs:
            if nr and {"id": nr, "issuedate": d} not in refs:
                refs.append({"id": nr, "issuedate": d})
    return allowances, refs, problems


def _split_negative_lines_to_allowances(invoice: dict) -> dict:
    """Vorverarbeitung fuer XRechnung-Konformitaet (BR-27, BR-S-01).

    Suite8 liefert Pfand-Rueckgaben / Storno-Verrechnungen als negative
    Invoice-Lines mit negativem PriceAmount. XRechnung-Spec verbietet das
    (BR-27 — Item net price darf nicht negativ sein). Korrekte Abbildung:
    negative Lines werden zu dokumentebenen ``<cac:AllowanceCharge>``-
    Bloecken (mit ``<cbc:ChargeIndicator>false</cbc:ChargeIndicator>`` =
    Allowance), und das Tax-Breakdown wird neu aggregiert so dass jede
    Kategorie/Prozent-Kombi (positive Lines − Allowances) sauber abbildet.

    Zusaetzlich behebt das BR-S-01: ohne diesen Schritt klassifizierte
    Suite8 das Breakdown bei aufhebenden +/− Zeilen als ``Z`` (Zero), die
    Lines aber als ``S`` (Standard) — KoSIT lehnt den Mismatch ab. Nach
    Re-Aggregation gewinnt die Kategorie aus den Lines.

    Gibt ein NEUES Invoice-Dict zurueck (Original bleibt unangetastet).
    """
    lines     = invoice.get("lines")     or []
    breakdown = invoice.get("tax_breakdown") or []
    if not lines:
        return invoice

    # BR-Z-08 (Vorab): Z-Kategorie verlangt zwingend Percent = 0. Suite8
    # liefert manchmal die ZTCD-Originalrate (z.B. 19/7) auch bei Z (Zero rated)
    # zurueck — sowohl auf Line-Ebene als auch in der TaxBreakdown-Aggregation
    # (z.B. "MwSt7" intern mit Z geflaggt aber Percent=7).
    def _norm_z_pct(d: dict, perc_key: str, cat_key: str) -> None:
        if (str(d.get(cat_key) or "")).upper() == "Z":
            d[perc_key] = 0
    # Kopien der Lines anlegen, BEVOR _norm_z_pct in-place mutiert — sonst
    # waere der Caller-seitige Original-Invoice-Dict beschaedigt (z.B. fuer
    # JSON-Snapshot fuers Archiv oder Retry-Loops).
    normalized_lines = []
    for ln in lines:
        ln = dict(ln)
        _norm_z_pct(ln, "classifiedtaxcategorypercent", "classifiedtaxcategoryid")
        normalized_lines.append(ln)
    lines = normalized_lines
    # Breakdown ebenfalls Z-normalisieren UND leere 0/0-Zeilen herausfiltern
    # (Suite8 schreibt manchmal die volle ZTCD-Tabelle, auch wenn die Rechnung
    # die Kategorie gar nicht enthaelt — KoSIT lehnt 0/0-Zeilen mit BR-CO-17 ab).
    cleaned_breakdown = []
    for b in breakdown:
        b = dict(b)  # Kopie VOR _norm_z_pct, damit das Original-Dict unangetastet bleibt.
        cat_was = (str(b.get("taxcategoryid") or "")).upper()
        _norm_z_pct(b, "taxcategorypercent", "taxcategoryid")
        try:
            ta = Decimal(str(b.get("taxableamount") or 0))
            tx = Decimal(str(b.get("taxamount")     or 0))
            pct = Decimal(str(b.get("taxcategorypercent") or 0))
        except (InvalidOperation, ValueError):
            ta, tx, pct = Decimal(0), Decimal(0), Decimal(0)
        if ta == 0 and tx == 0:
            continue
        # BR-CO-14 + BR-Z-08: Wenn wir Z-Kategorie auf percent=0 normalisiert
        # haben, MUSS der TaxAmount jetzt 0 sein. Bei S/E-Kategorien lassen
        # wir den Suite8-Original-TaxAmount stehen — er ist gegen Brutto
        # gerundet (Suite8-Konvention) und KoSIT toleriert dort 1-Cent-Diff.
        if cat_was == "Z" and tx != 0:
            b["taxamount"] = "0.00"
        cleaned_breakdown.append(b)
    breakdown = cleaned_breakdown

    from modules.invoice_fetcher import is_deposit_line
    pos_lines   = []
    allowances, billing_refs, _ = deposit_allowances(lines)
    for ln in lines:
        if is_deposit_line(ln):
            continue          # als Anzahlungs-Abschlag oben abgebildet
        try:
            price = Decimal(str(ln.get("priceamount") or ln.get("lineextensionamount") or 0))
            net   = Decimal(str(ln.get("lineextensionamountnet") or ln.get("lineextensionamount") or 0))
        except (InvalidOperation, ValueError):
            price, net = Decimal("0"), Decimal("0")
        if price < 0 or net < 0:
            reason = ln.get("itemname") or "Gutschrift"
            if ln.get("guestlabel"):   # Gruppenrechnung: Gast im Grund (BT-97)
                from modules.invoice_enrich import _HINWEIS_TRENNER
                reason = f"{reason}{_HINWEIS_TRENNER}{ln['guestlabel']}"
            allowances.append({
                "amount":     str(abs(net)),
                "category":   ln.get("classifiedtaxcategoryid") or "S",
                "percent":    ln.get("classifiedtaxcategorypercent") or 0,
                "reason":     reason,
                "vatparts":   ln.get("vatparts"),
            })
        else:
            pos_lines.append(ln)

    # Z-Percent auf den frisch erstellten Allowances ebenfalls normalisieren.
    for al in allowances:
        _norm_z_pct(al, "percent", "category")

    if not allowances:
        # Keine negativen Zeilen → kein AllowanceCharge-Mapping noetig.
        # Aber wir geben die (Z-normalisierten) Lines + das gesaeuberte
        # Breakdown zurueck, damit BR-Z-08 und BR-CO-17 auch ohne Split
        # behoben sind.
        out = dict(invoice)
        out["lines"] = lines
        out["tax_breakdown"] = breakdown
        return out

    # Tax-Breakdown re-aggregieren: pro (category-id, percent) summieren
    # Pos-Lines Netto + Pos-Lines VAT vs. Allowances (subtrahieren).
    agg: dict = {}  # (catid, percent) -> {"taxable": Decimal, "tax": Decimal}
    for ln in pos_lines:
        cat  = ln.get("classifiedtaxcategoryid") or "S"
        pct  = Decimal(str(ln.get("classifiedtaxcategorypercent") or 0))
        net  = Decimal(str(ln.get("lineextensionamountnet") or 0))
        # VAT pro Zeile: net * pct / 100  (Net-Basis-Aggregation). Eine
        # zusammengefasste Position (invoice_enrich.group_lines) traegt die
        # Summe der je Buchung gerundeten Steuer - sonst neue Rundungsdifferenz.
        vat  = (Decimal(str(ln["vatparts"])) if ln.get("vatparts") not in (None, "")
                else (net * pct / Decimal(100)).quantize(Decimal("0.01")))
        key  = (cat, str(pct))
        a    = agg.setdefault(key, {"taxable": Decimal(0), "tax": Decimal(0)})
        a["taxable"] += net
        a["tax"]     += vat
    for al in allowances:
        cat  = al["category"]
        pct  = Decimal(str(al["percent"]))
        net  = Decimal(str(al["amount"]))
        vat  = (abs(Decimal(str(al["vatparts"]))) if al.get("vatparts") not in (None, "")
                else (net * pct / Decimal(100)).quantize(Decimal("0.01")))
        key  = (cat, str(pct))
        a    = agg.setdefault(key, {"taxable": Decimal(0), "tax": Decimal(0)})
        a["taxable"] -= net
        a["tax"]     -= vat

    new_breakdown = [
        {
            "taxcategoryid":      cat,
            "taxcategorypercent": pct,
            "taxableamount":      str(v["taxable"]),
            "taxamount":          str(v["tax"]),
        }
        for (cat, pct), v in agg.items()
        # 0/0 nur behalten, wenn Anzahlungen die Gruppe exakt aufzehren: Position
        # und Abschlag nutzen sie, BG-23 braucht sie dann (BR-S-01/BR-S-08).
        if v["taxable"] != 0 or v["tax"] != 0 or billing_refs
    ]

    # Falls die Re-Aggregation nichts uebrig laesst (Net = 0 nach Verrechnung),
    # fallback auf das original-breakdown — der validator wirft die Rechnung
    # dann sowieso vorher per validate_invoice ab (Net = 0).
    if not new_breakdown:
        new_breakdown = breakdown

    # LegalMonetaryTotal komplett neu rechnen, damit BR-CO-10/11/15 stimmen:
    #   BT-106 (LineExtensionAmount)    = Sum of positive lines (net)
    #   BT-107 (AllowanceTotalAmount)   = Sum of allowance amounts
    #   BT-109 (TaxExclusiveAmount)     = BT-106 - BT-107
    #   BT-110 (TaxAmount, aussen)      = Sum of breakdown.taxamount
    #   BT-112 (TaxInclusiveAmount)     = BT-109 + BT-110
    # start=Decimal(0) ist Pflicht: bei Storno-Only-Rechnungen kann pos_lines
    # leer sein, dann liefert sum([]) ein int(0) und .quantize() crasht mit
    # AttributeError. Gleiches Argument fuer allowances / new_breakdown.
    sum_lines_net = sum(
        (Decimal(str(ln.get("lineextensionamountnet") or 0)) for ln in pos_lines),
        start=Decimal(0),
    ).quantize(Decimal("0.01"))
    sum_allowances = sum(
        (Decimal(str(al["amount"])) for al in allowances),
        start=Decimal(0),
    ).quantize(Decimal("0.01"))
    new_total_vat = sum(
        (Decimal(str(r["taxamount"])) for r in new_breakdown),
        start=Decimal(0),
    ).quantize(Decimal("0.01"))
    tax_excl = (sum_lines_net - sum_allowances).quantize(Decimal("0.01"))
    tax_incl = (tax_excl + new_total_vat).quantize(Decimal("0.01"))

    out = dict(invoice)
    out["lines"]         = pos_lines
    out["allowances"]    = allowances
    out["billing_references"] = billing_refs
    out["tax_breakdown"] = new_breakdown
    out["totals"]        = dict(invoice.get("totals") or {})
    out["totals"]["invoicenet"]            = str(sum_lines_net)
    out["totals"]["allowancetotalamount"]  = str(sum_allowances)
    out["totals"]["taxexclusiveamount"]    = str(tax_excl)
    out["totals"]["invoicetaxtotal"]       = str(new_total_vat)
    out["totals"]["invoicegross"]          = str(tax_incl)

    # BR-CO-16: PayableAmount = TaxInclusiveAmount - PrepaidAmount.
    # Nach Brutto-Recompute passt das Suite8-Original-prepaid/payable nicht
    # mehr exakt zum neuen Brutto.
    # Vorgehen: Suite8-PrepaidAmount erhalten (bis maximal neuesBrutto),
    # PayableAmount = neuesBrutto - PrepaidAmount.
    # Bei vorausbezahlten Hotel-Rechnungen (Standardfall: Gast hat beim
    # Check-out alles gezahlt) bleibt damit PayableAmount = 0 — kein
    # DueDate-Problem (BR-CO-25 verlangt DueDate/PaymentTerms NUR wenn
    # Payable > 0).
    header_in = invoice.get("header") or {}
    try:
        prepaid_old = Decimal(str(header_in.get("prepaidamount") or 0))
    except (InvalidOperation, ValueError):
        prepaid_old = Decimal(0)
    prepaid_capped = min(prepaid_old, tax_incl).quantize(Decimal("0.01"))
    payable_new    = (tax_incl - prepaid_capped).quantize(Decimal("0.01"))
    out["header"] = dict(header_in)
    out["header"]["prepaidamount"] = str(prepaid_capped)
    out["header"]["payableamount"] = str(payable_new)
    return out


def _ensure_duedate(invoice: dict, is_credit_note: bool = False) -> dict:
    """BR-CO-25: PayableAmount > 0 verlangt DueDate (BT-9) oder PaymentTerms
    (BT-20). Suite8-Header liefert ``duedate`` nicht immer mit. Fallback:
    duedate = issuedate + 14 Tage (uebliche Hotel-Zahlungs-Frist). Wenn
    auch issuedate fehlt, lassen wir das Feld leer — der Pflichtfeld-
    Validator schiesst die Rechnung dann ohnehin schon weg.

    Bei CreditNotes wird KEIN duedate gesetzt: das UBL-CreditNote-Schema
    kennt cbc:DueDate nicht (waere cvc-complex-type.2.4.a). ``is_credit_note``
    muss vom Aufrufer kommen, da hier bereits abs()'d wurde und eine reine
    Sum<0-Erkennung nicht mehr greift.
    """
    from datetime import date, timedelta
    if is_credit_note:
        return invoice
    header = invoice.get("header") or {}
    try:
        payable = float(header.get("payableamount") or 0)
    except (TypeError, ValueError):
        payable = 0.0
    if payable <= 0 or header.get("duedate"):
        return invoice
    issuedate = header.get("issuedate")
    if not issuedate:
        return invoice
    try:
        # issuedate ist meistens 'YYYY-MM-DD'
        d = date.fromisoformat(str(issuedate)[:10])
    except ValueError:
        return invoice
    out = dict(invoice)
    out["header"] = dict(header)
    out["header"]["duedate"] = (d + timedelta(days=14)).isoformat()
    return out


def _normalize_tax_categories(lines: list, breakdown: list) -> tuple[list, list]:
    """Z-Kategorie-Normalisierung + 0/0-Breakdown-Filter (BR-Z-08, BR-CO-17).

    Suite8 liefert bei Z-Kategorie manchmal Percent != 0 mit. UBL verlangt
    Percent=0. Plus: Suite8 schreibt manchmal volle ZTCD-Tabelle mit leeren
    0/0-Zeilen, die KoSIT mit BR-CO-17 ablehnt.

    Gibt KOPIEN beider Listen zurueck — Original-Items unangetastet.
    """
    def _norm_z_pct(d: dict, perc_key: str, cat_key: str) -> None:
        if (str(d.get(cat_key) or "")).upper() == "Z":
            d[perc_key] = 0

    normalized_lines = []
    for ln in lines or []:
        ln = dict(ln)
        _norm_z_pct(ln, "classifiedtaxcategorypercent", "classifiedtaxcategoryid")
        normalized_lines.append(ln)

    cleaned_breakdown = []
    for b in breakdown or []:
        b = dict(b)
        cat_was = (str(b.get("taxcategoryid") or "")).upper()
        _norm_z_pct(b, "taxcategorypercent", "taxcategoryid")
        try:
            ta = Decimal(str(b.get("taxableamount") or 0))
            tx = Decimal(str(b.get("taxamount") or 0))
        except (InvalidOperation, ValueError):
            ta, tx = Decimal(0), Decimal(0)
        if ta == 0 and tx == 0:
            continue
        if cat_was == "Z" and tx != 0:
            b["taxamount"] = "0.00"
        cleaned_breakdown.append(b)

    return normalized_lines, cleaned_breakdown


# Steuerkategorien ohne Steuerbetrag. Fehlt fuer eine davon die Gruppe in
# BG-23, darf sie aus den Positionen rekonstruiert werden (TaxAmount = 0).
_ZERO_TAX_CATEGORIES = {"Z", "E", "AE", "G", "K", "O"}


def _cat_key(cat, percent) -> tuple:
    """Normalisierter Schluessel (Kategorie, Prozent) fuer BG-23-Gruppen."""
    try:
        pct = Decimal(str(percent or 0)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        pct = Decimal("0.00")
    return (str(cat or "S").upper(), pct)


def _reconcile_vat_breakdown(invoice: dict) -> dict:
    """BR-Z-01 (und analog BR-E-01/BR-S-01): jede in Positionen bzw. Zu-/
    Abschlaegen verwendete Steuerkategorie braucht in BG-23 **genau eine**
    passende Gruppe.

    Zwei Abweichungen aus Suite8 machen das noetig:

    1. **Fehlende Gruppe.** ``sql/invoice_tax.sql`` baut die Aufschluesselung
       ausschliesslich aus Steuerbuchungen (``ZPOS_CDT=2``). Buchungen mit
       0 % MwSt — CityTax, Kurtaxe, durchlaufende Posten — haben gar keine
       Steuerbuchung, erscheinen also nie im Breakdown. Die Positionszeile
       wird in ``sql/invoice_lines.sql`` aber korrekt als ``Z`` klassifiziert
       (Steuersumme je TAXLINK = 0). Ergebnis ohne diesen Schritt: Position
       ``Z``, BG-23 ohne ``Z`` → KoSIT BR-Z-01.
       Die Netto-Summe der betroffenen Positionen steckt bereits in BT-106
       (``sql/invoice_totals.sql`` nutzt dieselbe Zeilenlogik), das Ergaenzen
       der Gruppe stellt also zugleich BR-CO-13 wieder her.

    2. **Doppelte Gruppe.** Der Breakdown gruppiert je Steuercode
       (``ZTCD_ID``), nicht je Kategorie/Satz. Zwei Steuercodes mit gleichem
       Satz ergeben zwei Zeilen — BR-Z-01/BR-S-01 verlangen aber *exactly
       one*. Solche Gruppen werden hier summiert zusammengefasst.

    Nur Kategorien aus ``_ZERO_TAX_CATEGORIES`` werden neu angelegt: dort ist
    der Steuerbetrag zwingend 0, der Wert also eindeutig ableitbar. Fuer eine
    fehlende ``S``-Gruppe waere er es nicht — dann bleibt es beim Original,
    damit die Suite8-Rundung (gegen Brutto) nicht ueberschrieben wird.

    Gibt ein NEUES Invoice-Dict zurueck (Original unangetastet).
    """
    breakdown = invoice.get("tax_breakdown") or []
    lines = invoice.get("lines") or []
    allowances = invoice.get("allowances") or []

    def _dec(v) -> Decimal:
        try:
            return Decimal(str(v if v not in (None, "") else 0))
        except (InvalidOperation, ValueError):
            return Decimal(0)

    # (1) Vorhandene Gruppen je (Kategorie, Satz) zusammenfassen — Reihenfolge
    #     der ersten Nennung bleibt erhalten.
    merged: dict = {}
    for b in breakdown:
        key = _cat_key(b.get("taxcategoryid"), b.get("taxcategorypercent"))
        slot = merged.get(key)
        if slot is None:
            slot = dict(b)
            slot["taxcategoryid"]      = key[0]
            slot["taxcategorypercent"] = key[1]
            slot["taxableamount"]      = _dec(b.get("taxableamount"))
            slot["taxamount"]          = _dec(b.get("taxamount"))
            merged[key] = slot
        else:
            slot["taxableamount"] += _dec(b.get("taxableamount"))
            slot["taxamount"]     += _dec(b.get("taxamount"))

    # (2) Tatsaechlich verwendete Kategorien samt Netto-Summe einsammeln.
    #     Allowances mindern die Bemessungsgrundlage ihrer Kategorie.
    used: dict = {}
    for ln in lines:
        key = _cat_key(ln.get("classifiedtaxcategoryid"),
                       ln.get("classifiedtaxcategorypercent"))
        used[key] = used.get(key, Decimal(0)) + _dec(
            ln.get("lineextensionamountnet") or ln.get("lineextensionamount"))
    for al in allowances:
        key = _cat_key(al.get("category"), al.get("percent"))
        used[key] = used.get(key, Decimal(0)) - _dec(al.get("amount"))

    # (3) Fehlende Nullsteuer-Gruppen ergaenzen.
    for key, net in used.items():
        if key in merged or key[0] not in _ZERO_TAX_CATEGORIES:
            continue
        merged[key] = {
            "taxcategoryid":      key[0],
            "taxcategorypercent": key[1],
            "taxableamount":      net,
            "taxamount":          Decimal(0),
        }

    out = dict(invoice)
    out["tax_breakdown"] = [
        {**slot,
         "taxableamount": str(slot["taxableamount"].quantize(Decimal("0.01"))),
         "taxamount":     str(slot["taxamount"].quantize(Decimal("0.01")))}
        for slot in merged.values()
    ]
    return out


RUNDUNGSAUSGLEICH_MODI = ("aus", "position", "abschlag")
_RUNDUNGSAUSGLEICH_GRUND = "Rundungsausgleich"


def _apply_rundungsausgleich(invoice: dict, mode: str) -> dict:
    """Steueraufschluesselung (BG-23) exakt zu den Positionen passend machen.

    Suite8 rundet die Steuer je Buchung. Bei vielen kleinen Bruttobuchungen
    weicht die Summe davon deutlich von Bemessung x Satz ab, und die
    Bemessung aus den Suite8-Steuerbuchungen passt nicht zur Positionssumme.
    KoSIT toleriert bei BR-S-08/BR-CO-17 +-1 EUR, Empfaenger wie SAP pruefen
    exakt.

    Je Standard-Steuersatz (S, Satz > 0):
      Brutto    = Bemessung der Positionen/Zu-/Abschlaege + bisherige Steuer
                  (also der Endbetrag, den die Rechnung ohne Ausgleich haette)
      Steuer    = Brutto x Satz / (100 + Satz), einmal kaufmaennisch gerundet
      Bemessung = Brutto - Steuer
    Den Rest zwischen Positionssumme und neuer Bemessung traegt
      "position": die betragsgroesste Position des Satzes (Preis 4-stellig neu),
      "abschlag": ein Abschlag bzw. Zuschlag "Rundungsausgleich" (BG-20/21).
    Endbetrag, Vorauszahlung und Zahlbetrag bleiben gleich.

    Gibt ein NEUES Invoice-Dict zurueck (Original unangetastet).
    """
    if mode not in ("position", "abschlag"):
        return invoice
    cent = Decimal("0.01")

    def _dec(v) -> Decimal:
        try:
            return Decimal(str(v if v not in (None, "") else 0))
        except (InvalidOperation, ValueError):
            return Decimal(0)

    def _net(ln) -> Decimal:
        return _dec(ln.get("lineextensionamountnet") or ln.get("lineextensionamount"))

    lines = [dict(ln) for ln in invoice.get("lines") or []]
    allowances = [dict(a) for a in invoice.get("allowances") or []]
    charges = [dict(c) for c in invoice.get("charges") or []]
    breakdown = [dict(b) for b in invoice.get("tax_breakdown") or []]

    changed = False
    for b in breakdown:
        key = _cat_key(b.get("taxcategoryid"), b.get("taxcategorypercent"))
        cat, pct = key
        if cat != "S" or pct <= 0:
            continue
        group = [ln for ln in lines
                 if _cat_key(ln.get("classifiedtaxcategoryid"),
                             ln.get("classifiedtaxcategorypercent")) == key]
        basis = (sum((_net(ln) for ln in group), Decimal(0))
                 - sum((_dec(a.get("amount")) for a in allowances
                        if _cat_key(a.get("category"), a.get("percent")) == key), Decimal(0))
                 + sum((_dec(c.get("amount")) for c in charges
                        if _cat_key(c.get("category"), c.get("percent")) == key), Decimal(0)))
        gross = basis + _dec(b.get("taxamount"))
        tax = (gross * pct / (Decimal(100) + pct)).quantize(cent, rounding=ROUND_HALF_UP)
        taxable = gross - tax
        rest = taxable - basis
        if rest == 0 and _dec(b.get("taxableamount")) == taxable and _dec(b.get("taxamount")) == tax:
            continue
        changed = True
        b["taxableamount"] = str(taxable)
        b["taxamount"] = str(tax)
        if rest == 0:
            continue
        if mode == "position" and group:
            target = max(group, key=_net)
            new_net = _net(target) + rest
            target["lineextensionamountnet"] = str(new_net)
            qty = _dec(target.get("invoicedquantity")) or Decimal(1)
            target["priceamount"] = str(abs(new_net / qty).quantize(Decimal("0.0001"),
                                                                    rounding=ROUND_HALF_UP))
            target.pop("vatparts", None)
        else:
            entry = {"amount": str(abs(rest)), "category": cat, "percent": pct,
                     "reason": _RUNDUNGSAUSGLEICH_GRUND}
            (charges if rest > 0 else allowances).append(entry)

    if not changed:
        return invoice

    sum_lines = sum((_net(ln) for ln in lines), Decimal(0)).quantize(cent)
    sum_allow = sum((_dec(a.get("amount")) for a in allowances), Decimal(0)).quantize(cent)
    sum_charge = sum((_dec(c.get("amount")) for c in charges), Decimal(0)).quantize(cent)
    tax_total = sum((_dec(b.get("taxamount")) for b in breakdown), Decimal(0)).quantize(cent)
    tax_excl = sum_lines - sum_allow + sum_charge
    tax_incl = tax_excl + tax_total

    out = dict(invoice)
    out["lines"] = lines
    out["allowances"] = allowances
    out["charges"] = charges
    out["tax_breakdown"] = breakdown
    out["totals"] = dict(invoice.get("totals") or {})
    out["totals"]["invoicenet"] = str(sum_lines)
    out["totals"]["allowancetotalamount"] = str(sum_allow)
    out["totals"]["chargetotalamount"] = str(sum_charge)
    out["totals"]["taxexclusiveamount"] = str(tax_excl)
    out["totals"]["invoicetaxtotal"] = str(tax_total)
    # Brutto je Satz ist unveraendert, also auch Endbetrag, Vorauszahlung und
    # Zahlbetrag im Kopf - die bleiben, wie sie sind.
    out["totals"]["invoicegross"] = str(tax_incl)
    return out


def _make_positive_for_credit_note(invoice: dict) -> dict:
    """UBL CreditNote verlangt POSITIVE Werte im Body. Suite8 liefert sie
    bei Gutschriften aber negativ (Sum<0). Diese Funktion wandelt alle
    Line-Werte, Tax-Breakdown-Werte, Totals UND header.payableamount /
    header.prepaidamount in positive Betraege um. Plus Z-Normalisierung
    und 0/0-Breakdown-Filter (BR-Z-08, BR-CO-17).

    Wird nur fuer CreditNotes aufgerufen, NICHT fuer regulaere Invoices.
    Gibt ein NEUES Dict zurueck (Original unangetastet).
    """
    # Z-Normalisierung + 0/0-Filter zuerst (KoSIT BR-Z-08 / BR-CO-17)
    norm_lines, norm_breakdown = _normalize_tax_categories(
        invoice.get("lines") or [],
        invoice.get("tax_breakdown") or [],
    )

    out = dict(invoice)

    # Header kopieren UND payable/prepaid abs()'d (BR-CO-16-Konsistenz)
    out["header"] = dict(invoice.get("header") or {})
    for key in ("payableamount", "prepaidamount"):
        v = out["header"].get(key)
        if v is None or v == "":
            continue
        try:
            out["header"][key] = str(abs(Decimal(str(v))))
        except (InvalidOperation, ValueError):
            pass

    # Lines: Vorzeichen der GANZEN Gutschrift umdrehen (nicht abs() je Zeile),
    # sonst stimmt bei einer gemischten Gutschrift (Storno-Positionen plus eine
    # positive Buchung) die Positionssumme nicht mehr mit BT-106 (BR-CO-10).
    # VOID-Stornos liefern positive Zeilen -> Faktor +1. Der Preis bleibt
    # immer positiv (BR-27), die Menge traegt das Vorzeichen.
    def _net_of(ln):
        try:
            return Decimal(str(ln.get("lineextensionamountnet") or ln.get("lineextensionamount") or 0))
        except (InvalidOperation, ValueError):
            return Decimal(0)
    factor = Decimal(-1) if sum(_net_of(ln) for ln in norm_lines) < 0 else Decimal(1)
    out["lines"] = []
    for ln in norm_lines:
        for key in ("lineextensionamount", "lineextensionamountnet", "invoicedquantity"):
            v = ln.get(key)
            if v is None:
                continue
            try:
                d = Decimal(str(v)) * factor
                ln[key] = format(d.normalize(), "f") if key == "invoicedquantity" else str(d)
            except (InvalidOperation, ValueError):
                pass
        if ln.get("priceamount") is not None:
            try:
                ln["priceamount"] = str(abs(Decimal(str(ln["priceamount"]))))
            except (InvalidOperation, ValueError):
                pass
        out["lines"].append(ln)

    # Breakdown: Betraege positiv - ausser die (schon umgedrehten) Positionen
    # der Kategorie ergeben zusammen einen negativen Betrag. Bei einer
    # gemischten Gutschrift (Erstattung 7 % minus Gebuehr 0 %) traegt die
    # Gruppe der Gegenbuchung dann das Minus wie ihre Positionen, sonst
    # passt die Gruppe nicht zur Positionssumme (BR-Z-08 / BR-S-08).
    je_kategorie: dict = {}
    for ln in out["lines"]:
        key = _cat_key(ln.get("classifiedtaxcategoryid"), ln.get("classifiedtaxcategorypercent"))
        je_kategorie[key] = je_kategorie.get(key, Decimal(0)) + _net_of(ln)
    out["tax_breakdown"] = []
    for b in norm_breakdown:
        key = _cat_key(b.get("taxcategoryid"), b.get("taxcategorypercent"))
        sign = Decimal(-1) if je_kategorie.get(key, Decimal(0)) < 0 else Decimal(1)
        for key in ("taxableamount", "taxamount"):
            v = b.get(key)
            if v is None:
                continue
            try:
                d = abs(Decimal(str(v)))
                b[key] = str(d * sign if d else d)      # kein "-0.00"
            except (InvalidOperation, ValueError):
                pass
        out["tax_breakdown"].append(b)

    # Totals abs()'d (inkl. spay_cl, taxexcl, allowancetotal)
    out["totals"] = dict(invoice.get("totals") or {})
    for key in ("invoicenet", "invoicegross", "invoicetaxtotal", "spay_cl",
                "taxexclusiveamount", "allowancetotalamount"):
        v = out["totals"].get(key)
        if v is None:
            continue
        try:
            out["totals"][key] = abs(float(v))
        except (TypeError, ValueError):
            pass
    return out


def _de_betrag(wert: Decimal) -> str:
    """1234.5 -> '1.234,50'"""
    return f"{wert:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def zahlungstext(invoice: dict, prepared: dict) -> Optional[str]:
    """Text fuer BT-20 bei einer vollstaendig beglichenen Rechnung:

      "Rechnung bereits beglichen am 03.12.2026 mit 107,00 EUR Visa sowie am ..."
      "Rechnung per Vorauszahlung beglichen # <Anzahlungsrechnung> sowie # ..."
      beides: "Rechnung per Vorauszahlung beglichen # ... sowie am ... mit ..."

    ``invoice`` ist die Rechnung wie gelesen (Anzahlungszeilen, Zahlungen),
    ``prepared`` die fertig gerechnete (Zahlbetrag, bereits gezahlt). Kein
    Text, wenn noch etwas offen ist oder die Zahlungen den bezahlten Betrag
    nicht genau erklaeren (z. B. Rueckzahlung) - lieber nichts als Falsches."""
    from modules.invoice_fetcher import is_deposit_line
    header = prepared.get("header") or {}
    try:
        payable = Decimal(str(header.get("payableamount") or 0))
        prepaid = Decimal(str(header.get("prepaidamount") or 0))
        zahlungen = [(str(z.get("datum") or "")[:10], str(z.get("zahlart") or "").strip(),
                      Decimal(str(z.get("betrag") or 0))) for z in invoice.get("zahlungen") or []]
    except (InvalidOperation, ValueError, AttributeError):
        return None
    if abs(payable) >= Decimal("0.005"):
        return None
    if any(b <= 0 or not z or len(d) != 10 for d, z, b in zahlungen):
        return None
    if abs(sum((b for _, _, b in zahlungen), Decimal(0)) - prepaid) > Decimal("0.05"):
        return None
    anzahlungen = sorted({(str(ln.get("depositinvoicedate") or "")[:10], str(ln.get("depositinvoicenumber") or "").strip())
                          for ln in invoice.get("lines") or [] if is_deposit_line(ln)})
    if any(not nr for _, nr in anzahlungen):
        return None
    waehrung = header.get("documentcurrencycode") or "EUR"
    teile = [f"# {nr}" for _, nr in anzahlungen]
    for d, z, b in zahlungen:
        j, m, t = d.split("-")
        teile.append(f"am {t}.{m}.{j} mit {_de_betrag(b)} {waehrung} {z}")
    if not teile:
        return None
    anfang = "Rechnung per Vorauszahlung beglichen " if anzahlungen else "Rechnung bereits beglichen "
    return anfang + " sowie ".join(teile)


def render(invoice: dict, version: str = "3.0") -> bytes:
    """Rendert Invoice-Dict zu XML-Bytes (UTF-8). Waehlt automatisch
    zwischen Invoice- und CreditNote-Template basierend auf is_credit_note().

    Pre-Processing:
    - CreditNote: _make_positive_for_credit_note (alle Betraege positiv)
    - Invoice:    _split_negative_lines_to_allowances (BR-27/BR-S-01-Fixes)
    Beide bekommen anschliessend _reconcile_vat_breakdown (BR-Z-01) und
    _ensure_duedate (BR-CO-25).
    """
    from modules.invoice_fetcher import is_credit_note
    is_cn = is_credit_note(invoice)
    if is_cn:
        prepared = _make_positive_for_credit_note(invoice)
        # CreditNote-Template mit '380' waere immer falsch (z. B. VOID-Storno,
        # fuer den das SQL '380' liefert) — Typcode hier verbindlich setzen.
        prepared["header"]["invoicetypecode"] = "381"
        tmpl_name = f"creditnote_{version}.xml.j2"
    else:
        prepared = _split_negative_lines_to_allowances(invoice)
        tmpl_name = f"xrechnung_{version}.xml.j2"
    # Muss NACH Split/Positivierung laufen: erst dann stehen die endgueltigen
    # Positions- und Allowance-Kategorien fest, gegen die BG-23 abgeglichen wird.
    prepared = _reconcile_vat_breakdown(prepared)
    # Nach dem Abgleich: erst jetzt stehen alle BG-23-Gruppen fest.
    prepared = _apply_rundungsausgleich(
        prepared, str(invoice.get("rundungsausgleich") or "aus").strip().lower())
    prepared = _ensure_duedate(prepared, is_credit_note=is_cn)
    # BT-20: beglichene Rechnung nennt Zahlung(en) bzw. Anzahlungsrechnung
    if not is_cn and not str(prepared["header"].get("paymentterms") or "").strip():
        text = zahlungstext(invoice, prepared)
        if text:
            prepared["header"] = dict(prepared["header"], paymentterms=text)
    template = _env.get_template(tmpl_name)
    return template.render(**prepared).encode("utf-8")


def validate_xsd(xml_bytes: bytes, version: str = "3.0.2", credit_note: bool = False) -> None:
    """Validiert XML gegen UBL-2.1-Schema falls vorhanden. Sonst No-Op + Warnung im Log.
    Wirft XmlBuildError bei Schema-Fehler.

    credit_note=True wechselt zum UBL-CreditNote-XSD.
    """
    sub = "UBL-CreditNote-2.1.xsd" if credit_note else "UBL-Invoice-2.1.xsd"
    xsd_path = VALIDATION_DIR / f"xrechnung-{version}" / "ubl-2.1" / "maindoc" / sub
    if not xsd_path.exists():
        # Schema noch nicht installiert - silent skip
        return
    schema = etree.XMLSchema(etree.parse(str(xsd_path)))
    try:
        doc = etree.fromstring(xml_bytes)
    except etree.XMLSyntaxError as e:
        raise XmlBuildError(f"XML-Syntax-Fehler: {e}")
    if not schema.validate(doc):
        errors = [str(e) for e in schema.error_log]
        raise XmlBuildError("XML-Schema-Validierung fehlgeschlagen:\n" + "\n".join(errors))


def build_and_validate(invoice: dict, version: str = "3.0", xsd_version: str = "3.0.2") -> bytes:
    """Convenience: rendert + validiert (XSD only)."""
    from modules.invoice_fetcher import is_credit_note
    xml = render(invoice, version)
    validate_xsd(xml, version=xsd_version, credit_note=is_credit_note(invoice))
    return xml
