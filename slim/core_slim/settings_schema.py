"""
slim/core_slim/settings_schema.py
---------------------------------
Beschreibung jeder Einstellung, die die Oberfläche anbietet: Datei, Schlüssel,
Typ, Prüfung, Erklärtext, ob geheim und ob ein Neustart nötig ist.

Die Dateien bleiben, wo sie sind (slim/config/*.json); unbekannte Schlüssel
in den Dateien bleiben beim Speichern erhalten.
"""
import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from modules.invoice_fetcher import BT13_FELD_STANDARD, bt13_feld_pruefen, bt13_feldauswahl
from modules.xrechnung_filter import karteitypen_auswahl


class SettingError(ValueError):
    pass


@dataclass(frozen=True)
class Setting:
    key: str
    file: str
    label: str
    help: str
    type: str = "str"            # str | int | bool | list | select | multi | secret
    restart: bool = False
    choices: tuple = ()
    minimum: Optional[int] = None
    maximum: Optional[int] = None
    check: Optional[Callable[[Any], None]] = None
    default: Any = None
    info: str = ""               # ausfuehrliche Erklaerung (HTML aus diesem Modul) hinter dem (!)-Knopf
    # Auswahl, die erst zur Laufzeit feststeht (z. B. Felder aus der Datenbank):
    # liefert [(Wert, Beschriftung)]. Dann prueft `check` den Wert, nicht `choices`.
    choices_from: Optional[Callable[[], list]] = None
    labels: tuple = ()           # feste Beschriftungen ((Wert, Text), ...) fuer `choices`


@dataclass(frozen=True)
class Section:
    id: str
    label: str
    settings: tuple = field(default_factory=tuple)
    page: str = ""               # Menuepunkt: xrechnung | hotel | system


def _regex_with_group(value: str) -> None:
    """Gleiche Regel wie Setup-Wizard und Pattern-Seite: kompilierbar und GENAU
    eine der Gruppen (?P<zinv_number>...) / (?P<zinv_id>...)."""
    if not value:
        return
    from modules.suite8_pattern import PatternMatchError, validate_pattern
    try:
        validate_pattern(value)
    except PatternMatchError as e:
        raise SettingError(str(e))


def _attachment_name(value: str) -> None:
    if "{zinv_number}" not in (value or ""):
        raise SettingError("muss {zinv_number} enthalten")


def _ip_list(values: list) -> None:
    for v in values:
        try:
            ipaddress.ip_network(str(v).strip(), strict=False)
        except ValueError:
            raise SettingError(f"{v!r} ist keine IP-Adresse und kein Netz (z. B. 192.168.1.0/24)")


def _gastzeile(value: str) -> None:
    import string
    try:
        names = {f for _, f, _, _ in string.Formatter().parse(value or "") if f is not None}
    except ValueError as e:
        raise SettingError(f"Vorlage ungültig ({e})")
    unknown = names - {"gast", "zimmer", "anreise", "abreise"}
    if unknown:
        raise SettingError("unbekannte Platzhalter: " + ", ".join(sorted(unknown)))


def _github_name(value: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value or "") or ".." in value:
        raise SettingError("nur Buchstaben, Ziffern, Punkt, Bindestrich, Unterstrich (max. 100)")


def _kanal(value: str) -> None:
    """Update-Kanal: leer = Standard, sonst ein kurzer Name wie AHORN."""
    if value and not re.fullmatch(r"[A-Za-z0-9]{1,30}", value):
        raise SettingError("nur Buchstaben und Ziffern (max. 30), leer = Standard")


def _local_dir(value: str) -> None:
    """Nur lokale absolute Ordner: Aus dem Client-Ordner lädt Slim
    Programmbibliotheken, ein Netzwerkpfad wäre ein Einfallstor."""
    if not value:
        return
    v = value.replace("/", "\\")
    if v.startswith("\\\\") or not re.match(r"^[A-Za-z]:\\", v):
        raise SettingError(r"lokaler absoluter Ordner erwartet (z. B. C:\oracle\instantclient), kein Netzwerkpfad")


def _email(value: str) -> None:
    if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise SettingError("keine gültige E-Mail-Adresse")


def _karteitypen(values: list) -> None:
    for v in values:
        if not re.fullmatch(r"\d{1,6}", str(v)):
            raise SettingError(f"{v!r} ist kein Karteityp")


def _mindestbetrag(value: str) -> None:
    if value and not re.fullmatch(r"\d{1,9}\.\d{2}", value):
        raise SettingError("Betrag erwartet, z. B. 250 oder 249,99 (leer = keine Grenze)")


def _bt13_feld(value: str) -> None:
    try:
        bt13_feld_pruefen(value)
    except ValueError as e:
        raise SettingError(str(e))


def _ad_namen(value) -> None:
    from slim.core_slim.ad_login import NAME_RE
    for n in value or []:
        if not NAME_RE.fullmatch(n):
            raise SettingError(f"„{n}“: nur Buchstaben, Ziffern, Punkt, Bindestrich und Unterstrich (höchstens 32 Zeichen)")


def _ad_server(value) -> None:
    from slim.core_slim.ad_login import HOST_RE
    for h in value or []:
        if not HOST_RE.fullmatch(h):
            raise SettingError(f"„{h}“ ist kein Rechnername")


def _ad_domain(value: str) -> None:
    from slim.core_slim.ad_login import HOST_RE
    if value and not HOST_RE.fullmatch(value):
        raise SettingError("Domänenname erwartet, z. B. haus.local")


def _datei(value: str) -> None:
    if value and not Path(value).is_file():
        raise SettingError("Diese Datei gibt es auf dem Server nicht")


