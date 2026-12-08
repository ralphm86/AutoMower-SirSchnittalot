"""
Use-case / integration tests for the FastAPI web layer (web_app.py).

These exercise the real ASGI app end-to-end (routing, request validation,
auth middleware, response shaping) while the BLE ``Mower`` is replaced by an
``AsyncMock`` — so no Bluetooth hardware is required.
"""

import datetime as dt
import time

import bcrypt
import pytest
from fastapi.testclient import TestClient

from automower_ble.protocol import MowerActivity, MowerState, TaskInformation

# GPS fixes must carry a plausible (not future) timestamp.
T0 = int(time.time()) - 3600


# ─── Connection guard ─────────────────────────────────────────────────────────
class TestConnectionGuard:
    def test_status_requires_connection(self, client):
        assert client.get("/api/status").status_code == 400

    def test_statistics_requires_connection(self, client):
        assert client.get("/api/statistics").status_code == 400

    def test_schedule_requires_connection(self, client):
        assert client.get("/api/schedule").status_code == 400


# ─── Status use case ──────────────────────────────────────────────────────────
class TestStatus:
    def test_reports_mowing(self, connected_client):
        r = connected_client.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        assert body["connected"] is True
        assert body["activity"] == "mowing"
        assert body["raw_activity"] == "MOWING"
        assert body["planner"] == {"state": "idle", "inhibit": None}
        assert body["daily_target"] == {
            "mode": "fixed",
            "target_s": 7200,
            "growth": {"owed_s": None, "threshold_s": None, "informational": True},
        }
        assert body["source"] == "live"
        assert body["age_s"] == 0
        assert body["fetched_at"]
        assert body["demo"] is False
        assert body["activity_description"] == "Mowing lawn"
        assert body["battery_level"] == 80
        assert body["charging"] is False
        assert body["model"] == "Automower 305"
        assert body["control_mode"] == "classic"

    def test_charging_adds_estimated_next_start(self, web, connected_client):
        web._mower.is_charging.return_value = True

        async def _cmd(name, **kw):
            if name == "GetRemainingChargingTime":
                return 3600
            return {
                "GetUserMowerNameAsAsciiString": "Sir Schnittalot",
                "GetSerialNumber": 1,
                "GetError": 0,
                "GetRestrictionReason": 0,
            }.get(name)

        web._mower.command.side_effect = _cmd
        body = connected_client.get("/api/status").json()
        assert body["charging"] is True
        assert body["remaining_charging_min"] == 60.0
        assert body["estimated_next_start_time"] is not None

    def test_smart_context_mowing_from_active_session(self, web, connected_client, monkeypatch):
        import datetime as dt

        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        web.planner._user_inhibited = False
        web.planner._active_session = {
            "start_dt": dt.datetime.now() - dt.timedelta(minutes=30),
            "duration_sec": 3600,
        }
        body = connected_client.get("/api/status").json()
        assert body["smart_context"].startswith("Mowing until ")

    def test_smart_context_mowing_from_firmware_override(self, web, connected_client, monkeypatch):
        # _active_session is None (e.g. after a restart/reconnect) but the mower
        # is actually mowing under a FORCEDMOW override — the Session field must
        # still show the current session, not the next planned one.
        import calendar as _cal
        import datetime as dt
        from automower_ble.protocol import OverrideAction

        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        web.planner._user_inhibited = False
        web.planner._active_session = None

        start_local = int(_cal.timegm((dt.datetime.now() - dt.timedelta(minutes=15)).timetuple()))

        async def _cmd(name, **kw):
            if name == "GetOverride":
                return {
                    "action": OverrideAction.FORCEDMOW.value,
                    "startTime": start_local,
                    "duration": 3600,
                }
            return {
                "GetUserMowerNameAsAsciiString": "Sir Schnittalot",
                "GetSerialNumber": 1,
                "GetError": 0,
                "GetRestrictionReason": 0,
            }.get(name)

        web._mower.command.side_effect = _cmd
        body = connected_client.get("/api/status").json()
        assert body["smart_context"].startswith("Mowing until ")

    def test_smart_context_charging_shows_resume_and_end(self, web, connected_client, monkeypatch):
        import datetime as dt
        from automower_ble.protocol import MowerActivity

        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        web.planner._user_inhibited = False
        web.planner._active_session = {
            "start_dt": dt.datetime.now() - dt.timedelta(minutes=30),
            "duration_sec": 7200,
        }
        web._mower.mower_activity.return_value = MowerActivity.CHARGING
        web._mower.is_charging.return_value = True

        async def _cmd(name, **kw):
            if name == "GetRemainingChargingTime":
                return 1800
            return {
                "GetUserMowerNameAsAsciiString": "Sir Schnittalot",
                "GetSerialNumber": 1,
                "GetError": 0,
                "GetRestrictionReason": 0,
            }.get(name)

        web._mower.command.side_effect = _cmd
        body = connected_client.get("/api/status").json()
        ctx = body["smart_context"]
        assert ctx.startswith("Charging until ~")
        assert "mowing until" in ctx

    @pytest.mark.parametrize(
        ("activity", "state", "error_code", "expected"),
        [
            (MowerActivity.MOWING, MowerState.IN_OPERATION, 0, "mowing"),
            (MowerActivity.GOING_OUT, MowerState.IN_OPERATION, 0, "mowing"),
            (MowerActivity.CHARGING, MowerState.IN_OPERATION, 0, "charging"),
            (MowerActivity.GOING_HOME, MowerState.IN_OPERATION, 0, "returning"),
            (MowerActivity.PARKED, MowerState.RESTRICTED, 0, "parked"),
            (MowerActivity.STOPPED_IN_GARDEN, MowerState.STOPPED, 0, "paused"),
            (MowerActivity.PARKED, MowerState.ERROR, 0, "error"),
            (MowerActivity.PARKED, MowerState.RESTRICTED, 5, "error"),
            (None, None, None, "unknown"),
        ],
    )
    def test_public_activity_vocabulary(
        self, web, connected_client, activity, state, error_code, expected
    ):
        web._mower.mower_activity.return_value = activity
        web._mower.mower_state.return_value = state
        web._mower.command.side_effect = lambda name, **kwargs: {
            "GetError": error_code,
        }.get(name, 0 if name == "GetRestrictionReason" else None)
        assert connected_client.get("/api/status").json()["activity"] == expected

    @pytest.mark.parametrize(
        ("enabled", "planning", "result", "windows", "expected"),
        [
            (False, False, "Never run", True, "idle"),
            (True, False, "Never run", True, "idle"),
            (True, True, "Never run", True, "running"),
            (True, False, "No available time windows configured", False, "invalid_setup"),
            (True, False, "Weather fetch failed: offline", True, "failed"),
            (True, False, "Planned 0 session(s) for next 7 days", True, "zero_sessions"),
            (True, False, "Planned 2 session(s) for next 7 days", True, "ok"),
        ],
    )
    def test_public_planner_state(
        self,
        web,
        connected_client,
        monkeypatch,
        enabled,
        planning,
        result,
        windows,
        expected,
    ):
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {
                "enabled": enabled,
                "available_windows": [{}] if windows else [],
            },
        )
        web.planner._planning = planning
        web.planner.last_result = result
        assert connected_client.get("/api/status").json()["planner"]["state"] == expected

    def test_public_planner_inhibits_are_distinct(
        self, web, connected_client, monkeypatch
    ):
        import datetime as dt

        cfg = {"enabled": True, "winter_mode": False}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))

        web.planner._user_inhibited = True
        web.planner._user_inhibit_reason = "paused_by_user"
        assert connected_client.get("/api/status").json()["planner"]["inhibit"] == "paused_by_user"

        web.planner._user_inhibit_reason = "parked_until_resumed"
        assert connected_client.get("/api/status").json()["planner"]["inhibit"] == "parked_until_resumed"

        web.planner._user_inhibit_reason = "parked_until"
        web.planner._user_inhibit_until = dt.datetime.now() + dt.timedelta(hours=1)
        assert connected_client.get("/api/status").json()["planner"]["inhibit"] == "parked_until"

        web.planner._user_inhibited = False
        web.watchdog._parked_by_watchdog = True
        assert connected_client.get("/api/status").json()["planner"]["inhibit"] == "weather_hold"

        cfg["winter_mode"] = True
        assert connected_client.get("/api/status").json()["planner"]["inhibit"] == "winter"

    def test_adaptive_daily_target_replaces_fixed_target(
        self, web, connected_client, monkeypatch
    ):
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {
                "enabled": True,
                "adaptive_enabled": True,
                "target_hours_per_day": 2.0,
            },
        )
        web.planner.last_growth = {"backlog_h": 1.5, "trigger_h": 2.3}
        target = connected_client.get("/api/status").json()["daily_target"]
        assert target == {
            "mode": "adaptive",
            "target_s": 5400,
            "growth": {"owed_s": 5400, "threshold_s": 8280, "informational": False},
        }

    def test_status_returns_cached_values_after_disconnect(
        self, web, connected_client, monkeypatch
    ):
        live = connected_client.get("/api/status").json()
        web._connected = False
        cached = connected_client.get("/api/status").json()
        assert cached["connected"] is False
        assert cached["source"] == "cached"
        assert cached["fetched_at"] == live["fetched_at"]
        assert cached["age_s"] >= 0
        assert cached["battery_level"] == live["battery_level"]

    def test_failed_live_read_falls_back_to_labelled_cache(
        self, web, connected_client, monkeypatch
    ):
        live = connected_client.get("/api/status").json()
        web._mower.mower_state.side_effect = RuntimeError("BLE read failed")
        cached = connected_client.get("/api/status").json()
        assert cached["source"] == "cached"
        assert cached["connected"] is False
        assert cached["fetched_at"] == live["fetched_at"]

    def test_demo_source_is_backend_owned(self, web, connected_client, monkeypatch):
        monkeypatch.setattr(web, "_demo", True)
        body = connected_client.get("/api/status").json()
        assert body["source"] == "demo"
        assert body["demo"] is True


