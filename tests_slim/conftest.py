"""Gemeinsame Vorkehrung für alle Tests: kein Test erreicht eine echte Datenbank
über die Trigger-Strecke. Speichern von Einstellungen kann den Suite8-Trigger
neu schreiben; ohne diese Sperre würde ein Test das auf einem Rechner mit
eingerichteter Verbindung tatsächlich tun. Tests, die die Strecke prüfen,
ersetzen ``get_connection`` selbst.
"""
import pytest


@pytest.fixture(autouse=True)
def _keine_datenbank_fuer_den_trigger(monkeypatch):
    from slim.api_slim import trigger_sql

    def _gesperrt(*a, **kw):
        raise RuntimeError("keine Datenbank im Test")

    monkeypatch.setattr(trigger_sql, "get_connection", _gesperrt)