_INFO_AD = """
<h3>Anmeldung mit den Windows-Benutzern (Active Directory)</h3>
<p>Die Benutzer melden sich an Slim mit demselben Namen und Passwort an wie an
Windows. Slim fragt dazu den Domänencontroller. Der Slim-Rechner muss
<b>nicht</b> in der Domäne sein, er muss den Domänencontroller nur im Netz
erreichen. Das Passwort wird nicht gespeichert.</p>
<h3>Verfahren</h3>
<ul>
<li><b>Kerberos (Port 88)</b> – dasselbe Verfahren, mit dem sich Windows an
der Domäne anmeldet. Braucht kein Zertifikat und funktioniert auch, wenn die
Domäne signierte LDAP-Verbindungen verlangt. Das Passwort geht nicht über das
Netz. Unter „Domäne“ muss der volle Name stehen (haus.local), kein Kurzname.
<b>Empfohlen, wenn der Domänencontroller kein Zertifikat hat.</b></li>
<li><b>LDAPS (Port 636)</b> – die Verbindung ist verschlüsselt. Der
Domänencontroller braucht dafür ein Zertifikat. Bricht „Verbindung testen“
mit „Verbindung abgebrochen“ ab, hat er keines.</li>
<li><b>NTLM über Port 389</b> – für Domänencontroller ohne Zertifikat. Das
Passwort geht dabei nicht über das Netz, die Verbindung selbst ist aber nicht
verschlüsselt und nicht gegen Umleiten geschützt. Nur in einem internen Netz
verwenden. Verlangt die Domäne signierte LDAP-Verbindungen, lehnt sie dieses
Verfahren ab; die Anmeldung meldet das dann.</li>
</ul>
<p><b>Sicherheit:</b> Nur LDAPS mit Zertifikatsprüfung beweist, dass Slim
wirklich mit dem Domänencontroller spricht. Bei Kerberos und NTLM könnte
jemand, der im Netz die Antworten des Domänencontrollers fälschen kann, sich
mit einem selbst gewählten Passwort anmelden. Beide Verfahren deshalb nur in
einem internen, vertrauenswürdigen Netz verwenden und die Verwalter-Rolle
sparsam vergeben.</p>
<h3>Wer darf sich anmelden?</h3>
<p>Eingetragen wird der <b>Anfang des Benutzernamens</b>. „ACC“ lässt ACC,
ACC1, ACC13 … zu (nach dem Anfang dürfen nur Ziffern folgen), nicht aber
ACCOUNT. Groß- und Kleinschreibung spielt keine Rolle. Ein vollständiger Name
wie GM14 lässt genau diesen Benutzer zu.</p>
<p><b>Beispiel:</b> „Dürfen ansehen“ = ACC, RES und „Dürfen verwalten“ = GM:
ACC13 und RES2 sehen Übersicht und Rechnungen, GM14 darf zusätzlich
Einstellungen ändern. FO7 kommt nicht hinein. Steht ein Name in beiden Listen,
gilt „verwalten“.</p>
<h3>Lokale Benutzer</h3>
<p>Ist die Anmeldung eingeschaltet, können sich lokale Benutzer (Menü
Benutzer) nur noch mit der Rolle „verwalten“ anmelden. Dieser Verwalter ist
der Notzugang, falls der Domänencontroller nicht erreichbar ist.</p>
<h3>Zertifikat (nur LDAPS)</h3>
<p>Der Name unter „Domänencontroller“ muss der Name sein, der im Zertifikat
des Domänencontrollers steht (z. B. dc1.haus.local), keine IP-Adresse. Kennt
der Slim-Rechner die Zertifizierungsstelle der Domäne nicht, entweder deren
Stammzertifikat in Windows unter „Vertrauenswürdige Stammzertifizierungsstellen“
importieren oder als Datei (PEM) hinterlegen und unten eintragen.
„Verbindung testen“ prüft die gespeicherten Angaben.</p>
"""

C, H, A, U = "connection.json", "hotel.json", "app_settings.json", "update.json"

_INFO_RUNDUNGSAUSGLEICH = """
<h3>Warum es den Rundungsausgleich gibt</h3>
<p><b>So rechnet Suite8:</b> Die Preise sind Bruttopreise. Zu jeder einzelnen
Buchung bucht Suite8 eine eigene Steuerbuchung und rundet sie auf den Cent –
jede Buchung ist für Journal und Tagesabschluss in sich abgeschlossen.</p>
<p><b>Beispiel:</b> 67 × Frühstück zu 3,85 € brutto mit 19 %. Genau wären es je
Buchung 0,6147 € Steuer, gerundet 0,61 € (netto 3,24 €). Zusammen
<b>40,87 € Steuer</b>. Rechnet man die Steuer einmal auf die Summe
(257,95 € × 19 / 119), sind es <b>41,19 €</b>. Die 0,32 € entstehen nur durch
das Runden je Buchung.</p>
<p><b>Was die XRechnung verlangt:</b> Je Steuersatz muss die
Bemessungsgrundlage genau der Summe der Positionen entsprechen (Regel BR-S-08)
und die Steuer genau Bemessungsgrundlage × Steuersatz sein (BR-CO-17). Der
KoSIT-Validator lässt bis zu 1 € Abweichung durch und meldet deshalb
„gültig“. Strenge Empfänger wie <b>SAP</b> prüfen auf den Cent und lehnen die
Rechnung ab.</p>

<h3>Die drei Einstellungen</h3>
<ul>
<li><b>aus</b> – die XRechnung übernimmt die Werte aus Suite8 unverändert. Die
Regeln BR-S-08/BR-CO-17 sind dann um Cent verletzt, strenge Empfänger lehnen
ab.</li>
<li><b>position</b> – je Steuersatz rechnet Slim vom Brutto aus: Steuer =
Brutto × Satz / (100 + Satz), einmal gerundet; Bemessungsgrundlage = Brutto −
Steuer. Den Rest von wenigen Cent bekommt die <b>größte Position</b> des
Steuersatzes (ihr Einzelpreis wird 4-stellig angepasst). Im Beispiel:
Frühstück 216,76 € statt 217,08 €.</li>
<li><b>abschlag</b> (Standard) – dieselbe Rechnung, aber alle Positionen bleiben wie in
Suite8. Der Rest steht als eigener <b>Abschlag bzw. Zuschlag
„Rundungsausgleich“</b> mit dem Steuersatz in der Rechnung. Im Beispiel:
Frühstück 217,08 € und Abschlag 0,32 €.</li>
</ul>
<p><b>position oder abschlag?</b> Beide liefern dieselbe Steuer und denselben
Endbetrag. „position“ ist unauffälliger, ändert aber eine Position um Cent.
„abschlag“ lässt alle Positionen unverändert und zeigt die Differenz offen als
eigene Zeile.</p>

<h3>Ergebnis: Datenbank, PDF und XML im Vergleich</h3>
<table>
<tr><th></th><th>Datenbank (Suite8)</th><th>PDF-Rechnung</th><th>XML „aus“</th><th>XML „position“</th><th>XML „abschlag“</th></tr>
<tr><th>Endbetrag</th><td>Suite8</td><td>wie Suite8</td><td>wie Suite8</td><td>wie Suite8</td><td>wie Suite8</td></tr>
<tr><th>Steuer</th><td>Summe der Steuerbuchungen</td><td>wie Suite8</td><td>je Buchung gerundet</td><td>je Satz neu berechnet, weicht um Cent ab</td><td>je Satz neu berechnet, weicht um Cent ab</td></tr>
<tr><th>Positionen netto</th><td>Suite8</td><td>wie Suite8</td><td>wie Suite8</td><td>eine Position je Satz um Cent geändert</td><td>wie Suite8</td></tr>
<tr><th>Zusätzliche Zeile</th><td>–</td><td>–</td><td>–</td><td>–</td><td>„Rundungsausgleich“ je Satz</td></tr>
<tr><th>Strenge Prüfung (z. B. SAP)</th><td>–</td><td>–</td><td>Ablehnung möglich</td><td>angenommen</td><td>angenommen</td></tr>
</table>

<h3>Was das für die Buchhaltung heißt</h3>
<ul>
<li>Slim ändert <b>nichts in Suite8</b>: Buchungen, Journal und PDF bleiben,
wie sie sind. Nur die XRechnung wird anders gerechnet.</li>
<li>Die Steuer in der XRechnung kann daher je Rechnung um einige Cent von den
Suite8-Steuerbuchungen abweichen, mal nach oben, mal nach unten.</li>
<li>Bei einer E-Rechnung ist die XRechnung das maßgebliche Dokument. Weist sie
mehr Steuer aus als gebucht, wird der ausgewiesene Betrag geschuldet
(§ 14c UStG). Es geht um Cent, sollte aber vor dem Einschalten mit
Buchhaltung bzw. Steuerberatung abgestimmt werden.</li>
<li>Die saubere Lösung an der Quelle wäre, dass Suite8 die Steuer je Rechnung
und Steuersatz statt je Buchung rechnet. Das ist eine Frage an den
Suite8-Support.</li>
</ul>
"""


