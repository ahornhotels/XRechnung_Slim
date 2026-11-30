"""
slim/main_slim.py
-----------------
Entry-Point für die Slim-Variante.

WICHTIG: setzt SUITE8_CONFIG_DIR=<repo>/slim/config BEVOR core.config_loader
importiert wird, damit alle nachgelagerten Module (db_connector,
invoice_fetcher, etc.) gegen die Slim-Konfiguration arbeiten.

Service-Profil:
  - NSSM-Name:  Suite8XRechnungSlim
  - Port:       8022 (Big-App ist 8021)
  - Bind:       127.0.0.1
"""
import os
import sys
from pathlib import Path

# Repo-Root in sys.path hängen (modules/, core/, sql/, templates/, validation/
# liegen dort).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Slim-Configdir HART setzen BEVOR irgendwer aus core importiert.
# (setdefault waere falsch — wenn die Variable vom Big-App-NSSM-Service
# oder einer Test-Sitzung schon gesetzt ist, wuerde Slim still mit
# Big-App-Konfig laufen.)
_SLIM_DIR = Path(__file__).resolve().parent
os.environ["SUITE8_CONFIG_DIR"] = str(_SLIM_DIR / "config")

import logging
import threading

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from core.config_loader import load_app_settings, load_hotel_config, CONFIG_DIR
from core.logging_setup import setup_logging

from slim.api_slim import status as status_api
from slim.api_slim import retry as retry_api
from slim.api_slim import config_api as config_api_module
from slim.api_slim import setup_api as setup_api_module
from slim.api_slim import sql_view as sql_view_module
from slim.api_slim import trigger_sql as trigger_sql_module
from slim.api_slim import run_now as run_now_module
from slim.api_slim import update_api as update_api_module
from slim.api_slim import archive_api as archive_api_module
from slim.api_slim import rechnung_api as rechnung_api_module
from slim.api_slim import schalter_api as schalter_api_module
from slim.api_slim import auth_api as auth_api_module
from slim.api_slim import settings_api as settings_api_module
from slim.core_slim import access
from slim.core_slim import audit_jsonl
from slim.core_slim import auto_update
from slim.core_slim.clock import now_local
from slim.jobs_slim import poller

DATA_DIR = _SLIM_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR = _SLIM_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

setup_logging(load_app_settings().get("log_level", "INFO"))
logger = logging.getLogger(__name__)

_VERSION_FILE = _REPO_ROOT / "VERSION"
_STARTED = __import__("datetime").datetime.now().isoformat(timespec="microseconds")
app_version = _VERSION_FILE.read_text(encoding="utf-8").strip() if _VERSION_FILE.exists() else "?"

app = FastAPI(
    title="Suite8 XRechnung Slim",
    description="Standalone Suite8-Anhang-Poller mit Anmeldung (ansehen/verwalten).",
    version=app_version,
)

# IP-Allowlist: wird beim Start gelesen (Konfig-Aenderung => Dienst-Neustart,
# konsistent mit host/port). localhost ist immer erlaubt; leere Liste =>
# effektiv nur localhost, auch wenn host=0.0.0.0 gebunden ist.
_app_settings = load_app_settings()
_ALLOWED_IPS = _app_settings.get("allowed_ips") or []

# Fehlkonfiguration sichtbar machen: LAN-Bind ohne Allowlist sperrt still alle
# Netzwerk-Clients aus (fail-safe) — beim Start einmal warnen.
_lan_warn = access.lan_exposure_warning(
    _app_settings.get("host", "127.0.0.1"), _ALLOWED_IPS)
if _lan_warn:
    logger.warning(_lan_warn)


# Anmeldung (Sitzung + Rolle). VOR der IP-Freigabe registriert, damit die
# IP-Freigabe als aeussere Schicht zuerst greift (Starlette: zuletzt
# registriert = aeusserste Middleware).
app.middleware("http")(auth_api_module.middleware)


@app.middleware("http")
async def _ip_allowlist(request, call_next):
    return await access.dispatch(request, call_next, _ALLOWED_IPS)


app.include_router(status_api.router)
app.include_router(retry_api.router)
app.include_router(config_api_module.router)
app.include_router(setup_api_module.router)
app.include_router(sql_view_module.router)
app.include_router(trigger_sql_module.router)
app.include_router(run_now_module.router)
app.include_router(update_api_module.router)
app.include_router(archive_api_module.router)
app.include_router(rechnung_api_module.router)
app.include_router(schalter_api_module.router)
app.include_router(auth_api_module.router)
app.include_router(auth_api_module.users_router)
app.include_router(settings_api_module.router)
app.include_router(settings_api_module.system_router)
app.include_router(settings_api_module.handbuch_router)


def _setup_done() -> bool:
    return (CONFIG_DIR / ".setup_done").exists()


@app.get("/")
async def root():
    # Wenn die App noch nicht durch den Setup-Wizard durchgelaufen ist,
    # zeigen wir nicht das Status-UI sondern den Wizard. Das gilt für den
    # Doppelklick-Workflow: User klickt setup_slim.cmd, Browser öffnet
    # http://127.0.0.1:8022/ → landet automatisch im Wizard.
    if not _setup_done():
        return RedirectResponse(url="/setup", status_code=307)
    return FileResponse(str(_SLIM_DIR / "frontend" / "index.html"))


@app.get("/login")
async def login_page():
    return FileResponse(str(_SLIM_DIR / "frontend" / "login.html"))


@app.get("/users")
async def users_page():
    return FileResponse(str(_SLIM_DIR / "frontend" / "users.html"))


