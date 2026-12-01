"""
Sir Schnittalot — web interface for Husqvarna Automower control.

Usage:
    python web_app.py [--host 127.0.0.1] [--port 8080] [--log-level info]

Then open http://127.0.0.1:8080 in your browser.
"""

# Copyright: Sir Schnittalot contributors

import argparse
import asyncio
import json
import logging
import os
import secrets
import tempfile
import datetime as dt
from contextlib import asynccontextmanager
from pathlib import Path
import time
from typing import Literal, Optional

import uvicorn
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import bcrypt
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field, field_validator
import subprocess
from bleak import BleakScanner

from automower_ble.mower import Mower
from automower_ble.demo import DEMO_ADDRESS, DemoMower
from automower_ble.protocol import (
    MowerState,
    MowerActivity,
    OverrideAction,
    ResponseResult,
    TaskInformation,
)
from automower_ble.error_codes import ErrorCodes
from automower_ble.models import MowerModels
import planner as planner_module
from planner import (
    PlannerAgent,
    WeatherWatchdog,
    load_config as planner_load_config,
    save_config as planner_save_config,
    DEFAULT_CONFIG as PLANNER_DEFAULT_CONFIG,
    geocode_city,
    fetch_winter_inputs,
    get_mow_sec_today,
    load_mow_history,
)
import growth as growth_model
import store

logger = logging.getLogger("web_app")

# ─── Authentication ───────────────────────────────────────────────────────────
_SESSION_COOKIE = "automower_session"
_SESSION_MAX_AGE = 8 * 3600  # 8 hours
_auth_hash: Optional[bytes] = None        # bcrypt hash; None = auth disabled
_session_secret: str = secrets.token_hex(32)  # overridden by --secret-key

# Simple in-memory rate-limiter for /login (per remote IP)
_login_attempts: dict[str, list[float]] = {}
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_S = 300  # 5 minutes


def _init_auth(password: Optional[str], secret: Optional[str]) -> None:
    """Hash *password* and store it; optionally override the session secret."""
    global _auth_hash, _session_secret
    if password:
        _auth_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt())
    if secret:
        _session_secret = secret


def _make_session_token() -> str:
    s = URLSafeTimedSerializer(_session_secret, salt="automower-session")
    return s.dumps("ok")


def _verify_session_token(token: Optional[str]) -> bool:
    if not token:
        return False
    try:
        s = URLSafeTimedSerializer(_session_secret, salt="automower-session")
        s.loads(token, max_age=_SESSION_MAX_AGE)
        return True
    except (BadSignature, SignatureExpired):
        return False


def _check_rate_limit(ip: str) -> bool:
    """Return True when the IP is allowed to attempt another login."""
    now = dt.datetime.now().timestamp()
    recent = [t for t in _login_attempts.get(ip, []) if now - t < _LOGIN_WINDOW_S]
    _login_attempts[ip] = recent
    return len(recent) < _LOGIN_MAX_ATTEMPTS


def _record_failed_attempt(ip: str) -> None:
    now = dt.datetime.now().timestamp()
    _login_attempts.setdefault(ip, []).append(now)


# Initialise from environment variables so `uvicorn web_app:app` works too.
_init_auth(os.environ.get("AUTH_PASSWORD"), os.environ.get("SECRET_KEY"))

# Shared secret for the on-mower GPS controller, which cannot hold a login cookie.
# When set, the ingest endpoints accept it in the X-GPS-Token header.
_gps_token: Optional[str] = None
_GPS_TOKEN_HEADER = "x-gps-token"
_GPS_INGEST_PATHS = frozenset({"/api/gps/update", "/api/gps/batch"})


def _init_gps_token(token: Optional[str]) -> None:
    global _gps_token
    if token:
        _gps_token = token


def _gps_token_valid(candidate: Optional[str]) -> bool:
    if not _gps_token or not candidate:
        return False
    return secrets.compare_digest(candidate.encode(), _gps_token.encode())


_init_gps_token(os.environ.get("GPS_TOKEN"))

# Home Assistant MQTT bridge; stays None (and ha_mqtt is never imported) unless a broker is set.
_mqtt_cfg: Optional[dict] = None
_ha_bridge = None


def _init_mqtt(
    host: Optional[str],
    port: Optional[int] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    prefix: Optional[str] = None,
    discovery_prefix: Optional[str] = None,
) -> None:
    global _mqtt_cfg
    # Merge so CLI flags override env vars one field at a time.
    merged = dict(_mqtt_cfg or {})
    for key, value in (
        ("host", host), ("port", port), ("username", username), ("password", password),
        ("prefix", prefix), ("discovery_prefix", discovery_prefix),
    ):
        if value:
            merged[key] = value
    if merged.get("host"):
        merged.setdefault("port", 1883)
        _mqtt_cfg = merged


_init_mqtt(
    os.environ.get("MQTT_HOST"),
    int(os.environ["MQTT_PORT"]) if os.environ.get("MQTT_PORT") else None,
    os.environ.get("MQTT_USER"),
    os.environ.get("MQTT_PASSWORD"),
    os.environ.get("MQTT_PREFIX"),
    os.environ.get("MQTT_DISCOVERY_PREFIX"),
)

# ─── Global connection state ──────────────────────────────────────────────────
_mower: Optional[Mower] = None
_connected: bool = False
_connection_lock = asyncio.Lock()   # serialises connect / disconnect operations
_server_start_time: Optional[dt.datetime] = None
_status_snapshot: Optional[dict] = None
_status_snapshot_at: Optional[dt.datetime] = None
_COMMAND_OBSERVATION_TIMEOUT_S = 120

# ─── Auto-reconnect ───────────────────────────────────────────────────────────
_RECONNECT_CONFIG_PATH = Path("reconnect_config.json")
# Saved target: {"address": str, "channel_id": int, "pin": int|None}
_reconnect_cfg: Optional[dict] = None
_reconnect_enabled: bool = False   # user-controlled toggle
_reconnect_task: Optional[asyncio.Task] = None
# Set after the first startup connect attempt (success or fail) so the
# planner knows it is safe to proceed with the first schedule push.
_startup_connect_done: Optional[asyncio.Event] = None

# ─── Runtime sampler ──────────────────────────────────────────────────────────
_MAX_SAMPLES = 2000       # window handed to the estimator (≈ 33 h at 60 s)
_SAMPLE_INTERVAL_S = 60

_sampler_task: Optional[asyncio.Task] = None

# Session tracking now lives in store.py: the sampler feeds it each tick and it
# opens/closes session rows itself, so no session state is held in this module.

# ─── BLE idle sleep ───────────────────────────────────────────────────────────
# Disconnect BLE automatically when no web user has been active for a while
# and the mower is parked (not mowing, not charging).  The reconnect loop
# re-establishes the link the moment a web request comes in or the planner
# has pending tasks to push.
_last_web_activity: float = 0.0   # epoch; updated by middleware on each request
_ble_idle_suspend: bool = False   # True = reconnect loop skips new connections
_idle_disconnect_task: Optional[asyncio.Task] = None
_BLE_IDLE_TIMEOUT_S: int = 300    # seconds of web inactivity before disconnect
_BLE_IDLE_CHECK_S: int = 60       # how often the idle checker polls

# ─── Demo mode ────────────────────────────────────────────────────────────────
# A simulated mower plus a throw-away data directory, so the app can be shown
# without Bluetooth hardware and without touching real history or settings.
_demo: bool = False
_demo_speed: float = 10.0
_demo_dir: Optional[tempfile.TemporaryDirectory] = None
_demo_mower: Optional[DemoMower] = None
_demo_gps_task: Optional[asyncio.Task] = None
_DEMO_GPS_DOCKED_EVERY = 30       # one fix per N seconds while parked in the station
_DEMO_HISTORY_HOURS = (2.5, 2.0, 3.0, 2.25, 2.75, 2.5, 3.0)  # one mow every 2nd day


def _init_demo(enabled: bool, speed: float = 10.0) -> None:
    global _demo, _demo_speed, _demo_dir, _SAMPLE_INTERVAL_S
    if not enabled:
        return
    _demo, _demo_speed = True, speed
    _SAMPLE_INTERVAL_S = 15   # fast-forwarded battery needs denser samples for charts
    if _demo_dir is None:
        _demo_dir = tempfile.TemporaryDirectory(prefix="automower-demo-")
        base = Path(_demo_dir.name)
        planner_module.CONFIG_PATH = base / "planner_config.json"
        planner_module.PLANNED_SESSIONS_PATH = base / "planned_sessions.json"
        planner_module.PLAN_LOG_PATH = base / "plan_log.json"


def _seed_demo_history() -> None:
    today = dt.date.today()
    for n, hours in enumerate(_DEMO_HISTORY_HOURS):
        store.record_mowing_day(today - dt.timedelta(days=13 - 2 * n), int(hours * 3600))


async def _start_demo_mower() -> None:
    global _mower, _connected, _demo_mower
    cfg = planner_load_config()
    _demo_mower = DemoMower(
        speed=_demo_speed,
        origin=(cfg["location_lat"], cfg["location_lon"]),
    )
    await _demo_mower.connect(None)
    _mower, _connected = _demo_mower, True
    await asyncio.to_thread(_seed_demo_history)
    _log_event("connect", "demo")


async def _demo_gps_loop() -> None:
    """Keep the simulation running and feed its position in like a GPS tracker would."""
    parked_ticks = 0
    while True:
        await asyncio.sleep(1.0)
        m = _demo_mower
        if m is None:
            continue
        m.advance()
        if m.docked:
            parked_ticks += 1
            if parked_ticks % _DEMO_GPS_DOCKED_EVERY != 1:
                continue
        else:
            parked_ticks = 0
        fix = m.gps_fix()
        try:
            await asyncio.to_thread(
                store.record_fix, int(time.time()), fix["lat"], fix["lon"], fix["accuracy_m"],
            )
        except Exception as exc:
            logger.debug("Demo GPS fix failed (ignored): %s", exc)


_init_demo(
    os.environ.get("DEMO_MODE", "").lower() in ("1", "true", "yes", "on"),
    float(os.environ.get("DEMO_SPEED") or 10.0),
)


def _load_reconnect_state() -> None:
    global _reconnect_cfg, _reconnect_enabled
    if _demo:
        return
    if _RECONNECT_CONFIG_PATH.exists():
        try:
            data = json.loads(_RECONNECT_CONFIG_PATH.read_text())
            _reconnect_cfg = data.get("target")
            _reconnect_enabled = bool(data.get("enabled", False))
        except Exception:
            pass


def _save_reconnect_state() -> None:
    if _demo:
        return
    _RECONNECT_CONFIG_PATH.write_text(json.dumps(
        {"target": _reconnect_cfg, "enabled": _reconnect_enabled}, indent=2
    ))


def _log_event(
    kind: str,
    detail: str = "",
    source: str = "mower",
    result: str = "observed",
) -> None:
    """Append a timeline event without letting bookkeeping break its caller."""
    try:
        store.record_event(kind, detail, source=source, result=result)
    except Exception as exc:
        logger.debug("Event log failed (ignored): %s", exc)


async def _read_live_sample() -> Optional[dict]:
    """Read battery/activity/charging/state/error; None when the core fields are unusable."""
    battery, activity, charging, state, error_code = await asyncio.gather(
        _mower.battery_level(),
        _mower.mower_activity(),
        _mower.is_charging(),
        _mower.mower_state(),
        _mower.command("GetError"),
        return_exceptions=True,
    )
    # GetError is not answered by every model; a failure there must not
    # cost us the whole sample.
    if isinstance(error_code, BaseException):
        error_code = None
    if not isinstance(battery, int) or not isinstance(activity, MowerActivity):
        return None
    return {
        "battery": battery,
        "activity": activity,
        "charging": bool(charging) if not isinstance(charging, BaseException) else False,
        "state": state if isinstance(state, MowerState) else None,
        "error_code": error_code or None,
    }


async def _sampler_loop() -> None:
    """
    Background task: record (timestamp, battery, activity, charging) every
    minute into the session store, which opens, updates and closes the
    corresponding mowing session row as the activity changes.
    """
    while True:
        await asyncio.sleep(_SAMPLE_INTERVAL_S)
        if not _connected or _mower is None:
            continue
        try:
            sample = await _read_live_sample()
            if sample is None:
                continue
            await asyncio.to_thread(
                store.record_sample,
                int(dt.datetime.now().timestamp()),
                sample["battery"],
                sample["activity"].value,
                sample["charging"],
                sample["state"].value if sample["state"] is not None else None,
                sample["error_code"],
                _SAMPLE_INTERVAL_S,
            )
            logger.debug("Sampler: battery=%d%% activity=%s",
                         sample["battery"], sample["activity"].name)
            if _ha_bridge is not None:
                await _ha_bridge.push_live(sample)
        except Exception as exc:
            logger.debug("Sampler error (ignored): %s", exc)


async def _idle_disconnect_loop() -> None:
    """
    Energy-saving background task: disconnect BLE when all three conditions hold:
      1. No web browser has sent a request in the last _BLE_IDLE_TIMEOUT_S seconds.
      2. The mower is parked / idle (not mowing and not going out).
      3. The mower is not currently charging.

    While BLE is idle-suspended the reconnect loop is suppressed.  Reconnect
    resumes automatically as soon as a new web request arrives OR the planner
    has pending tasks that need to be pushed.
    """
    global _ble_idle_suspend
    _IDLE_STATES = {MowerActivity.PARKED, MowerActivity.NONE}
    while True:
        await asyncio.sleep(_BLE_IDLE_CHECK_S)

        # If already suspended: lift the ban when a web user comes back or the
        # planner needs the connection for a pending schedule push.
        if _ble_idle_suspend:
            web_back = (time.time() - _last_web_activity) < _BLE_IDLE_TIMEOUT_S
            planner_needs = planner._needs_connection
            if web_back or planner_needs:
                _ble_idle_suspend = False
                reason = "web activity" if web_back else "planner pending tasks"
                logger.info("BLE idle sleep: %s detected — auto-reconnect re-enabled", reason)
            continue

        if not _connected or _mower is None:
            continue

        web_idle_s = time.time() - _last_web_activity
        if web_idle_s < _BLE_IDLE_TIMEOUT_S:
            continue

        # Web has been idle long enough — check mower state before disconnecting
        try:
            activity, charging = await asyncio.gather(
                _mower.mower_activity(),
                _mower.is_charging(),
            )
        except Exception as exc:
            logger.debug("BLE idle check: could not read mower state: %s", exc)
            continue

        if activity in _IDLE_STATES and not charging:
            # Don't disconnect while a mowing session is active or starting
            # within the next hour — accurate sampling matters more than energy.
            if planner._has_session_window_active_or_upcoming():
                logger.debug(
                    "BLE idle: mowing session active/upcoming — keeping BLE connection"
                )
                continue
            logger.info(
                "BLE idle sleep: no web activity for %.0fs, mower is %s — "
                "disconnecting BLE to save energy",
                web_idle_s,
                activity.name if activity else "unknown",
            )
            _ble_idle_suspend = True
            await _cleanup_connection("idle sleep")