_INFO_BT10 = """
<h3>Woher die Käuferreferenz (BT-10) kommt</h3>
<ol>
<li><b>Freitext 1 bis 4</b> aus dem Rechnungsfenster – nur die hier eingeschalteten.
Es gilt der erste gefüllte eingeschaltete Freitext, in der Reihenfolge 1 → 4. Er hat
Vorrang vor der DXR-Mitgliedschaft.</li>
<li><b>DXR-Mitgliedschaft</b> am Rechnungsempfänger
(<b>Leitweg-ID bzw. Käuferreferenz</b>) – gilt, wenn kein eingeschalteter Freitext
gefüllt ist.</li>
<li>Ist beides leer, steht wie bisher der Name des Profils in BT-10.</li>
</ol>
<p><b>Achtung:</b> Schalten Sie nur Freitexte ein, die das Haus wirklich für die
Käuferreferenz nutzt. Steht in einem eingeschalteten Freitext etwas anderes (etwa ein
Hinweis an den Gast), ersetzt dieser Text die Leitweg-ID aus dem Profil.</p>
<h3>Wo stehen die Freitexte in Suite8?</h3>
<p>Rechtsklick im Rechnungsfenster → „Bearbeite gewähltes Fenster“ → Reiter „Text“.
Die vier Zeilen dort sind Freitext 1 bis 4.</p>
<h3>Was davon steht sonst in der XRechnung?</h3>
<ul>
<li><b>Freitext 1</b> erscheint immer als Hinweis (BT-22) in der XRechnung,
eingeschaltet zusätzlich als Käuferreferenz.</li>
<li><b>Freitext 2 bis 4</b> erscheinen nur in der XRechnung, wenn sie hier eingeschaltet
sind – dann als Käuferreferenz.</li>
</ul>
"""


_INFO_BT13 = """
<p><b>Nur für Installer.</b> Wer hier ein Feld wählt, muss die Suite8-Datenbank
kennen. Für das Hotelpersonal ist diese Einstellung nicht gedacht.</p>
<h3>Was ist BT-13?</h3>
<p>BT-13 ist die <b>Bestellnummer des Käufers</b>: die Nummer, unter der der
Rechnungsempfänger die Leistung bei sich bestellt oder gebucht hat. Sein
Buchhaltungssystem ordnet die Rechnung damit dem eigenen Vorgang zu und kann
sie ohne Rückfrage prüfen und bezahlen. Das Feld ist freiwillig.</p>
<h3>Wofür ist es hier gedacht?</h3>
<p>Typischer Fall ist die Abrechnung mit <b>Reiseveranstaltern</b>: Der
Veranstalter gibt zu jeder Buchung eine Voucher-Nummer mit und sucht die
Rechnung später darüber. Genauso passt jede andere Nummer, die der Empfänger
zur Buchung vergeben hat, etwa eine Auftrags- oder Bestellnummer.</p>
<h3>Welches Feld wählen?</h3>
<p>Die Auswahl zeigt die Text- und Zahlenfelder der Tabellen <b>YRES</b>
(Reservierung) und <b>YRCF</b> (Zusatzfelder der Reservierung), so wie diese
Suite8 sie gerade hat. Slim liest die Liste bei jedem Öffnen der Seite aus der
Datenbank. Angepasste Felder, die es nur in diesem Haus gibt, stehen deshalb
mit in der Liste.</p>
<ol>
<li><b>Prüfen, ob das Feld schon genutzt wird.</b> Ein Feld, das bereits für
etwas anderes gefüllt wird, liefert falsche Bestellnummern.</li>
<li><b>Das Feld per Screen Painting in die Reservierungsmaske einbinden</b>,
damit Reservierung oder Rezeption die Nummer eintragen können.</li>
<li><b>Hier auswählen und speichern.</b> Die Wahl gilt für jede Rechnung ab
dem nächsten Abruf.</li>
</ol>
<h3>Wie kommt der Wert in die Rechnung?</h3>
<ul>
<li>Slim liest das Feld für jede Reservierung, deren Buchungen auf der
Rechnung stehen.</li>
<li>Bei mehreren Reservierungen stehen alle Werte in BT-13, ohne Doppelte,
durch Komma getrennt.</li>
<li>Ist das Feld bei keiner Reservierung gefüllt, bleibt BT-13 weg. Die
Rechnung geht trotzdem raus.</li>
<li>Gibt es das gewählte Feld in der Datenbank nicht mehr, bleibt BT-13
ebenfalls weg; im Protokoll des Dienstes steht eine Warnung.</li>
</ul>
<h3>Was es nicht ist</h3>
<p>BT-13 ersetzt nicht die Käuferreferenz (<b>BT-10</b>, bei Behörden die
<b>Leitweg-ID</b>). BT-10 ist Pflicht und sagt, an welche Stelle beim Empfänger
die Rechnung geht. BT-13 sagt, zu welcher Bestellung sie gehört.</p>
"""