@app.get("/settings")
async def settings_page():
    # Alte Lesezeichen: Die Einstellungen sind auf Menuepunkte verteilt.
    return RedirectResponse("/konfiguration", status_code=307)


@app.get("/konfiguration")
@app.get("/hoteldaten")
@app.get("/system")
async def settings_pages():
    # Eine Seite, die je nach Pfad nur die Abschnitte ihres Menuepunkts zeigt
    return FileResponse(str(_SLIM_DIR / "frontend" / "settings.html"))


@app.get("/archiv")
async def archiv_page():
    return FileResponse(str(_SLIM_DIR / "frontend" / "archiv.html"))


@app.get("/rechnung")
async def rechnung_page():
    return FileResponse(str(_SLIM_DIR / "frontend" / "rechnung.html"))


@app.get("/ansicht.js")
async def ansicht_js():
    return FileResponse(str(_SLIM_DIR / "frontend" / "ansicht.js"), media_type="application/javascript")


@app.get("/handbuch")
async def handbuch_page():
    return FileResponse(str(_SLIM_DIR / "frontend" / "handbuch.html"))


@app.get("/konfig_technik.js")
async def konfig_technik_js():
    return FileResponse(str(_SLIM_DIR / "frontend" / "konfig_technik.js"), media_type="application/javascript")


@app.get("/nav.js")
async def nav_js():
    return FileResponse(str(_SLIM_DIR / "frontend" / "nav.js"), media_type="application/javascript")


@app.get("/setup")
async def setup_page():
    return FileResponse(str(_SLIM_DIR / "frontend" / "setup.html"))


@app.get("/healthz")
async def healthz():
    # started: aendert sich bei jedem Neustart - daran erkennt die Oberflaeche,
    # dass der Dienst wirklich neu gestartet wurde.
    return {"ok": True, "version": app_version, "started": _STARTED}


# --- Scheduler ---
_scheduler = AsyncIOScheduler()


def _run_poller_safely():
    """APScheduler-Callback. Updated den Shared-State für das Status-API."""
    state = status_api.get_state()
    # Nicht waehrend des naechtlichen Updates: Der Neustart danach soll keine
    # Rechnungsmail mitten in der Verarbeitung treffen.
    if not auto_update.SPERRE.acquire(blocking=False):
        logger.info("Poller-Lauf ausgelassen: Update läuft")
        return
    try:
        summary = poller.run_once(data_dir=DATA_DIR)
    except Exception as e:
        logger.exception("Poller-Run crashed")
        audit_jsonl.record_safe(
            DATA_DIR, "poller_crash", details={"error": str(e)[:400]},
        )
        summary = {"crash": True, "error": str(e)[:400]}
    finally:
        auto_update.SPERRE.release()
    state["last_run"] = now_local().isoformat()
    state["last_run_summary"] = summary


@app.on_event("startup")
async def _startup():
    state = status_api.get_state()
    state["data_dir"] = DATA_DIR

    # Archiv-Metadaten fuer Bestandsdateien im Hintergrund nachtragen
    def _archiv_nachtragen():
        from slim.core_slim import archive_fs
        try:
            n = archive_fs.nachtragen(DATA_DIR)
            if n:
                logger.info("Archiv: Metadaten fuer %d Bestandsdateien nachgetragen", n)
        except Exception:
            logger.exception("Archiv-Nachtrag fehlgeschlagen")
    threading.Thread(target=_archiv_nachtragen, name="archiv-nachtrag", daemon=True).start()
    try:
        cfg = load_hotel_config()
        interval = int(cfg.get("suite8_poll_interval_seconds", 30))
    except Exception:
        # Im Setup-Modus ist hotel.json oft noch nicht da — kein Fehler,
        # Poller laeuft erst nach Setup-Abschluss los.
        logger.info("Hotel-Config noch nicht vorhanden — Poller-Start verzoegert")
        interval = 60
    state["interval_seconds"] = interval

    # Poller nur starten wenn Setup wirklich durch ist. Sonst Wizard-Modus —
    # da soll der Poller nicht ohne Konfig laufen und Audit-Crashes erzeugen.
    if _setup_done():
        _scheduler.add_job(
            _run_poller_safely,
            trigger=IntervalTrigger(seconds=interval),
            id="slim_suite8_attach_poller",
            max_instances=1, coalesce=True, misfire_grace_time=60,
            replace_existing=True,
        )
        # Kanal AHORN: naechtliches Update um 03:10 Uhr (Ortszeit des Servers).
        _scheduler.add_job(
            auto_update.run_nightly, kwargs={"data_dir": DATA_DIR},
            trigger=CronTrigger(hour=auto_update.STUNDE, minute=auto_update.MINUTE),
            id="slim_auto_update",
            max_instances=1, coalesce=True, misfire_grace_time=3600,
            replace_existing=True,
        )
        _scheduler.start()
        logger.info("Slim-Poller registriert (interval=%ds, data_dir=%s)",
                    interval, DATA_DIR)
    else:
        logger.info("Setup nicht abgeschlossen — Poller nicht gestartet. "
                    "Browser auf %s öffnen, um Setup-Wizard zu starten.",
                    f"http://127.0.0.1:{load_app_settings().get('port', 8022)}/")


@app.on_event("shutdown")
async def _shutdown():
    if _scheduler.running:
        _scheduler.shutdown(wait=False)


if __name__ == "__main__":
    import uvicorn
    settings = load_app_settings()
    uvicorn.run(
        "slim.main_slim:app",
        host=settings.get("host", "127.0.0.1"),
        port=int(settings.get("port", 8022)),
        log_level=str(settings.get("log_level", "info")).lower(),
    )
