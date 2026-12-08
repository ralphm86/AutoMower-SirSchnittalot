"""
Browser acceptance tests for the server-backed five-section GUI.

These tests drive the real page in a headless browser via Playwright and mock
only the HTTP boundary. They assert the user stories and backend contracts for
Overview, Control, Planning, Activity, and Settings without using Bluetooth or
the concept's unrestricted state switcher. The uvicorn fixture isolates runtime
loops and SQLite state from the user's configuration.

Not part of the default ``pytest`` run (excluded in pyproject). Run explicitly:

    pip install -e ".[test,ui]"
    playwright install chromium
    pytest tests/test_ui_playwright.py
"""

import socket
import threading
import time
from datetime import datetime, timedelta

import pytest

pytest.importorskip("playwright")
import uvicorn  # noqa: E402


# ─── Live server fixture ──────────────────────────────────────────────────────
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    """Run the web shell with all runtime loops and persistence isolated."""
    import store
    import web_app

    patches = pytest.MonkeyPatch()
    test_db = tmp_path_factory.mktemp("gui") / "automower.db"
    real_init_db = store.init_db

    async def _noop():
        return None

    patches.setattr(web_app, "_auth_hash", None)
    patches.setattr(web_app, "_demo", False)
    patches.setattr(web_app, "_mqtt_cfg", None)
    patches.setattr(web_app, "_ha_bridge", None)
    patches.setattr(web_app, "_load_reconnect_state", lambda: None)
    patches.setattr(web_app, "_reconnect_loop", _noop)
    patches.setattr(web_app, "_sampler_loop", _noop)
    patches.setattr(web_app, "_idle_disconnect_loop", _noop)
    patches.setattr(web_app, "_winter_advice_loop", _noop)
    patches.setattr(web_app, "_demo_gps_loop", _noop)
    patches.setattr(web_app, "_start_ha_bridge", lambda: None)
    patches.setattr(web_app, "_winter_inputs", None)
    patches.setattr(web_app, "_winter_error", None)
    patches.setattr(
        web_app,
        "planner_load_config",
        lambda: {
            "enabled": False,
            "watchdog_enabled": False,
            "winter_mode": False,
        },
    )
    patches.setattr(web_app.watchdog, "start", lambda: None)
    patches.setattr(web_app.watchdog, "stop", _noop)
    patches.setattr(web_app.planner, "stop", _noop)
    patches.setattr(
        store,
        "init_db",
        lambda *args, **kwargs: real_init_db(test_db, import_legacy=False),
    )

    port = _free_port()
    config = uvicorn.Config(web_app.app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                break
        except OSError:
            time.sleep(0.1)
    else:
        server.should_exit = True
        thread.join(timeout=10)
        patches.undo()
        raise RuntimeError("Live server did not start in time")

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(timeout=10)
    patches.undo()


# ─── Route-mock helpers ───────────────────────────────────────────────────────
def _json_route(page, url_glob, payload, status=200):
    page.route(url_glob, lambda route: route.fulfill(status=status, json=payload))


def _sequence_route(page, url_glob, payloads, statuses=None):
    """Return payloads in order, then keep serving the final payload."""
    responses = list(payloads)
    codes = list(statuses or [200] * len(responses))
    position = 0

    def fulfill(route):
        nonlocal position
        index = min(position, len(responses) - 1)
        position += 1
        route.fulfill(status=codes[index], json=responses[index])

    page.route(url_glob, fulfill)


def _error_route(page, url_glob, detail="Test request failed", status=503):
    _json_route(page, url_glob, {"detail": detail}, status=status)


CONNECTED = {
    "connected": True,
    "address": "AA:BB:CC:DD:EE:FF",
    "auto_reconnect": True,
    "reconnect_target": "AA:BB:CC:DD:EE:FF",
    "saved_channel_id": 1197489078,
    "saved_pin": None,
    "server_started_at": "2026-06-25T10:00:00",
    "uptime_seconds": 60,
}

STATUS_MOWING = {
    "connected": True,
    "mower_name": "Sir Schnittalot",
    "model": "Automower 305",
    "state": "IN_OPERATION",
    "state_description": "In operation (see activity for details)",
    "activity": "mowing",
    "activity_description": "Mowing lawn",
    "mode": "AUTO",
    "control_mode": "smart",
    "smart_context": "Mowing until 12:15",
    "planner": {"state": "ok", "inhibit": None},
    "daily_target": {
        "mode": "adaptive",
        "target_s": 7200,
        "growth": {"owed_s": 7200, "threshold_s": 8280, "informational": False},
    },
    "battery_level": 80,
    "charging": False,
    "remaining_charging_min": None,
    "next_start_time": "2026-11-19T10:00:00+01:00",
    "session": {
        "active": True,
        "kind": "manual",
        "ends_at": "2026-11-18T12:15:00+01:00",
        "remaining_s": 900,
        "mowing_s": 4500,
        "charging_s": 1800,
        "elapsed_s": 6300,
    },
    "error_code": 0,
    "error_name": "NO_ERROR",
    "fetched_at": "2026-11-18T12:00:00+01:00",
    "source": "demo",
    "age_s": 1,
}

PLANNER_STATUS = {
    "state": "ok",
    "calculated_at": "2026-11-18T09:00:00+01:00",
    "fetched_at": "2026-11-18T09:00:00+01:00",
    "source": "demo",
    "age_s": 1,
    "timezone": "Europe/Berlin",
    "summary": {"session_count": 2, "cutting_s": 10800},
    "days": [
        {
            "date": "2026-11-18",
            "decision": "done",
            "sessions": [],
            "detail": {},
        },
        {
            "date": "2026-11-19",
            "decision": "session",
            "sessions": [
                {
                    "start_at": "2026-11-19T10:00:00+01:00",
                    "end_at": "2026-11-19T12:15:00+01:00",
                    "mowing_s": 5400,
                }
            ],
            "detail": {"dew_clear": "2026-11-19T10:00:00+01:00"},
        },
    ],
}

CAPABILITIES = {
    "commands": ["mow", "pause", "resume", "park", "park_home", "park_duration"],
    "max_manual_duration_min": 720,
}

WINTER_ENTER = {
    "winter_mode": False,
    "since": None,
    "advice": "enter",
    "reason": "The lawn has stopped growing.",
    "snoozed_until": None,
    "metrics": {},
    "checked_at": "2026-11-18T09:00:00+01:00",
    "error": None,
}


def _mock_app_api(
    page,
    *,
    connection=CONNECTED,
    status=STATUS_MOWING,
    planner=PLANNER_STATUS,
    winter=None,
    sessions=None,
    messages=None,
    events=None,
    schedule=None,
    schedule_backup=None,
    watchdog=None,
    forecast=None,
    config=None,
    runtime_estimate=None,
):
    winter = winter or {**WINTER_ENTER, "advice": None, "reason": ""}
    sessions = sessions or {"sessions": []}
    messages = messages or {"messages": []}
    events = events or {"items": [], "next": None}
    schedule = schedule or {
        "tasks": [],
        "task_count": 0,
        "owner": "smart",
        "placeholder": True,
    }
    watchdog = watchdog or {
        "state": "monitoring",
        "last_check": "2026-11-18T11:58:00+01:00",
        "next_action_at": "2026-11-18T12:05:00+01:00",
        "mode": "smart",
    }
    forecast = forecast or {
        "forecast": [],
        "daily": {},
        "timezone": "Europe/Berlin",
        "source": "demo",
        "age_s": 1,
    }
    runtime_estimate = runtime_estimate or {
        "sample_count": 0,
        "data_source": "insufficient_data",
        "projection": None,
    }
    routes = {
        "**/api/connection": connection,
        "**/api/status": status,
        "**/api/planner/status": planner,
        "**/api/planner/config": config or {"enabled": True, "adaptive_enabled": True},
        "**/api/planner/forecast": forecast,
        "**/api/runtime_estimate*": runtime_estimate,
        "**/api/watchdog/status": watchdog,
        "**/api/capabilities": CAPABILITIES,
        "**/api/schedule": schedule,
        "**/api/schedule/backup": {
            "backup_id": "b-1",
            "taken_at": "2026-11-01T08:00:00+01:00",
            "task_count": 2,
        },
        "**/api/sessions*": sessions,
        "**/api/messages*": messages,
        "**/api/events*": events,
        "**/api/winter/advice": winter,
        "**/api/gps/**": {"track": []},
    }
    for pattern, payload in routes.items():
        if pattern == "**/api/runtime_estimate*" and callable(payload):
            page.route(pattern, payload)
        else:
            _json_route(page, pattern, payload)
    if schedule_backup is not None:
        _json_route(page, "**/api/schedule/backup", schedule_backup)


# ─── Tests ────────────────────────────────────────────────────────────────────
GUI_SECTIONS = (
    ("Overview", "overview"),
    ("Control", "control"),
    ("Planning", "planning"),
    ("Activity", "activity"),
    ("Settings", "settings"),
)


def _open_gui(page, live_server, route="overview", **api):
    _mock_app_api(page, **api)
    page.goto(f"{live_server}/#{route}")
    page.locator("body").wait_for(state="visible", timeout=5000)


def _main_nav(page):
    nav = page.get_by_role("navigation", name="Main navigation")
    nav.wait_for(state="visible", timeout=5000)
    return nav


def _visible_section(page, route):
    section = page.locator(f"#{route}:not([hidden])")
    section.wait_for(state="visible", timeout=5000)
    return section


class TestShell:
    def test_isolated_server_loads_the_app_shell(self, page, live_server):
        response = page.goto(live_server)
        assert response is not None
        assert response.ok
        assert "Sir Schnittalot" in page.title()

    def test_five_sections_are_hash_backed(self, page, live_server):
        _open_gui(page, live_server)
        nav = _main_nav(page)

        for label, route in GUI_SECTIONS:
            link = nav.get_by_role("link", name=label, exact=True)
            link.wait_for(state="visible", timeout=5000)

        nav.get_by_role("link", name="Control", exact=True).click()
        _visible_section(page, "control")
        assert page.url.endswith("#control")

    def test_entering_sections_refreshes_authoritative_state(self, page, live_server):
        _open_gui(page, live_server)
        page.get_by_label("Global status").get_by_text("DEMO", exact=False).wait_for(
            timeout=5000
        )
        watchdog_requests = []
        page.on(
            "request",
            lambda request: watchdog_requests.append(request.url)
            if request.url.endswith("/api/watchdog/status")
            else None,
        )
        nav = _main_nav(page)

        for _, route in GUI_SECTIONS[1:]:
            previous = len(watchdog_requests)
            nav.locator(f'a[data-view="{route}"]').click()
            _visible_section(page, route)
            deadline = time.time() + 5
            while len(watchdog_requests) == previous and time.time() < deadline:
                page.wait_for_timeout(20)
            assert len(watchdog_requests) == previous + 1

        previous = len(watchdog_requests)
        nav.get_by_role("link", name="Planning", exact=True).click()
        deadline = time.time() + 5
        while len(watchdog_requests) == previous and time.time() < deadline:
            page.wait_for_timeout(20)
        assert len(watchdog_requests) == previous + 1

        for tab_name in ("Rules & windows", "Upcoming week"):
            previous = len(watchdog_requests)
            page.get_by_role("tab", name=tab_name, exact=True).click()
            deadline = time.time() + 5
            while len(watchdog_requests) == previous and time.time() < deadline:
                page.wait_for_timeout(20)
            assert len(watchdog_requests) == previous + 1

    def test_direct_link_reload_and_history_keep_destination(self, page, live_server):
        _open_gui(page, live_server, "activity/sessions")
        _visible_section(page, "activity")
        page.reload()
        _visible_section(page, "activity")

        nav = _main_nav(page)
        nav.get_by_role("link", name="Planning", exact=True).click()
        _visible_section(page, "planning")
        nav.get_by_role("link", name="Control", exact=True).click()
        _visible_section(page, "control")
        page.go_back()
        _visible_section(page, "planning")
        assert page.url.endswith("#planning")
        page.go_forward()
        _visible_section(page, "control")
        assert page.url.endswith("#control")

    def test_default_route_is_overview(self, page, live_server):
        _open_gui(page, live_server, route="")
        _visible_section(page, "overview")
        assert _main_nav(page).get_by_role("link", name="Overview").get_attribute(
            "aria-current"
        ) == "page"

    def test_demo_marker_persists_across_every_section(self, page, live_server):
        _open_gui(page, live_server)
        nav = _main_nav(page)

        for label, route in GUI_SECTIONS:
            nav.get_by_role("link", name=label, exact=True).click()
            _visible_section(page, route)
            page.get_by_label("Global status").get_by_text(
                "DEMO", exact=False
            ).wait_for(state="visible", timeout=5000)


class TestTruthfulOverview:
    def test_active_session_is_shown_before_the_next_plan(self, page, live_server):
        _open_gui(page, live_server)
        overview = _visible_section(page, "overview")

        overview.get_by_role("heading", name="Mowing", exact=True).wait_for(
            state="visible", timeout=5000
        )
        assert "Until 12:15" in overview.inner_text()
        assert "15 min remaining" in overview.inner_text()
        assert "Mowing so far" in overview.inner_text()
        assert "elapsed including charging" in overview.inner_text()

    def test_paused_mower_is_never_labelled_parked(self, page, live_server):
        paused = {
            **STATUS_MOWING,
            "activity": "paused",
            "planner": {"state": "ok", "inhibit": "paused_by_user"},
            "session": None,
        }
        _open_gui(page, live_server, status=paused)
        band = _visible_section(page, "overview").locator(".status-band")

        band.get_by_role("heading", name="Paused in the garden", exact=True).wait_for(
            state="visible", timeout=5000
        )
        assert "Stopped where it is" in band.inner_text()
        assert "Parked at home" not in band.inner_text()
        assert "planner is paused" in band.inner_text().lower()

    def test_cached_status_is_labelled_last_known(self, page, live_server):
        stale = {
            **STATUS_MOWING,
            "connected": False,
            "source": "cached",
            "age_s": 300,
        }
        disconnected = {
            **CONNECTED,
            "connected": False,
            "address": "AA:BB:CC:DD:EE:FF",
        }
        _open_gui(page, live_server, connection=disconnected, status=stale)
        overview = _visible_section(page, "overview")
        overview.get_by_text("Last known data", exact=False).first.wait_for(
            state="visible", timeout=5000
        )
        assert "Updated just now" not in overview.inner_text()

    def test_enabled_watchdog_explains_its_pending_first_check(self, page, live_server):
        watchdog = {
            "enabled": True,
            "state": "monitoring",
            "mode": "smart",
            "last_check": None,
            "next_action_at": None,
            "last_weather": None,
        }
        _open_gui(page, live_server, watchdog=watchdog)
        overview = _visible_section(page, "overview")

        overview.get_by_text("First check pending", exact=True).wait_for(timeout=5000)
        assert "Never checked" not in overview.inner_text()
        assert "Checking current weather after enablement" in overview.inner_text()

    def test_completed_watchdog_check_shows_weather_measurements(
        self, page, live_server
    ):
        watchdog = {
            "enabled": True,
            "state": "monitoring",
            "mode": "smart",
            "last_check": "2026-11-18T11:58:00+01:00",
            "next_action_at": "2026-11-18T12:05:00+01:00",
            "last_weather": {
                "description": "mainly clear",
                "rain_mm": 0,
                "wind_ms": 1,
            },
        }
        _open_gui(page, live_server, watchdog=watchdog)
        overview = _visible_section(page, "overview")

        overview.get_by_text("Monitoring", exact=True).wait_for(timeout=5000)
        overview.get_by_text("mainly clear · 0.0 mm/h rain · 1.0 m/s wind", exact=True).wait_for(
            timeout=5000
        )
        assert "Last check" in overview.inner_text()

    def test_disabled_watchdog_points_back_to_planning_rules(self, page, live_server):
        watchdog = {
            "enabled": False,
            "state": "disabled",
            "mode": "smart",
            "last_check": "2026-11-18T11:58:00+01:00",
        }
        _open_gui(page, live_server, watchdog=watchdog)
        overview = _visible_section(page, "overview")

        overview.get_by_text("Watchdog off", exact=True).wait_for(timeout=5000)
        overview.get_by_text("Disabled in Planning rules", exact=True).wait_for(
            timeout=5000
        )

    def test_forecast_and_watchdog_are_separate_and_show_their_timestamps(
        self, page, live_server
    ):
        now = datetime.now().astimezone()
        forecast_at = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        forecast = {
            "forecast": [{
                "dt": forecast_at.isoformat(),
                "temp_c": 8,
                "rain_mm": 0,
                "wind_ms": 2.2,
                "description": "Partly cloudy",
                "icon": "1",
            }],
            "daily": {},
            "timezone": "Europe/Berlin",
            "fetched_at": now.isoformat(),
            "source": "live",
            "age_s": 45,
            "error": None,
        }
        watchdog = {
            "enabled": True,
            "state": "monitoring",
            "mode": "smart",
            "last_check": now.isoformat(),
            "next_action_at": (now + timedelta(minutes=5)).isoformat(),
            "last_weather": {
                "description": "mainly clear",
                "rain_mm": 0.2,
                "wind_ms": 1,
                "checked_at": now.isoformat(),
            },
        }
        _open_gui(page, live_server, forecast=forecast, watchdog=watchdog)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")
        forecast_block = conditions.locator(".forecast-block")
        watchdog_block = conditions.locator(".watchdog-block")

        forecast_block.get_by_text("Hourly forecast", exact=True).wait_for(timeout=5000)
        forecast_block.locator(".forecast-temperature").get_by_text(
            "8.0 °C", exact=True
        ).wait_for(timeout=5000)
        forecast_block.get_by_text("Partly cloudy", exact=False).wait_for(timeout=5000)
        forecast_block.locator(".forecast-status").get_by_text(
            "Live forecast", exact=True
        ).wait_for(timeout=5000)
        forecast_block.locator(".measurement-rain").get_by_text(
            "0.0 mm/h", exact=True
        ).wait_for(timeout=5000)
        assert "0.2 mm/h" not in forecast_block.inner_text()
        watchdog_block.get_by_text("Last check", exact=False).wait_for(timeout=5000)
        watchdog_block.get_by_text("Next action", exact=False).wait_for(timeout=5000)
        watchdog_block.locator(".watchdog-detail").get_by_text(
            "mainly clear · 0.2 mm/h rain · 1.0 m/s wind", exact=True
        ).wait_for(timeout=5000)

    def test_null_forecast_and_watchdog_measurements_stay_unknown(
        self, page, live_server
    ):
        forecast_at = datetime.now().astimezone() + timedelta(hours=1)
        forecast = {
            "forecast": [{
                "dt": forecast_at.isoformat(),
                "temp_c": None,
                "rain_mm": None,
                "wind_ms": None,
                "description": "Clearing",
                "icon": None,
            }],
            "timezone": "Europe/Berlin",
            "source": "live",
            "age_s": 30,
        }
        watchdog = {
            "enabled": True,
            "state": "monitoring",
            "last_check": datetime.now().astimezone().isoformat(),
            "last_weather": {
                "description": "Partial observation",
                "rain_mm": None,
                "wind_ms": None,
            },
        }
        _open_gui(page, live_server, forecast=forecast, watchdog=watchdog)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")

        assert conditions.locator(".forecast-temperature").inner_text() == "— °C"
        assert conditions.locator(".measurement-rain strong").inner_text() == "— mm/h"
        assert conditions.locator(".measurement-wind strong").inner_text() == "— m/s"
        assert conditions.locator(".watchdog-detail").inner_text() == (
            "Partial observation · — mm/h rain · — m/s wind"
        )
        assert "0.0" not in conditions.inner_text()

    def test_cached_forecast_keeps_values_and_marks_refresh_failure(
        self, page, live_server
    ):
        now = datetime.now().astimezone()
        forecast = {
            "forecast": [{
                "dt": (now + timedelta(hours=1)).isoformat(),
                "temp_c": 6,
                "rain_mm": 0.1,
                "wind_ms": 3,
                "description": "Cloudy",
                "icon": "3",
            }],
            "timezone": "Europe/Berlin",
            "fetched_at": (now - timedelta(hours=4)).isoformat(),
            "source": "cached",
            "age_s": 14400,
            "error": "Open-Meteo is unavailable",
        }
        _open_gui(page, live_server, forecast=forecast)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")

        conditions.locator(".forecast-status").get_by_text(
            "Cached forecast", exact=True
        ).wait_for(timeout=5000)
        conditions.get_by_text("Forecast refresh failed: Open-Meteo is unavailable").wait_for(
            timeout=5000
        )
        conditions.locator(".forecast-temperature").get_by_text(
            "6.0 °C", exact=True
        ).wait_for(timeout=5000)

    def test_missing_forecast_is_not_rendered_as_zero(self, page, live_server):
        forecast = {
            "forecast": [],
            "daily": {},
            "timezone": "Europe/Berlin",
            "source": "cached",
            "age_s": 7200,
            "error": "Open-Meteo is unavailable",
        }
        _open_gui(page, live_server, forecast=forecast)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")

        conditions.locator(".forecast-status").get_by_text(
            "Forecast unavailable", exact=True
        ).wait_for(timeout=5000)
        assert "0.0 mm/h" not in conditions.inner_text()
        assert "0.0 m/s" not in conditions.inner_text()

    def test_failed_weather_endpoints_are_reported_as_unavailable(self, page, live_server):
        _mock_app_api(page)
        _error_route(page, "**/api/planner/forecast", "Forecast endpoint failed")
        _error_route(page, "**/api/watchdog/status", "Watchdog endpoint failed")
        page.goto(f"{live_server}/#overview")
        page.locator("body").wait_for(state="visible", timeout=5000)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")

        conditions.locator(".forecast-status").get_by_text(
            "Forecast unavailable", exact=True
        ).wait_for(timeout=5000)
        conditions.get_by_text("Forecast endpoint failed", exact=False).wait_for(
            timeout=5000
        )
        conditions.locator(".watchdog-block").get_by_text(
            "Weather unavailable", exact=True
        ).wait_for(timeout=5000)
        conditions.get_by_text("Watchdog endpoint failed", exact=False).wait_for(
            timeout=5000
        )

    def test_refresh_failure_downgrades_previously_live_forecast_to_cached(
        self, page, live_server
    ):
        now = datetime.now().astimezone()
        forecast = {
            "forecast": [{
                "dt": (now + timedelta(hours=1)).isoformat(),
                "temp_c": 7,
                "rain_mm": 0,
                "wind_ms": 1,
                "description": "Clear",
                "icon": "0",
            }],
            "daily": {},
            "timezone": "Europe/Berlin",
            "fetched_at": now.isoformat(),
            "source": "live",
            "age_s": 1,
            "error": None,
        }
        _mock_app_api(page, forecast=forecast)
        _sequence_route(
            page,
            "**/api/planner/forecast",
            [forecast, {"detail": "Open-Meteo refresh failed"}],
            statuses=[200, 503],
        )
        page.goto(f"{live_server}/#overview")
        page.locator("body").wait_for(state="visible", timeout=5000)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")
        conditions.locator(".forecast-status").get_by_text(
            "Live forecast", exact=True
        ).wait_for(timeout=5000)

        page.locator('[data-action="refresh"]').click()

        conditions.locator(".forecast-status").get_by_text(
            "Cached forecast", exact=True
        ).wait_for(timeout=5000)
        conditions.locator(".forecast-temperature").get_by_text(
            "7.0 °C", exact=True
        ).wait_for(timeout=5000)
        conditions.get_by_text("Open-Meteo refresh failed", exact=False).wait_for(
            timeout=5000
        )

    def test_smart_mode_applies_configured_protections(self, page, live_server):
        config = {
            "enabled": True,
            "hedgehog_protection": True,
            "dew_avoidance_enabled": True,
            "dew_avoidance_auto": False,
            "dew_avoidance_hours_after_sunrise": 1.5,
            "heat_stress_protection": True,
            "heat_stress_temp_celsius": 28,
            "heat_stress_no_mow_start_hour": 11,
            "heat_stress_no_mow_end_hour": 17,
            "heat_stress_interval_days": 3,
        }
        _open_gui(page, live_server, config=config)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")
        conditions.locator('[data-protection="hedgehog_protection"]').get_by_text(
            "On", exact=True
        ).wait_for(timeout=5000)
        conditions.locator('[data-protection="dew_avoidance_enabled"]').get_by_text(
            "Fixed 1.5 h delay after sunrise.", exact=True
        ).wait_for(timeout=5000)
        conditions.locator('[data-protection="heat_stress_protection"]').get_by_text(
            "On hot days", exact=False
        ).wait_for(timeout=5000)

    def test_classic_mode_shows_forecast_but_hides_planner_protections(
        self, page, live_server
    ):
        classic_status = {**STATUS_MOWING, "control_mode": "classic"}
        config = {"enabled": False, "hedgehog_protection": True}
        _open_gui(page, live_server, status=classic_status, config=config)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")
        conditions.locator(".forecast-block").get_by_text(
            "Hourly forecast", exact=True
        ).wait_for(timeout=5000)
        conditions.locator(".watchdog-block").get_by_text("Classic mode", exact=False).wait_for(
            timeout=5000
        )
        assert conditions.locator(".protection-block").count() == 0
        assert "Saved settings are inactive in Classic mode." not in conditions.inner_text()

    def test_winter_mode_pauses_watchdog_and_planner_protections(self, page, live_server):
        config = {"enabled": True, "hedgehog_protection": True}
        winter = {**WINTER_ENTER, "winter_mode": True, "advice": None}
        _open_gui(page, live_server, config=config, winter=winter)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")
        conditions.get_by_text("Paused for winter", exact=True).wait_for(timeout=5000)
        conditions.locator('[data-protection="hedgehog_protection"]').get_by_text(
            "Paused", exact=True
        ).wait_for(timeout=5000)

    @pytest.mark.parametrize("width", [360, 390, 768, 1280])
    def test_conditions_fit_mobile_tablet_and_desktop_widths(
        self, page, live_server, width
    ):
        page.set_viewport_size({"width": width, "height": 900})
        now = datetime.now().astimezone()
        forecast = {
            "forecast": [{
                "dt": (now + timedelta(hours=1)).isoformat(),
                "temp_c": 8,
                "rain_mm": 1.2,
                "wind_ms": 8.5,
                "description": "Partly cloudy with periods of strong wind",
                "icon": "2",
            }],
            "timezone": "Europe/Berlin",
            "source": "live",
            "age_s": 30,
        }
        _open_gui(page, live_server, forecast=forecast)
        conditions = _visible_section(page, "overview").locator(".garden-conditions")
        conditions.get_by_text(
            "Partly cloudy with periods of strong wind", exact=False
        ).wait_for(timeout=5000)
        dimensions = page.evaluate(
            """() => ({
                scroll: document.documentElement.scrollWidth,
                client: document.documentElement.clientWidth
            })"""
        )
        assert dimensions["scroll"] <= dimensions["client"] + 1

    def test_public_sans_and_bootstrap_icons_load_without_external_requests(
        self, page, live_server
    ):
        external_requests = []
        page.on(
            "request",
            lambda request: external_requests.append(request.url)
            if not request.url.startswith(live_server)
            else None,
        )
        _open_gui(page, live_server)
        assets = page.evaluate(
            """async () => {
                await document.fonts.load('15px "Public Sans"');
                await document.fonts.ready;
                const icon = document.querySelector('#nav .bi');
                const iconContent = getComputedStyle(icon, '::before').content;
                return {
                    family: getComputedStyle(document.body).fontFamily,
                    fontLoaded: document.fonts.check('15px "Public Sans"'),
                    iconFamily: getComputedStyle(icon, '::before').fontFamily,
                    iconContent
                };
            }"""
        )

        assert "Public Sans" in assets["family"]
        assert assets["fontLoaded"]
        assert "bootstrap-icons" in assets["iconFamily"]
        assert assets["iconContent"] not in ("none", "normal")
        assert external_requests == []


class TestCommands:
    def test_invalid_duration_never_submits_a_command(self, page, live_server):
        submitted = []

        def record(route):
            submitted.append(route.request.post_data_json)
            route.fulfill(status=202, json={"command_id": "c-1", "state": "sent"})

        page.route("**/api/command/mow", record)
        _open_gui(page, live_server, "control")
        control = _visible_section(page, "control")
        duration = control.get_by_label("Duration (minutes)")
        duration.fill("14")
        control.get_by_role("button", name="Start mowing", exact=True).click()

        control.get_by_text("15 to 720", exact=False).wait_for(timeout=5000)
        assert duration.get_attribute("aria-invalid") == "true"
        assert submitted == []

    def test_command_progress_reaches_observed_without_duplicate_submit(
        self, page, live_server
    ):
        submitted = []

        def record(route):
            submitted.append(route.request.post_data_json)
            route.fulfill(status=202, json={"command_id": "c-1", "state": "sent"})

        page.route("**/api/command/mow", record)
        _sequence_route(
            page,
            "**/api/commands/c-1",
            [
                {
                    "command_id": "c-1",
                    "command": "mow",
                    "state": "accepted",
                    "expected": {"activity": "mowing"},
                },
                {
                    "command_id": "c-1",
                    "command": "mow",
                    "state": "observed",
                    "expected": {"activity": "mowing"},
                },
            ],
        )
        _open_gui(page, live_server, "control")
        control = _visible_section(page, "control")
        control.get_by_label("Duration (minutes)").fill("60")
        button = control.get_by_role("button", name="Start mowing", exact=True)
        button.click()

        assert button.is_disabled()
        assert len(submitted) == 1
        status = control.get_by_role("region", name="Command status")
        status.get_by_text("Accepted by the mower", exact=False).wait_for(timeout=5000)
        status.get_by_text("Confirmed by the mower", exact=False).wait_for(timeout=5000)
        assert len(submitted) == 1

    def test_rejected_command_preserves_duration_and_explains_retry(
        self, page, live_server
    ):
        _error_route(
            page,
            "**/api/command/mow",
            detail="The mower is busy; nothing changed.",
            status=503,
        )
        _open_gui(page, live_server, "control")
        control = _visible_section(page, "control")
        duration = control.get_by_label("Duration (minutes)")
        duration.fill("90")
        control.get_by_role("button", name="Start mowing", exact=True).click()

        alert = control.get_by_role("alert")
        alert.get_by_text("mower is busy", exact=False).wait_for(timeout=5000)
        assert duration.input_value() == "90"
        alert.get_by_role("button", name="Retry with the same settings").wait_for(
            timeout=5000
        )

    @pytest.mark.parametrize("terminal_state", ["failed", "timed_out"])
    def test_terminal_command_failure_explains_retry_and_dismiss(
        self, page, live_server, terminal_state
    ):
        page.route(
            "**/api/command/mow",
            lambda route: route.fulfill(
                status=202, json={"command_id": "c-terminal", "state": "sent"}
            ),
        )
        _sequence_route(
            page,
            "**/api/commands/c-terminal",
            [{
                "command_id": "c-terminal",
                "command": "mow",
                "state": terminal_state,
                "error": "Observation window expired",
            }],
        )
        _open_gui(page, live_server, "control")
        control = _visible_section(page, "control")
        control.get_by_role("button", name="Start mowing", exact=True).click()

        alert = control.get_by_role("alert")
        alert.get_by_text("not completed", exact=False).wait_for(timeout=5000)
        assert "Observation window expired" in alert.inner_text()
        alert.get_by_role("button", name="Retry with the same settings").wait_for(
            timeout=5000
        )
        alert.get_by_role("button", name="Dismiss").wait_for(timeout=5000)

    def test_skip_is_unavailable_without_an_active_session(self, page, live_server):
        parked = {
            **STATUS_MOWING,
            "activity": "parked",
            "session": None,
            "planner": {"state": "ok", "inhibit": None},
        }
        _open_gui(page, live_server, "control", status=parked)
        control = _visible_section(page, "control")

        button = control.get_by_role("button", name="Skip session", exact=True)
        assert button.is_disabled()
        control.get_by_text("No active session to skip", exact=False).wait_for(
            timeout=5000
        )


class TestPlanning:
    def test_classic_mode_does_not_show_persisted_smart_plan(self, page, live_server):
        stale_plan = {
            **PLANNER_STATUS,
            "enabled": False,
            "state": "idle",
            "source": "cached",
            "days": [{
                "date": "2026-11-12",
                "decision": "session",
                "reason": "A previous Smart plan",
                "sessions": [],
                "detail": {},
            }],
        }
        _open_gui(
            page,
            live_server,
            "planning",
            status={**STATUS_MOWING, "connected": False, "control_mode": "classic"},
            config={"enabled": False, "adaptive_enabled": False},
            planner=stale_plan,
        )
        planning = _visible_section(page, "planning")

        planning.get_by_role("tab", name="Calendar", exact=True).wait_for(
            timeout=5000
        )
        assert planning.get_by_role("tab", name="Calendar").get_attribute(
            "aria-selected"
        ) == "true"
        planning.get_by_role("tab", name="Weather watchdog", exact=True).wait_for(
            timeout=5000
        )
        assert planning.get_by_role("tab", name="Upcoming week", exact=True).count() == 0
        assert planning.get_by_role("tab", name="Rules & windows", exact=True).count() == 0
        assert "A previous Smart plan" not in planning.inner_text()
        assert planning.get_by_text("Why this plan?", exact=True).count() == 0

    def test_classic_watchdog_save_preserves_smart_configuration(self, page, live_server):
        config = {
            "enabled": False,
            "adaptive_enabled": True,
            "adaptive_session_hours": 3.5,
            "available_windows": [{"day": 1, "start_hour": 8, "end_hour": 12}],
            "target_hours_per_day": 2.0,
            "max_rain_mm_h": 0.5,
            "max_wind_speed_ms": 10.0,
            "watchdog_enabled": False,
            "watchdog_interval_minutes": 5,
            "watchdog_dry_delay_minutes": 15,
        }
        disconnected = {**CONNECTED, "connected": False}
        classic_status = {**STATUS_MOWING, "connected": False, "control_mode": "classic"}
        _open_gui(
            page,
            live_server,
            "planning/watchdog",
            connection=disconnected,
            status=classic_status,
            config=config,
        )
        planning = _visible_section(page, "planning")
        assert "Mowing windows" not in planning.inner_text()
        planning.get_by_text("Watchdog settings can be saved while offline", exact=False).wait_for(
            timeout=5000
        )
        planning.get_by_label("Park the mower during bad weather").check()
        planning.get_by_text("cannot send park or resume commands", exact=False).wait_for(
            timeout=5000
        )

        submitted = []
        saved_config = dict(config)

        def save_config(route):
            if route.request.method == "POST":
                payload = route.request.post_data_json
                submitted.append(payload)
                saved_config.update(payload)
                route.fulfill(json={"status": "ok", "enabled": False})
            else:
                route.fulfill(json=saved_config)

        page.route("**/api/planner/config", save_config)
        planning.get_by_role("button", name="Save watchdog settings", exact=True).click()
        page.get_by_text("Settings saved.", exact=True).wait_for(timeout=5000)

        assert len(submitted) == 1
        assert submitted[0]["enabled"] is False
        assert submitted[0]["watchdog_enabled"] is True
        assert submitted[0]["available_windows"] == config["available_windows"]
        assert submitted[0]["adaptive_enabled"] is True
        assert submitted[0]["adaptive_session_hours"] == 3.5

    def test_disconnected_classic_calendar_is_unavailable_and_read_only(
        self, page, live_server
    ):
        disconnected = {**CONNECTED, "connected": False}
        classic_status = {**STATUS_MOWING, "connected": False, "control_mode": "classic"}
        _mock_app_api(
            page,
            connection=disconnected,
            status=classic_status,
            config={"enabled": False},
        )
        _error_route(page, "**/api/schedule", "Not connected to any mower", status=400)
        page.goto(f"{live_server}/#planning/calendar")
        page.locator("body").wait_for(state="visible", timeout=5000)
        planning = _visible_section(page, "planning")

        planning.get_by_text("Calendar unavailable", exact=False).wait_for(timeout=5000)
        assert planning.get_by_role("button", name="Add task", exact=True).count() == 0
        assert planning.locator('[data-action="mode-switch"]').is_disabled()
        planning.get_by_role("button", name="Refresh", exact=True).wait_for(timeout=5000)

    def test_calendar_keeps_last_known_snapshot_read_only_after_disconnect(
        self, page, live_server
    ):
        disconnected = {**CONNECTED, "connected": False}
        classic_status = {**STATUS_MOWING, "control_mode": "classic"}
        cached_status = {**classic_status, "connected": False, "source": "cached", "age_s": 300}
        schedule = {
            "owner": "classic",
            "placeholder": False,
            "task_count": 1,
            "tasks": [{
                "start_time": "09:00",
                "start_seconds": 32400,
                "duration_seconds": 7200,
                "duration_str": "2 h",
                "monday": True,
                "tuesday": False,
                "wednesday": False,
                "thursday": False,
                "friday": False,
                "saturday": False,
                "sunday": False,
            }],
        }
        _mock_app_api(
            page,
            connection=CONNECTED,
            status=classic_status,
            config={"enabled": False},
            schedule=schedule,
        )
        _sequence_route(page, "**/api/connection", [CONNECTED, disconnected])
        _sequence_route(page, "**/api/status", [classic_status, cached_status])
        _sequence_route(
            page,
            "**/api/schedule",
            [schedule, {"detail": "Not connected to any mower"}],
            statuses=[200, 400],
        )
        page.goto(f"{live_server}/#planning/calendar")
        page.locator("body").wait_for(state="visible", timeout=5000)
        planning = _visible_section(page, "planning")
        planning.get_by_text("Live from mower", exact=True).wait_for(timeout=5000)

        planning.get_by_role("button", name="Refresh", exact=True).click()

        planning.get_by_text("Last known", exact=True).wait_for(timeout=5000)
        assert planning.get_by_label("Task 1 start").is_disabled()
        assert planning.get_by_role("button", name="Add task", exact=True).is_disabled()
        assert planning.locator('[data-action="mode-switch"]').is_disabled()
        planning.get_by_text("Not connected to any mower", exact=False).wait_for(timeout=5000)

    def test_classic_calendar_restore_confirms_and_verifies_backup(self, page, live_server):
        backup = {
            "backup_id": "b-restore",
            "taken_at": "2026-11-18T08:00:00+01:00",
            "task_count": 1,
        }
        current_schedule = {"owner": "classic", "placeholder": True, "task_count": 0, "tasks": []}
        restored_schedule = {
            "owner": "classic",
            "placeholder": False,
            "task_count": 1,
            "tasks": [{
                "start_time": "09:00",
                "start_seconds": 32400,
                "duration_seconds": 7200,
                "duration_str": "2 h",
                "monday": True,
                "tuesday": False,
                "wednesday": False,
                "thursday": False,
                "friday": False,
                "saturday": False,
                "sunday": False,
            }],
        }
        _mock_app_api(
            page,
            status={**STATUS_MOWING, "control_mode": "classic"},
            config={"enabled": False},
            schedule=current_schedule,
            schedule_backup=backup,
        )
        _sequence_route(page, "**/api/schedule", [current_schedule, restored_schedule])
        submitted = []

        def restore(route):
            submitted.append(route.request.post_data_json)
            route.fulfill(json={"backup_id": "b-restore", "verified": True, "task_count": 1})

        page.route("**/api/schedule/restore", restore)
        page.goto(f"{live_server}/#planning/calendar")
        page.locator("body").wait_for(state="visible", timeout=5000)
        planning = _visible_section(page, "planning")
        planning.get_by_role("button", name="Restore saved calendar", exact=False).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("heading", name="Restore saved calendar?", exact=True).wait_for(
            timeout=5000
        )
        dialog.get_by_role("button", name="Restore calendar", exact=True).click()

        page.get_by_text("Saved calendar restored and verified.", exact=True).wait_for(
            timeout=5000
        )
        assert submitted == [{"backup_id": "b-restore"}]
        assert planning.get_by_label("Task 1 start").input_value() == "09:00"

    @pytest.mark.parametrize(
        ("adaptive", "expected_lawn"),
        [
            (False, "Fixed target 4 h per mowing day · every 2 days"),
            (True, "Adaptive growth · 3 h per session at peak · every 2 days at peak"),
        ],
    )
    def test_week_calendar_shows_all_sessions_and_selected_day_details(
        self, page, live_server, adaptive, expected_lawn
    ):
        runtime_requests = []

        def record_runtime_request(request):
            if "/api/runtime_estimate?" in request.url:
                runtime_requests.append(request.url)

        def phase_estimate(route):
            duration_hours = float(route.request.url.rsplit("duration_hours=", 1)[1])
            total_s = round(duration_hours * 3600)
            mowing_s = round(total_s * 2 / 3)
            searching_s = round(total_s / 9)
            charging_s = total_s - mowing_s - searching_s
            segments = [
                {"kind": "mowing", "duration_s": mowing_s},
                {"kind": "searching", "duration_s": searching_s},
                {"kind": "charging", "duration_s": charging_s},
            ]
            route.fulfill(json={
                "data_source": "statistics",
                "sample_count": 21,
                "projection": {
                    "duration_hours": duration_hours,
                    "estimated_mowing_hours": round(mowing_s / 3600, 2),
                    "estimated_charging_hours": round(charging_s / 3600, 2),
                    "estimated_searching_hours": round(searching_s / 3600, 2),
                    "estimated_charge_stops": 1,
                    "segments": segments,
                },
            })

        page.on("request", record_runtime_request)
        first_session = {
            **PLANNER_STATUS["days"][1]["sessions"][0],
            "window_s": 8100,
            "cycle_data": {
                "avg_mow_h": 1.5,
                "avg_search_h": 0.25,
                "avg_chg_h": 0.5,
                "source": "samples",
                "observation_count": 21,
            },
            "phase_projection": {
                "duration_s": 8100,
                "min_partial_s": 1800,
                "source": "samples",
                "observation_count": 21,
                "segments": [
                    {"kind": "mowing", "duration_s": 5400},
                    {"kind": "searching", "duration_s": 900},
                    {"kind": "charging", "duration_s": 1800},
                ],
            },
        }
        second_session = {
            "start_at": "2026-11-19T14:00:00+01:00",
            "end_at": "2026-11-19T16:00:00+01:00",
            "mowing_s": 3600,
            "window_s": 7200,
            "cycle_data": {
                "avg_mow_h": 0.5,
                "avg_search_h": 0.25,
                "avg_chg_h": 0.5,
                "source": "statistics",
                "observation_count": 12,
            },
            "phase_projection": {
                "duration_s": 7200,
                "min_partial_s": 1800,
                "source": "statistics",
                "observation_count": 12,
                "segments": [
                    {"kind": "mowing", "duration_s": 1800},
                    {"kind": "searching", "duration_s": 900},
                    {"kind": "charging", "duration_s": 1800},
                    {"kind": "mowing", "duration_s": 1800},
                    {"kind": "searching", "duration_s": 900},
                ],
            },
        }
        plan = {
            **PLANNER_STATUS,
            "summary": {
                "session_count": 2,
                "cutting_s": 9000,
                "next_start_at": first_session["start_at"],
            },
            "days": [
                {
                    **PLANNER_STATUS["days"][1],
                    "reason": "Good — clear sky",
                    "detail": {
                        "session_count": 2,
                        "scheduled_mowing_s": 9000,
                        "scheduled_window_s": 15300,
                    },
                    "sessions": [first_session, second_session],
                },
                {
                    "date": "2026-11-20",
                    "decision": "rain",
                    "reason": "Weather unsuitable for mowing",
                    "detail": {"temp_c": 3.9, "min_temp_c": 5.0},
                    "sessions": [],
                },
            ],
        }
        config = {
            "enabled": True,
            "adaptive_enabled": adaptive,
            "target_hours_per_day": 4,
            "mowing_interval_days": 2,
            "adaptive_session_hours": 3,
            "adaptive_peak_interval_days": 2,
            "min_temp_celsius": 5.0,
            "max_rain_mm_h": 0.5,
            "max_wind_speed_ms": 8.0,
        }
        forecast = {
            "daily": {
                "2026-11-19": {
                    "temp_max_c": 9.0,
                    "temp_min_c": 6.0,
                    "precip_mm": 0.0,
                    "wind_max_ms": 2.8,
                    "sunrise": "2026-11-19T07:40:00+01:00",
                    "sunset": "2026-11-19T16:10:00+01:00",
                },
                "2026-11-20": {
                    "temp_max_c": 4.0,
                    "temp_min_c": 2.0,
                    "precip_mm": 1.2,
                    "wind_max_ms": 5.0,
                },
            },
            "timezone": "Europe/Berlin",
            "source": "demo",
            "age_s": 1,
        }
        _open_gui(
            page,
            live_server,
            "planning",
            planner=plan,
            config=config,
            forecast=forecast,
            runtime_estimate=phase_estimate,
        )
        planning = _visible_section(page, "planning")
        slots = planning.locator(
            '.week-day > button[data-arg="2026-11-19"] .slot'
        )

        slots.nth(1).wait_for(timeout=5000)
        assert slots.count() == 2
        assert "1 h 30 m mowing" in slots.nth(0).inner_text()
        assert "1 h mowing" in slots.nth(1).inner_text()

        first_day_button = planning.locator(
            '.week-day > button[data-arg="2026-11-19"]'
        )
        assert first_day_button.get_attribute("aria-pressed") == "true"
        details = planning.locator("#planning-day-detail")
        details.get_by_text("Good — clear sky", exact=True).wait_for(timeout=5000)
        details.get_by_text("10:00 – 12:15", exact=True).wait_for(timeout=5000)
        details.get_by_text("14:00 – 16:00", exact=True).wait_for(timeout=5000)
        details.get_by_text("2 h 30 m", exact=True).wait_for(timeout=5000)
        details.get_by_text("4 h 15 m", exact=True).wait_for(timeout=5000)
        details.get_by_text("High 9.0°C / low 6.0°C", exact=False).wait_for(timeout=5000)
        details.get_by_text("Max rain 0.5 mm/h", exact=False).wait_for(timeout=5000)
        details.get_by_text(expected_lawn, exact=True).wait_for(timeout=5000)
        phase_sessions = details.locator(".plan-phase-session")
        phase_sessions.nth(1).locator(".plan-phase-timeline").wait_for(timeout=5000)
        assert phase_sessions.count() == 2
        phase_sessions.nth(0).get_by_text("1 h 30 m", exact=True).wait_for(timeout=5000)
        phase_sessions.nth(0).get_by_text("30 m", exact=True).wait_for(timeout=5000)
        phase_sessions.nth(0).get_by_text("15 m", exact=True).wait_for(timeout=5000)
        phase_sessions.nth(0).get_by_text("1", exact=True).wait_for(timeout=5000)
        phase_sessions.nth(0).get_by_text("21 observed cycles", exact=False).wait_for(timeout=5000)
        assert phase_sessions.nth(0).locator(".plan-phase-timeline").get_attribute(
            "aria-label"
        ) == "Estimated phases: mowing 1 h 30 m, searching 15 m, charging 30 m"
        assert runtime_requests == []

        second_day_button = planning.locator(
            '.week-day > button[data-arg="2026-11-20"]'
        )
        second_day_button.click()
        assert second_day_button.get_attribute("aria-pressed") == "true"
        assert first_day_button.get_attribute("aria-pressed") == "false"
        details.get_by_text("Weather unsuitable for mowing", exact=True).wait_for(
            timeout=5000
        )
        details.get_by_text("No session planned", exact=True).wait_for(timeout=5000)
        details.get_by_text("High 4.0°C / low 2.0°C", exact=False).wait_for(timeout=5000)
        assert runtime_requests == []

    def test_phase_estimate_explains_when_history_is_insufficient(self, page, live_server):
        _open_gui(page, live_server, "planning")
        details = _visible_section(page, "planning").locator("#planning-day-detail")

        details.get_by_text(
            "Not enough complete cycle data to project phases.", exact=False
        ).wait_for(timeout=5000)

    def test_zero_session_plan_is_successful_but_not_empty_success(
        self, page, live_server
    ):
        zero_plan = {
            **PLANNER_STATUS,
            "state": "zero_sessions",
            "summary": {"session_count": 0, "cutting_s": 0},
            "days": [
                {
                    "date": "2026-11-18",
                    "decision": "cold",
                    "sessions": [],
                    "detail": {"temp_c": 1.2, "min_temp_c": 5.0},
                },
                {
                    "date": "2026-11-19",
                    "decision": "no_window",
                    "sessions": [],
                    "detail": {"available_windows": 0},
                },
            ],
        }
        _open_gui(page, live_server, "planning", planner=zero_plan)
        planning = _visible_section(page, "planning")

        decisions = planning.get_by_role("table")
        decisions.get_by_text("Too cold", exact=False).wait_for(timeout=5000)
        decisions.get_by_text("No window", exact=False).wait_for(timeout=5000)
        planning.get_by_text("no suitable sessions", exact=False).wait_for(timeout=5000)
        assert "2 upcoming sessions" not in planning.inner_text()

    @pytest.mark.parametrize("width", [390, 1280])
    def test_planning_evidence_is_human_readable_and_spaced(
        self, page, live_server, width
    ):
        page.set_viewport_size({"width": width, "height": 900})
        plan = {
            **PLANNER_STATUS,
            "days": [{
                "date": "2026-11-19",
                "decision": "session",
                "reason": "Good — clear sky [cycle-aware: 120m mowing target → 3h 00m window]",
                "detail": {
                    "session_count": 1,
                    "target_s": 7200,
                    "target_window_s": 10800,
                    "scheduled_window_s": 10800,
                    "scheduled_mowing_s": 6833,
                    "growth_index": 0.42,
                },
                "sessions": PLANNER_STATUS["days"][1]["sessions"],
            }],
        }
        _open_gui(page, live_server, "planning", planner=plan)
        planning = _visible_section(page, "planning")
        evidence = planning.locator(".plan-evidence")

        evidence.get_by_text("Cutting 1 h 54 m", exact=False).wait_for(timeout=5000)
        evidence.get_by_text("Total window 3 h", exact=False).wait_for(timeout=5000)
        text = planning.inner_text()
        assert "scheduled_window_s" not in text
        assert "target_window_s" not in text
        assert "cycle-aware" not in text
        assert planning.locator(".plan-summary small").evaluate(
            "element => getComputedStyle(element).display"
        ) == "block"
        assert evidence.evaluate(
            "element => getComputedStyle(element).display"
        ) == "block"
        dimensions = page.evaluate(
            """() => ({
                scroll: document.documentElement.scrollWidth,
                client: document.documentElement.clientWidth
            })"""
        )
        assert dimensions["scroll"] <= dimensions["client"] + 1

    def test_weather_failure_shows_summary_and_timestamped_hourly_details(
        self, page, live_server
    ):
        target_date = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
        plan = {
            **PLANNER_STATUS,
            "days": [{
                "date": target_date,
                "decision": "rain",
                "reason": "Weather unsuitable for mowing",
                "detail": {
                    "temp_c": 3.9,
                    "min_temp_c": 5.0,
                    "rain_mm": 1.2,
                    "max_rain_mm_h": 0.5,
                    "weather_failures": [
                        {"at": f"{target_date}T08:00:00", "rain_mm": 0.6, "temp_c": 3.9},
                        {"at": f"{target_date}T09:00:00", "rain_mm": 0.9, "temp_c": 4.1},
                        {"at": f"{target_date}T10:00:00", "rain_mm": 1.2, "temp_c": 4.5},
                    ],
                },
                "sessions": [],
            }],
        }
        _open_gui(page, live_server, "planning/week", planner=plan)
        planning = _visible_section(page, "planning")

        day_details = planning.locator("#planning-day-detail")
        day_details.get_by_text("Weather unsuitable for mowing", exact=True).wait_for(
            timeout=5000
        )
        evidence = planning.locator(".plan-evidence")
        evidence.get_by_text("Minimum temperature 3.9°C (limit 5.0°C)", exact=False).wait_for(
            timeout=5000
        )
        evidence.get_by_text("Rain up to 1.2 mm/h (limit 0.5 mm/h)", exact=False).wait_for(
            timeout=5000
        )

        details = day_details.locator(".plan-weather-details")
        summary = details.locator("summary")
        summary.get_by_text("Hourly details (3 periods)", exact=True).wait_for(
            timeout=5000
        )
        assert details.locator("li").count() == 3
        assert not details.locator("li").first.is_visible()
        summary.click()
        assert details.locator("li").first.is_visible()
        assert details.locator("li time").first.get_attribute("datetime") == (
            f"{target_date}T08:00:00"
        )

    def test_adaptive_growth_replaces_the_daily_target(self, page, live_server):
        _open_gui(page, live_server)
        overview = _visible_section(page, "overview")

        overview.get_by_role("heading", name="Mowing owed", exact=True).wait_for(
            timeout=5000
        )
        assert "Session due at" in overview.inner_text()
        assert "Daily target of" not in overview.inner_text()

    def test_tab_refresh_preserves_unsaved_planning_rules(self, page, live_server):
        config = {
            "enabled": True,
            "adaptive_enabled": False,
            "available_windows": [],
            "target_hours_per_day": 2,
            "mowing_interval_days": 2,
            "min_duration_minutes": 30,
            "max_duration_minutes": 180,
        }
        _open_gui(page, live_server, "planning/rules", config=config)
        planning = _visible_section(page, "planning")
        target = planning.get_by_label("Target mowing per day (h)")
        target.fill("3.5")
        planning.get_by_text("Unsaved changes", exact=True).wait_for(timeout=5000)

        page.get_by_role("tab", name="Upcoming week", exact=True).click()
        page.wait_for_timeout(100)
        page.get_by_role("tab", name="Rules & windows", exact=True).click()
        page.wait_for_timeout(100)

        target = _visible_section(page, "planning").get_by_label(
            "Target mowing per day (h)"
        )
        assert target.input_value() == "3.5"
        assert "Unsaved changes" in _visible_section(page, "planning").inner_text()

    def test_failed_plan_keeps_cached_evidence_and_forecast_error(self, page, live_server):
        failed = {
            **PLANNER_STATUS,
            "state": "failed",
            "source": "cached",
            "age_s": 7200,
        }
        forecast = {
            "daily": {},
            "timezone": "Europe/Berlin",
            "fetched_at": "2026-11-18T07:00:00+01:00",
            "source": "cached",
            "age_s": 7200,
            "error": "Open-Meteo is unavailable",
        }
        _open_gui(page, live_server, "planning", planner=failed, forecast=forecast)
        planning = _visible_section(page, "planning")

        planning.get_by_text("Recalculation failed", exact=True).wait_for(timeout=5000)
        planning.get_by_text("Why this plan?", exact=True).wait_for(timeout=5000)
        planning.get_by_text("Weather is unavailable", exact=False).wait_for(
            timeout=5000
        )
        assert "previous plan remains visible" in planning.inner_text()

    def test_smart_mode_keeps_mower_schedule_status_out_of_primary_tabs(
        self, page, live_server
    ):
        _open_gui(
            page,
            live_server,
            "planning/rules",
            schedule={"owner": "smart", "placeholder": True, "task_count": 1, "tasks": []},
            schedule_backup={
                "backup_id": "b-smart",
                "taken_at": "2026-11-18T08:00:00+01:00",
                "task_count": 2,
            },
        )
        planning = _visible_section(page, "planning")

        planning.get_by_role("tab", name="Upcoming week", exact=True).wait_for(
            timeout=5000
        )
        assert planning.get_by_role("tab", name="Rules & windows", exact=True).count() == 1
        assert planning.get_by_role("tab", name="Calendar", exact=True).count() == 0
        planning.get_by_role("heading", name="Mower schedule & recovery").wait_for(
            timeout=5000
        )
        planning.get_by_text("Planner placeholder verified", exact=False).wait_for(
            timeout=5000
        )
        planning.get_by_text("2 saved tasks", exact=False).wait_for(timeout=5000)
        assert planning.get_by_role("button", name="Save calendar", exact=False).count() == 0

    def test_failed_mode_transition_names_step_and_keeps_recovery(
        self, page, live_server
    ):
        failure = {
            "failed_step": "write",
            "recoverable": True,
            "backup_id": "b-1",
        }
        backup = {"backup_id": "b-1", "task_count": 2, "taken_at": "2026-11-18T08:00:00+01:00"}
        submitted = []

        def fail_transition(route):
            submitted.append(route.request.post_data_json)
            route.fulfill(status=409, json=failure)

        _open_gui(page, live_server, "planning", schedule_backup=backup)
        page.route("**/api/planner/mode", fail_transition)
        planning = _visible_section(page, "planning")
        planning.get_by_role("button", name="Switch to Classic", exact=False).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_text("saved tasks", exact=False).wait_for(timeout=5000)
        dialog.get_by_role("button", name="Switch and restore saved calendar", exact=True).click()

        dialog.get_by_text("write", exact=False).wait_for(timeout=5000)
        dialog.get_by_text("failed", exact=False).wait_for(timeout=5000)
        dialog.get_by_role("button", name="Retry", exact=True).wait_for(
            timeout=5000
        )
        assert submitted == [{"target_mode": "classic", "restore_calendar": True, "backup_id": "b-1"}]


class TestActivity:
    def test_session_list_labels_cutting_elapsed_and_record_state(
        self, page, live_server
    ):
        sessions = {
            "sessions": [
                {
                    "id": 7,
                    "started_at": "2026-11-18T10:50:00+01:00",
                    "ended_at": "2026-11-18T13:10:00+01:00",
                    "mowing_s": 5400,
                    "charging_s": 2700,
                    "searching_s": 300,
                    "elapsed_s": 8400,
                    "record_state": "complete",
                    "end_reason": "session complete",
                }
            ]
        }
        _open_gui(page, live_server, "activity/sessions", sessions=sessions)
        activity = _visible_section(page, "activity")

        activity.get_by_text("1 h 30 m", exact=False).wait_for(timeout=5000)
        activity.get_by_text("2 h 20 m elapsed", exact=False).wait_for(timeout=5000)
        activity.get_by_text("Complete", exact=False).wait_for(timeout=5000)

    def test_blade_usage_reset_requires_confirmation_and_refreshes_counter(
        self, page, live_server
    ):
        submitted = []

        def reset_blade(route):
            submitted.append(route.request.method)
            route.fulfill(
                status=200,
                json={
                    "status": "ok",
                    "action": "reset_blade_usage",
                    "message": "Blade Usage Timer reset.",
                },
            )

        page.route("**/api/command/reset_blade_usage", reset_blade)
        _sequence_route(
            page,
            "**/api/statistics",
            [
                {"cutting_blade_usage_hours": 84.2, "blade_wear_pct": 42.1},
                {"cutting_blade_usage_hours": 0, "blade_wear_pct": 0},
            ],
        )
        _open_gui(page, live_server, "activity/performance")
        activity = _visible_section(page, "activity")
        activity.get_by_text("84.2 h", exact=True).wait_for(timeout=5000)

        activity.get_by_role("button", name="Reset blade usage", exact=False).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("heading", name="Reset blade usage?", exact=True).wait_for(
            timeout=5000
        )
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        assert submitted == []

        activity.get_by_role("button", name="Reset blade usage", exact=False).click()
        dialog.get_by_role("button", name="Reset blade usage", exact=True).click()
        page.get_by_text("Blade Usage Timer reset.", exact=True).wait_for(timeout=5000)
        activity.get_by_text("0 h", exact=True).wait_for(timeout=5000)
        assert submitted == ["POST"]

    def test_unsupported_event_history_is_hidden(self, page, live_server):
        _open_gui(page, live_server, "activity", events={"supported": False})
        activity = _visible_section(page, "activity")
        assert activity.get_by_role("tab", name="Events", exact=True).count() == 0

    def test_active_error_links_to_message_evidence(self, page, live_server):
        status = {
            **STATUS_MOWING,
            "activity": "error",
            "error_code": 12,
            "error_name": "Outside work area",
            "session": None,
        }
        _open_gui(page, live_server, status=status)
        overview = _visible_section(page, "overview")
        overview.get_by_role("link", name="View error details", exact=False).click()
        _visible_section(page, "activity")
        assert page.url.endswith("#activity/messages")


class TestWinterMode:
    def test_entering_winter_mode_requires_an_explanation_and_confirmation(
        self, page, live_server
    ):
        start_requests = []
        _open_gui(page, live_server, winter=WINTER_ENTER)
        page.on(
            "request",
            lambda request: start_requests.append(request.url)
            if request.method == "POST" and request.url.endswith("/api/winter/start")
            else None,
        )
        _visible_section(page, "overview").get_by_role(
            "button", name="Review and enter winter mode", exact=False
        ).click()
        dialog = page.get_by_role("dialog")

        dialog.get_by_text("does not stop or store the mower", exact=False).wait_for(
            timeout=5000
        )
        dialog.get_by_text("mower schedule is unchanged", exact=False).wait_for(timeout=5000)
        assert start_requests == []
        dialog.get_by_role("button", name="Enter winter mode", exact=True).wait_for(
            timeout=5000
        )

    def test_winter_dialog_traps_focus_supports_escape_and_restores_trigger(
        self, page, live_server
    ):
        _open_gui(page, live_server, winter=WINTER_ENTER)
        trigger = _visible_section(page, "overview").get_by_role(
            "button", name="Review and enter winter mode", exact=False
        )
        trigger.focus()
        page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible", timeout=5000)

        assert dialog.evaluate(
            "element => element.contains(document.activeElement)"
        )
        for _ in range(5):
            page.keyboard.press("Tab")
            assert dialog.evaluate(
                "element => element.contains(document.activeElement)"
            )

        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden", timeout=5000)
        assert trigger.evaluate("element => element === document.activeElement")

    def test_confirmed_winter_mutation_restores_focus_after_refresh(
        self, page, live_server
    ):
        active = {
            **WINTER_ENTER,
            "winter_mode": True,
            "since": "2026-11-15",
            "advice": None,
        }
        _open_gui(page, live_server, winter=WINTER_ENTER)
        page.route("**/api/winter/start", lambda route: route.fulfill(json=active))
        page.route("**/api/winter/advice", lambda route: route.fulfill(json=active))

        overview = _visible_section(page, "overview")
        overview.get_by_role(
            "button", name="Review and enter winter mode", exact=False
        ).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("button", name="Enter winter mode", exact=True).click()
        dialog.wait_for(state="hidden", timeout=5000)
        page.wait_for_function(
            """() => document.getElementById('h-overview') === document.activeElement"""
        )
        overview.get_by_role("heading", name="Winter mode", exact=True).wait_for(
            timeout=5000
        )

    def test_active_winter_mode_is_global_and_truthful(self, page, live_server):
        active = {
            **WINTER_ENTER,
            "winter_mode": True,
            "since": "2026-11-15",
            "advice": None,
        }
        disconnected = {**CONNECTED, "connected": False}
        cached = {**STATUS_MOWING, "connected": False, "source": "cached"}
        _open_gui(
            page,
            live_server,
            connection=disconnected,
            status=cached,
            winter=active,
        )
        overview = _visible_section(page, "overview")

        overview.get_by_role("heading", name="Winter mode", exact=True).wait_for(
            timeout=5000
        )
        assert "does not stop or store the mower" in overview.inner_text().lower()
        page.get_by_label("Global status").get_by_text("Winter mode", exact=True).wait_for(
            timeout=5000
        )

    def test_active_winter_mode_applies_frost_theme_and_layered_snow(
        self, page, live_server
    ):
        active = {
            **WINTER_ENTER,
            "winter_mode": True,
            "since": "2026-11-15",
            "advice": None,
        }
        _open_gui(page, live_server, winter=active)
        _visible_section(page, "overview")

        assert page.locator("body").evaluate(
            "element => element.classList.contains('winter-mode')"
        )
        theme_paper = page.locator("body").evaluate(
            """element => ({
                winter: getComputedStyle(element).getPropertyValue('--paper').trim(),
                normal: getComputedStyle(document.documentElement).getPropertyValue('--paper').trim()
            })"""
        )
        assert theme_paper["winter"]
        assert theme_paper["winter"] != theme_paper["normal"]
        flakes = page.locator("#snow i")
        assert flakes.count() == 96
        sizes = set(flakes.evaluate_all(
            "elements => elements.map(element => getComputedStyle(element).width)"
        ))
        assert {"3px", "6px", "10px"}.issubset(sizes)
        positions = flakes.evaluate_all(
            "elements => elements.map(element => Number.parseFloat(element.style.left))"
        )
        assert len({round(position, 1) for position in positions}) > 80
        assert min(positions) < 10 and max(positions) > 90
        sway_values = flakes.evaluate_all(
            "elements => elements.map(element => element.style.getPropertyValue('--flake-sway-b'))"
        )
        assert len(set(sway_values)) > 80

    def test_snow_opt_out_keeps_winter_theme(self, page, live_server):
        page.add_init_script("localStorage.setItem('gui-snow', 'off')")
        active = {
            **WINTER_ENTER,
            "winter_mode": True,
            "since": "2026-11-15",
            "advice": None,
        }
        _open_gui(page, live_server, winter=active)
        _visible_section(page, "overview")

        assert page.locator("body").evaluate(
            "element => element.classList.contains('winter-mode')"
        )
        assert page.locator("#snow i").count() == 0

    def test_reduced_motion_suppresses_snow(self, page, live_server):
        page.emulate_media(reduced_motion="reduce")
        active = {
            **WINTER_ENTER,
            "winter_mode": True,
            "since": "2026-11-15",
            "advice": None,
        }
        _open_gui(page, live_server, winter=active)
        _visible_section(page, "overview")
        assert page.locator("body").evaluate(
            "element => element.classList.contains('winter-mode')"
        )
        assert page.locator("#snow i").count() == 0


class TestSettings:
    def test_failed_connection_keeps_address_and_clears_pin(self, page, live_server):
        _error_route(page, "**/api/connect", detail="Pairing was rejected.", status=503)
        disconnected = {**CONNECTED, "connected": False, "address": None}
        _open_gui(page, live_server, "settings", connection=disconnected)
        settings = _visible_section(page, "settings")
        address = settings.get_by_label("Bluetooth address")
        pin = settings.get_by_label("PIN (optional)")
        address.fill("AA:BB:CC:11:22:33")
        pin.fill("1234")
        settings.get_by_role("button", name="Connect", exact=True).click()

        settings.get_by_role("alert").get_by_text("Pairing was rejected", exact=False).wait_for(
            timeout=5000
        )
        assert address.input_value() == "AA:BB:CC:11:22:33"
        assert pin.input_value() == ""
        assert "1234" not in settings.inner_text()


class TestReleaseMatrix:
    @pytest.mark.parametrize("width", [360, 390, 768, 1280])
    @pytest.mark.parametrize("control_mode", ["smart", "classic"])
    @pytest.mark.parametrize(
        ("scenario", "expected_heading", "expected_text"),
        [
            ("mowing", "Mowing", "Manual session"),
            ("charging", "Charging between sessions", "Charging at the station"),
            ("paused", "Paused in the garden", "Stopped where it is"),
            ("parked", "Parked at home", "No session is running"),
            ("error", "Needs attention", "Outside work area"),
            ("weather_hold", "Parked at home", "Weather hold"),
            ("winter", "Winter mode", "does not stop or store the mower"),
            ("disconnected", "Connection lost", "Last known values"),
        ],
    )
    def test_state_and_mode_matrix(
        self,
        page,
        live_server,
        width,
        control_mode,
        scenario,
        expected_heading,
        expected_text,
    ):
        smart = control_mode == "smart"
        page.set_viewport_size({"width": width, "height": 900})
        connection = dict(CONNECTED)
        status = {
            **STATUS_MOWING,
            "control_mode": control_mode,
            "daily_target": {
                **STATUS_MOWING["daily_target"],
                "mode": "adaptive" if smart else "fixed",
                "growth": {
                    **STATUS_MOWING["daily_target"]["growth"],
                    "informational": not smart,
                },
            },
        }
        planner = dict(PLANNER_STATUS)
        watchdog = {
            "state": "monitoring",
            "last_check": "2026-11-18T11:58:00+01:00",
            "next_action_at": "2026-11-18T12:05:00+01:00",
            "mode": control_mode,
            "last_status": "Weather checks passed",
        }
        winter = {**WINTER_ENTER, "advice": None, "reason": ""}

        if scenario == "charging":
            status.update(activity="charging", charging=True, remaining_charging_min=12)
        elif scenario == "paused":
            status.update(
                activity="paused",
                session=None,
                planner={"state": "ok", "inhibit": "paused_by_user"},
            )
        elif scenario == "parked":
            status.update(
                activity="parked",
                session=None,
                planner={"state": "ok", "inhibit": None},
            )
        elif scenario == "error":
            status.update(
                activity="error",
                session=None,
                error_code=12,
                error_name="Outside work area",
            )
        elif scenario == "weather_hold":
            status.update(
                activity="parked",
                session=None,
                planner={"state": "ok", "inhibit": "weather_hold"},
            )
            watchdog.update(
                state="weather_hold",
                last_status="Heavy rain exceeds 0.5 mm/h",
            )
        elif scenario == "winter":
            winter = {
                **WINTER_ENTER,
                "winter_mode": True,
                "since": "2026-11-15",
                "advice": None,
                "reason": "",
            }
        elif scenario == "disconnected":
            connection.update(
                connected=False,
                auto_reconnect=False,
                reconnect_target=None,
                address="AA:BB:CC:DD:EE:FF",
            )
            status.update(
                connected=False,
                source="cached",
                age_s=300,
            )

        config = {
            "enabled": smart,
            "adaptive_enabled": smart,
            "available_windows": [],
        }
        schedule = {
            "owner": control_mode,
            "placeholder": smart,
            "task_count": 0 if smart else 1,
            "tasks": [] if smart else [{
                "start_time": "09:00",
                "start_seconds": 32400,
                "duration_seconds": 7200,
                "duration_str": "2h",
                "monday": True,
                "tuesday": False,
                "wednesday": False,
                "thursday": False,
                "friday": False,
                "saturday": False,
                "sunday": False,
            }],
        }
        _open_gui(
            page,
            live_server,
            connection=connection,
            status=status,
            planner=planner,
            watchdog=watchdog,
            winter=winter,
            schedule=schedule,
            config=config,
        )
        overview = _visible_section(page, "overview")
        overview.get_by_role("heading", name=expected_heading, exact=True).wait_for(
            timeout=5000
        )
        if scenario == "parked" and not smart:
            expected_text = "The mower follows its schedule."
        assert expected_text in overview.inner_text()
        chips = page.get_by_label("Global status")
        chips.get_by_text(f"{'Smart' if smart else 'Classic'} mode", exact=True).wait_for(
            timeout=5000
        )
        chips.get_by_text("DEMO", exact=False).wait_for(timeout=5000)

        nav = _main_nav(page)
        for _, route in GUI_SECTIONS:
            nav.locator(f'a[data-view="{route}"]').click()
            _visible_section(page, route)
            dimensions = page.evaluate(
                """() => ({
                    scroll: document.documentElement.scrollWidth,
                    client: document.documentElement.clientWidth
                })"""
            )
            assert dimensions["scroll"] <= dimensions["client"] + 1


class TestReleaseAccessibility:
    def test_200_percent_desktop_zoom_reflows_all_sections(
        self, browser, live_server
    ):
        context = browser.new_context(
            viewport={"width": 640, "height": 450},
            device_scale_factor=2,
        )
        zoomed_page = context.new_page()
        try:
            _open_gui(zoomed_page, live_server)
            assert zoomed_page.evaluate("window.devicePixelRatio") == 2
            nav = _main_nav(zoomed_page)
            for _, route in GUI_SECTIONS:
                nav.locator(f'a[data-view="{route}"]').click()
                _visible_section(zoomed_page, route)
                dimensions = zoomed_page.evaluate(
                    """() => ({
                        scroll: document.documentElement.scrollWidth,
                        client: document.documentElement.clientWidth
                    })"""
                )
                assert dimensions["scroll"] <= dimensions["client"] + 1
        finally:
            context.close()

    @pytest.mark.parametrize("width", [390, 1280])
    def test_primary_text_contrast_meets_wcag_aa(self, page, live_server, width):
        page.set_viewport_size({"width": width, "height": 900})
        _open_gui(page, live_server, winter=WINTER_ENTER)
        _visible_section(page, "overview").get_by_role(
            "heading", name="Your garden, at a glance.", exact=True
        ).wait_for(timeout=5000)
        page.get_by_label("Global status").get_by_text("DEMO", exact=False).wait_for(
            timeout=5000
        )
        ratios = page.evaluate(
            """() => {
                const parse = value => value.match(/[\\d.]+/g).slice(0, 4).map(Number);
                const luminance = rgb => {
                    const channels = rgb.slice(0, 3).map(channel => {
                        const value = channel / 255;
                        return value <= 0.04045
                            ? value / 12.92
                            : Math.pow((value + 0.055) / 1.055, 2.4);
                    });
                    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
                };
                const background = element => {
                    let current = element;
                    while (current) {
                        const color = parse(getComputedStyle(current).backgroundColor);
                        if (color.length < 4 || color[3] > 0) return color;
                        current = current.parentElement;
                    }
                    return [255, 255, 255, 1];
                };
                return ['body', '.nav a[aria-current="page"]', '.button.primary', '.chip.demo', '.subtitle']
                    .map(selector => {
                        const element = document.querySelector(selector);
                        if (!element) return { selector, ratio: 0, missing: true };
                        const foreground = parse(getComputedStyle(element).color);
                        const backdrop = background(element);
                        const light = Math.max(luminance(foreground), luminance(backdrop));
                        const dark = Math.min(luminance(foreground), luminance(backdrop));
                        return { selector, ratio: (light + 0.05) / (dark + 0.05) };
                    });
            }"""
        )
        assert all(item["ratio"] >= 4.5 for item in ratios), ratios

    def test_keyboard_only_command_submission_reaches_observed(
        self, page, live_server
    ):
        submitted = []

        def record(route):
            submitted.append(route.request.post_data_json)
            route.fulfill(
                status=202,
                json={"command_id": "c-keyboard", "state": "sent"},
            )

        page.route("**/api/command/mow", record)
        _sequence_route(
            page,
            "**/api/commands/c-keyboard",
            [{
                "command_id": "c-keyboard",
                "command": "mow",
                "state": "observed",
                "expected": {"activity": "mowing"},
            }],
        )
        _open_gui(page, live_server)
        control_link = _main_nav(page).get_by_role(
            "link", name="Control", exact=True
        )
        control_link.focus()
        page.keyboard.press("Enter")
        control = _visible_section(page, "control")
        duration = control.get_by_label("Duration (minutes)")
        duration.focus()
        page.keyboard.press("Control+A")
        page.keyboard.type("60")
        page.keyboard.press("Tab")
        assert page.evaluate(
            "document.activeElement?.getAttribute('data-action')"
        ) == "mow"
        page.keyboard.press("Enter")

        control.get_by_role("region", name="Command status").get_by_text(
            "Confirmed by the mower", exact=False
        ).wait_for(timeout=5000)
        assert submitted == [{"duration_hours": 1.0}]

    def test_keyboard_navigation_selects_planning_tab(
        self, page, live_server
    ):
        _open_gui(page, live_server, "planning/week")
        selected = page.get_by_role("tab", name="Upcoming week", exact=True)
        selected.focus()
        page.keyboard.press("ArrowRight")

        rules = page.get_by_role("tab", name="Rules & windows", exact=True)
        page.wait_for_function(
            """() => {
                const tab = document.getElementById('tab-rules');
                return tab?.getAttribute('aria-selected') === 'true'
                    && document.activeElement === tab;
            }"""
        )
        assert rules.get_attribute("aria-selected") == "true"
        assert rules.evaluate("element => element === document.activeElement")
        assert page.url.endswith("#planning/rules")


@pytest.mark.parametrize("width", [360, 390, 768, 1280])
class TestResponsiveNavigation:
    def test_every_section_avoids_page_horizontal_scroll(self, page, live_server, width):
        page.set_viewport_size({"width": width, "height": 900})
        _open_gui(page, live_server)
        nav = _main_nav(page)

        for label, route in GUI_SECTIONS:
            nav.get_by_role("link", name=label, exact=True).click()
            _visible_section(page, route)
            dimensions = page.evaluate(
                """() => ({
                    scroll: document.documentElement.scrollWidth,
                    client: document.documentElement.clientWidth
                })"""
            )
            assert dimensions["scroll"] <= dimensions["client"] + 1

        _json_route(
            page,
            "**/api/planner/config",
            {"enabled": False, "adaptive_enabled": False, "available_windows": []},
        )
        _json_route(
            page,
            "**/api/schedule",
            {
                "owner": "classic",
                "placeholder": False,
                "task_count": 1,
                "tasks": [
                    {
                        "start_time": "09:00",
                        "start_seconds": 32400,
                        "duration_seconds": 7200,
                        "duration_str": "2h",
                        "monday": True,
                        "tuesday": False,
                        "wednesday": False,
                        "thursday": False,
                        "friday": False,
                        "saturday": False,
                        "sunday": False,
                    }
                ],
            },
        )
        for route in ("planning/rules", "planning/calendar", "activity/performance"):
            page.goto(f"{live_server}/#{route}")
            _visible_section(page, route.split("/", 1)[0])
            dimensions = page.evaluate(
                """() => ({
                    scroll: document.documentElement.scrollWidth,
                    client: document.documentElement.clientWidth
                })"""
            )
            assert dimensions["scroll"] <= dimensions["client"] + 1

    def test_navigation_links_keep_44px_touch_targets(self, page, live_server, width):
        page.set_viewport_size({"width": width, "height": 900})
        _open_gui(page, live_server)
        sizes = _main_nav(page).locator("a").evaluate_all(
            """links => links.map(link => {
                const box = link.getBoundingClientRect();
                return { width: box.width, height: box.height };
            })"""
        )
        assert len(sizes) == 5
        assert all(size["width"] >= 44 and size["height"] >= 44 for size in sizes)

    def test_keyboard_focus_is_visible_on_primary_navigation(
        self, page, live_server, width
    ):
        page.set_viewport_size({"width": width, "height": 900})
        _open_gui(page, live_server)
        link = _main_nav(page).get_by_role("link", name="Control", exact=True)
        link.focus()
        outline = link.evaluate(
            """element => {
                const style = getComputedStyle(element);
                return `${style.outlineStyle} ${style.outlineWidth}`;
            }"""
        )
        assert outline.startswith("solid ") and not outline.endswith(" 0px")
