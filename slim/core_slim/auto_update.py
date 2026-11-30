"""
slim/core_slim/auto_update.py
-----------------------------
Nächtliches Update (nur Kanal AHORN): jede Nacht um 03:10 Uhr prüft der
Dienst, ob GitHub eine neuere Version des eingestellten Kanals hat, spielt sie
ein und startet sich neu.

- Abschaltbar über die Einstellung „Nachts automatisch aktualisieren“
  (update.json: auto_nightly). „Automatische Updates“ aus schaltet auch das
  nächtliche Update aus.
- Ein Kanalwechsel (z. B. zurück in den Standard) geschieht nie von selbst,
  nur von Hand über „Update prüfen“.
- Poller und Update laufen nie gleichzeitig: Beide nehmen SPERRE. So trifft
  der Neustart keine Rechnungsmail mitten in der Verarbeitung.
- Jedes Ergebnis außer „schon aktuell“ steht im Protokoll.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from slim.core_slim import audit_jsonl, updater

logger = logging.getLogger(__name__)

STUNDE, MINUTE = 3, 10
SPERRE = threading.Lock()
_WARTEN_AUF_POLLER_S = 600      # so lange wartet das Update auf einen laufenden Poller
_SPERRE_NACH_UPDATE_S = 120     # danach laeuft der Poller weiter, falls der Neustart ausbleibt


def _fehler(data_dir: Path, text: str) -> dict:
    logger.error("Nächtliches Update: %s", text)
    audit_jsonl.record_safe(data_dir, "auto_update_fehler", details={"error": text[:500]})
    return {"status": "fehler", "error": text}


def run_nightly(data_dir: Path) -> dict:
    """Ein Lauf des nächtlichen Updates. {"status": aus | aktuell |
    uebersprungen | fehler | aktualisiert, ...}. Wirft nie."""
    try:
        cfg = updater.load_update_config()
        if not cfg.get("enabled") or cfg.get("auto_nightly", True) is not True:
            return {"status": "aus"}
        check = updater.check_for_update(cfg)
        if check.get("error"):
            return _fehler(data_dir, check["error"])
        if not check.get("available"):
            logger.info("Nächtliches Update: Version %s ist aktuell", check.get("current_version"))
            return {"status": "aktuell", "version": check.get("current_version")}
        if check.get("channel_switch"):
            grund = (f"Version {check.get('latest_version')} gehört zu einem anderen Update-Kanal als die "
                     f"installierte {check.get('current_version')}; ein Kanalwechsel geschieht nur von Hand")
            audit_jsonl.record_safe(data_dir, "auto_update_uebersprungen", details={"grund": grund})
            return {"status": "uebersprungen", "grund": grund}
        if not SPERRE.acquire(timeout=_WARTEN_AUF_POLLER_S):
            return _fehler(data_dir, "Die Verarbeitung der Rechnungsmails lief noch; Update auf die nächste Nacht verschoben")
        try:
            res = updater.perform_full_update(cfg)
        except Exception:
            SPERRE.release()
            raise
        if not res.get("applied"):
            SPERRE.release()
            return {"status": "aktuell", "version": res.get("current_version")}
        # Sperre bis zum Neustart halten; bleibt er aus, gibt der Timer sie frei.
        t = threading.Timer(_SPERRE_NACH_UPDATE_S, _freigeben)
        t.daemon = True
        t.start()
        audit_jsonl.record_safe(data_dir, "auto_update", details={
            "von": res.get("from_version"), "auf": res.get("to_version"), "art": res.get("mode"),
            "kopiert": len(res.get("copied") or []), "geloescht": len(res.get("deleted") or []),
            "fehlgeschlagen": list(res.get("failed") or [])[:20]})
        logger.info("Nächtliches Update: %s -> %s, Dienst startet neu", res.get("from_version"), res.get("to_version"))
        return {"status": "aktualisiert", "von": res.get("from_version"), "auf": res.get("to_version")}
    except Exception as e:
        logger.exception("Nächtliches Update gescheitert")
        return _fehler(data_dir, str(e)[:500])


def _freigeben() -> None:
    try:
        SPERRE.release()
    except RuntimeError:
        pass