# ─── Watchdog contract ────────────────────────────────────────────────────────
class TestWatchdogContract:
    def test_watchdog_states_are_explicit_and_timezoned(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        cfg = {
            "enabled": True,
            "watchdog_enabled": False,
            "watchdog_interval_minutes": 5,
            "watchdog_dry_delay_minutes": 10,
        }
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))

        disabled = client.get("/api/watchdog/status").json()
        assert disabled["state"] == "disabled"
        assert disabled["next_action_at"] is None
        assert disabled["mode"] == "smart"

        cfg["watchdog_enabled"] = True
        web.watchdog.last_check = dt.datetime.now().isoformat(timespec="seconds")
        web.watchdog.last_status = "Weather OK: clear"
        monitoring = client.get("/api/watchdog/status").json()
        assert monitoring["state"] == "monitoring"
        assert monitoring["next_action_at"] is not None
        assert dt.datetime.fromisoformat(monitoring["last_check"]).utcoffset() is not None

        web.watchdog._parked_by_watchdog = True
        held = client.get("/api/watchdog/status").json()
        assert held["state"] == "weather_hold"
        assert held["next_action_at"] is None

        web.watchdog._weather_cleared_at = dt.datetime.now() - dt.timedelta(minutes=3)
        drying = client.get("/api/watchdog/status").json()
        assert drying["state"] == "drying_delay"
        assert dt.datetime.fromisoformat(drying["next_action_at"]).utcoffset() is not None

        web.watchdog._parked_by_watchdog = False
        web.watchdog._weather_cleared_at = None
        web.watchdog.last_status = "Weather fetch failed: offline"
        unavailable = client.get("/api/watchdog/status").json()
        assert unavailable["state"] == "unavailable"

    def test_enabling_watchdog_checks_weather_immediately_once(
        self, web, client, monkeypatch
    ):
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": False, "watchdog_enabled": False}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))
        checks = []

        async def check_once():
            checks.append(True)
            return "Weather OK"

        monkeypatch.setattr(web.watchdog, "check_once", check_once)

        response = client.post(
            "/api/planner/config", json={**cfg, "watchdog_enabled": True}
        )
        assert response.status_code == 200
        assert checks == [True]

        response = client.post(
            "/api/planner/config", json={**cfg, "watchdog_enabled": True}
        )
        assert response.status_code == 200
        assert checks == [True]


# ─── Connection lifecycle ─────────────────────────────────────────────────────
class TestConnection:
    def test_connection_status_disconnected(self, client):
        body = client.get("/api/connection").json()
        assert body["connected"] is False
        assert body["address"] is None

    def test_connection_status_connected(self, connected_client):
        body = connected_client.get("/api/connection").json()
        assert body["connected"] is True
        assert body["address"] == "AA:BB:CC:DD:EE:FF"

    def test_stale_connection_is_cleaned_up(self, web, connected_client, monkeypatch):
        # Simulate a BLE drop that bypassed /api/disconnect.
        web._mower.is_connected.return_value = False
        monkeypatch.setattr(web.subprocess, "run", lambda *a, **k: None)
        body = connected_client.get("/api/connection").json()
        assert body["connected"] is False
        assert web._connected is False

    def test_disconnect(self, web, connected_client):
        r = connected_client.post("/api/disconnect")
        assert r.status_code == 200
        assert r.json()["status"] == "disconnected"
        web._mower_was = None  # mower is cleared
        assert web._connected is False