async def _cleanup_connection(reason: str = "") -> None:
    """Disconnect from the mower and clear global state.

    Must be called instead of bare ``_mower = None`` assignments so the
    underlying BleakClient (and its bleak-retry-connector auto-reconnect
    machinery) is properly torn down and cannot leave a phantom BLE link at
    the OS level while the web app believes it is disconnected.
    """
    global _mower, _connected
    _connected = False
    if _mower is not None:
        m, _mower = _mower, None
        logger.info("Cleanup: disconnecting mower %s", m.address)
        try:
            await m.disconnect()
        except Exception as exc:
            logger.warning("Mower disconnect error (ignored): %s", exc)
        if not _demo:
            try:
                result = subprocess.run(
                    ["bluetoothctl", "disconnect", m.address],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                logger.debug("bluetoothctl disconnect: %s", result.stdout.strip() or result.stderr.strip())
            except Exception as exc:
                logger.debug("bluetoothctl cleanup failed: %s", exc)
        logger.info("Cleanup: mower %s disconnected", m.address)
        _log_event("disconnect", reason)


async def _reconnect_loop() -> None:
    """Background loop: scan for saved mower and reconnect automatically."""
    global _mower, _connected
    _SCAN_TIMEOUT = 8.0
    _RETRY_INTERVAL = 30.0
    _RETRY_INTERVAL_URGENT = 5.0
    _first = True  # skip initial sleep; attempt connection immediately on startup

    while True:
        if _first:
            _first = False
            logger.info("Auto-reconnect: startup — attempting immediate connect")
        else:
            interval = (
                _RETRY_INTERVAL_URGENT
                if planner._needs_connection
                else _RETRY_INTERVAL
            )
            await asyncio.sleep(interval)

        try:
            if not _reconnect_enabled or not _reconnect_cfg:
                continue

            # Sync stale flag: BLE dropped without going through /api/disconnect.
            # Use _cleanup_connection() so the old BleakClient is properly torn
            # down and bleak-retry-connector stops auto-reconnecting at the OS level.
            if _connected and (_mower is None or not _mower.is_connected()):
                logger.info("Auto-reconnect: detected unexpected disconnect")
                await _cleanup_connection("link lost")

            if _connected:
                continue  # already connected

            # Skip connection attempts while BLE idle sleep is active.
            if _ble_idle_suspend:
                continue

            # The mower is stored away in winter mode; scanning for it is pointless.
            if planner_load_config().get("winter_mode"):
                continue

            # Skip if /api/connect is already running a connect attempt.
            if _connection_lock.locked():
                continue

            addr = _reconnect_cfg["address"]
            logger.info("Auto-reconnect: scanning for %s ...", addr)
            device = await BleakScanner.find_device_by_address(addr, timeout=_SCAN_TIMEOUT)
            if device is None:
                # Device not visible in scan — could be a BlueZ zombie connection
                # where BlueZ still holds the link even though Bleak has given up.
                # In that state the mower is not discoverable until BlueZ releases it.
                try:
                    info = subprocess.run(
                        ["bluetoothctl", "info", addr],
                        capture_output=True, text=True, timeout=5, check=False,
                    )
                    if "Connected: yes" in info.stdout:
                        logger.warning(
                            "Auto-reconnect: %s is zombie-connected in BlueZ — "
                            "forcing bluetoothctl disconnect...",
                            addr,
                        )
                        subprocess.run(
                            ["bluetoothctl", "disconnect", addr],
                            timeout=5, check=False,
                        )
                        # BlueZ needs a moment to process the disconnect before
                        # the device becomes scannable again; the 30 s sleep at
                        # the top of the next loop iteration provides that gap.
                    else:
                        logger.debug("Auto-reconnect: %s not in range", addr)
                except Exception as exc:
                    logger.debug("Auto-reconnect: bluetoothctl check failed: %s", exc)
                continue

            logger.info("Auto-reconnect: found %s, connecting ...", addr)
            candidate = Mower(
                _reconnect_cfg["channel_id"],
                addr,
                _reconnect_cfg.get("pin"),
            )
            async with _connection_lock:
                # Re-check: a concurrent /api/connect may have beaten us here.
                if _connected:
                    logger.debug("Auto-reconnect: concurrent connect won the race, aborting")
                    try:
                        await candidate.disconnect()
                    except Exception:
                        pass
                    continue
                try:
                    result = await candidate.connect(device)
                except Exception as ce:
                    # connect() raised (e.g. response parsing error after BLE link
                    # was already established).  The BLE connection is live at the OS
                    # level but _mower / _connected were never set, so we must tear it
                    # down explicitly — otherwise the next scan sees a new zombie.
                    logger.warning(
                        "Auto-reconnect: connect() raised exception for %s — "
                        "tearing down BLE link: %s",
                        addr, ce,
                    )
                    try:
                        await candidate.disconnect()
                    except Exception:
                        pass
                    try:
                        subprocess.run(
                            ["bluetoothctl", "disconnect", addr],
                            timeout=5, check=False,
                        )
                    except Exception:
                        pass
                    raise  # re-raise so the outer except logs and the loop retries
                if result == ResponseResult.OK:
                    _mower = candidate
                    _connected = True
                    logger.info("Auto-reconnect: connected to %s ✓", addr)
                    _log_event("connect", "auto-reconnect")
                    # Sync clock
                    try:
                        await _mower.set_time()
                    except Exception as te:
                        logger.warning("Auto-reconnect: time sync failed: %s", te)
                    # In planner mode: ensure placeholder task is installed
                    _ar_cfg = planner_load_config()
                    if _ar_cfg.get("enabled"):
                        asyncio.create_task(planner._install_placeholder_if_needed(_mower))
                    if planner.is_replan_due():
                        asyncio.create_task(planner.run_once())
                    else:
                        logger.info(
                            "Auto-reconnect: planner interval not yet elapsed, skipping replan"
                        )
                else:
                    logger.warning("Auto-reconnect: failed (%s)", result.name)
                    try:
                        await candidate.disconnect()
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning("Auto-reconnect error: %s", exc)
        finally:
            # Signal the planner that the startup connect window has closed,
            # regardless of whether the attempt succeeded, failed, or was skipped.
            if _startup_connect_done is not None and not _startup_connect_done.is_set():
                _startup_connect_done.set()

# ─── Planner agent ────────────────────────────────────────────────────────────
planner = PlannerAgent()
planner.set_mower_provider(lambda: _mower)


def _learned_cycle_data() -> Optional[dict]:
    """
    Derive avg_mow_h / avg_chg_h from the observed battery discharge/charge
    rates in the stored samples.  Returns None when there is not enough sample
    history to compute reliable rates.
    """
    rates = _analyse_samples(store.recent_samples(_MAX_SAMPLES))
    dr = rates["discharge_rate_pct_per_h"]
    cr = rates["charge_rate_pct_per_h"]
    th = rates["return_threshold_pct"]
    if dr and cr and th is not None:
        usable = 100.0 - th
        return {
            "avg_mow_h": usable / dr,
            "avg_chg_h": usable / cr,
        }
    return None


planner.set_cycle_data_provider(_learned_cycle_data)
# The store keeps the open session's mow_sec rollup up to date on every sampler
# tick, so today's total already includes any session still in progress.
planner.set_mow_today_provider(get_mow_sec_today)

watchdog = WeatherWatchdog()
watchdog.set_mower_provider(lambda: _mower)
watchdog.set_planner_provider(lambda: planner)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _reconnect_task, _sampler_task, _startup_connect_done, _idle_disconnect_task, _last_web_activity, _server_start_time, _winter_task, _demo_gps_task, _demo_dir
    _server_start_time = dt.datetime.now()
    # Re-apply our logging config: uvicorn calls configure_logging() internally
    # during startup which resets the handlers we set before uvicorn.run().
    # Calling here guarantees our format is active for all subsequent output.
    _configure_app_logging(_log_level_str, _log_file, _log_max_mb, _log_backups)
    # Startup
    _load_reconnect_state()
    if _demo:
        _init_demo(True, _demo_speed)  # recreates the data dir after a previous shutdown
        store.init_db(Path(_demo_dir.name) / "demo.db", import_legacy=False)
    else:
        store.init_db()
    store.close_stale_sessions()
    store.prune()
    expired_commands = await asyncio.to_thread(
        store.expire_pending_commands, _COMMAND_OBSERVATION_TIMEOUT_S
    )
    if expired_commands:
        logger.warning("Timed out %d stale command record(s) at startup", expired_commands)
    _last_web_activity = time.time()  # treat server start as recent activity
    # Startup connect event: signals the planner when the first reconnect
    # attempt is done so it doesn't try to push before the mower is reachable.
    _startup_connect_done = asyncio.Event()
    if _demo or not _reconnect_enabled or not _reconnect_cfg:
        # No reconnect configured — planner may proceed immediately.
        _startup_connect_done.set()
    if _demo:
        logger.warning(
            "DEMO MODE: simulated mower (battery/charging %.4gx real time), "
            "temporary data, no Bluetooth", _demo_speed,
        )
        await _start_demo_mower()
        _demo_gps_task = asyncio.create_task(_demo_gps_loop())
    else:
        _reconnect_task = asyncio.create_task(_reconnect_loop())
        _idle_disconnect_task = asyncio.create_task(_idle_disconnect_loop())
    _sampler_task = asyncio.create_task(_sampler_loop())
    _winter_task = asyncio.create_task(_winter_advice_loop())
    cfg = planner_load_config()
    logger.info(
        "═══ Sir Schnittalot starting ═══  "
        "auth=%s  planner=%s  watchdog=%s  "
        "reconnect_target=%s  samples=%d",
        "on" if _auth_hash else "off",
        "enabled" if cfg.get("enabled") else "disabled",
        "enabled" if cfg.get("watchdog_enabled") else "disabled",
        _reconnect_cfg.get("address") if _reconnect_cfg else "none",
        len(store.recent_samples(_MAX_SAMPLES)),
    )
    if cfg.get("enabled") and not cfg.get("winter_mode"):
        planner.set_startup_event(_startup_connect_done)
        planner.start()
    watchdog.start()  # always running; gated internally by watchdog_enabled flag
    _start_ha_bridge()
    yield
    # Shutdown
    logger.info("Sir Schnittalot shutdown")
    if _ha_bridge is not None:
        await _ha_bridge.stop()
    for t in (_reconnect_task, _sampler_task, _idle_disconnect_task, _winter_task, _demo_gps_task):
        if t:
            t.cancel()
    await planner.stop()
    await watchdog.stop()
    store.close_db()
    if _demo_dir is not None:
        _demo_dir.cleanup()
        _demo_dir = None


app = FastAPI(title="Sir Schnittalot", lifespan=lifespan)
app.mount("/gui-assets", StaticFiles(directory="static"), name="gui-assets")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


@app.middleware("http")
async def _auth_middleware(request: Request, call_next):
    """Gate every route behind the session cookie when auth is enabled."""
    global _last_web_activity, _ble_idle_suspend
    path = request.url.path
    is_ingest = request.method == "POST" and path in _GPS_INGEST_PATHS
    # Record web activity for BLE idle sleep on any non-static request.
    # This covers both authenticated API calls and plain page loads; GPS ingest
    # is machine traffic and must not keep BLE awake or lift the idle suspend.
    if not path.startswith(("/static/", "/gui-assets/")) and not is_ingest:
        _last_web_activity = time.time()
        if _ble_idle_suspend:
            _ble_idle_suspend = False
            logger.info("BLE idle sleep: web request on %s — auto-reconnect re-enabled", path)

    if is_ingest and _gps_token is not None:
        if _gps_token_valid(request.headers.get(_GPS_TOKEN_HEADER)):
            return await call_next(request)
        if _auth_hash is None:
            # A configured token is mandatory even when the web UI is open.
            return JSONResponse({"detail": "Invalid GPS token"}, status_code=401)

    if _auth_hash is None:
        # Auth not configured — pass all requests through.
        return await call_next(request)
    # Public paths: login form + static assets
    if path in ("/login", "/logout") or path.startswith(("/static/", "/gui-assets/")):
        return await call_next(request)
    if not _verify_session_token(request.cookies.get(_SESSION_COOKIE)):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        return RedirectResponse("/login", status_code=302)
    return await call_next(request)

HUSQVARNA_COMPANY_ID = 0x0426


# ─── Pydantic models ──────────────────────────────────────────────────────────
class ConnectRequest(BaseModel):
    address: str
    channel_id: int = 1197489078
    pin: Optional[int] = None


class TaskModel(BaseModel):
    start_seconds: int      # seconds since midnight (0-86399)
    duration_seconds: int   # duration in seconds
    monday: bool = False
    tuesday: bool = False
    wednesday: bool = False
    thursday: bool = False
    friday: bool = False
    saturday: bool = False
    sunday: bool = False


class ScheduleRequest(BaseModel):
    tasks: list[TaskModel]


class ScheduleRestoreRequest(BaseModel):
    backup_id: str = Field(min_length=1)


class ControlModeRequest(BaseModel):
    target_mode: Literal["smart", "classic"]
    restore_calendar: bool = True
    backup_id: Optional[str] = None
    tasks: Optional[list[TaskModel]] = None


class CalendarTransitionError(RuntimeError):
    def __init__(
        self,
        failed_step: str,
        error: object,
        backup_id: Optional[str] = None,
        recoverable: bool = True,
    ) -> None:
        self.failed_step = failed_step
        self.backup_id = backup_id
        self.recoverable = recoverable
        detail = error.detail if isinstance(error, HTTPException) else str(error)
        super().__init__(str(detail))

    def public_detail(self) -> dict:
        return {
            "failed_step": self.failed_step,
            "recoverable": self.recoverable,
            "backup_id": self.backup_id,
            "error": str(self),
        }


class MowRequest(BaseModel):
    duration_hours: float = 3.0


class ParkDurationRequest(BaseModel):
    duration_hours: float = 1.0


_MANUAL_DURATION_MIN_MINUTES = 15
_MANUAL_DURATION_MAX_MINUTES = 720
_MANUAL_DURATION_MIN_HOURS = _MANUAL_DURATION_MIN_MINUTES / 60
_MANUAL_DURATION_MAX_HOURS = _MANUAL_DURATION_MAX_MINUTES / 60
_SUPPORTED_COMMANDS = ("mow", "pause", "resume", "park", "park_home", "park_duration")


def _validate_manual_duration(duration_hours: float) -> None:
    if not _MANUAL_DURATION_MIN_HOURS <= duration_hours <= _MANUAL_DURATION_MAX_HOURS:
        raise HTTPException(
            422,
            detail={
                "field": "duration_hours",
                "min": _MANUAL_DURATION_MIN_HOURS,
                "max": _MANUAL_DURATION_MAX_HOURS,
            },
        )


@app.get("/api/capabilities")
async def get_capabilities():
    return {
        "commands": list(_SUPPORTED_COMMANDS),
        "min_manual_duration_min": _MANUAL_DURATION_MIN_MINUTES,
        "max_manual_duration_min": _MANUAL_DURATION_MAX_MINUTES,
    }


# ─── HTML page ────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "gui.html")


@app.get("/legacy", response_class=HTMLResponse)
async def legacy_index(request: Request):
    return templates.TemplateResponse(request, "index.html")


# ─── Login / Logout ───────────────────────────────────────────────────────────
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    # Already authenticated → go straight to the app.
    if _verify_session_token(request.cookies.get(_SESSION_COOKIE)):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@app.post("/login")
async def login(
    request: Request,
    password: str = Form(...),
):
    client_ip = (request.client.host if request.client else None) or "unknown"
    if not _check_rate_limit(client_ip):
        logger.warning("Login rate-limit hit for %s", client_ip)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Too many failed attempts — try again in 5 minutes."},
            status_code=429,
        )
    if _auth_hash and bcrypt.checkpw(password.encode(), _auth_hash):
        response = RedirectResponse("/", status_code=302)
        response.set_cookie(
            _SESSION_COOKIE,
            _make_session_token(),
            max_age=_SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
        )
        return response
    _record_failed_attempt(client_ip)
    logger.warning("Failed login attempt from %s", client_ip)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": "Incorrect password."},
        status_code=401,
    )


