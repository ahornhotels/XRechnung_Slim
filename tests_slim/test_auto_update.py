"""Tests: nächtliches Update im Kanal AHORN (03:10 Uhr)."""
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from slim.core_slim import auto_update, settings_schema, updater

CFG = {"enabled": True, "auto_nightly": True, "channel": "ahorn"}
NEU = {"available": True, "current_version": "2.4.19-ahorn", "latest_version": "2.4.20-ahorn",
       "latest_tag": "v2.4.20-ahorn", "channel_switch": False}
ERGEBNIS = {"applied": True, "mode": "incremental", "from_version": "2.4.19-ahorn", "to_version": "2.4.20-ahorn",
            "copied": ["a.py", "b.py"], "deleted": [], "preserved": [], "failed": []}


@pytest.fixture(autouse=True)
def frische_sperre(monkeypatch):
    monkeypatch.setattr(auto_update, "SPERRE", threading.Lock())
    monkeypatch.setattr(auto_update, "_SPERRE_NACH_UPDATE_S", 0.05)
    monkeypatch.setattr(auto_update, "_WARTEN_AUF_POLLER_S", 0.05)


def _lauf(cfg=CFG, check=NEU, ergebnis=ERGEBNIS, fehler=None):
    with patch.object(updater, "load_update_config", return_value=dict(cfg)), \
         patch.object(updater, "check_for_update", return_value=dict(check)), \
         patch.object(updater, "perform_full_update", return_value=ergebnis, side_effect=fehler) as voll, \
         patch.object(auto_update.audit_jsonl, "record_safe") as audit:
        return auto_update.run_nightly(Path("x")), voll, audit


def test_uhrzeit_ist_drei_uhr_zehn():
    assert (auto_update.STUNDE, auto_update.MINUTE) == (3, 10)


def test_neue_version_wird_eingespielt_und_protokolliert():
    r, voll, audit = _lauf()
    assert r == {"status": "aktualisiert", "von": "2.4.19-ahorn", "auf": "2.4.20-ahorn"} and voll.call_count == 1
    assert audit.call_args[0][1] == "auto_update"
    assert audit.call_args[1]["details"]["kopiert"] == 2 and audit.call_args[1]["details"]["auf"] == "2.4.20-ahorn"
    # bis zum Neustart bleibt der Poller gesperrt
    assert auto_update.SPERRE.locked()


def test_bleibt_der_neustart_aus_laeuft_der_poller_wieder():
    sperre = auto_update.SPERRE
    _lauf()
    for _ in range(100):
        if not sperre.locked():
            break
        threading.Event().wait(0.02)
    assert not sperre.locked()


def test_schon_aktuell_tut_nichts():
    r, voll, audit = _lauf(check={**NEU, "available": False})
    assert r["status"] == "aktuell" and not voll.called and not audit.called
    assert not auto_update.SPERRE.locked()


def test_abgeschaltet():
    for cfg in ({**CFG, "auto_nightly": False}, {**CFG, "enabled": False}):
        r, voll, _ = _lauf(cfg=cfg)
        assert r == {"status": "aus"} and not voll.called


def test_kein_kanalwechsel_von_selbst():
    r, voll, audit = _lauf(check={**NEU, "channel_switch": True, "latest_version": "2.4.20"})
    assert r["status"] == "uebersprungen" and not voll.called
    assert audit.call_args[0][1] == "auto_update_uebersprungen"


def test_fehler_bei_pruefung_und_beim_einspielen_stehen_im_protokoll():
    r, voll, audit = _lauf(check={"available": False, "error": "GitHub nicht erreichbar"})
    assert r["status"] == "fehler" and not voll.called and audit.call_args[0][1] == "auto_update_fehler"
    r, _, audit = _lauf(fehler=updater.UpdateError("Download gescheitert"))
    assert r["status"] == "fehler" and "Download gescheitert" in audit.call_args[1]["details"]["error"]
    assert not auto_update.SPERRE.locked()          # nach einem Fehler laeuft der Poller weiter


def test_update_wartet_auf_den_poller_und_verschiebt_sich_sonst():
    auto_update.SPERRE.acquire()                    # Poller arbeitet gerade
    r, voll, audit = _lauf()
    assert r["status"] == "fehler" and "verschoben" in r["error"] and not voll.called


def test_einstellung_und_vorgabe():
    sec = next(s for s in settings_schema.SECTIONS if s.id == "update")
    f = next(x for x in sec.settings if x.key == "auto_nightly")
    assert f.type == "bool" and f.default is True and "03:10" in f.help
    with patch.object(updater, "load_json", return_value={}):
        assert updater.load_update_config()["auto_nightly"] is True


def test_dienst_plant_das_update_und_poller_achtet_auf_die_sperre():
    quelle = (Path(__file__).resolve().parent.parent / "slim" / "main_slim.py").read_text(encoding="utf-8")
    assert "CronTrigger(hour=auto_update.STUNDE, minute=auto_update.MINUTE)" in quelle
    assert 'id="slim_auto_update"' in quelle and "auto_update.SPERRE.acquire(blocking=False)" in quelle