# ─── Command lifecycle ───────────────────────────────────────────────────────
def _wait_for_command(client, command_id, expected_states, timeout=2.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.get(f"/api/commands/{command_id}").json()
        if last["state"] in expected_states:
            return last
        time.sleep(0.01)
    pytest.fail(f"Command {command_id} did not reach {expected_states}: {last}")


def _accepted_command(client, response):
    assert response.status_code == 202
    submitted = response.json()
    assert submitted["state"] == "sent"
    return _wait_for_command(
        client, submitted["command_id"], {"accepted", "observed"}
    )


class TestCommandLifecycle:
    def test_pause_returns_202_and_observes_authoritative_state(
        self, web, connected_client
    ):
        web._mower.mower_state.return_value = MowerState.PAUSED
        response = connected_client.post("/api/command/pause")
        assert response.status_code == 202
        body = response.json()
        assert body["state"] == "sent"
        assert body["command_id"].startswith("c-")
        command = _wait_for_command(
            connected_client, body["command_id"], {"observed"}
        )
        assert command["command"] == "pause"
        assert command["accepted_at"] is not None
        assert command["observed_at"] is not None
        assert command["expected"] == {"activity": "paused"}
        assert command["error"] is None
        events = connected_client.get(
            "/api/events?source=command&limit=10"
        ).json()["items"]
        assert {event["result"] for event in events} >= {"sent", "accepted", "observed"}
        assert all(event["command_id"] == body["command_id"] for event in events)

    def test_duplicate_pending_submission_reuses_command_id(
        self, web, connected_client
    ):
        first = connected_client.post("/api/command/pause").json()
        second = connected_client.post("/api/command/pause").json()
        assert second["command_id"] == first["command_id"]
        web._mower.mower_pause.assert_awaited_once()

        web._connected = False
        after_disconnect = connected_client.post("/api/command/pause")
        assert after_disconnect.status_code == 202
        assert after_disconnect.json()["command_id"] == first["command_id"]
        web._mower.mower_pause.assert_awaited_once()

    def test_ble_failure_records_failed_without_claiming_observation(
        self, web, connected_client
    ):
        web._mower.mower_pause.side_effect = RuntimeError("BLE rejected pause")
        submitted = connected_client.post("/api/command/pause").json()
        command = _wait_for_command(
            connected_client, submitted["command_id"], {"failed"}
        )
        assert command["accepted_at"] is None
        assert command["observed_at"] is None
        assert "BLE rejected pause" in command["error"]

    def test_pending_command_times_out_instead_of_claiming_success(
        self, web, connected_client, monkeypatch
    ):
        submitted = connected_client.post("/api/command/park_home").json()
        monkeypatch.setattr(web, "_COMMAND_OBSERVATION_TIMEOUT_S", 0)
        command = _wait_for_command(
            connected_client, submitted["command_id"], {"timed_out"}
        )
        assert command["observed_at"] is None
        assert "timed out" in command["error"].lower()

    def test_disconnected_status_cannot_observe_a_command(
        self, web, connected_client, isolated_store
    ):
        web._mower.mower_state.return_value = MowerState.PAUSED
        submitted = connected_client.post("/api/command/pause").json()
        persisted = isolated_store.get_command_record(submitted["command_id"])
        assert persisted["state"] == "accepted"
        web._connected = False
        still_accepted = connected_client.get(
            f"/api/commands/{submitted['command_id']}"
        ).json()
        assert still_accepted["state"] == "accepted"
        assert still_accepted["observed_at"] is None

    def test_smart_skip_without_active_session_is_an_observed_noop(
        self, web, connected_client, monkeypatch
    ):
        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        web.planner._active_session = None
        submitted = connected_client.post("/api/command/park").json()
        command = _wait_for_command(
            connected_client, submitted["command_id"], {"observed"}
        )
        assert command["action"] == "no_active_session"
        web._mower.mower_park_home.assert_not_awaited()

    def test_rejected_smart_command_does_not_mutate_planner_state(
        self, web, connected_client, monkeypatch
    ):
        import datetime as dt

        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        original = {
            "date": dt.date.today().isoformat(),
            "dow_name": "Manual",
            "start_dt": dt.datetime.now(),
            "duration_sec": 1800,
        }
        web.planner._active_session = original
        web.planner.set_user_inhibit("paused_by_user")
        web._mower.mower_park_home.side_effect = RuntimeError("rejected")

        submitted = connected_client.post("/api/command/park_home").json()
        _wait_for_command(connected_client, submitted["command_id"], {"failed"})
        assert web.planner._active_session is original
        assert web.planner._user_inhibit_reason == "paused_by_user"

    def test_unknown_command_id_is_404(self, client):
        assert client.get("/api/commands/c-missing").status_code == 404


class TestEventHistoryContract:
    def test_events_are_bounded_filtered_and_redacted(self, client, isolated_store):
        ts = 1_700_000_000
        isolated_store.record_event(
            "mow",
            "mower=AA:BB:CC:DD:EE:FF pin=1234",
            ts=ts,
            source="command",
            result="accepted",
            command_id="c-1",
        )
        isolated_store.record_event(
            "planner_run", "Planned 2 sessions", ts=ts + 10, source="planner"
        )
        isolated_store.record_event("activity", "MOWING", ts=ts + 20)

        response = client.get("/api/events?limit=1&source=command")
        assert response.status_code == 200
        body = response.json()
        assert body["supported"] is True
        assert len(body["items"]) == 1
        assert body["items"][0]["source"] == "command"
        assert body["items"][0]["kind"] == "mow"
        assert body["items"][0]["result"] == "accepted"
        assert body["items"][0]["ts"].startswith("2023-")
        assert "AA:BB:CC:DD:EE:FF" not in body["items"][0]["detail"]
        assert "1234" not in body["items"][0]["detail"]

    def test_events_cursor_advances_newest_first(self, client, isolated_store):
        for offset in range(3):
            isolated_store.record_event(
                f"event-{offset}", ts=1_700_000_000 + offset, source="planner"
            )
        first = client.get("/api/events?limit=2").json()
        assert [item["kind"] for item in first["items"]] == ["event-2", "event-1"]
        assert first["next"] is not None
        second = client.get(f"/api/events?limit=2&cursor={first['next']}").json()
        assert [item["kind"] for item in second["items"]] == ["event-0"]

    def test_events_since_and_source_are_validated(self, client, isolated_store):
        isolated_store.record_event("old", ts=1_700_000_000, source="planner")
        isolated_store.record_event("new", ts=1_700_003_600, source="planner")
        since = dt.datetime.fromtimestamp(1_700_001_800).astimezone().isoformat()
        body = client.get(f"/api/events?since={since}&source=planner").json()
        assert [item["kind"] for item in body["items"]] == ["new"]
        assert client.get("/api/events?source=unknown").status_code == 422


# ─── Commands: classic mode ───────────────────────────────────────────────────
class TestClassicCommands:
    def test_mow_calls_override(self, connected_client, web):
        r = connected_client.post("/api/command/mow", json={"duration_hours": 2})
        body = _accepted_command(connected_client, r)
        assert body["control_mode"] == "classic"
        web._mower.mower_override.assert_awaited_once_with(2)

    def test_mow_rejects_zero_duration(self, connected_client):
        r = connected_client.post("/api/command/mow", json={"duration_hours": 0})
        assert r.status_code == 422

    def test_pause(self, connected_client, web):
        r = connected_client.post("/api/command/pause")
        _accepted_command(connected_client, r)
        web._mower.mower_pause.assert_awaited_once()

    def test_resume(self, connected_client, web):
        r = connected_client.post("/api/command/resume")
        _accepted_command(connected_client, r)
        web._mower.mower_resume.assert_awaited_once()

    def test_park(self, connected_client, web):
        r = connected_client.post("/api/command/park")
        body = _accepted_command(connected_client, r)
        assert body["action"] == "park_until_next_start"
        web._mower.mower_park.assert_awaited_once()

    def test_park_home(self, connected_client, web):
        r = connected_client.post("/api/command/park_home")
        _accepted_command(connected_client, r)
        web._mower.mower_park_home.assert_awaited_once()


# ─── Commands: smart (planner) mode ───────────────────────────────────────────
@pytest.fixture
def smart(web, monkeypatch):
    """Switch the app into smart/planner mode and reset planner runtime state."""
    monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
    web.planner._user_inhibited = False
    web.planner._active_session = None
    return web.planner


class TestSmartCommands:
    def test_mow_sets_synthetic_session_and_clears_inhibit(
        self, connected_client, web, smart
    ):
        smart._user_inhibited = True
        r = connected_client.post("/api/command/mow", json={"duration_hours": 1.5})
        body = _accepted_command(connected_client, r)
        assert body["control_mode"] == "smart"
        assert smart._user_inhibited is False
        assert smart._user_inhibit_reason is None
        assert smart._user_inhibit_until is None
        assert smart._active_session is not None
        assert smart._active_session["dow_name"] == "Manual"
        assert smart._active_session["duration_sec"] == int(1.5 * 3600)

    def test_pause_sets_user_inhibit(self, connected_client, web, smart):
        r = connected_client.post("/api/command/pause")
        _accepted_command(connected_client, r)
        assert smart._user_inhibited is True
        assert smart._user_inhibit_reason == "paused_by_user"
        assert smart._user_inhibit_until is None

    def test_resume_clears_user_inhibit(self, connected_client, web, smart):
        smart.set_user_inhibit("parked_until_resumed")
        r = connected_client.post("/api/command/resume")
        _accepted_command(connected_client, r)
        assert smart._user_inhibited is False
        assert smart._user_inhibit_reason is None
        assert smart._user_inhibit_until is None

    def test_timed_park_exposes_until_reason(
        self, connected_client, web, smart, monkeypatch
    ):
        import datetime as dt

        def close_coroutine(coro):
            coro.close()
            return object()

        monkeypatch.setattr(web.asyncio, "create_task", close_coroutine)
        r = connected_client.post(
            "/api/command/park_duration", json={"duration_hours": 0.25}
        )
        _accepted_command(connected_client, r)
        assert smart._user_inhibit_reason == "parked_until"
        assert smart._user_inhibit_until > dt.datetime.now()

    def test_park_no_active_session_is_noop(self, connected_client, web, smart):
        r = connected_client.post("/api/command/park")
        body = _wait_for_command(connected_client, r.json()["command_id"], {"observed"})
        assert body["action"] == "no_active_session"
        web._mower.mower_park_home.assert_not_awaited()

    def test_park_cancels_active_session(self, connected_client, web, smart):
        import datetime as dt

        smart._active_session = {
            "date": str(dt.date.today()),
            "dow_name": "Monday",
            "start_dt": dt.datetime.now(),
            "duration_sec": 3600,
        }
        r = connected_client.post("/api/command/park")
        body = _accepted_command(connected_client, r)
        assert body["action"] == "session_cancelled"
        assert smart._active_session is None
        web._mower.mower_park_home.assert_awaited_once()

    def test_park_home_inhibits_and_clears_session(self, connected_client, web, smart):
        smart._active_session = {"x": 1}
        r = connected_client.post("/api/command/park_home")
        _accepted_command(connected_client, r)
        assert smart._user_inhibited is True
        assert smart._user_inhibit_reason == "parked_until_resumed"
        assert smart._user_inhibit_until is None
        assert smart._active_session is None


# ─── Capability and duration contract ─────────────────────────────────────────
class TestCapabilitiesAndDurations:
    def test_capabilities_are_explicit(self, client):
        body = client.get("/api/capabilities").json()
        assert body == {
            "commands": ["mow", "pause", "resume", "park", "park_home", "park_duration"],
            "min_manual_duration_min": 15,
            "max_manual_duration_min": 720,
        }

    @pytest.mark.parametrize("path", ["/api/command/mow", "/api/command/park_duration"])
    @pytest.mark.parametrize("duration", [0.0, 0.249, 12.001])
    def test_manual_duration_limits_are_structured(self, connected_client, path, duration):
        response = connected_client.post(path, json={"duration_hours": duration})
        assert response.status_code == 422
        assert response.json()["detail"] == {
            "field": "duration_hours",
            "min": 0.25,
            "max": 12.0,
        }

    @pytest.mark.parametrize("path", ["/api/command/mow", "/api/command/park_duration"])
    @pytest.mark.parametrize("duration", [0.25, 12.0])
    def test_manual_duration_boundaries_are_accepted(
        self, connected_client, path, duration
    ):
        response = connected_client.post(path, json={"duration_hours": duration})
        assert response.status_code == 202
        assert response.json()["state"] == "sent"


# ─── Schedule ─────────────────────────────────────────────────────────────────
def _schedule_task(start=36000, duration=7200, days=(True,)):
    enabled = list(days) + [False] * (7 - len(days))
    return TaskInformation(
        next_start_time=start,
        duration_in_seconds=duration,
        on_monday=enabled[0],
        on_tuesday=enabled[1],
        on_wednesday=enabled[2],
        on_thursday=enabled[3],
        on_friday=enabled[4],
        on_saturday=enabled[5],
        on_sunday=enabled[6],
    )


def _mock_schedule(web, initial_tasks):
    state = list(initial_tasks)

    async def command(name, **kwargs):
        if name == "GetNumberOfTasks":
            return len(state)
        return None

    async def get_task(index):
        return state[index] if 0 <= index < len(state) else None

    async def set_schedule(tasks):
        state[:] = list(tasks)

    web._mower.command.side_effect = command
    web._mower.get_task.side_effect = get_task
    web._mower.set_schedule.side_effect = set_schedule
    return state


class TestSchedule:
    def test_backup_reads_and_persists_exact_calendar(
        self, connected_client, web
    ):
        _mock_schedule(web, [_schedule_task()])
        created = connected_client.post("/api/schedule/backup")
        assert created.status_code == 200
        body = created.json()
        assert body["task_count"] == 1
        assert body["backup_id"].startswith("b-")

        latest = connected_client.get("/api/schedule/backup")
        assert latest.status_code == 200
        assert latest.json()["backup_id"] == body["backup_id"]
        assert latest.json()["tasks"][0]["start_seconds"] == 36000
        assert latest.json()["tasks"][0]["duration_seconds"] == 7200
        assert latest.json()["tasks"][0]["monday"] is True

    def test_restore_writes_and_verifies_saved_calendar(self, connected_client, web):
        original = _schedule_task(start=36000, duration=7200, days=(True, False, True))
        state = _mock_schedule(web, [original])
        backup = connected_client.post("/api/schedule/backup").json()
        state[:] = []

        restored = connected_client.post(
            "/api/schedule/restore", json={"backup_id": backup["backup_id"]}
        )
        assert restored.status_code == 200
        assert restored.json() == {
            "backup_id": backup["backup_id"],
            "verified": True,
            "task_count": 1,
        }
        assert web.planner_module.schedules_match(state, [original])
        latest = connected_client.get("/api/schedule/backup").json()
        assert latest["restored_at"] is not None

    def test_smart_transition_backs_up_stops_writes_and_verifies(
        self, connected_client, web, monkeypatch
    ):
        original = _schedule_task()
        state = _mock_schedule(web, [original])
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": False}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))
        stop_calls = []
        start_calls = []
        clear_calls = []

        async def stop():
            stop_calls.append(True)

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "start", lambda: start_calls.append(True))
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: clear_calls.append(True))
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)

        response = connected_client.post(
            "/api/planner/mode", json={"target_mode": "smart"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "smart"
        assert body["verified"] is True
        assert body["placeholder"] is True
        assert body["backup_id"]
        assert body["steps"] == ["backup", "stop", "write", "verify"]
        assert cfg["enabled"] is True
        assert stop_calls == [True]
        assert clear_calls == [True]
        assert start_calls == [True]
        assert web.planner_module.is_placeholder_schedule(state)
        backup = connected_client.get("/api/schedule/backup").json()
        assert backup["backup_id"] == body["backup_id"]
        assert backup["task_count"] == 1
        events = connected_client.get("/api/events?source=planner").json()["items"]
        assert {event["kind"] for event in events} >= {"calendar_backup", "control_mode"}
        assert all(event["result"] == "observed" for event in events)

    @pytest.mark.parametrize("failed_step", ["backup", "stop", "write", "verify"])
    def test_smart_transition_failure_names_recoverable_step(
        self, connected_client, web, monkeypatch, failed_step
    ):
        original = _schedule_task()
        state = _mock_schedule(web, [original])
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": False}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))

        async def stop():
            if failed_step == "stop":
                raise RuntimeError("stop failed")

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)

        if failed_step == "backup":
            async def fail_backup(reason):
                raise RuntimeError("backup failed")
            monkeypatch.setattr(web, "_create_schedule_backup", fail_backup)
        elif failed_step == "write":
            async def fail_write(tasks):
                raise RuntimeError("write failed")
            monkeypatch.setattr(web._mower, "set_schedule", fail_write)
        elif failed_step == "verify":
            async def write_without_effect(tasks):
                return None
            monkeypatch.setattr(web._mower, "set_schedule", write_without_effect)

        response = connected_client.post(
            "/api/planner/mode", json={"target_mode": "smart"}
        )
        assert response.status_code == 409
        assert response.json()["detail"]["failed_step"] == failed_step
        assert cfg["enabled"] is False
        if failed_step in {"write", "verify"}:
            assert response.json()["detail"]["backup_id"]
        assert web.planner_module.schedules_match(state, [original]) or failed_step in {
            "write",
            "verify",
        }

    def test_classic_transition_restores_and_verifies_saved_calendar(
        self, connected_client, web, monkeypatch
    ):
        original = _schedule_task(days=(True, False, True))
        state = _mock_schedule(web, [original])
        backup = connected_client.post("/api/schedule/backup").json()
        state[:] = web.planner_module.placeholder_schedule()
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": True}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))
        stop_calls = []
        start_calls = []

        async def stop():
            stop_calls.append(True)

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "start", lambda: start_calls.append(True))
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)

        response = connected_client.post(
            "/api/planner/mode",
            json={
                "target_mode": "classic",
                "restore_calendar": True,
                "backup_id": backup["backup_id"],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "classic"
        assert body["placeholder"] is False
        assert body["steps"] == ["stop", "write", "verify"]
        assert cfg["enabled"] is False
        assert web.planner_module.schedules_match(state, [original])
        assert stop_calls == [True]
        assert start_calls == []

    def test_classic_transition_accepts_verified_replacement_calendar(
        self, connected_client, web, monkeypatch
    ):
        state = _mock_schedule(web, web.planner_module.placeholder_schedule())
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": True}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))

        async def stop():
            return None

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)
        response = connected_client.post(
            "/api/planner/mode",
            json={
                "target_mode": "classic",
                "restore_calendar": False,
                "tasks": [{
                    "start_seconds": 32400,
                    "duration_seconds": 5400,
                    "monday": True,
                    "wednesday": True,
                    "friday": True,
                }],
            },
        )
        assert response.status_code == 200
        assert response.json()["mode"] == "classic"
        assert response.json()["placeholder"] is False
        assert cfg["enabled"] is False
        assert state[0].next_start_time == 32400
        assert state[0].on_monday and state[0].on_wednesday and state[0].on_friday

    def test_classic_review_choice_keeps_placeholder_explicitly(
        self, connected_client, web, monkeypatch
    ):
        state = _mock_schedule(web, web.planner_module.placeholder_schedule())
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": True}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))

        async def stop():
            return None

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)
        response = connected_client.post(
            "/api/planner/mode",
            json={"target_mode": "classic", "restore_calendar": False},
        )
        assert response.status_code == 200
        assert response.json()["placeholder"] is True
        assert cfg["enabled"] is False
        assert web.planner_module.is_placeholder_schedule(state)
        web._mower.set_schedule.assert_not_awaited()

    def test_failed_classic_verification_restarts_smart_agent(
        self, connected_client, web, monkeypatch
    ):
        original = _schedule_task()
        state = _mock_schedule(web, [original])
        backup = connected_client.post("/api/schedule/backup").json()
        state[:] = web.planner_module.placeholder_schedule()
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": True}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))

        async def stop():
            return None

        async def write_without_effect(tasks):
            return None

        start_calls = []
        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "start", lambda: start_calls.append(True))
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)
        monkeypatch.setattr(web._mower, "set_schedule", write_without_effect)

        response = connected_client.post(
            "/api/planner/mode",
            json={
                "target_mode": "classic",
                "restore_calendar": True,
                "backup_id": backup["backup_id"],
            },
        )
        assert response.status_code == 409
        assert response.json()["detail"]["failed_step"] == "verify"
        assert cfg["enabled"] is True
        assert start_calls == [True]
        assert web.planner_module.is_placeholder_schedule(state)

    def test_restore_reports_unverified_calendar(
        self, connected_client, web, monkeypatch
    ):
        original = _schedule_task()
        state = _mock_schedule(web, [original])
        backup = connected_client.post("/api/schedule/backup").json()
        state[:] = []

        async def write_without_effect(tasks):
            return None

        monkeypatch.setattr(web._mower, "set_schedule", write_without_effect)
        restored = connected_client.post(
            "/api/schedule/restore", json={"backup_id": backup["backup_id"]}
        )
        assert restored.status_code == 200
        assert restored.json()["verified"] is False
        assert restored.json()["task_count"] == 0

    def test_restore_is_blocked_while_smart_owns_calendar(
        self, connected_client, web, monkeypatch
    ):
        _mock_schedule(web, [_schedule_task()])
        backup = connected_client.post("/api/schedule/backup").json()
        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        response = connected_client.post(
            "/api/schedule/restore", json={"backup_id": backup["backup_id"]}
        )
        assert response.status_code == 409

    def test_planner_config_enable_uses_safe_calendar_transition(
        self, connected_client, web, monkeypatch
    ):
        original = _schedule_task()
        state = _mock_schedule(web, [original])
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": False}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))

        async def stop():
            return None

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "start", lambda: None)
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)

        response = connected_client.post("/api/planner/config", json={"enabled": True})
        assert response.status_code == 200
        assert response.json()["enabled"] is True
        assert response.json()["transition"]["verified"] is True
        assert cfg["enabled"] is True
        assert web.planner_module.is_placeholder_schedule(state)
        assert connected_client.get("/api/schedule/backup").json()["task_count"] == 1

    @pytest.mark.parametrize(
        "payload",
        [
            {"target_mode": "smart", "tasks": []},
            {
                "target_mode": "classic",
                "restore_calendar": True,
                "tasks": [],
            },
            {
                "target_mode": "classic",
                "restore_calendar": False,
                "backup_id": "b-1",
            },
        ],
    )
    def test_mode_request_rejects_ambiguous_calendar_choice(
        self, connected_client, payload
    ):
        response = connected_client.post("/api/planner/mode", json=payload)
        assert response.status_code == 422

    def test_planner_config_failure_keeps_previous_mode(
        self, connected_client, web, monkeypatch
    ):
        original = _schedule_task()
        _mock_schedule(web, [original])
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": False}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        monkeypatch.setattr(web, "planner_save_config", lambda value: cfg.update(value))

        async def stop():
            return None

        async def fail_write(tasks):
            raise RuntimeError("write failed")

        monkeypatch.setattr(web.planner, "stop", stop)
        monkeypatch.setattr(web.planner, "clear_sessions", lambda: None)
        monkeypatch.setattr(web.planner, "clear_user_inhibit", lambda: None)
        monkeypatch.setattr(web._mower, "set_schedule", fail_write)

        response = connected_client.post("/api/planner/config", json={"enabled": True})
        assert response.status_code == 409
        assert response.json()["detail"]["failed_step"] == "write"
        assert cfg["enabled"] is False
        assert connected_client.get("/api/schedule/backup").status_code == 200

    def test_idempotent_smart_request_verifies_existing_calendar(
        self, connected_client, web, monkeypatch
    ):
        _mock_schedule(web, [_schedule_task()])
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": True}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        response = connected_client.post(
            "/api/planner/mode", json={"target_mode": "smart"}
        )
        assert response.status_code == 409
        assert response.json()["detail"]["failed_step"] == "verify"
        assert cfg["enabled"] is True

    def test_classic_transition_without_backup_fails_before_stopping(
        self, connected_client, web, monkeypatch
    ):
        _mock_schedule(web, web.planner_module.placeholder_schedule())
        cfg = {**web.PLANNER_DEFAULT_CONFIG, "enabled": True}
        monkeypatch.setattr(web, "planner_load_config", lambda: dict(cfg))
        stop_calls = []

        async def stop():
            stop_calls.append(True)

        monkeypatch.setattr(web.planner, "stop", stop)
        response = connected_client.post(
            "/api/planner/mode",
            json={"target_mode": "classic", "restore_calendar": True},
        )
        assert response.status_code == 409
        assert response.json()["detail"]["failed_step"] == "backup"
        assert cfg["enabled"] is True
        assert stop_calls == []

    def test_schedule_reports_classic_and_smart_ownership(
        self, connected_client, web, monkeypatch
    ):
        state = _mock_schedule(web, [_schedule_task()])
        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": False})
        classic = connected_client.get("/api/schedule").json()
        assert classic["owner"] == "classic"
        assert classic["placeholder"] is False

        state[:] = web.planner_module.placeholder_schedule()
        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        smart = connected_client.get("/api/schedule").json()
        assert smart["owner"] == "smart"
        assert smart["placeholder"] is True

    def test_calendar_backup_and_restore_missing_ids_are_404(
        self, connected_client, web
    ):
        assert connected_client.get("/api/schedule/backup").status_code == 404
        response = connected_client.post(
            "/api/schedule/restore", json={"backup_id": "b-missing"}
        )
        assert response.status_code == 404

    def test_backup_is_all_or_nothing_when_a_task_cannot_be_read(
        self, connected_client, web
    ):
        async def command(name, **kwargs):
            return 1 if name == "GetNumberOfTasks" else None

        web._mower.command.side_effect = command
        web._mower.get_task.return_value = None
        response = connected_client.post("/api/schedule/backup")
        assert response.status_code == 500
        assert connected_client.get("/api/schedule/backup").status_code == 404

    def test_backup_rejects_placeholder_without_existing_recovery(self, connected_client, web):
        _mock_schedule(web, web.planner_module.placeholder_schedule())
        response = connected_client.post("/api/schedule/backup")
        assert response.status_code == 409
        assert "placeholder" in response.json()["detail"]

    def test_set_schedule_blocked_in_planner_mode(self, connected_client, web, monkeypatch):
        monkeypatch.setattr(web, "planner_load_config", lambda: {"enabled": True})
        r = connected_client.post("/api/schedule", json={"tasks": []})
        assert r.status_code == 409

    def test_disconnected_transition_reports_backup_failure(self, client):
        response = client.post("/api/planner/mode", json={"target_mode": "smart"})
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "failed_step": "backup",
            "recoverable": True,
            "backup_id": None,
            "error": "Not connected to any mower",
        }

    def test_set_schedule_classic(self, connected_client, web):
        _mock_schedule(web, [])
        payload = {
            "tasks": [
                {
                    "start_seconds": 36000,
                    "duration_seconds": 7200,
                    "monday": True,
                    "wednesday": True,
                }
            ]
        }
        r = connected_client.post("/api/schedule", json=payload)
        assert r.status_code == 200
        assert r.json()["tasks_set"] == 1
        assert r.json()["verified"] is True
        web._mower.set_schedule.assert_awaited_once()

    def test_set_schedule_reports_verification_failure(
        self, connected_client, web, monkeypatch
    ):
        state = _mock_schedule(web, [])

        async def write_without_effect(tasks):
            return None

        monkeypatch.setattr(web._mower, "set_schedule", write_without_effect)
        response = connected_client.post(
            "/api/schedule",
            json={
                "tasks": [{
                    "start_seconds": 36000,
                    "duration_seconds": 7200,
                    "monday": True,
                }]
            },
        )
        assert response.status_code == 409
        assert response.json()["detail"]["failed_step"] == "verify"
        assert state == []

    def test_get_schedule_empty(self, connected_client):
        body = connected_client.get("/api/schedule").json()
        assert body["task_count"] == 0
        assert body["tasks"] == []