@app.post("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie(_SESSION_COOKIE)
    return response


# ─── BLE Scan ────────────────────────────────────────────────────────────────
@app.get("/api/scan")
async def scan_devices(timeout: float = 10.0):
    """Scan for nearby BLE devices. Husqvarna devices are flagged."""
    if _demo:
        return [{
            "address": DEMO_ADDRESS,
            "name": "Automower (demo)",
            "rssi": -52,
            "husqvarna": True,
        }]
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    results = []
    for d, a in devices.values():
        mfr_id = next(iter(a.manufacturer_data.keys()), None)
        results.append(
            {
                "address": d.address,
                "name": d.name or "Unknown",
                "rssi": a.rssi,
                "husqvarna": mfr_id == HUSQVARNA_COMPANY_ID,
            }
        )
    results.sort(key=lambda x: (not x["husqvarna"], -(x["rssi"] or -100)))
    return results


# ─── Connect / Disconnect ─────────────────────────────────────────────────────
@app.post("/api/connect")
async def connect_mower(req: ConnectRequest):
    """Connect and pair with a mower by BLE address."""
    global _mower, _connected, _reconnect_cfg, _reconnect_enabled

    if _connected and _mower:
        raise HTTPException(400, "Already connected — disconnect first.")

    device = None if _demo else await BleakScanner.find_device_by_address(req.address)
    if device is None and not _demo:
        raise HTTPException(404, f"BLE device not found: {req.address}")

    async with _connection_lock:
        # Re-check inside lock: auto-reconnect may have connected while we scanned.
        if _connected and _mower:
            raise HTTPException(400, "Already connected — disconnect first.")

        # The demo mower keeps "driving" while disconnected, like a real one.
        candidate = _demo_mower if _demo else Mower(req.channel_id, req.address, req.pin)
        result = await candidate.connect(device)

        if result == ResponseResult.OK:
            _mower = candidate
            _connected = True
            logger.info(
                "Connected: address=%s  channel_id=%d  pin=%s",
                req.address, req.channel_id, "yes" if req.pin else "no",
            )
            _log_event("connect", "manual")
            # Sync mower clock to local time immediately after pairing
            try:
                await _mower.set_time()
            except Exception as te:
                logger.warning("Time sync after connect failed: %s", te)
            # Persist target so auto-reconnect can find it after a dropout
            _reconnect_cfg = {"address": req.address, "channel_id": req.channel_id, "pin": req.pin}
            _reconnect_enabled = True
            _save_reconnect_state()
            return {"status": "connected", "address": req.address}

        # Connect failed — disconnect the candidate to prevent an orphaned BLE link.
        try:
            await candidate.disconnect()
        except Exception:
            pass

        if result == ResponseResult.INVALID_PIN:
            raise HTTPException(401, "Invalid PIN")
        elif result == ResponseResult.NOT_ALLOWED:
            raise HTTPException(
                403,
                "Connection not allowed — the mower may require a PIN or is locked.",
            )
        else:
            raise HTTPException(500, f"Connection failed: {result.name}")


@app.post("/api/disconnect")
async def disconnect_mower():
    """Disconnect from the currently connected mower."""
    global _mower, _connected, _reconnect_enabled
    _require_connection()
    addr = _mower.address
    await _mower.disconnect()
    _mower = None
    _connected = False
    _log_event("disconnect", "user")
    # Disable auto-reconnect so we don't immediately re-connect after user disconnect
    _reconnect_enabled = False
    _save_reconnect_state()
    return {"status": "disconnected"}


@app.post("/api/sync_time")
async def sync_time():
    """Synchronise the mower's internal clock to the current local time."""
    _require_connection()
    local_time = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    await _mower.set_time()
    logger.info("Time sync: mower=%s  local_time=%s", _mower.address, local_time)
    return {"status": "ok", "local_time": local_time}


@app.post("/api/reconnect/toggle")
async def toggle_auto_reconnect(enabled: bool):
    """Enable or disable the auto-reconnect background loop."""
    global _reconnect_enabled
    if enabled and not _reconnect_cfg:
        raise HTTPException(400, "No saved mower address — connect manually first.")
    _reconnect_enabled = enabled
    _save_reconnect_state()
    return {"auto_reconnect": _reconnect_enabled, "target": _reconnect_cfg.get("address") if _reconnect_cfg else None}


@app.get("/api/connection")
async def connection_status():
    """Return whether a mower is currently connected."""
    global _connected, _mower
    # Sync stale flag (BLE dropped without explicit /api/disconnect).
    # Properly tear down the old client so bleak-retry-connector does not keep
    # the BLE link alive at the OS level while the app believes it's gone.
    if _connected and (_mower is None or not _mower.is_connected()):
        await _cleanup_connection("link lost")
    uptime_s = int((dt.datetime.now() - _server_start_time).total_seconds()) if _server_start_time else None
    return {
        "connected": _connected,
        "address": _mower.address if _connected and _mower else None,
        "auto_reconnect": _reconnect_enabled,
        "reconnect_target": _reconnect_cfg.get("address") if _reconnect_cfg else None,
        "saved_channel_id": _reconnect_cfg.get("channel_id") if _reconnect_cfg else None,
        "saved_pin": _reconnect_cfg.get("pin") if _reconnect_cfg else None,
        "server_started_at": _server_start_time.isoformat(timespec="seconds") if _server_start_time else None,
        "uptime_seconds": uptime_s,
        "demo": _demo,
    }


# ─── Status ───────────────────────────────────────────────────────────────────
def _status_activity(
    activity: Optional[MowerActivity],
    state: Optional[MowerState],
    error_code: Optional[int],
) -> str:
    """Map BLE state/activity into the stable public C-01 vocabulary."""
    if error_code not in (None, 0) or state in (MowerState.FATAL_ERROR, MowerState.ERROR):
        return "error"
    if state == MowerState.PAUSED:
        return "paused"
    if activity in (MowerActivity.MOWING, MowerActivity.GOING_OUT):
        return "mowing"
    if activity == MowerActivity.CHARGING:
        return "charging"
    if activity == MowerActivity.GOING_HOME:
        return "returning"
    if activity == MowerActivity.PARKED:
        return "parked"
    if activity == MowerActivity.STOPPED_IN_GARDEN:
        return "paused"
    return "unknown"


def _planner_last_result(config: dict) -> str:
    cfg = {**PLANNER_DEFAULT_CONFIG, **config}
    if planner.last_result and planner.last_result != "Never run":
        return planner.last_result
    return str(cfg.get("last_plan_result") or "Never run")


def _planner_public_state(config: dict) -> str:
    cfg = {**PLANNER_DEFAULT_CONFIG, **config}
    if cfg.get("winter_mode"):
        return "winter"
    if not cfg.get("enabled"):
        return "idle"
    if getattr(planner, "_planning", False):
        return "running"
    if (
        not cfg.get("available_windows")
        or cfg.get("location_lat") is None
        or cfg.get("location_lon") is None
    ):
        return "invalid_setup"

    result = _planner_last_result(cfg)
    lowered = result.lower()
    if "never run" in lowered:
        return "idle"
    if "no available time windows" in lowered:
        return "invalid_setup"
    if "failed" in lowered or lowered.startswith("error:"):
        return "failed"
    if "planned 0 session" in lowered or "no upcoming sessions" in lowered:
        return "zero_sessions"
    return "ok"


def _planner_public_inhibit(config: dict) -> Optional[str]:
    cfg = {**PLANNER_DEFAULT_CONFIG, **config}
    if cfg.get("winter_mode"):
        return "winter"
    if planner._user_inhibited:
        reason = getattr(planner, "_user_inhibit_reason", None)
        if reason in {"paused_by_user", "parked_until_resumed", "parked_until"}:
            until = getattr(planner, "_user_inhibit_until", None)
            if reason != "parked_until" or (until and until > dt.datetime.now()):
                return reason
        return "paused_by_user"
    if watchdog._parked_by_watchdog:
        return "weather_hold"
    return None


def _daily_target_status(config: dict) -> dict:
    cfg = {**PLANNER_DEFAULT_CONFIG, **config}
    growth = planner.last_growth or {}
    owed_s = int(round(float(growth["backlog_h"]) * 3600)) if "backlog_h" in growth else None
    threshold_s = int(round(float(growth["trigger_h"]) * 3600)) if "trigger_h" in growth else None
    adaptive = bool(cfg.get("adaptive_enabled"))
    target_s = owed_s if adaptive else int(round(float(cfg.get("target_hours_per_day", 2.0)) * 3600))
    return {
        "mode": "adaptive" if adaptive else "fixed",
        "target_s": target_s,
        "growth": {
            "owed_s": owed_s,
            "threshold_s": threshold_s,
            "informational": not adaptive,
        },
    }


def _cached_status_response() -> Optional[dict]:
    if _status_snapshot is None or _status_snapshot_at is None:
        return None
    cached = dict(_status_snapshot)
    fetched_at = _status_snapshot_at.astimezone().isoformat(timespec="seconds")
    cfg = planner_load_config()
    cached.update(
        {
            "connected": False,
            "fetched_at": fetched_at,
            "source": "cached",
            "age_s": max(0, int((dt.datetime.now().astimezone() - _status_snapshot_at).total_seconds())),
            "planner": {
                "state": _planner_public_state(cfg),
                "inhibit": _planner_public_inhibit(cfg),
            },
            "daily_target": _daily_target_status(cfg),
            "winter_mode": bool(cfg.get("winter_mode")),
        }
    )
    return cached


def _smart_context_text(
    active_end_dt: Optional[dt.datetime],
    activity: Optional[MowerActivity],
    remaining_charging_min: Optional[float],
) -> str:
    """Human-readable planner context line shown as "Session" in the UI and HA."""
    next_planned = planner.get_next_planned_session()
    if planner._user_inhibited:
        when = (
            next_planned["start_dt"].strftime("%a %-d %b at %H:%M")
            if next_planned else "no sessions planned"
        )
        return f"Parked by user — next session ({when}) will be skipped until you Resume"
    if active_end_dt is not None:
        mins_left = max(0, int((active_end_dt - dt.datetime.now()).total_seconds() / 60))
        if activity == MowerActivity.CHARGING:
            if remaining_charging_min is not None:
                resume_dt = dt.datetime.now() + dt.timedelta(minutes=remaining_charging_min)
                return (
                    f"Charging until ~{resume_dt.strftime('%H:%M')}"
                    f" — mowing until {active_end_dt.strftime('%H:%M')}"
                )
            return f"Charging — mowing until {active_end_dt.strftime('%H:%M')}"
        return f"Mowing until {active_end_dt.strftime('%H:%M')} ({mins_left} min left)"
    if next_planned:
        start = next_planned["start_dt"]
        return (
            f"Next: {next_planned['dow_name']} {start.strftime('%-d %b')}"
            f" at {start.strftime('%H:%M')}"
            f" ({next_planned['duration_sec'] // 60} min)"
        )
    return "No sessions planned — run planner"


@app.get("/api/status")
async def get_status():
    """Return live mower status, or an explicitly labelled cached snapshot."""
    if not _connected or _mower is None or not _mower.is_connected():
        cached = _cached_status_response()
        if cached is not None:
            return cached
        _require_connection()

    try:
        return await _read_status()
    except HTTPException:
        raise
    except Exception as exc:
        cached = _cached_status_response()
        if cached is not None:
            logger.warning("Mower status read failed; serving cached data: %s", exc)
            return cached
        raise HTTPException(503, "Failed to retrieve mower status") from exc


async def _read_status() -> dict:
    global _status_snapshot, _status_snapshot_at
    state = await _mower.mower_state()
    activity = await _mower.mower_activity()
    battery = await _mower.battery_level()
    charging = await _mower.is_charging()
    next_start = await _mower.mower_next_start_time()
    # In planner mode the firmware scheduler only holds a dummy placeholder,
    # so next_start_time must come from the planner's planned sessions.
    _planner_cfg = planner_load_config()
    _planner_active = bool(_planner_cfg.get("enabled"))
    if _planner_active:
        _next_planned = planner.get_next_planned_session()
        # If mower is currently charging mid-session, prefer the charge-based
        # estimate (shown as estimated_next_start_time) over the session start
        # time (which is already in the past).
        if planner._active_session:
            next_start = None
        elif _next_planned:
            next_start = _next_planned["start_dt"]
        else:
            next_start = None
    mower_name = await _mower.command("GetUserMowerNameAsAsciiString")
    serial = await _mower.command("GetSerialNumber")
    manufacturer = await _mower.get_manufacturer()
    model = await _mower.get_model()
    supports_cutting_height = await _mower.get_supports_cutting_height()
    error_code = await _mower.command("GetError")
    mode = await _mower.mower_mode()
    restriction_raw = await _mower.command("GetRestrictionReason")

    # When the mower is charging there is no native next_start_time.
    # Estimate it from the remaining charging time so the UI stays informative.
    estimated_next_start: Optional[dt.datetime] = None
    remaining_charging_min: Optional[float] = None
    if charging:
        rem_s = await _mower.command("GetRemainingChargingTime")
        if rem_s:
            remaining_charging_min = round(rem_s / 60, 1)
            if next_start is None:
                estimated_next_start = dt.datetime.now() + dt.timedelta(seconds=rem_s)

    try:
        error_name = ErrorCodes(error_code).name if error_code else "NO_ERROR"
    except ValueError:
        error_name = f"UNKNOWN_{error_code}"

    mode_name = mode.name if mode is not None else None

    _RESTRICTION_REASONS = {
        0: "None",
        1: "Week schedule",
        2: "Park override",
        3: "Sensor",
        4: "Daily limit",
    }
    restriction_reason = (
        _RESTRICTION_REASONS.get(restriction_raw, f"Code {restriction_raw}")
        if restriction_raw is not None else None
    )

    # ── Control mode & smart context ─────────────────────────────────────────
    control_mode = "smart" if _planner_active else "classic"
    smart_context: Optional[str] = None
    if _planner_active:
        # Determine the end of the session currently in progress (if any).
        # Prefer the planner's tracked session; otherwise fall back to the
        # firmware override, which is authoritative and survives server
        # restarts / reconnects and also covers sessions the planner is no
        # longer tracking (e.g. after _active_session was cleared while the
        # mower kept running). A FORCEDMOW override runs from startTime for
        # `duration` seconds, so the session ends at startTime + duration.
        active_end_dt: Optional[dt.datetime] = None
        if planner._active_session:
            active_end_dt = (
                planner._active_session["start_dt"]
                + dt.timedelta(seconds=planner._active_session["duration_sec"])
            )
        elif not planner._user_inhibited and activity in (
            MowerActivity.MOWING,
            MowerActivity.GOING_OUT,
            MowerActivity.CHARGING,
        ):
            override = await _mower.command("GetOverride")
            if (
                override
                and override.get("action") == OverrideAction.FORCEDMOW
                and override.get("startTime")
                and override.get("duration")
            ):
                ov_end = dt.datetime.utcfromtimestamp(
                    override["startTime"] + override["duration"]
                )
                if ov_end > dt.datetime.now():
                    active_end_dt = ov_end

        smart_context = _smart_context_text(active_end_dt, activity, remaining_charging_min)

    smart_context = _winter_context_text(_planner_cfg) or smart_context
    _status_snapshot_at = dt.datetime.now().astimezone()
    _status_snapshot = {
        "connected": True,
        "address": _mower.address,
        "mower_name": mower_name,
        "serial_number": serial,
        "manufacturer": manufacturer,
        "model": model,
        "supports_cutting_height": supports_cutting_height,
        "state": state.name if state is not None else None,
        "state_description": _state_description(state),
        "raw_activity": activity.name if activity is not None else None,
        "activity": _status_activity(activity, state, error_code),
        "activity_description": _activity_description(activity),
        "mode": mode_name,
        "control_mode": control_mode,
        "smart_context": smart_context,
        "planner": {
            "state": _planner_public_state(_planner_cfg),
            "inhibit": _planner_public_inhibit(_planner_cfg),
        },
        "daily_target": _daily_target_status(_planner_cfg),
        "winter_mode": bool(_planner_cfg.get("winter_mode")),
        "user_inhibited": planner._user_inhibited if _planner_active else False,
        "restriction_reason": restriction_reason,
        "battery_level": battery,
        "charging": charging,
        "remaining_charging_min": remaining_charging_min,
        "next_start_time": next_start.isoformat() if next_start else None,
        "estimated_next_start_time": estimated_next_start.isoformat() if estimated_next_start else None,
        "error_code": error_code,
        "error_name": error_name,
        "fetched_at": _status_snapshot_at.isoformat(timespec="seconds"),
        "source": "demo" if _demo else "live",
        "age_s": 0,
        "demo": _demo,
    }
    return dict(_status_snapshot)


_BLADE_REPLACEMENT_INTERVAL_H = 200  # Husqvarna recommended blade interval (hours)


@app.get("/api/statistics")
async def get_statistics():
    """Return usage statistics from the mower."""
    _require_connection()

    # Fetch core lifetime counters and supplementary live data in parallel.
    stats, remaining_charge, override = await asyncio.gather(
        _mower.command("GetAllStatistics"),
        _mower.command("GetRemainingChargingTime"),
        _mower.command("GetOverride"),
    )

    if stats is None:
        raise HTTPException(500, "Failed to retrieve statistics from mower")

    running_s: int = stats["totalRunningTime"]
    cutting_s: int = stats["totalCuttingTime"]
    charging_s: int = stats["totalChargingTime"]
    searching_s: int = stats["totalSearchingTime"]
    collisions: int = stats["numberOfCollisions"]
    charge_cycles: int = stats["numberOfChargingCycles"]
    blade_s: int = stats["cuttingBladeUsageTime"]

    # ── Derived metrics ───────────────────────────────────────────────────────
    cutting_ratio = round(cutting_s / running_s * 100, 1) if running_s else None
    searching_ratio = round(searching_s / running_s * 100, 1) if running_s else None
    avg_charge_h = round(charging_s / charge_cycles / 3600, 2) if charge_cycles else None
    collision_rate = round(collisions / (running_s / 360000), 1) if running_s else None
    blade_wear_pct = round(blade_s / (_BLADE_REPLACEMENT_INTERVAL_H * 3600) * 100, 1)

    # ── Override status ───────────────────────────────────────────────────────
    override_info = None
    if override is not None:
        action_val = override.get("action", 0)
        try:
            action_name = OverrideAction(action_val).name
        except ValueError:
            action_name = f"UNKNOWN_{action_val}"
        if action_val != OverrideAction.NONE:
            override_info = {
                "action": action_name,
                "remaining_seconds": override.get("duration"),
            }

    return {
        # ── Lifetime counters ─────────────────────────────────────────────
        "total_running_hours": round(running_s / 3600, 1),
        "total_cutting_hours": round(cutting_s / 3600, 1),
        "total_charging_hours": round(charging_s / 3600, 1),
        "total_searching_hours": round(searching_s / 3600, 1),
        "number_of_collisions": collisions,
        "number_of_charging_cycles": charge_cycles,
        "cutting_blade_usage_hours": round(blade_s / 3600, 1),
        # ── Derived efficiency / health metrics ───────────────────────────
        "cutting_ratio_pct": cutting_ratio,
        "searching_ratio_pct": searching_ratio,
        "avg_charge_duration_hours": avg_charge_h,
        "collision_rate_per_100h": collision_rate,
        "blade_wear_pct": blade_wear_pct,
        # ── Live supplementary data ───────────────────────────────────────
        "remaining_charging_time_min": (
            round(remaining_charge / 60, 1) if remaining_charge else None
        ),
        "override": override_info,
    }

@app.post("/api/command/reset_blade_usage")
async def command_reset_blade_usage():
    """
    Reset the Blade Usage Timer. Useful if the blades have been changed.

    """
    _require_connection()
    logger.info("Reset the Blade Usage Timer")
    await _mower.cmd_reset_blade_time()
    msg = "Blade Usage Timer reset."
    return {"status": "ok", "action": "reset_blade_usage", "message": msg}


# ─── Runtime estimation helpers ───────────────────────────────────────────────
_MIN_SEG_SAMPLES = 3      # minimum samples to qualify a segment
_MIN_SEG_MINUTES = 3.0    # minimum segment duration (minutes)


def _analyse_samples(samples: list[dict]) -> dict:
    """
    Segment samples into completed mowing / charging runs and derive rates.
    The last (possibly ongoing) segment is always skipped.
    """
    discharge_rates: list[float] = []
    charge_rates: list[float] = []
    return_thresholds: list[float] = []

    if len(samples) < 2:
        return {
            "discharge_rate_pct_per_h": None,
            "charge_rate_pct_per_h": None,
            "return_threshold_pct": None,
            "mow_segment_count": 0,
            "charge_segment_count": 0,
        }

    # Build completed segments (skip last ongoing one)
    segments: list[tuple[int, list[dict]]] = []
    seg_start = 0
    for i in range(1, len(samples)):
        if samples[i]["activity"] != samples[seg_start]["activity"]:
            segments.append((samples[seg_start]["activity"], samples[seg_start:i]))
            seg_start = i
    # samples[seg_start:] is the current segment — intentionally skipped

    for idx, (act, seg) in enumerate(segments):
        if len(seg) < _MIN_SEG_SAMPLES:
            continue
        duration_h = (seg[-1]["ts"] - seg[0]["ts"]) / 3600
        if duration_h < _MIN_SEG_MINUTES / 60:
            continue

        if act == MowerActivity.MOWING.value:
            drop = seg[0]["battery"] - seg[-1]["battery"]
            if drop > 0:
                discharge_rates.append(drop / duration_h)
            # Capture the battery % at which the mower leaves for home.
            # Only record when the end battery is below 40 % — this filters out
            # segments that ended because the planner sent the mower home
            # mid-cycle (forced park), which would otherwise inflate the
            # return threshold with artificially high values.
            if idx + 1 < len(segments):
                next_act = segments[idx + 1][0]
                if (next_act in (MowerActivity.GOING_HOME.value, MowerActivity.CHARGING.value)
                        and seg[-1]["battery"] < 40):
                    return_thresholds.append(float(seg[-1]["battery"]))

        elif act == MowerActivity.CHARGING.value:
            gain = seg[-1]["battery"] - seg[0]["battery"]
            if gain > 0:
                charge_rates.append(gain / duration_h)

    # Use only the most recent 5 segments for each rate so behaviour changes
    # (new blades, seasonal variation) are reflected within a few cycles
    # rather than being diluted by a long history of stale measurements.
    _RECENCY = 5
    recent_discharge = discharge_rates[-_RECENCY:]
    recent_charge    = charge_rates[-_RECENCY:]
    recent_threshold = return_thresholds[-_RECENCY:]

    return {
        "discharge_rate_pct_per_h": round(sum(recent_discharge) / len(recent_discharge), 1) if recent_discharge else None,
        "charge_rate_pct_per_h": round(sum(recent_charge) / len(recent_charge), 1) if recent_charge else None,
        "return_threshold_pct": round(sum(recent_threshold) / len(recent_threshold), 1) if recent_threshold else None,
        "mow_segment_count": len(discharge_rates),
        "charge_segment_count": len(charge_rates),
    }


def _compute_runtime_estimate(
    samples: list[dict],
    stats: Optional[dict],
    current_battery: Optional[int],
    current_activity: Optional[MowerActivity],
    remaining_charge_s: Optional[int],
    duration_hours: float,
) -> dict:
    """
    Estimate mowing vs charging breakdown for a session of *duration_hours*.

    Priority:
      1. Sample-derived rates (discharge/charge %/h + observed return threshold).
      2. Lifetime statistics averages (totalCuttingTime / numberOfChargingCycles etc.).
      3. Returns source="insufficient_data" with no projection when neither is available.
    """
    rates = _analyse_samples(samples)
    discharge_rate = rates["discharge_rate_pct_per_h"]
    charge_rate = rates["charge_rate_pct_per_h"]
    threshold = rates["return_threshold_pct"]

    mow_h: Optional[float] = None
    charge_h: Optional[float] = None
    other_h: float = 0.0
    source = "insufficient_data"

    if discharge_rate and charge_rate and threshold is not None:
        usable_pct = 100.0 - threshold
        mow_h = usable_pct / discharge_rate
        charge_h = usable_pct / charge_rate
        source = "samples"
    elif stats and stats.get("numberOfChargingCycles", 0) > 0:
        n = stats["numberOfChargingCycles"]
        mow_h = stats["totalCuttingTime"] / n / 3600
        charge_h = stats["totalChargingTime"] / n / 3600
        other_h = stats["totalSearchingTime"] / n / 3600
        source = "statistics"

    # ── Current status ────────────────────────────────────────────────────────
    act_val = current_activity.value if current_activity is not None else None
    current_status: Optional[dict] = None

    if act_val is not None and current_battery is not None:
        if act_val == MowerActivity.MOWING.value:
            if discharge_rate and threshold is not None:
                secs = max(0.0, (current_battery - threshold) / discharge_rate * 3600)
                current_status = {"phase": "mowing", "min_until_charge": round(secs / 60)}
            else:
                current_status = {"phase": "mowing", "min_until_charge": None}
        elif act_val == MowerActivity.CHARGING.value:
            current_status = {
                "phase": "charging",
                "min_until_resume": round(remaining_charge_s / 60) if remaining_charge_s else None,
            }
        elif act_val == MowerActivity.GOING_HOME.value:
            current_status = {"phase": "going_home", "min_until_charge": 0}
        else:
            current_status = {"phase": current_activity.name.lower()}

    if mow_h is None or charge_h is None:
        return {
            "sample_count": len(samples),
            "data_source": source,
            "rates": rates,
            "current_status": current_status,
            "projection": None,
        }

    # ── Projection ────────────────────────────────────────────────────────────
    cycle_h = mow_h + charge_h + other_h
    if cycle_h <= 0:
        return {
            "sample_count": len(samples),
            "data_source": "insufficient_data",
            "rates": rates,
            "current_status": current_status,
            "projection": None,
        }
    mow_efficiency_pct = round(mow_h / cycle_h * 100, 1)
    total_s = int(round(duration_hours * 3600))
    pattern = (
        ("mowing", mow_h * 3600),
        ("searching", other_h * 3600),
        ("charging", charge_h * 3600),
    )
    raw_segments: list[tuple[str, float]] = []
    remaining = float(total_s)
    while remaining > 0.01:
        for kind, component_s in pattern:
            if remaining <= 0.01:
                break
            if component_s <= 0:
                continue
            used = min(remaining, component_s)
            if raw_segments and raw_segments[-1][0] == kind:
                raw_segments[-1] = (kind, raw_segments[-1][1] + used)
            else:
                raw_segments.append((kind, used))
            remaining -= used

    segments: list[dict] = []
    assigned_s = 0
    cumulative_s = 0.0
    for index, (kind, duration_s) in enumerate(raw_segments):
        cumulative_s += duration_s
        target_s = (
            total_s
            if index == len(raw_segments) - 1
            else min(total_s, int(round(cumulative_s)))
        )
        rounded_s = max(0, target_s - assigned_s)
        assigned_s = target_s
        if rounded_s:
            segments.append({"kind": kind, "duration_s": rounded_s})

    totals = {"mowing": 0, "charging": 0, "searching": 0}
    for segment in segments:
        totals[segment["kind"]] += segment["duration_s"]

    return {
        "sample_count": len(samples),
        "data_source": source,
        "rates": rates,
        "cycle": {
            "avg_mow_h_per_cycle": round(mow_h, 2),
            "avg_search_h_per_cycle": round(other_h, 2),
            "avg_charge_h_per_cycle": round(charge_h, 2),
            "cycle_total_h": round(cycle_h, 2),
            "mow_efficiency_pct": mow_efficiency_pct,
        },
        "current_status": current_status,
        "projection": {
            "duration_hours": duration_hours,
            "estimated_mowing_hours": round(totals["mowing"] / 3600, 2),
            "estimated_charging_hours": round(totals["charging"] / 3600, 2),
            "estimated_searching_hours": round(totals["searching"] / 3600, 2),
            "estimated_charge_stops": sum(
                segment["kind"] == "charging" for segment in segments
            ),
            "segments": segments,
        },
    }


@app.get("/api/runtime_estimate")
async def get_runtime_estimate(duration_hours: float = 3.0):
    """Estimate mowing, searching, and charging time for a session window."""
    _require_connection()
    _validate_manual_duration(duration_hours)

    battery, activity, remaining_charge, stats = await asyncio.gather(
        _mower.battery_level(),
        _mower.mower_activity(),
        _mower.command("GetRemainingChargingTime"),
        _mower.command("GetAllStatistics"),
    )

    return _compute_runtime_estimate(
        samples=store.recent_samples(_MAX_SAMPLES),
        stats=stats,
        current_battery=battery,
        current_activity=activity,
        remaining_charge_s=remaining_charge,
        duration_hours=duration_hours,
    )


@app.delete("/api/runtime_samples")
async def clear_runtime_samples():
    """Clear all collected runtime samples, resetting the estimator history."""
    await asyncio.to_thread(store.clear_samples)
    return {"status": "ok", "sample_count": 0}


# ─── Commands ─────────────────────────────────────────────────────────────────
async def _execute_mow(req: MowRequest):
    """Force the mower to mow for the given duration (hours).

    Smart mode: clears _user_inhibited and replaces any active executor session
                with a synthetic one matching the requested duration.  This prevents
                the executor from parking at the old session end time and ensures
                it parks at the correct time when the manual override expires.
                After the session the executor resumes normal planned-session dispatch.
    Classic mode: raw SetOverrideMow — firmware parks when the override expires.
    """
    _require_connection()
    _validate_manual_duration(req.duration_hours)
    _cfg = planner_load_config()
    _smart = bool(_cfg.get("enabled"))
    logger.info("CMD mow: duration=%.1f h  mode=%s  mower=%s",
                req.duration_hours, "smart" if _smart else "classic", _mower.address)
    await _mower.mower_override(req.duration_hours)
    if _smart:
        planner.clear_user_inhibit()
        # Replace any existing active session with a synthetic one so the executor
        # parks at the right time (end of this manual override) and not sooner.
        _now = dt.datetime.now()
        planner._active_session = {
            "date": str(_now.date()),
            "dow_name": "Manual",
            "start_dt": _now,
            "duration_sec": int(req.duration_hours * 3600),
        }
        logger.info("CMD mow: cleared inhibit, set synthetic active session for %.1f h", req.duration_hours)
    msg = (
        f"Mowing for {req.duration_hours:.4g} h — executor will park when done and then resume planned sessions."
        if _smart else
        f"Mowing for {req.duration_hours:.4g} h."
    )
    return {"status": "ok", "action": "mow",
            "control_mode": "smart" if _smart else "classic",
            "duration_hours": req.duration_hours, "message": msg}


async def _execute_pause():
    """Pause the mower.

    Smart mode: also sets _user_inhibited so the executor does not restart the
                mower at the next planned session. Use Resume to clear.
    Classic mode: raw Pause command only.
    """
    _require_connection()
    _cfg = planner_load_config()
    _smart = bool(_cfg.get("enabled"))
    logger.info("CMD pause  mode=%s  mower=%s", "smart" if _smart else "classic", _mower.address)
    await _mower.mower_pause()
    if _smart:
        planner.set_user_inhibit("paused_by_user")
        logger.info("CMD pause: set user inhibit — executor will skip sessions until resumed")
    msg = (
        "Paused — executor inhibited. Use Resume to let the planner take over again."
        if _smart else
        "Mower paused."
    )
    return {"status": "ok", "action": "pause", "control_mode": "smart" if _smart else "classic", "message": msg}


async def _execute_resume():
    """Resume the mower.

    Classic mode: ClearOverride + AUTO + StartTrigger — follows firmware schedule.

    Smart mode — two sub-cases:
      a) Active session still running (now < session end): re-issues
         mower_override_seconds(remaining_sec) so the executor's mowing window
         is restored without touching ClearOverride.  ClearOverride would cancel
         the SetOverrideMow the executor issued and the mower would stop.
      b) No active session (between sessions or paused independently): falls back
         to mower_resume() which is safe — ClearOverride has nothing important to
         clear and the executor will start the next session on schedule.
    """
    _require_connection()
    _cfg = planner_load_config()
    _smart = bool(_cfg.get("enabled"))
    logger.info("CMD resume  mode=%s  mower=%s", "smart" if _smart else "classic", _mower.address)

    clear_manual_session = False
    if _smart and planner._active_session:
        sess = planner._active_session
        # If this is a manual mow session (set by command_mow), Resume means
        # "hand control back to the planner" — clear it only after the mower
        # accepts the resume command.
        if sess.get("dow_name") == "Manual":
            clear_manual_session = True
        else:
            end_dt = sess["start_dt"] + dt.timedelta(seconds=sess["duration_sec"])
            remaining_sec = int((end_dt - dt.datetime.now()).total_seconds())
            if remaining_sec > 0:
                logger.info(
                    "CMD resume: active session, re-issuing override for %ds remaining (ends %s)",
                    remaining_sec, end_dt.strftime("%H:%M"),
                )
                await _mower.mower_override_seconds(remaining_sec)
                planner.clear_user_inhibit()
                msg = (
                    f"Resumed active session — mowing until {end_dt.strftime('%H:%M')} "
                    f"({remaining_sec // 60} min remaining)."
                )
                return {"status": "ok", "action": "resume_active_session",
                        "control_mode": "smart", "message": msg}
            # Session window just expired — fall through to normal resume

    await _mower.mower_resume()
    if _smart:
        planner.clear_user_inhibit()
        if clear_manual_session:
            planner._active_session = None
        logger.info("CMD resume: cleared user inhibit")
    msg = (
        "Resumed — mower will follow the planner's next scheduled session."
        if _smart else
        "Resumed — mower will follow its firmware weekly schedule."
    )
    return {"status": "ok", "action": "resume", "control_mode": "smart" if _smart else "classic", "message": msg}


async def _execute_park():
    """Skip the current session and send the mower home.

    Classic mode: SetOverrideParkUntilNextStart — parks until the firmware's
                  own next weekly task.
    Smart mode:   Only acts when a session is currently active. Cancels that
                  session and sends the mower home. The executor will dispatch
                  the next planned session normally — no inhibit is set.
                  If no session is active, returns a no-op message.
    """
    _require_connection()
    _cfg = planner_load_config()
    _smart = bool(_cfg.get("enabled"))
    logger.info("CMD park  mode=%s  mower=%s", "smart" if _smart else "classic", _mower.address)
    if _smart:
        if planner._active_session:
            _cancelled = planner._active_session
            await _mower.mower_park_home()
            planner._active_session = None  # executor won't act on this session any more
            _next = planner.get_next_planned_session()
            _when = (
                _next["start_dt"].strftime("%a %-d %b at %H:%M")
                if _next else "no further sessions planned"
            )
            msg = (
                f"Session cancelled — mower sent home. "
                f"Next planned session: {_when}."
            )
            logger.info("CMD park: cancelled active session %s, next=%s",
                        _cancelled["date"], _when)
            return {"status": "ok", "action": "session_cancelled",
                    "control_mode": "smart", "message": msg}
        else:
            return {"status": "ok", "action": "no_active_session",
                    "control_mode": "smart",
                    "message": "No active session — mower is already between sessions."}
    else:
        await _mower.mower_park()
        return {"status": "ok", "action": "park_until_next_start", "control_mode": "classic",
                "message": "Parked — will resume at next firmware scheduled start."}


async def _execute_park_home():
    """
    Park the mower until further notice (HOME mode).

    Smart mode: also sets _user_inhibited so the executor does not start any
                future planned sessions. Use Resume to clear.
    Both modes: mower is sent home and will not mow again until manually resumed.
    """
    _require_connection()
    _cfg = planner_load_config()
    _smart = bool(_cfg.get("enabled"))
    logger.info("CMD park_home  mode=%s  mower=%s", "smart" if _smart else "classic", _mower.address)
    await _mower.mower_park_home()
    if _smart:
        planner.set_user_inhibit("parked_until_resumed")
        planner._active_session = None  # cancel any in-progress session tracking
        logger.info("CMD park_home: set user inhibit + cleared active session")
    msg = (
        "Parked until further notice — executor inhibited. Use Resume to let the planner take over again."
        if _smart else
        "Parked until further notice."
    )
    return {"status": "ok", "action": "park_until_further_notice",
            "control_mode": "smart" if _smart else "classic", "message": msg}


async def _execute_park_duration(req: ParkDurationRequest):
    """Park the mower for the specified duration (hours), then resume normal schedule.

    Smart mode: sets _user_inhibited to block the executor during the park window,
                then schedules a background task to clear it after the duration so
                the executor resumes dispatching planned sessions automatically.
    Classic mode: raw SetOverridePark — firmware resumes its own schedule after expiry.
    """
    _require_connection()
    _validate_manual_duration(req.duration_hours)
    _cfg = planner_load_config()
    _smart = bool(_cfg.get("enabled"))
    logger.info("CMD park_duration  mode=%s  h=%.2f  mower=%s",
                "smart" if _smart else "classic", req.duration_hours, _mower.address)
    await _mower.mower_park_duration(req.duration_hours)
    if _smart:
        duration_sec = req.duration_hours * 3600
        inhibit_until = dt.datetime.now() + dt.timedelta(seconds=duration_sec)
        planner.set_user_inhibit("parked_until", inhibit_until)

        async def _auto_clear_inhibit():
            await asyncio.sleep(duration_sec)
            if (
                planner._user_inhibited
                and planner._user_inhibit_reason == "parked_until"
                and planner._user_inhibit_until == inhibit_until
            ):
                planner.clear_user_inhibit()
                logger.info("CMD park_duration: auto-cleared user inhibit after %.0f s", duration_sec)

        asyncio.create_task(_auto_clear_inhibit())
        logger.info("CMD park_duration: set user inhibit, will auto-clear in %.0f s", duration_sec)
    msg = (
        f"Parked for {req.duration_hours:.4g} h — executor inhibited. "
        f"Planner will resume automatically after the park window expires."
        if _smart else
        f"Parked for {req.duration_hours:.4g} h — firmware will resume its schedule afterwards."
    )
    return {"status": "ok", "action": "park_duration",
            "control_mode": "smart" if _smart else "classic",
            "duration_hours": req.duration_hours, "message": msg}


_COMMAND_EXPECTATIONS = {
    "mow": {"activity": "mowing"},
    "pause": {"activity": "paused"},
    "resume": {"mode": "AUTO"},
    "park": {"activity": "parked"},
    "park_home": {"activity": "parked"},
    "park_duration": {"activity": "parked"},
}


def _command_public(record: dict) -> dict:
    response = {
        "command_id": record["command_id"],
        "command": record["command"],
        "state": record["state"],
        "sent_at": _epoch_iso(record["sent_at"]),
        "accepted_at": _epoch_iso(record.get("accepted_at")),
        "observed_at": _epoch_iso(record.get("observed_at")),
        "expected": record.get("expected"),
        "error": record.get("error"),
    }
    result = record.get("result") or {}
    if isinstance(result, dict):
        if "action" in result:
            response["action"] = result["action"]
        if "control_mode" in result:
            response["control_mode"] = result["control_mode"]
        if "message" in result:
            response["message"] = result["message"]
    return response


def _epoch_iso(timestamp: Optional[int]) -> Optional[str]:
    if timestamp is None:
        return None
    return dt.datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def _command_event_detail(command: str, payload: dict) -> str:
    if command in {"mow", "park_duration"}:
        return f"{command} duration_hours={payload.get('duration_hours')}"
    return command


async def _command_event(command_id: str, command: str, state: str, result=None) -> None:
    detail = (
        result.get("message")
        if isinstance(result, dict) and result.get("message")
        else _command_event_detail(command, result if isinstance(result, dict) else {})
    )
    try:
        await asyncio.to_thread(
            store.record_event,
            command,
            detail,
            None,
            None,
            "command",
            state,
            command_id,
        )
    except Exception as exc:
        logger.debug("Command event persistence failed (ignored): %s", exc)


async def _execute_lifecycle_command(command: str, payload: dict) -> dict:
    if command == "mow":
        return await _execute_mow(MowRequest(**payload))
    if command == "pause":
        return await _execute_pause()
    if command == "resume":
        return await _execute_resume()
    if command == "park":
        return await _execute_park()
    if command == "park_home":
        return await _execute_park_home()
    if command == "park_duration":
        return await _execute_park_duration(ParkDurationRequest(**payload))
    raise HTTPException(400, f"Unsupported command: {command}")


async def _run_lifecycle_command(command_id: str, command: str, payload: dict) -> None:
    try:
        result = await _execute_lifecycle_command(command, payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        detail = str(getattr(exc, "detail", exc))
        current = await asyncio.to_thread(
            store.transition_command,
            command_id,
            "failed",
            None,
            detail,
            None,
        )
        if current and current["state"] == "failed":
            await _command_event(command_id, command, "failed", {"message": detail})
        return

    accepted = await asyncio.to_thread(
        store.transition_command,
        command_id,
        "accepted",
        None,
        None,
        result,
    )
    if accepted and accepted["state"] == "accepted":
        await _command_event(command_id, command, "accepted", result)
        if result.get("action") == "no_active_session":
            observed = await asyncio.to_thread(
                store.transition_command, command_id, "observed"
            )
            if observed and observed["state"] == "observed":
                await _command_event(command_id, command, "observed", result)


async def _submit_command(
    command: str,
    background_tasks: BackgroundTasks,
    payload: Optional[dict] = None,
) -> dict:
    payload = payload or {}
    if command in {"mow", "park_duration"}:
        _validate_manual_duration(float(payload.get("duration_hours", 0)))
    pending = await asyncio.to_thread(store.find_pending_command, command, payload)
    if pending is not None:
        return _command_public(pending)

    _require_connection()
    record, created = await asyncio.to_thread(
        store.begin_command,
        command,
        payload,
        _COMMAND_EXPECTATIONS[command],
    )
    if created:
        await _command_event(record["command_id"], command, "sent", payload)
        background_tasks.add_task(
            _run_lifecycle_command,
            record["command_id"],
            command,
            payload,
        )
    return _command_public(record)


def _expected_value(status: dict, path: str):
    value = status
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _command_was_observed(status: dict, expected: Optional[dict]) -> bool:
    if not expected:
        return True
    return all(_expected_value(status, path) == value for path, value in expected.items())


async def _refresh_command_record(command_id: str) -> Optional[dict]:
    record = await asyncio.to_thread(store.get_command_record, command_id)
    if record is None or record["state"] in store.COMMAND_TERMINAL_STATES:
        return record

    now = int(dt.datetime.now().timestamp())
    if now - record["sent_at"] >= _COMMAND_OBSERVATION_TIMEOUT_S:
        timed_out = await asyncio.to_thread(
            store.transition_command,
            command_id,
            "timed_out",
            now,
            "Observation timed out",
            None,
        )
        if timed_out and timed_out["state"] == "timed_out":
            await _command_event(command_id, record["command"], "timed_out")
        return timed_out

    if record["state"] != "accepted":
        return record
    if not _connected or _mower is None or not _mower.is_connected():
        return record

    try:
        status = await _read_status()
    except Exception:
        return record
    if not _command_was_observed(status, record.get("expected")):
        return record
    observed = await asyncio.to_thread(
        store.transition_command, command_id, "observed"
    )
    if observed and observed["state"] == "observed":
        await _command_event(
            command_id, record["command"], "observed", record.get("result")
        )
    return observed


@app.post("/api/command/mow", status_code=202)
async def command_mow(req: MowRequest, background_tasks: BackgroundTasks):
    return await _submit_command("mow", background_tasks, req.model_dump())


@app.post("/api/command/pause", status_code=202)
async def command_pause(background_tasks: BackgroundTasks):
    return await _submit_command("pause", background_tasks)


@app.post("/api/command/resume", status_code=202)
async def command_resume(background_tasks: BackgroundTasks):
    return await _submit_command("resume", background_tasks)


@app.post("/api/command/park", status_code=202)
async def command_park(background_tasks: BackgroundTasks):
    return await _submit_command("park", background_tasks)


@app.post("/api/command/park_home", status_code=202)
async def command_park_home(background_tasks: BackgroundTasks):
    return await _submit_command("park_home", background_tasks)


@app.post("/api/command/park_duration", status_code=202)
async def command_park_duration(req: ParkDurationRequest, background_tasks: BackgroundTasks):
    return await _submit_command("park_duration", background_tasks, req.model_dump())


@app.get("/api/commands/{command_id}")
async def get_command_status(command_id: str):
    record = await _refresh_command_record(command_id)
    if record is None:
        raise HTTPException(404, f"No command with id {command_id}")
    return _command_public(record)


@app.get("/api/events")
async def get_events(
    since: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    source: Optional[Literal["command", "planner", "mower"]] = None,
    cursor: Optional[int] = Query(None, ge=1),
):
    since_ts = None
    if since:
        candidate = since.replace("Z", "+00:00")
        if " " in candidate and candidate.rsplit(" ", 1)[-1].count(":") == 1:
            date_part, offset = candidate.rsplit(" ", 1)
            candidate = f"{date_part}+{offset}"
        try:
            since_ts = int(dt.datetime.fromisoformat(candidate).timestamp())
        except ValueError as exc:
            raise HTTPException(422, "since must be an ISO 8601 timestamp") from exc
    page = await asyncio.to_thread(
        store.list_events,
        limit,
        source,
        since_ts,
        cursor,
    )
    return {
        "supported": True,
        "items": [
            {**item, "ts": _epoch_iso(item["ts"])} for item in page["items"]
        ],
        "next": page["next"],
    }


# ─── Schedule ─────────────────────────────────────────────────────────────────
async def _read_schedule_tasks() -> list[TaskInformation]:
    _require_connection()
    count = await _mower.command("GetNumberOfTasks")
    if count is None:
        raise RuntimeError("Failed to get task count from mower")
    tasks = []
    for index in range(int(count)):
        task = await _mower.get_task(index)
        if task is None:
            raise RuntimeError(f"Failed to read task {index} from mower")
        tasks.append(task)
    return tasks


def _task_object(task: dict) -> TaskInformation:
    return TaskInformation(
        next_start_time=int(task["start_seconds"]),
        duration_in_seconds=int(task["duration_seconds"]),
        on_monday=bool(task.get("monday")),
        on_tuesday=bool(task.get("tuesday")),
        on_wednesday=bool(task.get("wednesday")),
        on_thursday=bool(task.get("thursday")),
        on_friday=bool(task.get("friday")),
        on_saturday=bool(task.get("saturday")),
        on_sunday=bool(task.get("sunday")),
    )


def _task_public(task: TaskInformation, index: Optional[int] = None) -> dict:
    data = {
        "start_seconds": int(task.next_start_time),
        "start_time": _seconds_to_hhmm(task.next_start_time),
        "duration_seconds": int(task.duration_in_seconds),
        "duration_str": _seconds_to_duration_str(task.duration_in_seconds),
        "monday": bool(task.on_monday),
        "tuesday": bool(task.on_tuesday),
        "wednesday": bool(task.on_wednesday),
        "thursday": bool(task.on_thursday),
        "friday": bool(task.on_friday),
        "saturday": bool(task.on_saturday),
        "sunday": bool(task.on_sunday),
    }
    if index is not None:
        data["task_id"] = index
    return data


def _backup_public(backup: dict) -> dict:
    return {
        "backup_id": backup["backup_id"],
        "taken_at": _epoch_iso(backup["taken_at"]),
        "reason": backup["reason"],
        "task_count": int(backup["task_count"]),
        "tasks": backup["tasks"],
        "restored_at": _epoch_iso(backup.get("restored_at")),
    }


async def _create_schedule_backup(reason: str) -> dict:
    try:
        tasks = await _read_schedule_tasks()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"Failed to read calendar: {exc}") from exc
    if planner_module.is_placeholder_schedule(tasks):
        latest = await asyncio.to_thread(store.latest_schedule_backup)
        if latest is not None:
            return latest
        raise HTTPException(409, "Cannot back up the planner placeholder calendar")
    serialised = [_task_public(task) for task in tasks]
    backup = await asyncio.to_thread(
        store.create_schedule_backup, serialised, reason
    )
    _log_event(
        "calendar_backup",
        f"Saved {backup['task_count']} task(s) as {backup['backup_id']}",
        source="planner",
    )
    return backup


@app.get("/api/schedule")
async def get_schedule():
    """Read the firmware schedule and expose who currently owns it."""
    try:
        tasks = await _read_schedule_tasks()
    except RuntimeError as exc:
        raise HTTPException(500, str(exc)) from exc
    cfg = planner_load_config()
    return {
        "task_count": len(tasks),
        "tasks": [_task_public(task, index) for index, task in enumerate(tasks)],
        "owner": "smart" if cfg.get("enabled") else "classic",
        "placeholder": planner_module.is_placeholder_schedule(tasks),
    }


@app.post("/api/schedule/backup")
async def create_schedule_backup():
    backup = await _create_schedule_backup("manual")
    return _backup_public(backup)


@app.get("/api/schedule/backup")
async def get_schedule_backup():
    backup = await asyncio.to_thread(store.latest_schedule_backup)
    if backup is None:
        raise HTTPException(404, "No calendar backup is available")
    return _backup_public(backup)


async def _restore_schedule_backup(backup_id: str) -> dict:
    _require_connection()
    backup = await asyncio.to_thread(store.get_schedule_backup, backup_id)
    if backup is None:
        raise HTTPException(404, f"No calendar backup with id {backup_id}")
    expected = [_task_object(task) for task in backup["tasks"]]
    try:
        await _mower.set_schedule(expected)
    except Exception as exc:
        raise HTTPException(
            409,
            detail={
                "failed_step": "write",
                "recoverable": True,
                "backup_id": backup_id,
                "error": str(exc),
            },
        ) from exc

    try:
        actual = await _read_schedule_tasks()
    except Exception as exc:
        raise HTTPException(
            409,
            detail={
                "failed_step": "verify",
                "recoverable": True,
                "backup_id": backup_id,
                "error": str(exc),
            },
        ) from exc
    verified = planner_module.schedules_match(actual, expected)
    if verified:
        await asyncio.to_thread(store.mark_schedule_backup_restored, backup_id)
        _log_event(
            "calendar_restore",
            f"Calendar backup {backup_id} restored and verified",
            source="planner",
        )
    else:
        _log_event(
            "calendar_restore",
            "Calendar read-back did not match the saved backup",
            source="planner",
            result="failed",
        )
    return {
        "backup_id": backup_id,
        "verified": verified,
        "task_count": len(actual),
    }


@app.post("/api/schedule/restore")
async def restore_schedule(req: ScheduleRestoreRequest):
    if planner_load_config().get("enabled"):
        raise HTTPException(
            409,
            "Restore the saved calendar by switching out of Smart mode first.",
        )
    return await _restore_schedule_backup(req.backup_id)


async def _stop_planner_for_calendar_transition() -> None:
    await planner.stop()
    planner.clear_sessions()
    planner.clear_user_inhibit()


async def _transition_control_mode(
    target_mode: str,
    *,
    restore_calendar: bool = True,
    backup_id: Optional[str] = None,
    replacement_tasks: Optional[list[TaskModel]] = None,
) -> dict:
    """Atomically change calendar ownership and only then persist the mode."""
    cfg = {**PLANNER_DEFAULT_CONFIG, **planner_load_config()}
    current_mode = "smart" if cfg.get("enabled") else "classic"
    target_smart = target_mode == "smart"

    if target_mode == current_mode:
        try:
            actual = await _read_schedule_tasks()
        except Exception as exc:
            raise CalendarTransitionError("verify", exc, backup_id) from exc
        placeholder = planner_module.is_placeholder_schedule(actual)
        if target_smart and not placeholder:
            raise CalendarTransitionError(
                "verify",
                "Smart mode is enabled but the firmware calendar is not the placeholder",
                backup_id,
            )
        if target_smart:
            await _apply_planner_enabled(True)
        else:
            await _apply_planner_enabled(False)
        return {
            "status": "ok",
            "mode": target_mode,
            "verified": True,
            "backup_id": backup_id,
            "placeholder": placeholder,
            "steps": [],
        }

    if target_smart:
        backup = None
        try:
            backup = await _create_schedule_backup("smart_transition")
        except Exception as exc:
            raise CalendarTransitionError("backup", exc) from exc
        backup_id = backup["backup_id"]

        try:
            await _stop_planner_for_calendar_transition()
        except Exception as exc:
            raise CalendarTransitionError("stop", exc, backup_id) from exc

        expected = planner_module.placeholder_schedule()
        try:
            await _mower.set_schedule(expected)
        except Exception as exc:
            raise CalendarTransitionError("write", exc, backup_id) from exc

        try:
            actual = await _read_schedule_tasks()
            if not planner_module.schedules_match(actual, expected):
                raise RuntimeError("Firmware calendar did not match the placeholder")
        except Exception as exc:
            raise CalendarTransitionError("verify", exc, backup_id) from exc

        cfg["enabled"] = True
        planner_save_config(cfg)
        planner.start()
        _log_event(
            "control_mode",
            f"Smart mode enabled and placeholder verified (backup {backup_id})",
            source="planner",
        )
        return {
            "status": "ok",
            "mode": "smart",
            "verified": True,
            "backup_id": backup_id,
            "placeholder": True,
            "steps": ["backup", "stop", "write", "verify"],
        }

    backup = None
    expected: list[TaskInformation]
    if restore_calendar:
        selected_id = backup_id
        if selected_id:
            backup = await asyncio.to_thread(store.get_schedule_backup, selected_id)
        else:
            backup = await asyncio.to_thread(store.latest_schedule_backup)
        if backup is None:
            raise CalendarTransitionError(
                "backup",
                "No recoverable calendar backup is available",
            )
        backup_id = backup["backup_id"]
        expected = [_task_object(task) for task in backup["tasks"]]
    elif replacement_tasks is not None:
        expected = [
            TaskInformation(
                next_start_time=task.start_seconds,
                duration_in_seconds=task.duration_seconds,
                on_monday=task.monday,
                on_tuesday=task.tuesday,
                on_wednesday=task.wednesday,
                on_thursday=task.thursday,
                on_friday=task.friday,
                on_saturday=task.saturday,
                on_sunday=task.sunday,
            )
            for task in replacement_tasks
        ]
    else:
        try:
            expected = await _read_schedule_tasks()
        except Exception as exc:
            raise CalendarTransitionError("backup", exc, backup_id) from exc

    try:
        await _stop_planner_for_calendar_transition()
    except Exception as exc:
        await _apply_planner_enabled(True)
        raise CalendarTransitionError("stop", exc, backup_id) from exc

    try:
        if restore_calendar or replacement_tasks is not None:
            await _mower.set_schedule(expected)
    except Exception as exc:
        await _apply_planner_enabled(True)
        raise CalendarTransitionError("write", exc, backup_id) from exc

    try:
        actual = await _read_schedule_tasks()
        if not planner_module.schedules_match(actual, expected):
            raise RuntimeError("Firmware calendar verification failed")
    except Exception as exc:
        await _apply_planner_enabled(True)
        raise CalendarTransitionError("verify", exc, backup_id) from exc

    if backup is not None:
        await asyncio.to_thread(store.mark_schedule_backup_restored, backup["backup_id"])
    cfg["enabled"] = False
    planner_save_config(cfg)
    _log_event(
        "control_mode",
        "Classic mode enabled and firmware calendar verified",
        source="planner",
    )
    return {
        "status": "ok",
        "mode": "classic",
        "verified": True,
        "backup_id": backup_id,
        "placeholder": planner_module.is_placeholder_schedule(actual),
        "steps": ["stop", "write", "verify"],
    }


@app.post("/api/planner/mode")
async def switch_control_mode(req: ControlModeRequest):
    if req.target_mode == "smart" and (req.tasks is not None or req.backup_id):
        raise HTTPException(
            422,
            "Smart mode uses an automatic calendar backup, not replacement tasks",
        )
    if req.target_mode == "classic" and req.restore_calendar and req.tasks is not None:
        raise HTTPException(
            422,
            "Choose either a saved backup or replacement tasks, not both",
        )
    if req.target_mode == "classic" and not req.restore_calendar and req.backup_id:
        raise HTTPException(
            422,
            "A backup id requires restore_calendar=true",
        )
    try:
        return await _transition_control_mode(
            req.target_mode,
            restore_calendar=req.restore_calendar,
            backup_id=req.backup_id,
            replacement_tasks=req.tasks,
        )
    except CalendarTransitionError as exc:
        _log_event(
            "control_mode",
            f"Mode switch failed at {exc.failed_step}: {exc}",
            source="planner",
            result="failed",
        )
        raise HTTPException(409, detail=exc.public_detail()) from exc


@app.post("/api/schedule")
async def set_schedule(schedule: ScheduleRequest):
    """
    Replace the entire mowing schedule.
    Blocked when the planner is active (the planner owns the scheduler).
    """
    _require_connection()
    _s_cfg = planner_load_config()
    if _s_cfg.get("enabled"):
        raise HTTPException(
            409,
            "Schedule is managed by the planner — disable the planner first.",
        )

    task_objects = [
        TaskInformation(
            next_start_time=t.start_seconds,
            duration_in_seconds=t.duration_seconds,
            on_monday=t.monday,
            on_tuesday=t.tuesday,
            on_wednesday=t.wednesday,
            on_thursday=t.thursday,
            on_friday=t.friday,
            on_saturday=t.saturday,
            on_sunday=t.sunday,
        )
        for t in schedule.tasks
    ]
    try:
        await _mower.set_schedule(task_objects)
    except Exception as exc:
        raise HTTPException(
            409,
            detail={
                "failed_step": "write",
                "recoverable": True,
                "backup_id": None,
                "error": str(exc),
            },
        ) from exc
    try:
        actual = await _read_schedule_tasks()
    except Exception as exc:
        raise HTTPException(
            409,
            detail={
                "failed_step": "verify",
                "recoverable": True,
                "backup_id": None,
                "error": str(exc),
            },
        ) from exc
    if not planner_module.schedules_match(actual, task_objects):
        raise HTTPException(
            409,
            detail={
                "failed_step": "verify",
                "recoverable": True,
                "backup_id": None,
                "error": "Firmware calendar did not match the submitted tasks",
            },
        )
    return {
        "status": "ok",
        "tasks_set": len(schedule.tasks),
        "verified": True,
        "owner": "classic",
        "placeholder": False,
    }


# ─── Messages ─────────────────────────────────────────────────────────────────
@app.get("/api/messages")
async def get_messages(count: int = 10):
    """Return the most recent mower log messages (up to `count`)."""
    _require_connection()
    num = await _mower.command("GetNumberOfMessages")
    if num is None:
        raise HTTPException(500, "Failed to get message count")
    messages = []
    for i in range(min(count, num)):
        msg = await _mower.command("GetMessage", messageId=i)
        if msg:
            try:
                code_name = ErrorCodes(msg["code"]).name
            except ValueError:
                code_name = f"UNKNOWN_{msg['code']}"
            messages.append(
                {
                    "message_id": i,
                    "time": dt.datetime.utcfromtimestamp(
                        msg["time"]
                    ).isoformat(),
                    "code": msg["code"],
                    "code_name": code_name,
                    "severity": msg["severity"],
                }
            )
    return {"total": num, "messages": messages}


# ─── Internal helpers ─────────────────────────────────────────────────────────
def _require_connection() -> None:
    if not _connected or _mower is None:
        raise HTTPException(400, "Not connected to any mower")


def _seconds_to_hhmm(seconds: int) -> str:
    h = (seconds // 3600) % 24
    m = (seconds % 3600) // 60
    return f"{h:02d}:{m:02d}"


def _seconds_to_duration_str(seconds: int) -> str:
    h = seconds // 3600
    m = (seconds % 3600) // 60
    if h and m:
        return f"{h}h {m:02d}m"
    if h:
        return f"{h}h"
    return f"{m}m"


def _state_description(state: Optional[MowerState]) -> str:
    if state is None:
        return "Unknown"
    _descriptions = {
        MowerState.OFF: "Mower is turned off",
        MowerState.WAIT_FOR_SAFETYPIN: "Waiting for safety pin insertion",
        MowerState.STOPPED: "Stopped — requires manual action",
        MowerState.FATAL_ERROR: "Fatal error",
        MowerState.PENDING_START: "Pending start",
        MowerState.PAUSED: "Paused by user",
        MowerState.IN_OPERATION: "In operation (see activity for details)",
        MowerState.RESTRICTED: "Restricted by week calendar or override park",
        MowerState.ERROR: "Error — check error code",
    }
    return _descriptions.get(state, f"Unknown state ({state})")


def _activity_description(activity: Optional[MowerActivity]) -> str:
    if activity is None:
        return "Unknown"
    _descriptions = {
        MowerActivity.NONE: "No current activity",
        MowerActivity.CHARGING: "Charging in station (low battery)",
        MowerActivity.GOING_OUT: "Leaving charging station",
        MowerActivity.MOWING: "Mowing lawn",
        MowerActivity.GOING_HOME: "Returning to charging station",
        MowerActivity.PARKED: "Parked",
        MowerActivity.STOPPED_IN_GARDEN: "Stopped in garden — needs manual action",
    }
    return _descriptions.get(activity, f"Unknown activity ({activity})")


# ─── Planner API ─────────────────────────────────────────────────────────────

class WindowModel(BaseModel):
    day: int           # 0=Monday … 6=Sunday
    start_hour: int    # 0–23
    end_hour: int      # 1–24


_MONTH_DAY_PATTERN = r"^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"


class PlannerConfigRequest(BaseModel):
    enabled: bool = False
    location_lat: float = 52.52
    location_lon: float = 13.40
    location_name: str = ""
    available_windows: list[WindowModel] = []
    target_hours_per_day: float = 2.0
    min_duration_minutes: int = 30
    max_duration_minutes: int = 180
    mowing_interval_days: int = 2
    replan_interval_hours: float = 6.0
    replan_time: str = ""  # HH:MM daily fixed time, empty = interval only
    max_wind_speed_ms: float = 10.0
    max_rain_mm_h: float = 0.5
    min_temp_celsius: float = 5.0
    rain_delay_minutes: int = 0
    watchdog_enabled: bool = False
    watchdog_interval_minutes: int = 5
    watchdog_dry_delay_minutes: int = 0
    hedgehog_protection: bool = False
    heat_stress_protection: bool = False
    heat_stress_temp_celsius: float = 28.0
    heat_stress_no_mow_start_hour: int = 11
    heat_stress_no_mow_end_hour: int = 17
    heat_stress_interval_days: int = 2
    dew_avoidance_enabled: bool = False
    dew_avoidance_auto: bool = True
    dew_avoidance_hours_after_sunrise: float = 2.0
    adaptive_enabled: bool = False
    adaptive_session_hours: float = 3.0
    adaptive_peak_interval_days: int = 2
    adaptive_soil_capacity_mm: float = 40.0
    winter_earliest_md: str = Field("10-01", pattern=_MONTH_DAY_PATTERN)
    winter_exit_earliest_md: str = Field("03-01", pattern=_MONTH_DAY_PATTERN)


@app.get("/api/planner/config")
async def get_planner_config():
    """Return the current planner configuration."""
    cfg = planner_load_config()
    # Strip runtime-only keys from the response
    cfg.pop("last_plan_time", None)
    cfg.pop("last_plan_result", None)
    return cfg


@app.post("/api/planner/config")
async def set_planner_config(req: PlannerConfigRequest):
    """Save config and route control-mode changes through calendar ownership."""
    existing = planner_load_config()
    cfg = req.model_dump()
    cfg["available_windows"] = [w.model_dump() for w in req.available_windows]
    cfg["last_plan_time"] = existing.get("last_plan_time")
    cfg["last_plan_result"] = existing.get("last_plan_result")
    for key in ("winter_mode", "winter_since", "winter_snooze_until"):
        cfg[key] = existing.get(key, PLANNER_DEFAULT_CONFIG[key])

    target_enabled = bool(cfg["enabled"])
    current_enabled = bool(existing.get("enabled"))
    if target_enabled == current_enabled:
        planner_save_config(cfg)
        await _apply_planner_enabled(target_enabled)
        return {"status": "ok", "enabled": target_enabled}

    # Persist all non-mode edits while the old owner is still authoritative.
    cfg["enabled"] = current_enabled
    planner_save_config(cfg)
    try:
        transition = await _transition_control_mode(
            "smart" if target_enabled else "classic",
            restore_calendar=False,
        )
    except CalendarTransitionError as exc:
        _log_event(
            "control_mode",
            f"Planner config mode switch failed at {exc.failed_step}: {exc}",
            source="planner",
            result="failed",
        )
        raise HTTPException(409, detail=exc.public_detail()) from exc
    return {
        "status": "ok",
        "enabled": target_enabled,
        "transition": transition,
    }


async def _apply_planner_enabled(enabled: bool) -> None:
    """Start or stop the background agent to match the saved `enabled` flag."""
    if enabled:
        if not planner.is_running():
            planner.start()
    else:
        await planner.stop()


@app.post("/api/planner/run")
async def run_planner_now():
    """Trigger an immediate planning run."""
    result = await planner.run_once()
    return {"status": "ok", "result": result}


_PLAN_STATUS_DECISIONS = {
    "scheduled": "session",
    "complete": "done",
    "no_window": "no_window",
    "past_window": "no_window",
    "short_window": "no_window",
    "interval": "interval",
    "growth": "growth",
    "hedgehog": "hedgehog",
    "dew": "dew",
    "heat_stress": "heat_stress",
    "firmware": "firmware",
}


def _timestamp_age(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
        now = dt.datetime.now(parsed.tzinfo) if parsed.tzinfo else dt.datetime.now()
        return max(0, int((now - parsed).total_seconds()))
    except (TypeError, ValueError):
        return None


def _normalise_plan_log_entry(entry: dict) -> dict:
    normalised = dict(entry)
    normalised["decision"] = (
        entry.get("decision") or _PLAN_STATUS_DECISIONS.get(entry.get("status"), "none")
    )
    detail = entry.get("detail")
    normalised["detail"] = dict(detail) if isinstance(detail, dict) else {}
    return normalised


def _public_planned_session(session: dict) -> dict:
    start = session["start_dt"]
    duration_s = int(session["duration_sec"])
    return {
        "start_at": start.astimezone().isoformat(),
        "end_at": (start + dt.timedelta(seconds=duration_s)).astimezone().isoformat(),
        "window_s": duration_s,
        "mowing_s": int(session.get("mowing_sec", duration_s)),
        "reason": session.get("reason"),
    }


def _future_planned_sessions() -> list[dict]:
    future = []
    for session in planner._planned_sessions:
        start = session["start_dt"]
        now = dt.datetime.now(start.tzinfo) if start.tzinfo else dt.datetime.now()
        if start > now:
            future.append(session)
    return sorted(future, key=lambda session: session["start_dt"])


def _planner_days() -> list[dict]:
    by_date: dict[str, list[dict]] = {}
    for session in planner._planned_sessions:
        by_date.setdefault(session["date"], []).append(_public_planned_session(session))

    days = []
    for raw in planner.last_log:
        entry = _normalise_plan_log_entry(raw)
        sessions = [] if entry["decision"] == "done" else by_date.get(entry["date"], [])
        days.append(
            {
                "date": entry["date"],
                "dow_name": entry.get("dow_name"),
                "decision": entry["decision"],
                "sessions": sessions,
                "detail": entry["detail"],
                "reason": entry.get("reason"),
            }
        )
    return days


def _planner_freshness(cfg: dict, state: str) -> dict:
    fetched_at = planner.last_run or cfg.get("last_plan_time")
    if _demo:
        source = "demo"
    elif planner.last_run is None or state in {"failed", "invalid_setup", "running"}:
        source = "cached"
    else:
        source = "live"
    return {
        "fetched_at": _offset_timestamp(fetched_at),
        "source": source,
        "age_s": _timestamp_age(fetched_at),
    }


@app.get("/api/planner/status")
async def get_planner_status():
    """Return planner state, structured decisions, and the future session summary."""
    cfg = {**PLANNER_DEFAULT_CONFIG, **planner_load_config()}
    state = _planner_public_state(cfg)
    normalised_log = [_normalise_plan_log_entry(entry) for entry in planner.last_log]
    future = _future_planned_sessions()
    freshness = _planner_freshness(cfg, state)
    next_session = _public_planned_session(future[0]) if future else None
    return {
        "enabled": bool(cfg.get("enabled")),
        "state": state,
        "running": planner.is_running(),
        "timezone": planner.last_timezone or str(dt.datetime.now().astimezone().tzinfo),
        "last_run": planner.last_run or cfg.get("last_plan_time"),
        "last_result": _planner_last_result(cfg),
        "calculated_at": freshness["fetched_at"],
        **freshness,
        "summary": {
            "session_count": len(future),
            "window_s": sum(int(session["duration_sec"]) for session in future),
            "cutting_s": sum(
                int(session.get("mowing_sec", session["duration_sec"]))
                for session in future
            ),
            "next_start_at": next_session["start_at"] if next_session else None,
        },
        "days": _planner_days(),
        "last_log": normalised_log,
        "replan_interval_hours": cfg.get("replan_interval_hours", 6.0),
        "replan_time": cfg.get("replan_time", ""),
        "next_run": planner.next_run_dt.isoformat() if planner.next_run_dt else None,
        "active_session": (
            {
                "date": planner._active_session["date"],
                "start_time": planner._active_session["start_dt"].strftime("%H:%M"),
                "end_time": (
                    planner._active_session["start_dt"]
                    + dt.timedelta(seconds=planner._active_session["duration_sec"])
                ).strftime("%H:%M"),
                "duration_minutes": planner._active_session["duration_sec"] // 60,
            }
            if planner._active_session else None
        ),
        "planned_sessions": [
            {
                "date": session["date"],
                "dow_name": session["dow_name"],
                "start_time": session["start_dt"].strftime("%H:%M"),
                "duration_minutes": session["duration_sec"] // 60,
                "mowing_minutes": int(
                    session.get("mowing_sec", session["duration_sec"])
                ) // 60,
                "start_dt": session["start_dt"].isoformat(),
            }
            for session in planner._planned_sessions
        ],
    }


@app.get("/api/planner/forecast")
async def get_planner_forecast():
    """Return weather/growth data with freshness independent of mower status."""
    fetched_at = planner.last_forecast_at
    return {
        "forecast": planner.last_forecast,
        "daily": planner.last_daily,
        "growth": planner.last_growth,
        "timezone": planner.last_timezone or str(dt.datetime.now().astimezone().tzinfo),
        "fetched_at": _offset_timestamp(fetched_at),
        "source": (
            "demo"
            if _demo
            else "cached"
            if planner.last_forecast_error or not planner.last_forecast
            else "live"
        ),
        "age_s": _timestamp_age(fetched_at),
        "error": planner.last_forecast_error,
    }


@app.get("/api/mow_history")
async def get_mow_history():
    """Return the full mow history (up to 90 days)."""
    history = load_mow_history()
    # Sort descending by date so newest entries come first
    entries = [
        {
            "date": date,
            "mow_sec": v.get("mow_sec", 0),
            "mow_min": round(v.get("mow_sec", 0) / 60),
            "complete": v.get("complete", False),
            "last_updated": v.get("last_updated"),
        }
        for date, v in sorted(history.items(), reverse=True)
    ]
    return {"entries": entries}


@app.get("/api/planner/geocode")
async def geocode(city: str):
    """Geocode a city name using Open-Meteo — returns lat/lon candidates."""
    try:
        results = await geocode_city(city)
    except Exception as e:
        raise HTTPException(500, f"Geocoding failed: {e}") from e
    return results


# ─── GPS location / coverage API ─────────────────────────────────────────────
_GPS_TRACK_MAX = 2000          # cap on points returned to the live map


_GPS_MIN_TS = 1_577_836_800     # 2020-01-01; rejects a GNSS module that has no date yet
_GPS_MAX_TS_AHEAD_S = 3600      # tolerated clock skew into the future
_GPS_BATCH_MAX = 500


class GpsUpdate(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    accuracy_m: Optional[float] = Field(default=None, ge=0)
    ts: Optional[int] = None   # epoch seconds; defaults to server time
    mowing: Optional[bool] = None  # None = infer from the mower sample at ts

    @field_validator("ts")
    @classmethod
    def _ts_plausible(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not _GPS_MIN_TS <= v <= time.time() + _GPS_MAX_TS_AHEAD_S:
            raise ValueError("ts is not a plausible epoch time")
        return v


class GpsBatch(BaseModel):
    fixes: list[GpsUpdate] = Field(min_length=1, max_length=_GPS_BATCH_MAX)


def _resolve_session(session: str) -> Optional[int]:
    """
    Map the ``session`` query parameter to a session id.

    'all' → None (every session); 'live' → the open session, falling back to the
    most recent one so the view stays useful between runs; otherwise a numeric id.
    """
    if session == "all":
        return None
    if session == "live":
        return store.latest_session_id()
    try:
        return int(session)
    except ValueError as exc:
        raise HTTPException(422, "session must be 'live', 'all' or a session id") from exc


@app.post("/api/gps/update")
async def gps_update(pos: GpsUpdate):
    """Accept a GPS fix from the on-mower controller."""
    ts = pos.ts if pos.ts is not None else int(time.time())
    session_id = await asyncio.to_thread(
        store.record_fix, ts, pos.lat, pos.lon, pos.accuracy_m, pos.mowing,
    )
    return {
        "status": "ok",
        "session_id": session_id,
        "track_length": await asyncio.to_thread(store.fix_count),
    }


@app.post("/api/gps/batch")
async def gps_batch(batch: GpsBatch):
    """Accept several buffered GPS fixes at once; each carries its own ``ts``."""
    now = int(time.time())
    rows = [
        (f.ts if f.ts is not None else now, f.lat, f.lon, f.accuracy_m, f.mowing)
        for f in batch.fixes
    ]
    accepted, session_id = await asyncio.to_thread(store.record_fixes, rows)
    return {
        "status": "ok",
        "accepted": accepted,
        "session_id": session_id,
        "track_length": await asyncio.to_thread(store.fix_count),
    }


@app.get("/api/gps/track")
async def gps_get_track(max_points: int = 500, session: str = "live"):
    """
    Return GPS fixes and the latest position.

    Defaults to the live session so the map shows the current run.
    """
    session_id = await asyncio.to_thread(_resolve_session, session)
    limit = min(max_points, _GPS_TRACK_MAX) if max_points > 0 else None
    points = await asyncio.to_thread(
        store.fixes, session_id, False, limit,
    )
    current = await asyncio.to_thread(store.latest_fix)
    return {
        "current": current,
        "track": points,
        "session_id": session_id,
        "total_fixes": await asyncio.to_thread(store.fix_count, session_id),
    }


@app.get("/api/gps/coverage")
async def gps_coverage(
    session: str = "live",
    cell_m: float = 1.0,
    max_accuracy_m: Optional[float] = None,
):
    """
    Return the lawn-coverage heat map grid for one session or all of them.

    Each cell carries the accumulated dwell time in seconds plus a 0..1 weight
    normalised against the busiest cell, ready for a heat-map layer.
    """
    if not 0.1 <= cell_m <= 20.0:
        raise HTTPException(422, "cell_m must be between 0.1 and 20")
    session_id = await asyncio.to_thread(_resolve_session, session)
    grid = await asyncio.to_thread(
        store.coverage_grid, session_id, cell_m, max_accuracy_m,
    )
    grid["session_id"] = session_id
    return grid


@app.delete("/api/gps/track")
async def gps_clear_track(session: str = "all"):
    """Clear stored GPS fixes for one session, or all of them."""
    session_id = await asyncio.to_thread(_resolve_session, session)
    await asyncio.to_thread(store.delete_fixes, session_id)
    return {"status": "ok", "track_length": await asyncio.to_thread(store.fix_count)}


# ─── Session history API ──────────────────────────────────────────────────────

def _iso(ts: Optional[int]) -> Optional[str]:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _session_summary(r: dict) -> dict:
    """Serialize one session from its observed segment timeline when available."""
    started, ended = r["started_ts"], r["ended_ts"]
    raw_segments = r.get("segments") or []
    totals = {"mowing_s": 0, "charging_s": 0, "searching_s": 0}
    for segment in raw_segments:
        totals[f"{segment['kind']}_s"] += int(segment["end_ts"] - segment["start_ts"])

    if raw_segments:
        mowing_s = totals["mowing_s"]
        charging_s: Optional[int] = totals["charging_s"]
        searching_s: Optional[int] = totals["searching_s"]
        elapsed_s: Optional[int] = sum(totals.values())
    else:
        mowing_s = int(r["mow_sec"])
        charging_s = int(r["charge_sec"])
        searching_s = int(r["search_sec"])
        elapsed_s = None

    if r["source"] == "gps":
        charging_s = None
        searching_s = None

    if r["source"] in {"legacy", "import"}:
        record_state = "imported"
    elif ended is None:
        record_state = "live"
    elif raw_segments and r["source"] == "sampler":
        record_state = "complete"
    else:
        record_state = "incomplete"

    segments = [
        {
            "kind": segment["kind"],
            "start": _iso(segment["start_ts"]),
            "end": _iso(segment["end_ts"]),
            "source": segment["source"],
        }
        for segment in raw_segments
    ]
    return {
        "id": r["id"],
        "started": _iso(started),
        "ended": _iso(ended),
        "date": r["local_date"],
        "mowing_s": mowing_s,
        "charging_s": charging_s,
        "searching_s": searching_s,
        "elapsed_s": elapsed_s,
        "elapsed_min": round(elapsed_s / 60) if elapsed_s is not None else None,
        "mow_min": round(mowing_s / 60),
        "charge_min": round(charging_s / 60) if charging_s is not None else None,
        "search_min": round(searching_s / 60) if searching_s is not None else None,
        "segments": segments,
        "record_state": record_state,
        "battery_start": r["battery_start"],
        "battery_end": r["battery_end"],
        "battery_min": r["battery_min"],
        "covered_m2": r["covered_m2"],
        "fix_count": r.get("fix_count", 0),
        "end_reason": r["end_reason"],
        "source": r["source"],
        "active": ended is None,
    }


@app.get("/api/sessions")
async def list_sessions(limit: int = 50, with_coverage: bool = False):
    """
    List recent mowing sessions, newest first.

    ``with_coverage`` restricts the result to sessions that actually have GPS
    fixes, which is what the map's session picker needs.
    """
    limit = max(1, min(limit, 500))
    rows = await asyncio.to_thread(store.list_sessions, limit, with_coverage)
    return {"sessions": [_session_summary(r) for r in rows]}


@app.get("/api/sessions/{session_id}")
async def get_session_detail(session_id: int):
    """Full history for one session: rollups, plan, battery series and timeline."""
    detail = await asyncio.to_thread(store.session_detail, session_id)
    if detail is None:
        raise HTTPException(404, f"No session with id {session_id}")
    return {
        "session": _session_summary(detail["session"]),
        "plan": detail["plan"],
        "samples": detail["samples"],
        "events": detail["events"],
    }


@app.delete("/api/sessions/{session_id}")
async def delete_session(session_id: int):
    """Delete a mowing session together with its fixes and events."""
    if await asyncio.to_thread(store.get_session, session_id) is None:
        raise HTTPException(404, f"No session with id {session_id}")
    await asyncio.to_thread(store.delete_session, session_id)
    return {"status": "ok"}


# ─── Weather Watchdog API ─────────────────────────────────────────────────────
def _offset_timestamp(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return value
    return parsed.astimezone().isoformat(timespec="seconds")


@app.get("/api/watchdog/status")
async def get_watchdog_status():
    """Return the watchdog's public C-11 state and legacy diagnostics."""
    cfg = {**PLANNER_DEFAULT_CONFIG, **planner_load_config()}
    public = watchdog.public_status(cfg)
    return {
        "state": public["state"],
        "last_check": _offset_timestamp(public["last_check"]),
        "next_action_at": _offset_timestamp(public["next_action_at"]),
        "mode": "smart" if cfg.get("enabled") else "classic",
        "enabled": bool(cfg.get("watchdog_enabled")),
        "interval_minutes": cfg.get("watchdog_interval_minutes", 5),
        "dry_delay_minutes": cfg.get("watchdog_dry_delay_minutes", 0),
        "running": watchdog.is_running(),
        "parked_by_watchdog": watchdog._parked_by_watchdog,
        "last_status": watchdog.last_status,
        "last_weather": watchdog.last_weather,
    }


@app.post("/api/watchdog/check")
async def watchdog_check_now():
    """Trigger an immediate weather check (ignores watchdog_enabled flag)."""
    result = await watchdog.check_once()
    return {"status": "ok", "result": result}


# ─── Winter mode ──────────────────────────────────────────────────────────────
_WINTER_REFRESH_S = 3 * 3600
_WINTER_RETRY_S = 900
_WINTER_SNOOZE_DAYS = 7

# Forecast-derived inputs for growth.winter_advice; the advice itself is computed per
# request so the current winter mode and snooze always apply.
_winter_inputs: Optional[dict] = None
_winter_error: Optional[str] = None
_winter_task: Optional[asyncio.Task] = None


async def _refresh_winter_inputs() -> None:
    global _winter_inputs, _winter_error
    try:
        _winter_inputs = await fetch_winter_inputs({**PLANNER_DEFAULT_CONFIG, **planner_load_config()})
        _winter_error = None
    except Exception as exc:
        _winter_error = str(exc)
        logger.warning("Winter advice: forecast unavailable: %s", exc)


async def _winter_advice_loop() -> None:
    """Keep the advice fresh without a browser open, so Home Assistant sees it too."""
    while True:
        await _refresh_winter_inputs()
        if _ha_bridge is not None:
            await _ha_bridge.push_planner()
        await asyncio.sleep(_WINTER_RETRY_S if _winter_error else _WINTER_REFRESH_S)


def _winter_view() -> dict:
    cfg = {**PLANNER_DEFAULT_CONFIG, **planner_load_config()}
    winter = bool(cfg["winter_mode"])
    today_iso = dt.date.today().isoformat()
    advice: dict = {"action": None, "reason": "", "metrics": {}}
    if _winter_inputs:
        advice = growth_model.winter_advice(
            _winter_inputs["growth"], _winter_inputs["daily"], today_iso, winter,
            _winter_inputs["backlog_sec"], _winter_inputs["session_sec"],
            cfg["winter_earliest_md"], cfg["winter_exit_earliest_md"],
        )
    snooze = cfg.get("winter_snooze_until")
    snoozed = bool(snooze and snooze > today_iso)
    suggested = None if snoozed else advice["action"]
    return {
        "winter_mode": winter,
        "since": cfg.get("winter_since"),
        "advice": suggested,
        "reason": advice["reason"] if suggested else "",
        "snoozed_until": snooze if snoozed else None,
        "metrics": advice["metrics"],
        "checked_at": _winter_inputs["checked_at"] if _winter_inputs else None,
        "error": _winter_error,
    }


def _winter_context_text(cfg: dict) -> Optional[str]:
    if not cfg.get("winter_mode"):
        return None
    since = cfg.get("winter_since")
    return f"Winter mode since {since}" if since else "Winter mode"


async def _apply_winter_mode(active: bool) -> None:
    """Start or end winter mode: the app stops planning and reconnecting while it is on."""
    cfg = planner_load_config()
    if bool(cfg.get("winter_mode")) == active:
        return
    cfg["winter_mode"] = active
    cfg["winter_since"] = dt.date.today().isoformat() if active else None
    cfg["winter_snooze_until"] = None
    planner_save_config(cfg)
    if active:
        await planner.stop()
        planner.clear_sessions()
    else:
        await _apply_planner_enabled(bool(cfg.get("enabled")))
    logger.info("Winter mode %s", "started" if active else "ended")
    if _ha_bridge is not None:
        await _ha_bridge.push_planner()


async def _snooze_winter() -> None:
    cfg = planner_load_config()
    cfg["winter_snooze_until"] = (
        dt.date.today() + dt.timedelta(days=_WINTER_SNOOZE_DAYS)
    ).isoformat()
    planner_save_config(cfg)
    if _ha_bridge is not None:
        await _ha_bridge.push_planner()


@app.get("/api/winter/advice")
async def get_winter_advice():
    """Winter mode state plus a suggestion to enter or leave it (null when none applies)."""
    if _winter_inputs is None:
        await _refresh_winter_inputs()
    return _winter_view()


@app.post("/api/winter/start")
async def start_winter_mode():
    await _apply_winter_mode(True)
    return _winter_view()


@app.post("/api/winter/end")
async def end_winter_mode():
    await _apply_winter_mode(False)
    return _winter_view()


@app.post("/api/winter/snooze")
async def snooze_winter_advice():
    await _snooze_winter()
    return _winter_view()


# ─── Home Assistant bridge wiring ─────────────────────────────────────────────
def _ha_wake() -> None:
    global _ble_idle_suspend
    _ble_idle_suspend = False


def _ha_address() -> Optional[str]:
    if _mower is not None:
        return _mower.address
    return _reconnect_cfg.get("address") if _reconnect_cfg else None


async def _ha_read_identity() -> dict:
    name, serial, manufacturer, model = await asyncio.gather(
        _mower.command("GetUserMowerNameAsAsciiString"),
        _mower.command("GetSerialNumber"),
        _mower.get_manufacturer(),
        _mower.get_model(),
        return_exceptions=True,
    )

    def ok(v):
        return None if isinstance(v, BaseException) else v

    return {"name": ok(name), "serial": ok(serial),
            "manufacturer": ok(manufacturer), "model": ok(model)}


async def _ha_read_live() -> Optional[dict]:
    if not _connected or _mower is None:
        return None
    return await _read_live_sample()


async def _ha_read_stats() -> Optional[dict]:
    try:
        return await get_statistics()
    except HTTPException:
        return None


def _ha_planner_snapshot() -> dict:
    """Planner and watchdog state; reads no BLE, so it is safe while the link sleeps."""
    cfg = planner_load_config()
    enabled = bool(cfg.get("enabled"))
    smart_context = None
    next_start = None
    if enabled:
        active_end = (
            planner._active_session["start_dt"]
            + dt.timedelta(seconds=planner._active_session["duration_sec"])
            if planner._active_session else None
        )
        smart_context = _smart_context_text(active_end, None, None)
        nxt = planner.get_next_planned_session()
        if nxt and not planner._active_session:
            next_start = nxt["start_dt"].astimezone().isoformat()
    winter = _winter_view()
    return {
        "planner_enabled": enabled,
        "watchdog_enabled": bool(cfg.get("watchdog_enabled")),
        "watchdog_parked": watchdog._parked_by_watchdog,
        "watchdog_status": watchdog.last_status,
        "smart_context": _winter_context_text(cfg) or smart_context,
        "next_start": None if winter["winter_mode"] else next_start,
        "winter_mode": winter["winter_mode"],
        "winter_advice": winter["advice"] or "none",
        "winter_reason": winter["reason"],
    }


async def _ha_run_command(name: str, args: dict) -> str:
    if name not in _COMMAND_EXPECTATIONS:
        raise RuntimeError(f"Unsupported command: {name}")
    background_tasks = BackgroundTasks()
    try:
        submitted = await _submit_command(name, background_tasks, args)
        await background_tasks()
    except HTTPException as exc:
        raise RuntimeError(exc.detail) from exc

    record = await asyncio.to_thread(store.get_command_record, submitted["command_id"])
    if record is None:
        raise RuntimeError("Command record disappeared")
    if record["state"] == "failed":
        raise RuntimeError(record.get("error") or f"{name} failed")
    result = record.get("result") or {}
    return result.get("message", f"{name} accepted")


async def _ha_set_planner_enabled(enabled: bool) -> None:
    current = bool(planner_load_config().get("enabled"))
    if current == enabled:
        await _apply_planner_enabled(enabled)
        return
    try:
        await _transition_control_mode(
            "smart" if enabled else "classic",
            restore_calendar=not enabled,
        )
    except CalendarTransitionError as exc:
        _log_event(
            "control_mode",
            f"Home Assistant mode switch failed at {exc.failed_step}: {exc}",
            source="planner",
            result="failed",
        )
        raise RuntimeError(str(exc)) from exc


def _ha_set_watchdog_enabled(enabled: bool) -> None:
    cfg = planner_load_config()
    cfg["watchdog_enabled"] = enabled
    planner_save_config(cfg)


def _start_ha_bridge() -> None:
    global _ha_bridge
    if _mqtt_cfg is None or _ha_bridge is not None:
        return
    import ha_mqtt  # deferred: aiomqtt is an optional dependency

    hooks = ha_mqtt.Hooks(
        is_connected=lambda: _connected and _mower is not None,
        wake=_ha_wake,
        address=_ha_address,
        read_identity=_ha_read_identity,
        read_live=_ha_read_live,
        read_stats=_ha_read_stats,
        planner_snapshot=_ha_planner_snapshot,
        run_command=_ha_run_command,
        set_planner_enabled=_ha_set_planner_enabled,
        set_watchdog_enabled=_ha_set_watchdog_enabled,
        set_winter_mode=_apply_winter_mode,
        snooze_winter=_snooze_winter,
    )
    _ha_bridge = ha_mqtt.HaBridge(ha_mqtt.MqttConfig(**_mqtt_cfg), hooks)
    _ha_bridge.start()
    logger.info("Home Assistant MQTT bridge enabled (broker %s:%s)",
                _mqtt_cfg["host"], _mqtt_cfg["port"])


# ─── Entry point ──────────────────────────────────────────────────────────────
_APP_LOGGERS = ("web_app", "automower_ble", "planner", "uvicorn", "uvicorn.error", "uvicorn.access")

# Module-level storage so lifespan can re-apply logging after uvicorn's
# internal configure_logging() runs and may reset our handlers.
_log_level_str: str = "info"
_log_file: Optional[str] = None
_log_max_mb: int = 10
_log_backups: int = 5


def _configure_app_logging(
    level_str: str,
    log_file: Optional[str] = None,
    log_max_mb: int = 10,
    log_backups: int = 5,
) -> None:
    """
    Configure logging for every automower logger independently of the root
    logger so that uvicorn's own logging initialisation (which calls
    logging.config.dictConfig and may reset root-logger handlers) does not
    silence our output.

    Each automower logger gets its own StreamHandler plus an optional
    RotatingFileHandler.  propagate=False prevents double-printing via root.
    """
    level = getattr(logging, level_str.upper())
    fmt = logging.Formatter(
        "%(levelname)s: %(asctime)s  %(name)-28s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    handlers: list[logging.Handler] = [logging.StreamHandler()]

    if log_file:
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(
            log_file,
            maxBytes=log_max_mb * 1024 * 1024,
            backupCount=log_backups,
            encoding="utf-8",
        )
        handlers.append(fh)

    for h in handlers:
        h.setFormatter(fmt)
        h.setLevel(level)

    for name in _APP_LOGGERS:
        lg = logging.getLogger(name)
        lg.setLevel(level)
        lg.handlers = []          # clear any handlers added at import time
        for h in handlers:
            lg.addHandler(h)
        lg.propagate = False      # don't double-print via root logger

    if log_file:
        logging.getLogger("web_app").info(
            "File logging active: %s  (max %d MB × %d backup(s))",
            log_file, log_max_mb, log_backups,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sir Schnittalot Web Interface")
    parser.add_argument(
        "--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port", type=int, default=8080, help="Port to listen on (default: 8080)"
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["debug", "info", "warning", "error"],
        help="Logging level",
    )
    parser.add_argument(
        "--password",
        default=None,
        help="Web UI password (or set AUTH_PASSWORD env var). "
             "If omitted, auth is disabled.",
    )
    parser.add_argument(
        "--secret-key",
        default=None,
        help="Secret for signing session cookies (or set SECRET_KEY env var). "
             "Defaults to a random value — sessions expire on restart.",
    )
    parser.add_argument(
        "--gps-token",
        default=None,
        help="Shared secret the on-mower GPS controller sends in the X-GPS-Token "
             "header (or set GPS_TOKEN env var). Lets it post fixes without a login.",
    )
    parser.add_argument(
        "--mqtt-host",
        default=None,
        help="MQTT broker host (or MQTT_HOST env var). Enables the Home Assistant "
             "bridge; requires the 'ha' extra (pip install -e \".[ha]\").",
    )
    parser.add_argument("--mqtt-port", type=int, default=None,
                        help="MQTT broker port (or MQTT_PORT; default 1883).")
    parser.add_argument("--mqtt-user", default=None,
                        help="MQTT username (or MQTT_USER env var).")
    parser.add_argument("--mqtt-password", default=None,
                        help="MQTT password (or MQTT_PASSWORD env var).")
    parser.add_argument("--mqtt-prefix", default=None,
                        help="Topic prefix for state/command topics (or MQTT_PREFIX; "
                             "default 'automower').")
    parser.add_argument("--mqtt-discovery-prefix", default=None,
                        help="Home Assistant discovery prefix (or MQTT_DISCOVERY_PREFIX; "
                             "default 'homeassistant').")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Demo mode (or DEMO_MODE=1): simulate a mower instead of using "
             "Bluetooth. Uses a temporary database and settings, so real data "
             "is never touched.",
    )
    parser.add_argument(
        "--demo-speed",
        type=float,
        default=None,
        metavar="X",
        help="Demo mode: run battery drain/charging X times faster than real "
             "time (default: 10; also DEMO_SPEED).",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        metavar="PATH",
        help="Write logs to this rotating file in addition to stderr "
             "(e.g. --log-file automower.log). Useful for multi-day diagnostics.",
    )
    parser.add_argument(
        "--log-max-mb",
        type=int,
        default=10,
        metavar="MB",
        help="Maximum size in MB before the log file is rotated (default: 10).",
    )
    parser.add_argument(
        "--log-backups",
        type=int,
        default=5,
        metavar="N",
        help="Number of rotated log files to keep (default: 5 → up to 50 MB total).",
    )
    args = parser.parse_args()

    # CLI args take precedence over env vars (already applied at import time).
    _init_auth(
        args.password or os.environ.get("AUTH_PASSWORD"),
        args.secret_key or os.environ.get("SECRET_KEY"),
    )
    _init_gps_token(args.gps_token)
    if args.demo_speed is not None and args.demo_speed <= 0:
        parser.error("--demo-speed must be > 0")
    _init_demo(args.demo or _demo, args.demo_speed or _demo_speed)
    _init_mqtt(
        args.mqtt_host, args.mqtt_port, args.mqtt_user, args.mqtt_password,
        args.mqtt_prefix, args.mqtt_discovery_prefix,
    )
    if _auth_hash is None:
        logging.warning(
            "No --password set: web UI is unprotected. "
            "Pass --password <pw> or set AUTH_PASSWORD to enable authentication."
        )

    _configure_app_logging(
        args.log_level,
        log_file=args.log_file,
        log_max_mb=args.log_max_mb,
        log_backups=args.log_backups,
    )

    # Store params so lifespan can re-apply after uvicorn's internal setup.
    _log_level_str = args.log_level
    _log_file      = args.log_file
    _log_max_mb    = args.log_max_mb
    _log_backups   = args.log_backups

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        log_config=None,   # prevent uvicorn from resetting our log handlers
    )