_INFO_EMPFAENGER = """
<h3>Wie die Auswahl wirkt</h3>
<p>Suite8 sperrt jede Rechnungsmail, bis Slim sie bearbeitet hat. Slim liest
die Rechnung und entscheidet dann:</p>
<ol>
<li><b>Mitgliedschaft geht vor.</b> Hat der Rechnungsempfänger die
DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz) oder die
Nur-XML-Mitgliedschaft, bekommt er immer eine XRechnung.</li>
<li><b>Karteityp.</b> Sind Typen angekreuzt und der Typ des
Rechnungsempfängers ist nicht dabei, gibt Slim die Mail sofort frei.</li>
<li><b>Mindestbetrag.</b> Ist ein Betrag eingetragen und die Rechnung liegt
brutto darunter, gibt Slim die Mail sofort frei.</li>
<li>Sonst hängt Slim wie bisher die XRechnung an.</li>
</ol>
<p>Eine freigegebene Mail verschickt Suite8 sofort, nur mit PDF. Jede solche
Freigabe steht mit Grund im Protokoll und im Verlauf der Rechnung. Auf der
Seite „Rechnung“ lässt sich die XRechnung für eine solche Rechnung bei Bedarf
nachträglich erzeugen.</p>
<h3>Karteitypen</h3>
<p>Die Liste kommt aus dieser Suite8 (Kategorie der Kartei). Firma, Reisebüro
und Reservierungsstelle sind dort getrennte Typen; Gäste stehen unter
„Individuell“. Maßgeblich ist die Kartei, auf die die Rechnung ausgestellt
ist.</p>
<h3>Mindestbetrag</h3>
<p>Verglichen wird der Bruttobetrag der Rechnung, nicht der noch offene
Zahlbetrag. Rechnungen bis 250 Euro brutto sind Kleinbetragsrechnungen und
von der Pflicht zur E-Rechnung ausgenommen. Ob das Haus solche Rechnungen
trotzdem als XRechnung verschicken will, entscheidet es hier.</p>
<h3>Was es nicht ist</h3>
<p>Die Auswahl allein ändert nichts am Trigger in Suite8: Er hält weiter jede
Rechnungsmail an, entschieden wird in Slim. Soll schon der Trigger nach
Karteityp unterscheiden, schalten Sie im Abschnitt „Trigger in Suite8“ die
Einstellung „Karteityp schon im Trigger prüfen“ ein.</p>
"""