class TestRequestValidation:
    @pytest.mark.parametrize(
        "task",
        [
            {"start_seconds": -1, "duration_seconds": 60, "monday": True},
            {"start_seconds": 60, "duration_seconds": 0, "monday": True},
            {"start_seconds": 60, "duration_seconds": 60},
        ],
    )
    def test_invalid_schedule_task_is_rejected_before_ble(
        self, connected_client, web, task
    ):
        response = connected_client.post("/api/schedule", json={"tasks": [task]})
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], list)
        web._mower.set_schedule.assert_not_awaited()

    @pytest.mark.parametrize(
        "windows",
        [
            [{"day": 0, "start_hour": 12, "end_hour": 10}],
            [
                {"day": 0, "start_hour": 8, "end_hour": 12},
                {"day": 0, "start_hour": 10, "end_hour": 14},
            ],
        ],
    )
    def test_invalid_planner_windows_are_rejected_before_save(
        self, client, windows, monkeypatch, web
    ):
        save_calls = []
        monkeypatch.setattr(web, "planner_save_config", save_calls.append)
        response = client.post(
            "/api/planner/config", json={"available_windows": windows}
        )
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], list)
        assert save_calls == []

    def test_invalid_duration_relationship_is_rejected_before_save(
        self, client, monkeypatch, web
    ):
        save_calls = []
        monkeypatch.setattr(web, "planner_save_config", save_calls.append)
        response = client.post(
            "/api/planner/config",
            json={"min_duration_minutes": 180, "max_duration_minutes": 60},
        )
        assert response.status_code == 422
        assert save_calls == []

    def test_blank_connection_address_is_structured_validation_error(self, client):
        response = client.post("/api/connect", json={"address": "   "})
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], list)


