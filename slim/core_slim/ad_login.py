"""
slim/core_slim/ad_login.py
--------------------------
Anmeldung mit Active-Directory-Benutzern (nur Kanal AHORN).

Der Rechner muss nicht in der Domäne sein: Slim meldet sich mit Benutzername
und Passwort am Domänencontroller an. Gelingt das, stimmt das Passwort. Es
wird nirgends gespeichert. Drei Verfahren (ad_verfahren):

  kerberos - über Port 88, wie eine Windows-Anmeldung (kerberos_check.py).
          Braucht kein Zertifikat und kein LDAP; das Passwort geht nicht über
          das Netz. Wie bei NTLM kann Slim die Echtheit des Domänencontrollers
          nicht beweisen (siehe kerberos_check.py, GRENZE).

  ldaps - verschlüsselt über Port 636; der Domänencontroller braucht dafür ein
          Zertifikat.
  ntlm  - über Port 389 ohne Verschlüsselung der Verbindung, für Domänen-
          controller ohne Zertifikat. Das Passwort geht dabei nicht über das
          Netz (Frage-Antwort-Verfahren NTLMv2), die Verbindung selbst ist
          aber nicht gegen Mitlesen oder Umleiten geschützt. Verlangt die
          Domäne signierte LDAP-Verbindungen, lehnt sie dieses Verfahren ab.

Wer sich anmelden darf, steht in den Einstellungen als Liste von Namens-
anfängen: „ACC“ lässt ACC, ACC1, ACC13 … zu (Anfang, danach nur Ziffern),
nicht aber ACCOUNT. Groß- und Kleinschreibung spielt keine Rolle. Die Rolle
ergibt sich aus der Liste, in der der Anfang steht.

Einstellungen (app_settings.json): ad_enabled, ad_verfahren, ad_server, ad_domain, ad_port,
ad_cert_pruefen, ad_ca_datei, ad_namen_ansehen, ad_namen_verwalten.
"""
from __future__ import annotations

import logging
import re
import ssl
import struct
from typing import Optional

from core.config_loader import load_app_settings

logger = logging.getLogger(__name__)

PORTS = {"ldaps": 636, "ntlm": 389, "kerberos": 88}
NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def _liste(wert) -> list:
    teile = wert if isinstance(wert, list) else str(wert or "").replace("\n", ",").split(",")
    return [str(t).strip() for t in teile if str(t).strip()]


def einstellungen(roh: Optional[dict] = None) -> dict:
    """Die AD-Einstellungen in fester Form (fehlende Werte = Vorgabe)."""
    a = load_app_settings() if roh is None else roh
    verfahren = str(a.get("ad_verfahren") or "").strip().lower()
    if verfahren not in PORTS:
        verfahren = "ldaps"
    standard = PORTS[verfahren]
    try:
        port = int(a.get("ad_port") or 0) or standard
    except (TypeError, ValueError):
        port = standard
    if port in PORTS.values():
        port = standard     # der Standardport eines anderen Verfahrens ist nie gemeint
    return {
        "aktiv": a.get("ad_enabled") is True,
        "verfahren": verfahren,
        "server": _liste(a.get("ad_server")),
        "domain": str(a.get("ad_domain") or "").strip(),
        "port": port,
        "cert_pruefen": a.get("ad_cert_pruefen", True) is not False,
        "ca_datei": str(a.get("ad_ca_datei") or "").strip(),
        "ansehen": [n.upper() for n in _liste(a.get("ad_namen_ansehen"))],
        "verwalten": [n.upper() for n in _liste(a.get("ad_namen_verwalten"))],
    }


def _passt(name: str, anfang: str) -> bool:
    rest = name[len(anfang):]
    return bool(anfang) and name.startswith(anfang) and (rest == "" or rest.isdigit())


def rolle_fuer(name: str, cfg: dict) -> Optional[str]:
    """Rolle eines AD-Benutzernamens laut Einstellungen, None = darf sich
    nicht anmelden. 'verwalten' geht vor."""
    n = (name or "").strip().upper()
    if not cfg.get("aktiv") or not NAME_RE.fullmatch(n):
        return None
    for rolle in ("verwalten", "ansehen"):
        if any(_passt(n, a) for a in cfg.get(rolle, ())):
            return rolle
    return None