_INFO_TRIGGER = """
<h3>Was ist ein Trigger?</h3>
<p>Ein Trigger ist eine kleine Regel, die in der Suite8-Datenbank hinterlegt
ist. Sie läuft von selbst, sobald Suite8 eine Rechnungsmail zum Versand ablegt,
und hält diese Mail kurz an – wie ein Brief, der im Postausgang liegen bleibt.
Slim hängt die XRechnung an und gibt die Mail frei; erst dann verschickt Suite8
sie.</p>
<p><b>Beispiel:</b> Die Rezeption verschickt die Rechnung 4711 an die Muster
GmbH. Der Trigger hält die Mail an, Slim hängt die XRechnung an und gibt die
Mail frei. Die Muster GmbH bekommt PDF und XRechnung.</p>
<h3>Was der Trigger tut</h3>
<p>Der Trigger <b>WMAI_XRECHNUNG_BLOCK</b> in Suite8 hält Rechnungsmails an, bis
Slim sie bearbeitet hat. Im Standard hält er <b>jede</b> Rechnungsmail an; Slim
liest die Rechnung und entscheidet dann (Karteityp, Mindestbetrag). Jede
Entscheidung steht im Protokoll.</p>
<p>Mit den Einstellungen dieses Abschnitts entscheidet schon der Trigger, welche
Mails er gar nicht erst anhält. Solche Mails verschickt Suite8 sofort, nur mit
PDF – auch wenn der Dienst Slim nicht läuft.</p>
<h3>Die Einstellungen und die Empfehlung</h3>
<table>
<tr><th>Einstellung</th><th>Empfehlung</th><th>Warum</th></tr>
<tr><td>Karteityp schon im Trigger prüfen</td><td><b>ein</b>, wenn bei
„Karteitypen mit XRechnung“ Typen angekreuzt sind</td><td>Mails an Gäste werden
nicht angehalten und nicht verzögert. Das Ergebnis ist dasselbe wie bei der
Prüfung in Slim, nur ohne Eintrag im Protokoll.</td></tr>
<tr><td>Rechnungen ohne Steuerbetrag nicht anhalten</td><td><b>aus</b></td>
<td>Slim erzeugt auch für solche Rechnungen eine gültige XRechnung. Eingeschaltet
gehen sie ohne XRechnung hinaus, auch an Empfänger mit Leitweg-ID.</td></tr>
<tr><td>Rechnungen mit Umsatz ohne Steuerbuchung nicht anhalten</td><td><b>aus</b></td>
<td>Umsatz ohne Steuerbuchung ist meist ein Buchungsfehler. Slim hält die
Rechnung an und meldet den Fehler. Eingeschaltet geht sie unbemerkt ohne
XRechnung hinaus.</td></tr>
</table>
<h3>Beispiele</h3>
<ul>
<li><b>Karteityp schon im Trigger prüfen:</b> Angekreuzt sind Firma,
Reisebüro/Agentur und Reservierungsstelle. Eingeschaltet geht die Mail an
Familie Müller (Individuell) sofort hinaus, auch wenn der Dienst Slim nicht
läuft. Ausgeschaltet wird auch sie angehalten; Slim gibt sie nach kurzer Zeit
frei und vermerkt das im Protokoll.</li>
<li><b>Ohne Steuerbetrag:</b> Eine Rechnung enthält nur steuerfreie Posten, oder
19,00 € Steuer und −19,00 € Steuer ergeben zusammen 0,00 €. Eingeschaltet geht
sie ohne XRechnung hinaus, auch an eine Behörde mit Leitweg-ID.</li>
<li><b>Umsatz ohne Steuerbuchung:</b> Der Artikel „Parkplatz 10,00 €“ wurde ohne
Steuersatz angelegt. Ausgeschaltet hält Slim die Rechnung an und zeigt den
Fehler in der Übersicht. Eingeschaltet geht sie unbemerkt ohne XRechnung
hinaus.</li>
</ul>
<h3>Was immer gilt und nicht einstellbar ist</h3>
<ul>
<li>Angehalten werden nur Mails, die die Erkennungsmuster (Betreff, Dateiname)
als Rechnungsmail erkennen.</li>
<li>Hängt schon eine XRechnung an der Mail, hält der Trigger sie nicht noch
einmal an.</li>
<li><b>Im Zweifel anhalten:</b> Findet der Trigger die Rechnung zur Mail nicht
oder scheitert eine Abfrage, hält er die Mail an und Slim entscheidet.</li>
<li>Karteityp: Geprüft werden die Rechnungskartei und der abweichende
Rechnungsempfänger des Rechnungsfensters. Hat eine davon einen angekreuzten Typ,
keinen Typ, die DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz) oder die
Nur-XML-Mitgliedschaft, wird angehalten.</li>
</ul>
<h3>Speichern schreibt den Trigger</h3>
<p>Ändert sich beim Speichern etwas, das im Trigger steht (dieser Abschnitt,
die Erkennungsmuster, die Karteitypen, die Nur-XML-Mitgliedschaft), schreibt
Slim den Trigger sofort neu nach Suite8. Das Ergebnis steht neben
„Gespeichert“.</p>
<ul>
<li>Der neue Trigger wird zuerst zur Probe übersetzt. Ist er fehlerhaft, bleibt
der alte unverändert.</li>
<li>Der alte Trigger wird im Ordner <code>data/trigger_sicherung</code>
gesichert. Ist XRechnung ausgeschaltet, bleibt der Trigger ausgeschaltet.</li>
<li>Ein <b>von Hand angepasster</b> Trigger wird nicht automatisch
überschrieben. Die Warnung oben auf der Seite bietet das Überschreiben an.</li>
<li>Fehlt dem Datenbankbenutzer das Recht, zeigt Slim den Befehl für den
Datenbank-Administrator an.</li>
</ul>
<h3>Was Sie beachten müssen</h3>
<p>Mails, die der Trigger nicht anhält, sieht Slim nicht: kein Eintrag in
Übersicht, Archiv oder Protokoll. Eine XRechnung lässt sich auf der Seite
„Rechnung“ nachträglich erzeugen.</p>
"""