# ─── Statistics ───────────────────────────────────────────────────────────────
class TestStatistics:
    def test_derived_metrics(self, connected_client):
        body = connected_client.get("/api/statistics").json()
        assert body["total_running_hours"] == 100.0
        assert body["number_of_charging_cycles"] == 40
        # cutting_ratio = 300000/360000*100
        assert body["cutting_ratio_pct"] == pytest.approx(83.3, abs=0.1)
        assert body["blade_wear_pct"] == pytest.approx(25.0, abs=0.1)


# ─── Runtime estimate ─────────────────────────────────────────────────────────
class TestRuntimeEstimate:
    def test_learned_cycle_data_includes_observed_searching(self, web, monkeypatch):
        from automower_ble.protocol import MowerActivity

        samples = []
        timestamp = 0
        phases = [
            (MowerActivity.MOWING, 3600, 80, 20),
            (MowerActivity.GOING_HOME, 900, 20, 20),
            (MowerActivity.CHARGING, 1800, 20, 80),
            (MowerActivity.GOING_OUT, 600, 80, 80),
            (MowerActivity.MOWING, 300, 80, 75),
        ]
        for activity, duration_s, start_battery, end_battery in phases:
            for step in range(4):
                fraction = step / 3
                samples.append({
                    "ts": timestamp + duration_s * fraction,
                    "activity": activity.value,
                    "battery": start_battery + (end_battery - start_battery) * fraction,
                })
            timestamp += duration_s

        monkeypatch.setattr(web.store, "recent_samples", lambda _limit: samples)
        cycle_data = web._learned_cycle_data()

        assert cycle_data["avg_search_h"] == pytest.approx(1500 / 3600)
        assert cycle_data["observation_count"] == 1

    @pytest.mark.parametrize("duration", [0, 0.249, 12.001])
    def test_rejects_out_of_range_duration(self, connected_client, duration):
        response = connected_client.get(
            f"/api/runtime_estimate?duration_hours={duration}"
        )
        assert response.status_code == 422
        assert response.json()["detail"] == {
            "field": "duration_hours",
            "min": 0.25,
            "max": 12.0,
        }

    @pytest.mark.parametrize("duration", [0.25, 1.17, 3, 12])
    def test_supported_duration_timeline_sums_exactly(
        self, connected_client, duration
    ):
        response = connected_client.get(
            f"/api/runtime_estimate?duration_hours={duration}"
        )
        assert response.status_code == 200
        projection = response.json()["projection"]
        assert sum(segment["duration_s"] for segment in projection["segments"]) == round(
            duration * 3600
        )

    def test_projection_timeline_matches_duration_and_category_totals(
        self, connected_client
    ):
        body = connected_client.get("/api/runtime_estimate?duration_hours=3").json()
        assert body["data_source"] == "statistics"
        projection = body["projection"]
        assert projection is not None
        segments = projection["segments"]
        assert sum(segment["duration_s"] for segment in segments) == 3 * 3600
        for kind in ("mowing", "charging", "searching"):
            seconds = sum(
                segment["duration_s"]
                for segment in segments
                if segment["kind"] == kind
            )
            assert seconds / 3600 == pytest.approx(
                projection[f"estimated_{kind}_hours"], abs=0.01
            )
        assert any(segment["kind"] == "searching" for segment in segments)
        assert body["cycle"]["avg_search_h_per_cycle"] > 0

    def test_zero_cycle_statistics_are_insufficient_data(
        self, web, connected_client
    ):
        async def command(name, **kwargs):
            if name == "GetAllStatistics":
                return {
                    "totalCuttingTime": 0,
                    "totalChargingTime": 0,
                    "totalSearchingTime": 0,
                    "numberOfChargingCycles": 1,
                }
            return 0 if name == "GetRemainingChargingTime" else None

        web._mower.command.side_effect = command
        body = connected_client.get("/api/runtime_estimate?duration_hours=1").json()
        assert body["data_source"] == "insufficient_data"
        assert body["projection"] is None

    def test_clear_samples(self, connected_client):
        r = connected_client.delete("/api/runtime_samples")
        assert r.status_code == 200
        assert r.json()["sample_count"] == 0