def unvollstaendig(cfg: dict) -> Optional[str]:
    """Was in den Einstellungen fehlt, damit die AD-Anmeldung arbeiten kann."""
    if not cfg["server"]:
        return "Kein Domänencontroller eingetragen."
    if not cfg["domain"]:
        return "Keine Domäne eingetragen."
    if not cfg["ansehen"] and not cfg["verwalten"]:
        return "Es sind keine Benutzernamen eingetragen, die sich anmelden dürfen."
    return None


def _md4(daten: bytes) -> bytes:
    """MD4 (RFC 1320). Das ausgelieferte Python (OpenSSL 3) bietet MD4 nicht
    mehr an, NTLM braucht es fuer den Passwort-Hash."""
    def rot(x, n):
        return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF
    msg = daten + b"\x80" + b"\x00" * ((55 - len(daten)) % 64) + struct.pack("<Q", len(daten) * 8)
    a, b, c, d = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476
    for off in range(0, len(msg), 64):
        x = struct.unpack("<16I", msg[off:off + 64])
        aa, bb, cc, dd = a, b, c, d
        for i in range(16):
            k, s = i, (3, 7, 11, 19)[i % 4]
            a, b, c, d = d, rot((a + ((b & c) | (~b & d)) + x[k]) & 0xFFFFFFFF, s), b, c
        for i in range(16):
            k, s = (i % 4) * 4 + i // 4, (3, 5, 9, 13)[i % 4]
            a, b, c, d = d, rot((a + ((b & c) | (b & d) | (c & d)) + x[k] + 0x5A827999) & 0xFFFFFFFF, s), b, c
        for i in range(16):
            k, s = (0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15)[i], (3, 9, 11, 15)[i % 4]
            a, b, c, d = d, rot((a + (b ^ c ^ d) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s), b, c
        a, b, c, d = (a + aa) & 0xFFFFFFFF, (b + bb) & 0xFFFFFFFF, (c + cc) & 0xFFFFFFFF, (d + dd) & 0xFFFFFFFF
    return struct.pack("<4I", a, b, c, d)


def nt_hash(passwort: str) -> str:
    """NT-Hash eines Passworts als Hex (MD4 ueber UTF-16LE)."""
    return _md4(passwort.encode("utf-16-le")).hex()


def _server(host: str, cfg: dict):
    from ldap3 import NONE, Server
    if cfg["verfahren"] == "ntlm":
        return Server(host, port=cfg["port"], use_ssl=False, connect_timeout=5, get_info=NONE)
    return Server(host, port=cfg["port"], use_ssl=True, tls=_tls(cfg), connect_timeout=5, get_info=NONE)


def _klartext(host: str, fehler: Exception, cfg: dict) -> str:
    text = str(fehler)
    if cfg["verfahren"] == "ldaps" and ("10054" in text or "session terminated" in text or "EOF occurred" in text):
        return (f"{host}: Der Domänencontroller hat die verschlüsselte Verbindung abgebrochen. Meist hat er kein "
                "Zertifikat für LDAPS. Abhilfe: Verfahren „Kerberos“ wählen (braucht kein Zertifikat) "
                "oder ein Zertifikat auf dem Domänencontroller einrichten.")
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return (f"{host}: Dem Zertifikat des Domänencontrollers wird nicht vertraut. Stammzertifikat in Windows "
                "importieren oder als Datei eintragen.")
    if "10061" in text or "10060" in text or "timed out" in text:
        return f"{host}: Auf Port {cfg['port']} nicht erreichbar (Name, Firewall oder Port prüfen)."
    return f"{host}: {text}"[:300]


def _tls(cfg: dict):
    from ldap3 import Tls
    return Tls(validate=ssl.CERT_REQUIRED if cfg["cert_pruefen"] else ssl.CERT_NONE,
               ca_certs_file=cfg["ca_datei"] or None)


def anmelden(name: str, passwort: str, cfg: dict) -> tuple:
    """Prüft Name und Passwort am Domänencontroller.
    ("ok", "") | ("falsch", Grund) | ("fehler", Grund: nicht erreichbar, Zertifikat, Einstellung)."""
    if not passwort:
        # Ein leeres Passwort wäre für LDAP eine anonyme Anmeldung - und die gelingt.
        return "falsch", "leeres Passwort"
    fehlt = unvollstaendig(cfg)
    if fehlt:
        return "fehler", fehlt
    if cfg["verfahren"] == "kerberos":
        return _kerberos(name, passwort, cfg)
    try:
        from ldap3 import NTLM, SIMPLE, Connection
        from ldap3.core.exceptions import LDAPException
    except ImportError:
        return "fehler", "Das Python-Paket ldap3 fehlt in dieser Installation."
    if cfg["verfahren"] == "ntlm":
        # Als Hash uebergeben: ldap3 rechnet damit weiter und braucht selbst kein MD4.
        zugang = {"user": f"{cfg['domain']}\\{name}", "password": "0" * 32 + ":" + nt_hash(passwort),
                  "authentication": NTLM}
    else:
        zugang = {"user": f"{name}@{cfg['domain']}", "password": passwort, "authentication": SIMPLE}
    grund = ""
    for host in cfg["server"]:
        try:
            conn = Connection(_server(host, cfg), receive_timeout=10, raise_exceptions=False, **zugang)
            if conn.bind():
                conn.unbind()
                return "ok", ""
            ergebnis = conn.result or {}
            art = ergebnis.get("description")
            if art == "invalidCredentials":
                return "falsch", str(ergebnis.get("message") or "")[:200]
            if art == "strongerAuthRequired":
                return "fehler", (f"{host}: Die Domäne verlangt signierte oder verschlüsselte LDAP-Verbindungen und "
                                  "lehnt dieses Verfahren ab. Abhilfe: Verfahren „Kerberos“ wählen.")
            grund = (f"{host}: {art or conn.last_error or 'keine Antwort auf die Anmeldung'} "
                     f"{ergebnis.get('message') or ''}").strip()[:300]
        except (LDAPException, OSError, ssl.SSLError) as e:
            grund = _klartext(host, e, cfg)
    return "fehler", grund


_KERBEROS_DOMAIN = ("Für Kerberos bitte den vollen Domänennamen eintragen (z. B. haus.local), "
                    "nicht den Kurznamen.")


def _kerberos(name: str, passwort: str, cfg: dict) -> tuple:
    from slim.core_slim import kerberos_check
    if "." not in cfg["domain"]:
        return "fehler", _KERBEROS_DOMAIN
    grund = ""
    for host in cfg["server"]:
        try:
            status, text = kerberos_check.pruefe(host, cfg["port"], cfg["domain"], name, passwort)
        except OSError as e:
            grund = _klartext(host, e, cfg)
            continue
        if status != "fehler":
            return status, text
        grund = f"{host}: {text}"[:300]
    return "fehler", grund


def _kerberos_testen(cfg: dict) -> dict:
    from slim.core_slim import kerberos_check
    if "." not in cfg["domain"]:
        return {"ok": False, "error": _KERBEROS_DOMAIN}
    ergebnisse, alle_ok = [], True
    for host in cfg["server"]:
        try:
            ok, text = kerberos_check.erreichbar(host, cfg["port"], cfg["domain"])
            ergebnisse.append(f"{host}: {text}")
        except OSError as e:
            ok = False
            ergebnisse.append(_klartext(host, e, cfg))
        alle_ok = alle_ok and ok
    out = {"ok": alle_ok, "server": ergebnisse}
    if not alle_ok:
        out["error"] = "; ".join(ergebnisse)
    return out


def verbindung_testen(cfg: dict) -> dict:
    """Baut die Verbindung zu jedem Domänencontroller auf (ohne Anmeldung);
    bei LDAPS einschließlich Verschlüsselung und Zertifikat."""
    fehlt = unvollstaendig(cfg)
    if fehlt:
        return {"ok": False, "error": fehlt}
    if cfg["verfahren"] == "kerberos":
        return _kerberos_testen(cfg)
    try:
        from ldap3 import Connection
        from ldap3.core.exceptions import LDAPException
    except ImportError:
        return {"ok": False, "error": "Das Python-Paket ldap3 fehlt in dieser Installation."}
    ergebnisse, alle_ok = [], True
    for host in cfg["server"]:
        try:
            conn = Connection(_server(host, cfg), receive_timeout=10)
            conn.open()
            ergebnisse.append(f"{host}: erreichbar auf Port {cfg['port']}"
                              + (", Zertifikat in Ordnung" if cfg["verfahren"] == "ldaps" and cfg["cert_pruefen"] else ""))
            try:
                conn.unbind()
            except Exception:
                pass
        except (LDAPException, OSError, ssl.SSLError) as e:
            alle_ok = False
            ergebnisse.append(_klartext(host, e, cfg))
    out = {"ok": alle_ok, "server": ergebnisse}
    if not alle_ok:
        out["error"] = "; ".join(ergebnisse)
    return out