SECTIONS: tuple[Section, ...] = (
    Section("erkennung", "Erkennung und Anhang", (
        Setting("suite8_recognize_subject_pattern", H, "Erkennung im Betreff", "Regulärer Ausdruck, der die Rechnungsnummer aus dem Mail-Betreff liest, mit (?P<zinv_number>...).", check=_regex_with_group, default=r"Rechnung\s+Nr\.?\s*(?P<zinv_number>\d+)"),
        Setting("suite8_recognize_filename_pattern", H, "Erkennung im Dateinamen", "Regulärer Ausdruck für den PDF-Dateinamen, mit (?P<zinv_number>...) oder (?P<zinv_id>...). Leer = nicht verwendet.", check=_regex_with_group, default=""),
        Setting("suite8_attachment_name_template", H, "Name des XML-Anhangs", "Dateiname der XRechnung, muss {zinv_number} enthalten.", check=_attachment_name, default="{zinv_number}.xml"),
        Setting("xml_only_all", H, "Nur XML für alle", "Ein: Jede Rechnungsmail enthält nur die XRechnung, PDF und RTF werden aus der Mail genommen.", type="bool", default=False),
        Setting("xml_only_membership", H, "Membership für Nur-XML", "Kurzbezeichnung des Suite8-Memberships, mit dem ein Rechnungsempfänger nur die XRechnung bekommt. Leer = aus.", default="PDF"),
        Setting("freigabe_nach_tagen", H, "Ohne XRechnung freigeben nach (Tagen)", "Rechnungsmails, die so viele Tage (nach Hoteldatum) noch gesperrt sind (z. B. weil die XRechnung fehlerhaft ist und sich niemand gekümmert hat), gibt Slim frei: Suite8 verschickt sie dann ohne XRechnung, nur mit PDF. Gesucht wird bis 7 Tage darüber hinaus, ältere Mails bleiben gesperrt. Jede Freigabe steht im Protokoll. 0 = nie freigeben. Gilt nicht, solange XRechnung ausgeschaltet ist.", type="int", minimum=0, maximum=365, default=0),
    ), page="xrechnung"),
    Section("inhalt", "Rechnungsinhalt", (
        Setting("gastzeile", H, "Gastzeile (BT-22)", "Hinweis bei genau einem Gast. Platzhalter {gast}, {zimmer}, {anreise}, {abreise}. Leer = keine Gastzeile.", check=_gastzeile, default="Gast: {gast}, Zimmer {zimmer}, {anreise} bis {abreise}"),
        Setting("positionen_zusammenfassen", H, "Positionen zusammenfassen", "Gleiche Buchungen (gleicher Gast, Zimmer, Artikel, Preis) als eine Position mit Menge ausweisen.", type="bool", default=True),
        Setting("auslagen_artikel", H, "Auslage-Artikel", "Suite8-Artikel (Kurzname), die ohne Steuerbuchung als Auslage mit 0 % gelten. Andere Artikel ohne Steuerbuchung blockieren die Rechnung.", type="list", default=["AUS", "DUR"]),
        Setting("rundungsausgleich", H, "Rundungsausgleich je Steuersatz", "Suite8 rundet die Steuer je Buchung, dadurch passen Bemessung und Steuer nicht exakt zu den Positionen (manche Empfänger wie SAP lehnen das ab). abschlag (Standard) = Rest als Abschlag/Zuschlag „Rundungsausgleich“, alle Positionen wie in Suite8. position = Steuer je Satz vom Brutto neu, Rest von wenigen Cent in der größten Position. aus = Werte wie aus Suite8, kann von strengen Empfängern abgelehnt werden. Endbetrag bleibt immer gleich, die Steuer kann um Cent von Suite8 abweichen.", type="select", choices=("aus", "position", "abschlag"), default="abschlag", info=_INFO_RUNDUNGSAUSGLEICH),
    ), page="xrechnung"),
    Section("kaeuferreferenz", "Käuferreferenz (BT-10)", (
        Setting("bt10_freitext1", H, "Freitext 1", "Eingeschaltet und gefüllt hat der Freitext Vorrang vor der DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz); ist er leer, gilt die DXR-Mitgliedschaft. Erscheint immer als Hinweis (BT-22) in der XRechnung, eingeschaltet zusätzlich als Käuferreferenz.", type="bool", default=False, info=_INFO_BT10),
        Setting("bt10_freitext2", H, "Freitext 2", "Eingeschaltet und gefüllt hat der Freitext Vorrang vor der DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz); ist er leer, gilt die DXR-Mitgliedschaft. Erscheint nur in der XRechnung, wenn hier eingeschaltet – dann als Käuferreferenz.", type="bool", default=False, info=_INFO_BT10),
        Setting("bt10_freitext3", H, "Freitext 3", "Eingeschaltet und gefüllt hat der Freitext Vorrang vor der DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz); ist er leer, gilt die DXR-Mitgliedschaft. Erscheint nur in der XRechnung, wenn hier eingeschaltet – dann als Käuferreferenz.", type="bool", default=False, info=_INFO_BT10),
        Setting("bt10_freitext4", H, "Freitext 4", "Eingeschaltet und gefüllt hat der Freitext Vorrang vor der DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz); ist er leer, gilt die DXR-Mitgliedschaft. Erscheint nur in der XRechnung, wenn hier eingeschaltet – dann als Käuferreferenz.", type="bool", default=False, info=_INFO_BT10),
    ), page="xrechnung"),
    Section("empfaenger", "Wer bekommt eine XRechnung", (
        Setting("xrechnung_karteitypen", H, "Karteitypen mit XRechnung", "Nur Rechnungen an Karteien dieser Typen bekommen eine XRechnung. Alle anderen gibt Slim sofort frei: Suite8 verschickt sie ohne XRechnung, nur mit PDF. Nichts angekreuzt = alle Typen. Ausnahme: Hat der Rechnungsempfänger die DXR-Mitgliedschaft (Leitweg-ID bzw. Käuferreferenz) oder die Nur-XML-Mitgliedschaft, bekommt er immer eine XRechnung.", type="multi", default=[], check=_karteitypen, choices_from=karteitypen_auswahl, info=_INFO_EMPFAENGER),
        Setting("xrechnung_mindestbetrag", H, "Keine XRechnung unter Betrag (brutto)", "Rechnungen mit einem Bruttobetrag unter diesem Wert gehen ohne XRechnung hinaus, nur mit PDF. Genau dieser Betrag bekommt eine XRechnung. Gilt nur für Rechnungen (Art 380), nicht für Gutschriften und nicht für Beträge von 0,00 oder darunter. Leer oder 0 = keine Grenze. Gleiche Ausnahme wie beim Karteityp.", check=_mindestbetrag, default="", info=_INFO_EMPFAENGER),
    ), page="xrechnung"),
    Section("trigger", "Trigger in Suite8: Welche Rechnungsmails werden angehalten", (
        Setting("trigger_karteitypen_pruefen", H, "Karteityp schon im Trigger prüfen", "Ein: Der Trigger hält nur Rechnungsmails an, bei denen die Rechnungskartei oder der abweichende Rechnungsempfänger des Fensters einen bei „Karteitypen mit XRechnung“ angekreuzten Typ hat, keinen Typ hat oder die DXR- bzw. Nur-XML-Mitgliedschaft. Alle anderen (z. B. Individualgäste) verschickt Suite8 sofort, nur mit PDF; Slim sieht diese Mails nicht, sie stehen weder in der Übersicht noch im Protokoll. Ohne angekreuzte Karteitypen ohne Wirkung. Empfehlung: ein, wenn Karteitypen angekreuzt sind. Speichern schreibt den Trigger neu nach Suite8.", type="bool", default=False, info=_INFO_TRIGGER),
        Setting("trigger_ohne_steuer_durchlassen", H, "Rechnungen ohne Steuerbetrag nicht anhalten", "Ein: Ergeben die Steuerbuchungen einer Rechnung zusammen 0 (oder hat sie keine), hält der Trigger die Mail nicht an; sie geht ohne XRechnung hinaus, auch an Empfänger mit Leitweg-ID. Empfehlung: aus – Slim erzeugt auch für solche Rechnungen eine XRechnung. Speichern schreibt den Trigger neu nach Suite8.", type="bool", default=False, info=_INFO_TRIGGER),
        Setting("trigger_umsatz_ohne_steuer_durchlassen", H, "Rechnungen mit Umsatz ohne Steuerbuchung nicht anhalten", "Ein: Enthält eine Rechnung eine Umsatzbuchung ohne Steuerbuchung, hält der Trigger die Mail nicht an; sie geht ohne XRechnung hinaus. Empfehlung: aus – ausgeschaltet hält Slim die Rechnung an und meldet den Buchungsfehler. Speichern schreibt den Trigger neu nach Suite8.", type="bool", default=False, info=_INFO_TRIGGER),
    ), page="xrechnung"),
    Section("bestellnummer", "Bestellnummer (BT-13)", (
        Setting("bt13_feld", H, "Feld für die Bestellnummer (nur für Installer)", "Suite8-Feld der Reservierung (Tabelle YRES oder YRCF), dessen Inhalt als Bestellnummer des Käufers (BT-13) in der XRechnung steht – zum Beispiel die Voucher-Nummer eines Reiseveranstalters. aus = kein BT-13. Einstellung für Installer: Vorher prüfen, ob das Feld nicht schon anders genutzt wird, und es per Screen Painting in die Reservierungsmaske einbinden.", type="select", choices=("",), labels=(("", "aus – kein BT-13"),), choices_from=bt13_feldauswahl, check=_bt13_feld, default=BT13_FELD_STANDARD, info=_INFO_BT13),
    ), page="xrechnung"),
    Section("pruefung", "Prüfung", (
        Setting("kosit_validation", A, "KoSIT-Prüfung", "Jede XRechnung vor dem Versand mit dem KoSIT-Validator prüfen.", type="bool", default=True),
        Setting("xrechnung_version", A, "XRechnung-Version", "Version der Prüfregeln.", type="select", choices=("3.0.2",), default="3.0.2"),
    ), page="xrechnung"),
    Section("hotel", "Haus", (
        Setting("hotel_code", H, "Hauskürzel", "Kurzname des Hauses, erscheint in Protokoll und Archiv."),
        Setting("hotel_long_name", H, "Hausname", "Ausgeschriebener Name des Hauses, erscheint in der Statusanzeige, wenn kein Hauskürzel gesetzt ist."),
        Setting("currency", H, "Währung", "Ersatzwährung, wenn Suite8 keine Basiswährung liefert (ISO, z. B. EUR).", default="EUR"),
        Setting("default_payment_terms_days", H, "Zahlungsziel (Tage)", "Tage bis zur Fälligkeit, falls Suite8 kein Zahlungsziel liefert.", type="int", minimum=0, maximum=365, default=14),
    ), page="hotel"),
    Section("ansprechpartner", "Ansprechpartner und Absender", (
        Setting("seller_contact_name", H, "Ansprechpartner", "Name im Verkäuferkontakt (BT-41), wenn Suite8 keinen liefert.", default="Buchhaltung"),
        Setting("seller_contact_phone", H, "Telefon Ansprechpartner", "Telefon im Verkäuferkontakt (BT-42), wenn Suite8 keines liefert."),
        Setting("seller_contact_email", H, "E-Mail Ansprechpartner", "E-Mail im Verkäuferkontakt (BT-43), wenn Suite8 keine liefert.", check=_email),
        Setting("absender_email", H, "Absender-E-Mail", "Absenderadresse der Rechnungsmails.", check=_email),
    ), page="hotel"),
    Section("datenbank", "Datenbank (Suite8)", (
        Setting("tns_alias", C, "TNS-Alias", "Name der Suite8-Datenbank aus der tnsnames.ora, z. B. V8.", restart=True),
        Setting("username", C, "Benutzer", "Oracle-Benutzer, mit dem Slim liest und Anhänge schreibt.", restart=True),
        Setting("password", C, "Passwort", "Oracle-Passwort. Wird verschlüsselt gespeichert und nie angezeigt. Leer lassen = unverändert.", type="secret", restart=True),
        Setting("tns_admin", C, "Ordner der tnsnames.ora", "Ordner mit tnsnames.ora (TNS_ADMIN), auch ein Netzwerkordner.", restart=True),
        Setting("oracle_client_lib_dir", C, "Oracle-Client-Ordner", "Lokaler Ordner des 64-bit Oracle Instant Client. Leer = Thin-Modus bzw. automatische Suche.", restart=True, check=_local_dir),
    ), page="system"),
    Section("abruf", "Abruf", (
        Setting("suite8_poll_interval_seconds", H, "Abrufintervall (Sekunden)", "Wie oft Slim nach neuen Rechnungsmails sucht.", type="int", minimum=5, maximum=3600, restart=True, default=30),
    ), page="system"),
    Section("server", "Server", (
        Setting("host", A, "Adresse", "127.0.0.1 = nur am Server erreichbar, 0.0.0.0 = im Netzwerk (dann erlaubte Adressen pflegen).", type="select", choices=("127.0.0.1", "0.0.0.0"), restart=True, default="127.0.0.1"),
        Setting("port", A, "Port", "Port der Oberfläche.", type="int", minimum=1, maximum=65535, restart=True, default=8022),
        Setting("allowed_ips", A, "Erlaubte Adressen", "IP-Adressen oder Netze (z. B. 192.168.1.0/24), die die Oberfläche erreichen dürfen. localhost ist immer erlaubt.", type="list", restart=True, check=_ip_list, default=[]),
        Setting("log_level", A, "Protokoll-Stufe", "Ausführlichkeit der Logdatei.", type="select", choices=("DEBUG", "INFO", "WARNING", "ERROR"), restart=True, default="INFO"),
        Setting("audit_retention_months", A, "Aufbewahrung Protokoll (Monate)", "Wie lange Audit-Einträge aufbewahrt werden.", type="int", minimum=1, maximum=240, default=24),
    ), page="system"),
    Section("ad", "Anmeldung mit Windows-Benutzern (Active Directory)", (
        Setting("ad_enabled", A, "Anmeldung über Active Directory", "Ein: Die unten freigegebenen Benutzer melden sich mit ihrem Windows-Namen und -Passwort an. Lokal bleibt dann nur der Verwalter.", type="bool", default=False, info=_INFO_AD),
        Setting("ad_namen_ansehen", A, "Dürfen ansehen", "Anfänge der Benutzernamen, die sich anmelden dürfen, mit Komma getrennt. Beispiel: ACC, RES – dann dürfen ACC13 und RES2 hinein, FO7 nicht.", type="list", default=[], check=_ad_namen),
        Setting("ad_namen_verwalten", A, "Dürfen verwalten", "Anfänge der Benutzernamen, die zusätzlich Einstellungen ändern dürfen. Beispiel: GM. Leer = kein AD-Benutzer verwaltet.", type="list", default=[], check=_ad_namen),
        Setting("ad_verfahren", A, "Verfahren", "LDAPS: verschlüsselt über Port 636, der Domänencontroller braucht ein Zertifikat. Kerberos: über Port 88 wie eine Windows-Anmeldung, ohne Zertifikat, auch wenn die Domäne signierte LDAP-Verbindungen verlangt. NTLM: über Port 389 für Domänencontroller ohne Zertifikat; das Passwort geht nicht über das Netz, die Verbindung ist aber unverschlüsselt – nur im internen Netz.", type="select", choices=("ldaps", "kerberos", "ntlm"), labels=(("ldaps", "LDAPS (Port 636, verschlüsselt)"), ("kerberos", "Kerberos (Port 88, ohne Zertifikat)"), ("ntlm", "NTLM über Port 389 (ohne Zertifikat)")), default="ldaps"),
        Setting("ad_server", A, "Domänencontroller", "Rechnername, z. B. dc1.haus.local (bei LDAPS so, wie er im Zertifikat steht). Mehrere mit Komma: Der nächste wird versucht, wenn einer nicht antwortet.", type="list", default=[], check=_ad_server),
        Setting("ad_domain", A, "Domäne", "Voller Name der Domäne, z. B. haus.local. Nur bei NTLM geht auch der Kurzname (z. B. HAUS), falls die Anmeldung mit dem langen Namen scheitert.", default="", check=_ad_domain),
        Setting("ad_port", A, "Port", "0 = Standard des Verfahrens (636 bei LDAPS, 88 bei Kerberos, 389 bei NTLM).", type="int", minimum=0, maximum=65535, default=0),
        Setting("ad_cert_pruefen", A, "Zertifikat prüfen", "Nur LDAPS. Ein (empfohlen): Slim prüft, dass es wirklich mit dem Domänencontroller spricht. Aus: Die Verbindung bleibt verschlüsselt, aber ein fremder Rechner im Netz könnte sich als Domänencontroller ausgeben und Passwörter mitlesen.", type="bool", default=True),
        Setting("ad_ca_datei", A, "Stammzertifikat (Datei)", "Nur LDAPS. Pfad zur Datei mit dem Stammzertifikat der Domäne (PEM). Leer = Zertifikatsspeicher von Windows.", default="", check=_datei),
    ), page="system"),
    Section("update", "Update", (
        Setting("enabled", U, "Automatische Updates", "Neue Versionen von GitHub einspielen.", type="bool", default=True),
        Setting("auto_nightly", U, "Nachts automatisch aktualisieren", "Ein: Jede Nacht um 03:10 Uhr prüft der Dienst, ob es auf GitHub eine neuere Version des eingestellten Update-Kanals gibt, spielt sie ein und startet sich neu. Läuft gerade die Verarbeitung von Rechnungsmails, wartet das Update, bis sie fertig ist. Ein Kanalwechsel geschieht nie von selbst. Jedes Update und jeder Fehler steht im Protokoll. Wirkt nur, wenn „Automatische Updates“ eingeschaltet ist.", type="bool", default=True),
        Setting("owner", U, "GitHub-Besitzer", "Besitzer des Repositorys.", default="ahornhotels", check=_github_name),
        Setting("repo", U, "GitHub-Repository", "Name des Repositorys.", default="XRechnung_Slim", check=_github_name),
        Setting("channel", U, "Update-Kanal", "Leer = Standard. Ein Name wie AHORN holt nur die Versionen dieses Kanals (Standard plus Zusätze für diese Häuser).", default="", check=_kanal,
                info="Ein Kanal ist ein eigener Zweig des Programms: Er enthält immer den Standard und dazu Zusätze, die nur bestimmte Häuser brauchen. Seine Versionen heißen z. B. 2.4.4-ahorn. Nach dem Eintragen zeigt „Update prüfen“ den Wechsel an, auch wenn die Versionsnummer gleich ist. Feld leeren und erneut aktualisieren stellt das Haus zurück auf den Standard, die Zusätze werden dabei entfernt. Ein Kanal wird nie auf eine ältere Version zurückgestellt."),
        Setting("pat_token", U, "Zugriffstoken", "Nur nötig, wenn das Repository privat ist (Leserecht auf Inhalte). Wird verschlüsselt gespeichert und nie angezeigt. Leer lassen = unverändert.", type="secret"),
    ), page="system"),
)


