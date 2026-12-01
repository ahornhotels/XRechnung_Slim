"""
slim/core_slim/ad_login.py
--------------------------
Anmeldung mit Active-Directory-Benutzern (nur Kanal AHORN).

Der Rechner muss nicht in der Domäne sein: Slim meldet sich mit Benutzername
und Passwort per LDAPS (Standard Port 636) am Domänencontroller an. Gelingt
das, stimmt das Passwort. Es wird nirgends gespeichert.

Wer sich anmelden darf, steht in den Einstellungen als Liste von Namens-
anfängen: „ACC“ lässt ACC, ACC1, ACC13 … zu (Anfang, danach nur Ziffern),
nicht aber ACCOUNT. Groß- und Kleinschreibung spielt keine Rolle. Die Rolle
ergibt sich aus der Liste, in der der Anfang steht.

Einstellungen (app_settings.json): ad_enabled, ad_server, ad_domain, ad_port,
ad_cert_pruefen, ad_ca_datei, ad_namen_ansehen, ad_namen_verwalten.
"""
from __future__ import annotations

import logging
import re
import ssl
from typing import Optional

from core.config_loader import load_app_settings

logger = logging.getLogger(__name__)

NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def _liste(wert) -> list:
    teile = wert if isinstance(wert, list) else str(wert or "").replace("\n", ",").split(",")
    return [str(t).strip() for t in teile if str(t).strip()]


def einstellungen(roh: Optional[dict] = None) -> dict:
    """Die AD-Einstellungen in fester Form (fehlende Werte = Vorgabe)."""
    a = load_app_settings() if roh is None else roh
    try:
        port = int(a.get("ad_port") or 636)
    except (TypeError, ValueError):
        port = 636
    return {
        "aktiv": a.get("ad_enabled") is True,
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
    try:
        from ldap3 import NONE, SIMPLE, Connection, Server
        from ldap3.core.exceptions import LDAPException
    except ImportError:
        return "fehler", "Das Python-Paket ldap3 fehlt in dieser Installation."
    grund = ""
    for host in cfg["server"]:
        try:
            srv = Server(host, port=cfg["port"], use_ssl=True, tls=_tls(cfg), connect_timeout=5, get_info=NONE)
            conn = Connection(srv, user=f"{name}@{cfg['domain']}", password=passwort,
                              authentication=SIMPLE, receive_timeout=10, raise_exceptions=False)
            if conn.bind():
                conn.unbind()
                return "ok", ""
            ergebnis = conn.result or {}
            if ergebnis.get("description") == "invalidCredentials":
                return "falsch", str(ergebnis.get("message") or "")[:200]
            grund = f"{host}: {ergebnis.get('description')} {ergebnis.get('message') or ''}".strip()[:300]
        except (LDAPException, OSError, ssl.SSLError) as e:
            grund = f"{host}: {e}"[:300]
    return "fehler", grund


def verbindung_testen(cfg: dict) -> dict:
    """Baut die verschlüsselte Verbindung zu jedem Domänencontroller auf (ohne Anmeldung)."""
    fehlt = unvollstaendig(cfg)
    if fehlt:
        return {"ok": False, "error": fehlt}
    try:
        from ldap3 import NONE, Connection, Server
        from ldap3.core.exceptions import LDAPException
    except ImportError:
        return {"ok": False, "error": "Das Python-Paket ldap3 fehlt in dieser Installation."}
    ergebnisse, alle_ok = [], True
    for host in cfg["server"]:
        try:
            conn = Connection(Server(host, port=cfg["port"], use_ssl=True, tls=_tls(cfg), connect_timeout=5, get_info=NONE),
                              receive_timeout=10)
            conn.open()
            ergebnisse.append(f"{host}: erreichbar")
            try:
                conn.unbind()
            except Exception:
                pass
        except (LDAPException, OSError, ssl.SSLError) as e:
            alle_ok = False
            ergebnisse.append(f"{host}: {e}"[:300])
    out = {"ok": alle_ok, "server": ergebnisse}
    if not alle_ok:
        out["error"] = "; ".join(ergebnisse)
    return out