# ─── Planner status and forecast contracts ────────────────────────────────────
class TestPlannerContracts:
    def test_status_exposes_structured_days_and_future_summary(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        now = dt.datetime.now().astimezone()
        start = now + dt.timedelta(days=1, hours=2)
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {
                "enabled": True,
                "available_windows": [{"day": start.weekday(), "start_hour": 9, "end_hour": 16}],
                "adaptive_enabled": True,
                "last_plan_time": None,
                "last_plan_result": "Never run",
            },
        )
        web.planner.last_run = now.isoformat(timespec="seconds")
        web.planner.last_result = "Planned 1 session(s) for next 7 days"
        web.planner.last_timezone = "Europe/Berlin"
        cycle_data = {
            "avg_mow_h": 1.5,
            "avg_search_h": 0.25,
            "avg_chg_h": 0.5,
            "source": "statistics",
            "observation_count": 12,
        }
        phase_projection = {
            "duration_s": 8100,
            "min_partial_s": 1800,
            "source": "statistics",
            "observation_count": 12,
            "segments": [
                {"kind": "mowing", "duration_s": 5400},
                {"kind": "searching", "duration_s": 900},
                {"kind": "charging", "duration_s": 1800},
            ],
        }
        web.planner._cycle_data_used = cycle_data
        web.planner.last_log = [
            {
                "date": start.date().isoformat(),
                "dow_name": start.strftime("%A"),
                "status": "scheduled",
                "decision": "session",
                "detail": {
                    "session_count": 1,
                    "target_s": 5400,
                    "scheduled_window_s": 8100,
                    "scheduled_mowing_s": 5400,
                },
                "reason": "Good — clear sky",
                "task": [{"start_time": start.strftime("%H:%M"), "duration_minutes": 135, "mowing_minutes": 90}],
            },
            {
                "date": now.date().isoformat(),
                "dow_name": now.strftime("%A"),
                "status": "complete",
                "decision": "done",
                "detail": {"mowed_s": 5400, "target_s": 5400},
                "reason": "Daily target met",
                "task": None,
            },
        ]
        web.planner._planned_sessions = [
            {
                "date": start.date().isoformat(),
                "dow_name": start.strftime("%A"),
                "start_dt": start,
                "duration_sec": 8100,
                "mowing_sec": 5400,
                "reason": "Good — clear sky",
                "cycle_data": cycle_data,
                "phase_projection": phase_projection,
            }
        ]

        body = client.get("/api/planner/status").json()
        assert body["state"] == "ok"
        assert body["timezone"] == "Europe/Berlin"
        assert body["source"] == "live"
        assert body["age_s"] >= 0
        assert body["fetched_at"] == now.isoformat(timespec="seconds")
        assert body["summary"]["session_count"] == 1
        assert body["summary"]["window_s"] == 8100
        assert body["summary"]["cutting_s"] == 5400
        assert body["summary"]["next_start_at"] == start.isoformat()
        assert body["cycle_data"] == cycle_data

        day = next(day for day in body["days"] if day["decision"] == "session")
        assert day["date"] == start.date().isoformat()
        assert day["detail"]["scheduled_mowing_s"] == 5400
        assert day["sessions"] == [
            {
                "start_at": start.isoformat(),
                "end_at": (start + dt.timedelta(seconds=8100)).isoformat(),
                "window_s": 8100,
                "mowing_s": 5400,
                "reason": "Good — clear sky",
                "cycle_data": cycle_data,
                "phase_projection": phase_projection,
            }
        ]
        assert body["days"][1]["decision"] == "done"
        assert body["days"][1]["sessions"] == []

    def test_status_upgrades_legacy_log_fields_and_marks_persisted_plan_cached(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        fetched_at = dt.datetime.now().astimezone() - dt.timedelta(hours=7)
        date = dt.date.today().isoformat()
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {
                "enabled": True,
                "available_windows": [{}],
                "last_plan_time": fetched_at.isoformat(),
                "last_plan_result": "Planned 1 session(s) for next 7 days",
            },
        )
        web.planner.last_run = None
        web.planner.last_result = "Never run"
        web.planner.last_log = [
            {
                "date": date,
                "dow_name": dt.date.today().strftime("%A"),
                "status": "scheduled",
                "reason": "Legacy success",
                "task": [{"start_time": "10:00", "duration_minutes": 60}],
            }
        ]

        body = client.get("/api/planner/status").json()
        assert body["state"] == "ok"
        assert body["last_result"] == "Planned 1 session(s) for next 7 days"
        assert body["source"] == "cached"
        assert body["age_s"] >= 7 * 3600 - 5
        assert body["days"][0]["decision"] == "session"
        assert body["days"][0]["detail"] == {}
        assert body["last_log"][0]["status"] == "scheduled"
        assert "decision" in body["last_log"][0]

    def test_status_keeps_history_but_hides_plan_when_classic_mode_is_active(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        now = dt.datetime.now().astimezone()
        old_date = (now.date() - dt.timedelta(days=27)).isoformat()
        start = now + dt.timedelta(days=1)
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {"enabled": False, "winter_mode": False},
        )
        web.planner.last_run = None
        web.planner.last_result = "Never run"
        web.planner.last_log = [
            {
                "date": old_date,
                "dow_name": "Thursday",
                "status": "scheduled",
                "reason": "A previous Smart plan",
                "task": [{"start_time": "10:00", "duration_minutes": 60}],
            }
        ]
        web.planner._planned_sessions = [
            {
                "date": start.date().isoformat(),
                "dow_name": start.strftime("%A"),
                "start_dt": start,
                "duration_sec": 3600,
                "mowing_sec": 3600,
                "reason": "A persisted future Smart session",
            }
        ]
        web.planner._active_session = None

        body = client.get("/api/planner/status").json()

        assert body["enabled"] is False
        assert body["days"] == []
        assert body["summary"]["session_count"] == 0
        assert body["planned_sessions"] == []
        assert body["last_log"][0]["date"] == old_date

    def test_invalid_setup_has_distinct_state(self, web, client, monkeypatch):
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {
                "enabled": True,
                "available_windows": [],
                "last_plan_time": None,
                "last_plan_result": "Never run",
            },
        )
        body = client.get("/api/planner/status").json()
        assert body["state"] == "invalid_setup"

    def test_forecast_freshness_survives_a_failed_refresh(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        fetched_at = dt.datetime.now().astimezone() - dt.timedelta(minutes=20)
        web.planner.last_forecast = [{"dt": fetched_at.isoformat(), "temp_c": 12.0}]
        web.planner.last_daily = {dt.date.today().isoformat(): {"temp_max_c": 15.0}}
        web.planner.last_growth = {"backlog_h": 1.5, "trigger_h": 2.3}
        web.planner.last_forecast_at = fetched_at.isoformat(timespec="seconds")
        web.planner.last_forecast_error = "offline"
        web.planner.last_timezone = "Europe/Berlin"

        body = client.get("/api/planner/forecast").json()
        assert body["source"] == "cached"
        assert body["fetched_at"] == fetched_at.isoformat(timespec="seconds")
        assert body["age_s"] >= 1200 - 5
        assert body["timezone"] == "Europe/Berlin"
        assert body["error"] == "offline"
        assert body["forecast"]

    def test_demo_forecast_source_is_backend_owned(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        monkeypatch.setattr(web, "_demo", True)
        fetched_at = dt.datetime.now().astimezone()
        web.planner.last_forecast = [{"dt": fetched_at.isoformat()}]
        web.planner.last_forecast_at = fetched_at.isoformat(timespec="seconds")
        assert client.get("/api/planner/forecast").json()["source"] == "demo"

    def test_forecast_endpoint_refreshes_cache_without_smart_planning(
        self, web, client, monkeypatch
    ):
        import datetime as dt

        monkeypatch.setattr(web, "_demo", False)
        monkeypatch.setattr(
            web,
            "planner_load_config",
            lambda: {
                "enabled": False,
                "location_lat": 52.0,
                "location_lon": 4.0,
            },
        )
        monkeypatch.setattr(web, "_forecast_refresh_attempt_at", None)
        web.planner.last_forecast = []
        web.planner.last_daily = {}
        web.planner.last_forecast_at = None
        web.planner.last_forecast_error = None
        calls = []
        forecast_time = (dt.datetime.now() + dt.timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )
        response_data = {
            "hourly": {
                "time": [forecast_time.isoformat(timespec="minutes")],
                "temperature_2m": [8.5],
                "precipitation": [0.2],
                "windspeed_10m": [2.0],
                "weathercode": [1],
            },
            "daily": {},
            "timezone": "Europe/Berlin",
            "utc_offset_seconds": 3600,
        }

        async def fake_fetch_forecast(latitude, longitude):
            calls.append((latitude, longitude))
            return response_data

        monkeypatch.setattr(web.planner_module, "fetch_forecast", fake_fetch_forecast)

        body = client.get("/api/planner/forecast").json()

        assert calls == [(52.0, 4.0)]
        assert body["source"] == "live"
        assert body["forecast"][0]["temp_c"] == 8.5
        assert body["timezone"] == "Europe/Berlin"
        assert client.get("/api/planner/forecast").json()["forecast"] == body["forecast"]
        assert calls == [(52.0, 4.0)]


# ─── GPS location and lawn coverage ───────────────────────────────────────────
class TestGpsCoverage:
    @staticmethod
    def _post_fix(client, ts, lat, lon, **kw):
        return client.post("/api/gps/update",
                           json={"ts": ts, "lat": lat, "lon": lon, **kw})

    def test_empty_track(self, client):
        body = client.get("/api/gps/track").json()
        assert body["current"] is None
        assert body["track"] == []

    def test_update_and_read_back(self, client):
        r = self._post_fix(client, T0, 52.52, 13.405, accuracy_m=1.5)
        assert r.status_code == 200
        assert r.json()["track_length"] == 1

        body = client.get("/api/gps/track?session=all").json()
        assert body["current"]["lat"] == 52.52
        assert body["current"]["accuracy_m"] == 1.5

    def test_mowing_fix_creates_a_session(self, client):
        self._post_fix(client, T0, 52.52, 13.405, mowing=True)
        sessions = client.get("/api/sessions?with_coverage=true").json()["sessions"]
        assert len(sessions) == 1
        assert sessions[0]["active"] is True

    def test_coverage_grid(self, client):
        for i in range(4):
            self._post_fix(client, T0 + i * 10,
                           52.5200 + i * 0.000045, 13.4050, mowing=True)

        body = client.get("/api/gps/coverage?session=live&cell_m=1").json()
        assert len(body["cells"]) == 3
        assert body["covered_m2"] == 3.0
        assert body["bounds"] is not None
        assert all(0.0 <= c["w"] <= 1.0 for c in body["cells"])

    def test_coverage_reports_cell_size_in_degrees(self, client):
        """The map needs this to draw true-to-scale cells instead of blobs."""
        for i in range(2):
            self._post_fix(client, T0 + i * 10,
                           52.5200 + i * 0.000045, 13.4050, mowing=True)
        body = client.get("/api/gps/coverage?session=live&cell_m=1").json()
        d_lat, d_lon = body["cell_deg"]
        assert d_lat == pytest.approx(1 / 111320.0, rel=1e-6)
        assert d_lon > d_lat        # a degree of longitude is shorter this far north

    def test_coverage_cell_size_is_validated(self, client):
        assert client.get("/api/gps/coverage?cell_m=0").status_code == 422
        assert client.get("/api/gps/coverage?cell_m=100").status_code == 422

    def test_coverage_rejects_bad_session(self, client):
        assert client.get("/api/gps/coverage?session=nope").status_code == 422

    def test_coverage_is_empty_without_fixes(self, client):
        body = client.get("/api/gps/coverage").json()
        assert body["cells"] == []
        assert body["covered_m2"] == 0.0

    def test_clear_track(self, client):
        self._post_fix(client, T0, 52.52, 13.405, mowing=True)
        r = client.delete("/api/gps/track?session=all")
        assert r.status_code == 200
        assert r.json()["track_length"] == 0

    def test_delete_unknown_session(self, client):
        assert client.delete("/api/sessions/999").status_code == 404

    def test_delete_session(self, client):
        self._post_fix(client, T0, 52.52, 13.405, mowing=True)
        sid = client.get("/api/sessions").json()["sessions"][0]["id"]
        assert client.delete(f"/api/sessions/{sid}").status_code == 200
        assert client.get("/api/sessions").json()["sessions"] == []


# ─── Session history ───────────────────────────────────────────────────
class TestSessionHistory:
    MOW = int(MowerActivity.MOWING)
    CHARGING = int(MowerActivity.CHARGING)

    @staticmethod
    def _tick(isolated_store, ts, activity, battery):
        isolated_store.record_sample(ts, battery, activity, activity == int(MowerActivity.CHARGING))

    def test_empty_history(self, client):
        assert client.get("/api/sessions").json()["sessions"] == []

    def test_list_reports_rollups_and_truthful_segments(self, client, isolated_store):
        t0 = T0
        for i, batt in enumerate([90, 80, 70]):
            self._tick(isolated_store, t0 + i * 60, self.MOW, batt)
        self._tick(isolated_store, t0 + 180, self.CHARGING, 65)

        s = client.get("/api/sessions").json()["sessions"][0]
        assert s["mow_min"] == 2
        assert s["mowing_s"] == 120
        assert s["charging_s"] == 60
        assert s["searching_s"] == 0
        assert s["elapsed_s"] == 180
        assert s["record_state"] == "live"
        assert [segment["kind"] for segment in s["segments"]] == [
            "mowing",
            "charging",
        ]
        assert s["segments"][0]["start"].endswith("+00:00") or "+" in s["segments"][0]["start"]
        assert s["battery_start"] == 90
        assert s["battery_min"] == 65
        assert s["active"] is True

    def test_imported_session_does_not_fabricate_segments_or_elapsed(
        self, client, isolated_store
    ):
        isolated_store.record_mowing_day(dt.date.today(), 900)
        session = client.get("/api/sessions").json()["sessions"][0]
        assert session["record_state"] == "imported"
        assert session["mowing_s"] == 900
        assert session["charging_s"] == 0
        assert session["searching_s"] == 0
        assert session["elapsed_s"] is None
        assert session["segments"] == []

    def test_pre_segment_session_is_incomplete(self, client, isolated_store):
        sid = isolated_store.open_session(T0, battery=80)
        isolated_store.close_session(sid, T0 + 60, end_reason="interrupted")
        session = client.get("/api/sessions").json()["sessions"][0]
        assert session["record_state"] == "incomplete"
        assert session["elapsed_s"] is None
        assert session["segments"] == []

    def test_complete_session_has_matching_list_and_detail_totals(
        self, client, isolated_store
    ):
        t0 = T0
        self._tick(isolated_store, t0, self.MOW, 90)
        self._tick(isolated_store, t0 + 60, self.MOW, 85)
        self._tick(isolated_store, t0 + 120, self.CHARGING, 80)
        sid = isolated_store.latest_session_id()
        isolated_store.close_session(sid, t0 + 120, end_reason="manual", battery_end=80)

        list_summary = client.get("/api/sessions").json()["sessions"][0]
        detail_summary = client.get(f"/api/sessions/{sid}").json()["session"]
        assert detail_summary == list_summary
        assert detail_summary["record_state"] == "complete"
        assert detail_summary["mowing_s"] == 60
        assert detail_summary["charging_s"] == 60
        assert detail_summary["elapsed_s"] == 120
        assert detail_summary["end_reason"] == "manual"

    def test_gps_only_record_marks_unobserved_categories_unavailable(
        self, client, isolated_store
    ):
        isolated_store.record_fix(T0, 52.52, 13.405, mowing=True)
        isolated_store.record_fix(T0 + 10, 52.52, 13.405, mowing=True)
        session = client.get("/api/sessions").json()["sessions"][0]
        assert session["source"] == "gps"
        assert session["record_state"] == "live"
        assert session["mowing_s"] == 10
        assert session["charging_s"] is None
        assert session["searching_s"] is None
        assert session["elapsed_s"] == 10
        assert len(session["segments"]) == 1
        assert session["segments"][0]["source"] == "gps"

    def test_detail_returns_samples_events_and_segments(self, client, isolated_store):
        t0 = T0
        self._tick(isolated_store, t0, self.MOW, 90)
        self._tick(isolated_store, t0 + 60, self.MOW, 85)
        self._tick(isolated_store, t0 + 120, self.CHARGING, 80)

        sid = client.get("/api/sessions").json()["sessions"][0]["id"]
        body = client.get(f"/api/sessions/{sid}").json()

        assert body["session"]["id"] == sid
        assert [s["battery"] for s in body["samples"]] == [90, 85, 80]
        assert body["samples"][0]["activity_name"] == "MOWING"
        assert [segment["kind"] for segment in body["session"]["segments"]] == [
            "mowing",
            "charging",
        ]
        # Only transitions become events, not every sample.
        kinds = [(e["kind"], e["detail"]) for e in body["events"]]
        assert kinds == [("activity", "MOWING"), ("activity", "CHARGING")]

    def test_detail_includes_the_plan_that_caused_the_session(self, client, isolated_store):
        t0 = T0
        isolated_store.record_plan(t0, 3600, reason="grass is due", dispatched_ts=t0 - 300)
        self._tick(isolated_store, t0, self.MOW, 90)

        sid = client.get("/api/sessions").json()["sessions"][0]["id"]
        body = client.get(f"/api/sessions/{sid}").json()
        assert body["plan"]["reason"] == "grass is due"

    def test_detail_404_for_unknown_session(self, client):
        assert client.get("/api/sessions/999").status_code == 404


# ─── Auth ─────────────────────────────────────────────────────────────────────
class TestAuth:
    @pytest.fixture
    def secured(self, web):
        web._auth_hash = bcrypt.hashpw(b"hunter2", bcrypt.gensalt())
        return TestClient(web.app)

    def test_api_requires_auth(self, secured):
        # follow_redirects off so the 401 from middleware is observed directly.
        r = secured.get("/api/connection")
        assert r.status_code == 401

    def test_page_redirects_to_login(self, secured):
        r = secured.get("/", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"] == "/login"

    def test_login_wrong_password(self, secured):
        r = secured.post("/login", data={"password": "nope"}, follow_redirects=False)
        assert r.status_code == 401
        assert "Incorrect password" in r.text

    def test_login_success_sets_cookie(self, web, secured):
        r = secured.post("/login", data={"password": "hunter2"}, follow_redirects=False)
        assert r.status_code == 302
        assert web._SESSION_COOKIE in r.cookies

    def test_login_rate_limited(self, web, secured):
        # Exhaust the limiter then assert the next attempt is throttled.
        web._login_attempts.clear()
        for _ in range(web._LOGIN_MAX_ATTEMPTS):
            secured.post("/login", data={"password": "x"}, follow_redirects=False)
        r = secured.post("/login", data={"password": "x"}, follow_redirects=False)
        assert r.status_code == 429


# ─── HTML page rendering (smoke) ──────────────────────────────────────────────
class TestPagesRender:
    def test_index_renders_new_gui(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "Sir Schnittalot" in r.text
        assert 'aria-label="Main navigation"' in r.text
        assert "/gui-assets/gui.js" in r.text

    def test_legacy_ui_remains_available(self, client):
        r = client.get("/legacy")
        assert r.status_code == 200
        assert 'id="nav-conn-badge"' in r.text

    def test_static_mount_exposes_assets_not_repository_files(self, client):
        assert client.get("/static/logo.png").status_code == 200
        assert client.get("/static/planner_config.json").status_code == 404
        assert client.get("/static/web_app.py").status_code == 404

    def test_login_page_renders(self, web):
        web._auth_hash = bcrypt.hashpw(b"pw", bcrypt.gensalt())
        c = TestClient(web.app)
        r = c.get("/login")
        assert r.status_code == 200
        assert "Sign in to continue" in r.text


# ─── Winter mode ──────────────────────────────────────────────────────────────
def _md(offset_days):
    import datetime as dt

    return (dt.date.today() + dt.timedelta(days=offset_days)).strftime("%m-%d")


# A season that contains today / does not contain today.
IN_SEASON = {"winter_earliest_md": _md(-1), "winter_exit_earliest_md": _md(2)}
OFF_SEASON = {"winter_earliest_md": _md(1), "winter_exit_earliest_md": _md(2)}


@pytest.fixture
def winter(web, monkeypatch):
    """In-memory planner config and a fake forecast; nothing touches the disk or network."""
    import datetime as dt

    from tests.test_growth import _winter_case

    store = {"enabled": False, "watchdog_enabled": False, **IN_SEASON}
    monkeypatch.setattr(web, "planner_load_config", lambda: dict(store))
    monkeypatch.setattr(web, "planner_save_config", lambda cfg: store.update(cfg))
    monkeypatch.setattr(web, "_winter_inputs", None)
    monkeypatch.setattr(web, "_winter_error", None)

    class Env:
        cfg = store
        calls = 0

        def forecast(self, past_t, future_t, future_min=None, backlog_sec=0.0):
            today = dt.date.today().isoformat()
            daily, g = _winter_case(today, past_t, future_t, future_min)

            async def fetch(_cfg):
                self.calls += 1
                return {
                    "growth": g,
                    "daily": daily,
                    "backlog_sec": backlog_sec,
                    "session_sec": 3 * 3600,
                    "checked_at": "now",
                }

            monkeypatch.setattr(web, "fetch_winter_inputs", fetch)

    return Env()


class TestWinterMode:
    def test_no_advice_in_mild_weather(self, winter, client):
        winter.forecast(past_t=16.0, future_t=16.0, future_min=5.0)
        body = client.get("/api/winter/advice").json()
        assert body["winter_mode"] is False
        assert body["advice"] is None

    def test_advises_entering_when_lawn_is_dormant(self, winter, client):
        winter.forecast(past_t=2.0, future_t=0.0)
        body = client.get("/api/winter/advice").json()
        assert body["advice"] == "enter"
        assert body["reason"]
        assert body["metrics"]["frost_days"] >= 3

    def test_forecast_failure_is_reported_not_raised(self, winter, client, web, monkeypatch):
        async def fail(_cfg):
            raise RuntimeError("offline")

        monkeypatch.setattr(web, "fetch_winter_inputs", fail)
        body = client.get("/api/winter/advice").json()
        assert body["advice"] is None
        assert body["error"] == "offline"

    def test_start_sets_flags_and_clears_sessions(self, winter, client, web):
        winter.forecast(past_t=2.0, future_t=0.0)
        web.planner._planned_sessions = [{"start_dt": None, "duration_sec": 60}]
        body = client.post("/api/winter/start").json()
        assert body["winter_mode"] is True
        assert body["since"]
        assert winter.cfg["winter_mode"] is True
        assert web.planner._planned_sessions == []
        # Already in winter mode: the entering advice no longer applies.
        assert body["advice"] is None

    def test_end_clears_flags(self, winter, client):
        winter.forecast(past_t=12.0, future_t=14.0, future_min=6.0)
        winter.cfg.update(winter_mode=True, winter_since="2026-11-15", **OFF_SEASON)
        body = client.post("/api/winter/end").json()
        assert body["winter_mode"] is False
        assert body["since"] is None
        assert winter.cfg["winter_mode"] is False

    def test_advises_ending_in_spring(self, winter, client):
        winter.forecast(past_t=12.0, future_t=14.0, future_min=6.0, backlog_sec=7200)
        winter.cfg.update(winter_mode=True, winter_since="2026-11-15", **OFF_SEASON)
        body = client.get("/api/winter/advice").json()
        assert body["advice"] == "exit"
        assert "2.0 h" in body["reason"]

    def test_snooze_hides_advice(self, winter, client):
        winter.forecast(past_t=2.0, future_t=0.0)
        assert client.get("/api/winter/advice").json()["advice"] == "enter"
        body = client.post("/api/winter/snooze").json()
        assert body["advice"] is None
        assert body["snoozed_until"] == winter.cfg["winter_snooze_until"]

    def test_starting_clears_a_snooze(self, winter, client):
        winter.forecast(past_t=2.0, future_t=0.0)
        client.post("/api/winter/snooze")
        client.post("/api/winter/start")
        assert winter.cfg["winter_snooze_until"] is None

    def test_status_shows_winter_context(self, winter, connected_client):
        winter.cfg.update(winter_mode=True, winter_since="2026-11-15")
        body = connected_client.get("/api/status").json()
        assert body["smart_context"] == "Winter mode since 2026-11-15"

    def test_config_save_preserves_winter_state(self, winter, client):
        winter.cfg.update(winter_mode=True, winter_since="2026-11-15", winter_snooze_until=None)
        r = client.post(
            "/api/planner/config",
            json={"enabled": False, "winter_earliest_md": "11-01", "winter_exit_earliest_md": "04-01"},
        )
        assert r.status_code == 200
        assert winter.cfg["winter_mode"] is True
        assert winter.cfg["winter_since"] == "2026-11-15"
        assert winter.cfg["winter_earliest_md"] == "11-01"

    @pytest.mark.parametrize("bad", ["13-01", "1-1", "10/01", "10-32"])
    def test_config_rejects_invalid_season_dates(self, winter, client, bad):
        r = client.post("/api/planner/config", json={"winter_earliest_md": bad})
        assert r.status_code == 422