def section(section_id: str) -> Section:
    for s in SECTIONS:
        if s.id == section_id:
            return s
    raise KeyError(section_id)


def coerce(setting: Setting, value: Any) -> Any:
    """Wandelt einen Eingabewert in den gespeicherten Typ und prüft ihn.
    Wirft SettingError mit verständlicher Meldung."""
    t = setting.type
    if t == "bool":
        if isinstance(value, bool):
            v = value
        elif str(value).strip().lower() in ("1", "true", "ja", "an", "on"):
            v = True
        elif str(value).strip().lower() in ("0", "false", "nein", "aus", "off", ""):
            v = False
        else:
            raise SettingError("ja oder nein erwartet")
    elif t == "int":
        try:
            v = int(str(value).strip())
        except (TypeError, ValueError):
            raise SettingError("ganze Zahl erwartet")
        if setting.minimum is not None and v < setting.minimum:
            raise SettingError(f"mindestens {setting.minimum}")
        if setting.maximum is not None and v > setting.maximum:
            raise SettingError(f"höchstens {setting.maximum}")
    elif t == "list":
        items = value if isinstance(value, list) else str(value or "").replace("\n", ",").split(",")
        v = [str(i).strip() for i in items if str(i).strip()]
    elif t == "multi":
        items = value if isinstance(value, list) else str(value or "").replace("\n", ",").split(",")
        v = sorted({str(i).strip() for i in items if str(i).strip()}, key=lambda x: (len(x), x))
    elif t == "select":
        v = str(value)
        if setting.choices_from is None and v not in setting.choices:
            raise SettingError("erlaubt: " + ", ".join(setting.choices))
    else:
        v = "" if value is None else str(value).strip()
        if len(v) > 500:
            raise SettingError("höchstens 500 Zeichen")
    if setting.key == "xrechnung_mindestbetrag" and v:
        try:                                     # 250 / 12,5 -> 250.00 / 12.50
            v = f"{float(v.replace(',', '.')):.2f}" if re.fullmatch(r"\d+([.,]\d{1,2})?", v) else v
        except ValueError:
            pass
        if v == "0.00":
            v = ""
    if setting.check:
        setting.check(v)
    return v
