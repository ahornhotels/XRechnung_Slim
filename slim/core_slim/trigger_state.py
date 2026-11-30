"""
slim/core_slim/trigger_state.py
-------------------------------
Zustand des Suite8-Triggers WMAI_XRECHNUNG_BLOCK lesen und schalten.

Der Zustand wird nie in Slim gespeichert, sondern immer aus der Datenbank
gelesen (ALL_TRIGGERS). So zeigt die Oberflaeche auch dann die Wahrheit, wenn
der DBA den Trigger von Hand schaltet oder neu anlegt.

Zustaende:
  aktiv           - Trigger vorhanden und ENABLED
  inaktiv         - Trigger vorhanden und DISABLED
  fehlt           - WMAI gehoert Slims Benutzer, aber der Trigger existiert nicht
  nicht_pruefbar  - Datenbankfehler oder keine Sicht (WMAI gehoert einem anderen
                    Benutzer und der Trigger ist nicht sichtbar). Bewusst NICHT
                    "fehlt", damit niemand einen vorhandenen Trigger neu anlegt.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

TRIGGER_NAME = "WMAI_XRECHNUNG_BLOCK"
_TABLE = "WMAI"
_IDENT = re.compile(r"^[A-Z0-9_$#]{1,128}$")


class TriggerSchaltFehler(RuntimeError):
    """Schalten nicht moeglich (Trigger fehlt, nicht pruefbar, Oracle-Fehler)."""


def _wmai_owner(cur, user: str) -> Optional[str]:
    cur.execute("SELECT owner FROM all_tables WHERE table_name = :t", {"t": _TABLE})
    owners = [r[0] for r in cur.fetchall()]
    if user in owners:
        return user
    cur.execute(
        "SELECT table_owner FROM all_synonyms WHERE synonym_name = :t "
        "AND owner IN (:u, 'PUBLIC') ORDER BY DECODE(owner, 'PUBLIC', 1, 0)",
        {"t": _TABLE, "u": user},
    )
    row = cur.fetchone()
    if row and row[0]:
        return row[0]
    return owners[0] if len(owners) == 1 else None


def read_state(conn) -> dict:
    out = {"state": "nicht_pruefbar", "owner": None, "user": None,
           "grant_sql": None, "error": None}
    try:
        cur = conn.cursor()
        cur.execute("SELECT USER FROM dual")
        row = cur.fetchone()
        user = str(row[0]) if row and row[0] else None
        out["user"] = user
        if not user:
            out["error"] = "Datenbankbenutzer nicht ermittelbar"
            return out
        owner = _wmai_owner(cur, user)
        cur.execute(
            "SELECT owner, status FROM all_triggers WHERE trigger_name = :n "
            "AND table_name = :t AND table_owner = :o",
            {"n": TRIGGER_NAME, "t": _TABLE, "o": owner or user},
        )
        trig = cur.fetchone()
        if trig:
            t_owner, status = str(trig[0]), str(trig[1] or "").upper()
            out["owner"] = t_owner
            out["state"] = {"ENABLED": "aktiv", "DISABLED": "inaktiv"}.get(status, "nicht_pruefbar")
            if t_owner != user:
                out["grant_sql"] = f"GRANT ALTER ANY TRIGGER TO {user};"
        elif owner == user:
            out["state"] = "fehlt"
        else:
            # ALL_TRIGGERS zeigt fremde Trigger auf fremden Tabellen nicht. Mit
            # Leserecht auf DBA_TRIGGERS ist der Zustand trotzdem pruefbar.
            try:
                cur.execute(
                    "SELECT owner, status FROM sys.dba_triggers WHERE trigger_name = :n "
                    "AND table_name = :t AND table_owner = :o",
                    {"n": TRIGGER_NAME, "t": _TABLE, "o": owner or user},
                )
                dba = cur.fetchone()
            except Exception as e:
                out["error"] = ("Trigger nicht sichtbar - WMAI gehoert einem anderen "
                                f"Datenbankbenutzer ({str(e)[:200]})")
                out["grant_sql"] = (f"GRANT SELECT ON SYS.DBA_TRIGGERS TO {user};\n"
                                    f"GRANT ALTER ANY TRIGGER TO {user};")
                return out
            if dba:
                out["owner"] = str(dba[0])
                out["state"] = {"ENABLED": "aktiv", "DISABLED": "inaktiv"}.get(
                    str(dba[1] or "").upper(), "nicht_pruefbar")
                if out["owner"] != user:
                    out["grant_sql"] = f"GRANT ALTER ANY TRIGGER TO {user};"
            else:
                out["state"] = "fehlt"
    except Exception as e:  # jede DB-Stoerung = nicht pruefbar, nie "fehlt"
        logger.warning("Triggerzustand nicht lesbar: %s", e)
        out["state"] = "nicht_pruefbar"
        out["error"] = str(e)[:500]
    return out


def read_source(conn) -> dict:
    """Ausloeser und Rumpf des Triggers, wie er in Suite8 steht (nur SELECT):
    {"state", "event", "body", "error"}. body ist None, wenn der Trigger fehlt
    oder nicht lesbar ist."""
    st = read_state(conn)
    out = {"state": st["state"], "event": None, "body": None, "error": st.get("error")}
    if st["state"] not in ("aktiv", "inaktiv") or not st.get("owner"):
        return out
    letzter = None
    for sicht in ("all_triggers", "sys.dba_triggers"):
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT triggering_event, trigger_body FROM {sicht} "
                        "WHERE trigger_name = :n AND owner = :o",
                        {"n": TRIGGER_NAME, "o": st["owner"]})
            row = cur.fetchone()
        except Exception as e:
            letzter = str(e)[:300]
            continue
        if row and row[1]:
            body = row[1].read() if hasattr(row[1], "read") else row[1]
            out["event"], out["body"] = str(row[0] or "").strip(), str(body)
            return out
    out["error"] = letzter or "Quelltext des Triggers nicht sichtbar"
    return out


def set_enabled(conn, enabled: bool) -> dict:
    st = read_state(conn)
    if st["state"] == "fehlt":
        raise TriggerSchaltFehler("Trigger fehlt - bitte zuerst das Trigger-SQL vom DBA ausfuehren lassen")
    if st["state"] not in ("aktiv", "inaktiv"):
        raise TriggerSchaltFehler("Triggerzustand nicht pruefbar" + (f": {st['error']}" if st["error"] else ""))
    owner = st["owner"] or ""
    if not _IDENT.match(owner):
        raise TriggerSchaltFehler(f"Ungueltiger Besitzername des Triggers: {owner!r}")
    sql = f'ALTER TRIGGER "{owner}"."{TRIGGER_NAME}" {"ENABLE" if enabled else "DISABLE"}'
    try:
        conn.cursor().execute(sql)
    except Exception as e:
        raise TriggerSchaltFehler(str(e)[:500]) from e
    return read_state(conn)


# ─────────────────────────── Trigger schreiben ───────────────────────────

PRUEF_NAME = "WMAI_XRECHNUNG_PRUEF"
_AUSLOESER = "BEFORE INSERT OR UPDATE OF WMAI_NO_OF_ATTEMPTS, WMAI_SENT"


def _ddl(owner: str, tab_owner: str, name: str, rumpf: str, disabled: bool) -> str:
    return (f'CREATE OR REPLACE TRIGGER "{owner}"."{name}"\n{_AUSLOESER}\n'
            f'ON "{tab_owner}"."{_TABLE}"\nFOR EACH ROW\n' + ("DISABLE\n" if disabled else "") + rumpf)


def _uebersetzt(cur, owner: str, name: str) -> Optional[bool]:
    """True = Trigger ohne Fehler uebersetzt, False = fehlerhaft, None = nicht sichtbar."""
    cur.execute("SELECT status FROM all_objects WHERE object_type = 'TRIGGER' "
                "AND owner = :o AND object_name = :n", {"o": owner, "n": name})
    row = cur.fetchone()
    if not row:
        return None
    return str(row[0] or "").upper() == "VALID"


def _fehlertext(cur, owner: str, name: str) -> str:
    try:
        cur.execute("SELECT line, text FROM all_errors WHERE type = 'TRIGGER' AND owner = :o "
                    "AND name = :n ORDER BY sequence", {"o": owner, "n": name})
        return "; ".join(f"Zeile {r[0]}: {str(r[1]).strip()}" for r in cur.fetchall())[:800]
    except Exception:
        return ""


def _alte_ddl(cur, owner: str) -> Optional[str]:
    """Anlege-Befehl des vorhandenen Triggers, zum Sichern und Zuruecksetzen."""
    for sicht in ("all_triggers", "sys.dba_triggers"):
        try:
            cur.execute(f"SELECT description, when_clause, trigger_body FROM {sicht} "
                        "WHERE trigger_name = :n AND owner = :o", {"n": TRIGGER_NAME, "o": owner})
            row = cur.fetchone()
        except Exception:
            continue
        if row and row[2]:
            body = row[2].read() if hasattr(row[2], "read") else row[2]
            wann = f"WHEN ({str(row[1]).strip()})\n" if row[1] else ""
            return f"CREATE OR REPLACE TRIGGER {str(row[0] or '').rstrip()}\n{wann}{str(body)}"
    return None


def _zuruecksetzen(cur, owner: str, user: str, alt: Optional[str], war_inaktiv: bool) -> None:
    """Nach einem fehlgeschlagenen Schreiben: alten Trigger wiederherstellen,
    oder den neuen entfernen, wenn es vorher keinen gab."""
    if not alt:
        cur.execute(f'DROP TRIGGER "{owner}"."{TRIGGER_NAME}"')
        return
    # Der gesicherte Befehl nennt Namen ohne Schema: im Schema des Besitzers ausfuehren.
    cur.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{owner}"')
    try:
        cur.execute(alt)
        if war_inaktiv:
            cur.execute(f'ALTER TRIGGER "{owner}"."{TRIGGER_NAME}" DISABLE')
    finally:
        cur.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{user}"')


def write_trigger(conn, rumpf: str) -> dict:
    """Schreibt den Trigger mit dem Rumpf ``rumpf`` (ab DECLARE) nach Suite8.

    Ablauf: Der Rumpf wird zuerst unter dem Namen PRUEF_NAME als
    ausgeschalteter Trigger uebersetzt - ein ausgeschalteter Trigger laeuft
    nie, ein Fehler darin stoert Suite8 also nicht. Erst wenn das fehlerfrei
    ist, wird der echte Trigger ersetzt; aktiv/inaktiv bleibt, wie es war.
    Ist der echte Trigger danach wider Erwarten fehlerhaft, wird der alte
    wiederhergestellt.

    Liefert read_state() plus "vorher" (Anlege-Befehl des alten Triggers oder
    None). Wirft TriggerSchaltFehler (mit .grant_sql, wenn ein Recht fehlt)."""
    rumpf = (rumpf or "").strip().rstrip("/").rstrip()
    if not rumpf.upper().startswith("DECLARE") or not rumpf.upper().endswith("END;"):
        raise TriggerSchaltFehler("Trigger-Rumpf unvollstaendig")
    st = read_state(conn)
    if st["state"] not in ("aktiv", "inaktiv", "fehlt"):
        raise TriggerSchaltFehler("Triggerzustand nicht pruefbar" + (f": {st['error']}" if st["error"] else ""))
    cur = conn.cursor()
    user = st["user"] or ""
    tab_owner = _wmai_owner(cur, user) or ""
    owner = st["owner"] or tab_owner
    for name in (user, tab_owner, owner):
        if not _IDENT.match(name):
            raise TriggerSchaltFehler(f"Besitzer von Tabelle oder Trigger nicht ermittelbar: {name!r}")
    war_inaktiv = st["state"] == "inaktiv"
    alt = _alte_ddl(cur, owner) if st["state"] != "fehlt" else None
    if st["state"] != "fehlt" and not alt:
        raise TriggerSchaltFehler("Der vorhandene Trigger ist nicht lesbar und kann deshalb nicht gesichert werden")

    def _fehler(e: Exception) -> TriggerSchaltFehler:
        f = TriggerSchaltFehler(str(e)[:500])
        if "ORA-01031" in str(e):
            f.grant_sql = f"GRANT CREATE {'ANY ' if owner != user else ''}TRIGGER TO {user};"
        return f

    # 1) Probe: ausgeschaltet uebersetzen
    try:
        cur.execute(_ddl(owner, tab_owner, PRUEF_NAME, rumpf, True))
        ok = _uebersetzt(cur, owner, PRUEF_NAME)
        text = "" if ok else _fehlertext(cur, owner, PRUEF_NAME)
    except Exception as e:
        raise _fehler(e) from e
    finally:
        try:
            cur.execute(f'DROP TRIGGER "{owner}"."{PRUEF_NAME}"')
        except Exception:
            pass
    if ok is None:
        raise TriggerSchaltFehler("Ob der Trigger fehlerfrei übersetzt wird, ist für diesen "
                                  "Datenbankbenutzer nicht prüfbar - nichts geändert")
    if not ok:
        raise TriggerSchaltFehler("Der Trigger lässt sich in dieser Datenbank nicht übersetzen - "
                                  "nichts geändert" + (f" ({text})" if text else ""))

    # 2) Echten Trigger ersetzen
    try:
        cur.execute(_ddl(owner, tab_owner, TRIGGER_NAME, rumpf, war_inaktiv))
    except Exception as e:
        raise _fehler(e) from e
    if not _uebersetzt(cur, owner, TRIGGER_NAME):
        text = _fehlertext(cur, owner, TRIGGER_NAME)
        try:
            _zuruecksetzen(cur, owner, user, alt, war_inaktiv)
        except Exception as e:
            logger.error("Trigger nicht zurueckgesetzt: %s", e)
            raise TriggerSchaltFehler("Der neue Trigger ist fehlerhaft und der alte konnte nicht "
                                      f"wiederhergestellt werden: {str(e)[:300]}") from e
        raise TriggerSchaltFehler("Der neue Trigger war fehlerhaft, der alte Stand wurde "
                                  "wiederhergestellt" + (f" ({text})" if text else ""))
    out = read_state(conn)
    out["vorher"] = alt
    return out
