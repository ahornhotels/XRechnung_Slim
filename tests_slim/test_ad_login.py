"""Tests: Anmeldung mit Active-Directory-Benutzern (Kanal AHORN)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slim.api_slim import auth_api
from slim.core_slim import ad_login, auth, settings_schema

AD = {"ad_enabled": True, "ad_server": ["dc1.haus.local"], "ad_domain": "haus.local",
      "ad_namen_ansehen": ["ACC", "res"], "ad_namen_verwalten": ["GM"]}


def test_namensanfaenge_bestimmen_wer_darf_und_mit_welcher_rolle():
    cfg = ad_login.einstellungen(AD)
    assert ad_login.rolle_fuer("ACC13", cfg) == "ansehen"
    assert ad_login.rolle_fuer("acc13", cfg) == "ansehen"
    assert ad_login.rolle_fuer("RES2", cfg) == "ansehen"
    assert ad_login.rolle_fuer("ACC", cfg) == "ansehen"
    assert ad_login.rolle_fuer("GM14", cfg) == "verwalten"
    for nicht in ("FO7", "ACCOUNT", "ACC13X", "XACC13", "", "ACC 13", "ACC13@fremd.de", "ACC*"):
        assert ad_login.rolle_fuer(nicht, cfg) is None, nicht


def test_abgeschaltet_darf_niemand():
    assert ad_login.rolle_fuer("ACC13", ad_login.einstellungen({**AD, "ad_enabled": False})) is None
    assert ad_login.rolle_fuer("ACC13", ad_login.einstellungen({})) is None


def test_leeres_passwort_geht_nie_an_den_domaenencontroller():
    assert ad_login.anmelden("ACC13", "", ad_login.einstellungen(AD))[0] == "falsch"


def test_unvollstaendige_einstellungen_werden_benannt():
    assert "Domänencontroller" in ad_login.anmelden("ACC13", "x", ad_login.einstellungen({**AD, "ad_server": []}))[1]
    assert "Domäne" in ad_login.unvollstaendig(ad_login.einstellungen({**AD, "ad_domain": ""}))
    assert "Benutzernamen" in ad_login.unvollstaendig(
        ad_login.einstellungen({**AD, "ad_namen_ansehen": [], "ad_namen_verwalten": []}))
    assert ad_login.verbindung_testen(ad_login.einstellungen({**AD, "ad_server": ""}))["ok"] is False


def test_nicht_erreichbarer_server_ist_ein_fehler_kein_falsches_passwort():
    cfg = ad_login.einstellungen({**AD, "ad_server": ["127.0.0.1"], "ad_port": 1})
    status, grund = ad_login.anmelden("ACC13", "geheim", cfg)
    assert status == "fehler" and "127.0.0.1" in grund
    assert ad_login.verbindung_testen(cfg)["ok"] is False


def test_einstellungen_im_schema():
    sec = next(s for s in settings_schema.SECTIONS if s.id == "ad")
    keys = {x.key: x for x in sec.settings}
    assert sec.page == "system" and keys["ad_enabled"].default is False
    assert {"ad_server", "ad_domain", "ad_port", "ad_cert_pruefen", "ad_ca_datei",
            "ad_namen_ansehen", "ad_namen_verwalten"} <= set(keys)
    assert settings_schema.coerce(keys["ad_namen_ansehen"], "acc, RES") == ["acc", "RES"]
    for key, wert in (("ad_namen_ansehen", "ACC*"), ("ad_server", "dc 1"), ("ad_domain", "haus local")):
        with pytest.raises(settings_schema.SettingError):
            settings_schema.coerce(keys[key], wert)


# --- Anmeldung im Server ------------------------------------------------------

@pytest.fixture
def env(tmp_path, monkeypatch):
    users = auth.UserStore(tmp_path / "users.json")
    users.create("admin", "langes-passwort", "verwalten", must_change=False)
    users.create("leser", "langes-passwort", "ansehen", must_change=False)
    monkeypatch.setattr(auth_api, "USERS", users)
    monkeypatch.setattr(auth_api, "SESSIONS", auth.SessionStore())
    monkeypatch.setattr(auth_api, "GUARD", auth.LoginGuard())
    monkeypatch.setattr(auth_api, "AD_GUARD", auth.LoginGuard(limit=3, window=15 * 60))
    monkeypatch.setattr(auth_api, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth_api, "_is_local", lambda request: False)
    monkeypatch.setattr(auth_api, "_setup_done", lambda: True)
    stand = {"cfg": dict(AD), "antwort": ("ok", ""), "aufrufe": []}
    monkeypatch.setattr(ad_login, "load_app_settings", lambda: stand["cfg"])

    def anmelden(name, passwort, cfg):
        stand["aufrufe"].append((name, passwort))
        return stand["antwort"]
    monkeypatch.setattr(ad_login, "anmelden", anmelden)
    app = FastAPI()
    app.middleware("http")(auth_api.middleware)
    app.include_router(auth_api.router)

    @app.get("/api/status")
    def status():
        return {"ok": True}

    @app.get("/api/sql/templates")
    def sql():
        return {"ok": True}

    return TestClient(app), stand


def _login(client, name, pw="geheim"):
    return client.post("/api/auth/login", json={"username": name, "password": pw})


def test_ad_benutzer_meldet_sich_an_und_bekommt_die_rolle_ansehen(env):
    client, stand = env
    r = _login(client, "acc13")
    assert r.status_code == 200 and r.json() == {"ok": True, "role": "ansehen", "must_change": False}
    assert stand["aufrufe"] == [("ACC13", "geheim")]
    assert client.get("/api/status").status_code == 200
    assert client.get("/api/sql/templates").status_code == 403
    s = client.get("/api/auth/state").json()
    assert s["user"] == "ACC13" and s["role"] == "ansehen" and s["ad"] is True


def test_ad_benutzer_aus_der_verwalten_liste_darf_verwalten(env):
    client, _ = env
    assert _login(client, "GM14").json()["role"] == "verwalten"
    assert client.get("/api/sql/templates").status_code == 200


def test_nicht_freigegebener_name_wird_gar_nicht_erst_geprueft(env):
    client, stand = env
    assert _login(client, "FO7").status_code == 401
    assert stand["aufrufe"] == []


def test_falsches_ad_passwort(env):
    client, stand = env
    stand["antwort"] = ("falsch", "52e")
    r = _login(client, "ACC13")
    assert r.status_code == 401 and r.json()["detail"] == "Anmeldung fehlgeschlagen"


def test_nach_drei_fehlversuchen_geht_fuer_das_konto_nichts_mehr_an_die_domaene(env):
    client, stand = env
    stand["antwort"] = ("falsch", "52e")
    for schreibweise in ("ACC13", "acc13", "Acc13"):
        assert _login(client, schreibweise).status_code == 401
    stand["antwort"] = ("ok", "")
    for schreibweise in ("aCC13", "ACC13"):
        assert _login(client, schreibweise).status_code == 429
    assert len(stand["aufrufe"]) == 3            # die Domäne sieht höchstens drei Fehlversuche
    assert _login(client, "ACC14").status_code == 200      # andere Konten sind nicht betroffen


def test_domaenencontroller_nicht_erreichbar_wird_gesagt_und_sperrt_nicht(env):
    client, stand = env
    stand["antwort"] = ("fehler", "dc1: timeout")
    for _ in range(8):
        r = _login(client, "ACC13")
        assert r.status_code == 503 and "nicht erreichbar" in r.json()["detail"]
    stand["antwort"] = ("ok", "")
    assert _login(client, "ACC13").status_code == 200


def test_lokal_bleibt_nur_der_verwalter(env):
    client, stand = env
    assert _login(client, "admin", "langes-passwort").status_code == 200
    assert client.get("/api/sql/templates").status_code == 200
    client.cookies.clear()
    assert _login(client, "leser", "langes-passwort").status_code == 401
    assert stand["aufrufe"] == []          # lokale Namen gehen nie an den Domänencontroller


def test_ohne_ad_bleibt_alles_wie_bisher(env):
    client, stand = env
    stand["cfg"] = {}
    assert _login(client, "leser", "langes-passwort").status_code == 200
    client.cookies.clear()
    assert _login(client, "ACC13").status_code == 401 and stand["aufrufe"] == []


def test_aenderung_der_einstellungen_wirkt_auf_laufende_sitzungen(env):
    client, stand = env
    assert _login(client, "ACC13").status_code == 200
    stand["cfg"] = {**AD, "ad_namen_ansehen": ["RES"]}
    assert client.get("/api/status").status_code == 401
    stand["cfg"] = dict(AD)
    assert client.get("/api/status").status_code == 200
    stand["cfg"] = {**AD, "ad_enabled": False}
    assert client.get("/api/status").status_code == 401


def test_ad_benutzer_aendert_sein_passwort_nicht_in_slim(env):
    client, _ = env
    _login(client, "ACC13")
    r = client.post("/api/auth/password", json={"old": "geheim", "new": "ein-neues-langes"})
    assert r.status_code == 400 and "Active Directory" in r.json()["detail"]
