"""
Unit tests for the planner's pure logic (planner.py).

These cover the core use cases of the smart scheduler: time windows, mowing
interval enforcement, weather gating, cycle-aware window sizing and the mow
history round-trip — all without network or Bluetooth access.
"""

import datetime as dt

import pytest

import planner
import store
from planner import (
    plan_schedule,
    parse_forecast,
    _effective_window_sec,
    _mowing_seconds_in_window,
    _project_cycle_phases,
    _snap_to_cycle_boundary,
    record_mowing_day,
    get_mow_sec_today,
    get_last_mow_date,
)


# ─── Isolate file-backed state ────────────────────────────────────────────────
@pytest.fixture
def tmp_history(isolated_store):
    """Mow history is a projection of the per-test session store."""
    return isolated_store


# ─── Helpers ──────────────────────────────────────────────────────────────────
def _all_day_windows(start=8, end=20):
    return [{"day": d, "start_hour": start, "end_hour": end} for d in range(7)]


def _cfg(**over):
    cfg = {
        "available_windows": _all_day_windows(),
        "target_hours_per_day": 2.0,
        "min_duration_minutes": 30,
        "max_duration_minutes": 180,
        "mowing_interval_days": 1,
        "max_wind_speed_ms": 10.0,
        "max_rain_mm_h": 0.5,
        "min_temp_celsius": 5.0,
    }
    cfg.update(over)
    return cfg


def _good_forecast(days=7):
    """Hourly periods with mow-friendly weather for the next *days* days."""
    periods = []
    base = dt.datetime.combine(dt.date.today(), dt.time(0, 0))
    for d in range(days):
        for h in range(24):
            periods.append(
                {
                    "dt": base + dt.timedelta(days=d, hours=h),
                    "rain_mm": 0.0,
                    "temp_c": 18.0,
                    "wind_ms": 2.0,
                    "description": "clear sky",
                    "icon": "0",
                    "dew_point_c": 8.0,
                    "humidity_pct": 50.0,
                }
            )
    return periods


# ─── plan_schedule ────────────────────────────────────────────────────────────
class TestPlanSchedule:
    def test_placeholder_requires_all_day_flags_to_match(self):
        placeholder = planner.placeholder_schedule()[0]
        assert planner.is_placeholder_schedule([placeholder])
        placeholder.on_tuesday = True
        assert not planner.is_placeholder_schedule([placeholder])
        assert planner.schedules_match(
            planner.placeholder_schedule(), planner.placeholder_schedule()
        )

    def test_no_windows_schedules_nothing(self):
        sessions, log = plan_schedule(_cfg(available_windows=[]), _good_forecast())
        assert sessions == []
        assert all(entry["status"] == "no_window" for entry in log)

    def test_good_weather_produces_sessions(self):
        sessions, _ = plan_schedule(_cfg(), _good_forecast())
        assert len(sessions) >= 1
        for s in sessions:
            assert s["duration_sec"] > 0
            assert isinstance(s["start_dt"], dt.datetime)

    def test_interval_blocks_consecutive_days(self):
        # Mowed today, interval 2 → tomorrow must be blocked by interval.
        sessions, log = plan_schedule(
            _cfg(mowing_interval_days=2),
            _good_forecast(),
            seeded_last_mow_date=dt.date.today(),
        )
        tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        entry = next(e for e in log if e["date"] == tomorrow)
        assert entry["status"] == "interval"

    def test_rain_blocks_window(self):
        rainy = _good_forecast()
        for p in rainy:
            p["rain_mm"] = 5.0  # well above max_rain_mm_h
        sessions, log = plan_schedule(_cfg(), rainy)
        assert sessions == []
        assert any(e["status"] == "weather" for e in log)

    def test_cold_blocks_window(self):
        cold = _good_forecast()
        for p in cold:
            p["temp_c"] = -2.0  # below min_temp_celsius
        sessions, _ = plan_schedule(_cfg(), cold)
        assert sessions == []

    def test_high_wind_blocks_window(self):
        windy = _good_forecast()
        for p in windy:
            p["wind_ms"] = 25.0  # above max_wind_speed_ms
        sessions, _ = plan_schedule(_cfg(), windy)
        assert sessions == []

    def test_today_session_never_starts_in_the_past(self):
        # A same-day (re)plan must schedule today's session from now onward,
        # never at a window-start hour that has already passed.
        now = dt.datetime.now()
        sessions, _ = plan_schedule(_cfg(), _good_forecast())
        today = dt.date.today().isoformat()
        for s in sessions:
            if s["date"] == today:
                assert s["start_dt"] >= now.replace(microsecond=0) - dt.timedelta(seconds=1)

    def test_already_mowed_today_marks_complete(self):
        sessions, log = plan_schedule(
            _cfg(target_hours_per_day=1.0, mowing_interval_days=2),
            _good_forecast(),
            already_mowed_today_sec=3600,  # full target already mowed
        )
        today = dt.date.today().isoformat()
        entry = next(e for e in log if e["date"] == today)
        assert entry["status"] == "complete"
        assert entry["decision"] == "done"
        assert entry["detail"]["mowed_s"] == 3600
        assert entry["detail"]["target_s"] == 3600

    def test_structured_decisions_keep_measured_weather_values(self):
        cold = _good_forecast()
        for period in cold:
            period["temp_c"] = -2.0
        _, cold_log = plan_schedule(_cfg(), cold)
        cold_entry = next(entry for entry in cold_log if entry["status"] == "weather")
        assert cold_entry["decision"] == "cold"
        assert cold_entry["detail"]["temp_c"] == -2.0
        assert cold_entry["detail"]["min_temp_c"] == 5.0

        rainy = _good_forecast()
        for period in rainy:
            period["rain_mm"] = 5.0
        _, rain_log = plan_schedule(_cfg(), rainy)
        rain_entry = next(entry for entry in rain_log if entry["status"] == "weather")
        assert rain_entry["decision"] == "rain"
        assert rain_entry["detail"]["rain_mm"] == 5.0
        assert rain_entry["detail"]["max_rain_mm_h"] == 0.5

    def test_weather_failure_includes_timestamped_hourly_details(self):
        target_day = dt.date.today() + dt.timedelta(days=1)
        forecast = _good_forecast()
        weather = [(8, 0.6, 3.9), (9, 0.9, 4.1), (10, 1.2, 4.5)]
        expected_failures = []
        for hour, rain, temperature in weather:
            timestamp = dt.datetime.combine(target_day, dt.time(hour))
            period = next(p for p in forecast if p["dt"] == timestamp)
            period["rain_mm"] = rain
            period["temp_c"] = temperature
            expected_failures.append({
                "at": timestamp.isoformat(),
                "rain_mm": rain,
                "temp_c": temperature,
            })

        _, log = plan_schedule(
            _cfg(available_windows=[{
                "day": target_day.weekday(),
                "start_hour": 8,
                "end_hour": 11,
            }]),
            forecast,
        )

        entry = next(item for item in log if item["date"] == target_day.isoformat())
        assert entry["reason"] == "Weather unsuitable for mowing"
        assert entry["detail"]["temp_c"] == 3.9
        assert entry["detail"]["rain_mm"] == 1.2
        assert entry["detail"]["weather_failures"] == expected_failures

    def test_structured_decisions_cover_windows_and_intervals(self):
        _, no_window_log = plan_schedule(
            _cfg(available_windows=[]), _good_forecast()
        )
        assert all(entry["decision"] == "no_window" for entry in no_window_log)
        assert all(entry["detail"]["available_windows"] == 0 for entry in no_window_log)

        _, interval_log = plan_schedule(
            _cfg(mowing_interval_days=2),
            _good_forecast(),
            seeded_last_mow_date=dt.date.today(),
        )
        tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        interval = next(entry for entry in interval_log if entry["date"] == tomorrow)
        assert interval["decision"] == "interval"
        assert interval["detail"]["min_interval_days"] == 2
        assert interval["detail"]["last_mow_date"] == dt.date.today().isoformat()

    def test_scheduled_decisions_expose_sessions_and_target_detail(self):
        _, log = plan_schedule(_cfg(), _good_forecast())
        scheduled = [entry for entry in log if entry["status"] == "scheduled"]
        assert scheduled
        assert all(entry["decision"] == "session" for entry in scheduled)
        assert all(entry["detail"]["session_count"] == len(entry["task"]) for entry in scheduled)
        assert all(entry["detail"]["target_s"] > 0 for entry in scheduled)

    def test_structured_plan_log_survives_persistence(self, tmp_path, monkeypatch):
        _, log = plan_schedule(_cfg(available_windows=[]), _good_forecast())
        monkeypatch.setattr(planner, "PLAN_LOG_PATH", tmp_path / "plan_log.json")
        planner.save_plan_log(log)
        loaded = planner.load_plan_log()
        assert loaded == log
        assert all(entry["decision"] == "no_window" for entry in loaded)
        assert all(entry["detail"]["available_windows"] == 0 for entry in loaded)


# ─── Cycle-aware sizing ───────────────────────────────────────────────────────
class TestCycleMath:
    def test_effective_window_inflates_for_charging(self):
        # 2 h mowing, 1 h mow per cycle, 0.5 h charge per cycle.
        win = _effective_window_sec(
            target_mow_sec=2 * 3600, mow_sec=3600, chg_sec=1800
        )
        # 2 full mow segments + 1 charge between = 2h + 0.5h = 2.5h
        assert win == pytest.approx(2.5 * 3600, abs=60)

    def test_effective_window_no_data_returns_target(self):
        assert _effective_window_sec(7200, 0, 0) == 7200

    def test_effective_window_accounts_for_search_between_mow_cycles(self):
        window = _effective_window_sec(
            target_mow_sec=2 * 3600,
            mow_sec=3600,
            chg_sec=1800,
            search_sec=900,
        )
        assert window == 2 * 3600 + 1800 + 900
        assert _mowing_seconds_in_window(window, 3600, 1800, 900) == 2 * 3600

    def test_snap_keeps_short_single_segment(self):
        # Window shorter than one full cycle is returned unchanged.
        assert _snap_to_cycle_boundary(1800, 3600, 1800, 1800) == 1800

    def test_snap_trims_tiny_tail(self):
        # mow 1h, charge 0.5h. Session 1h40m → tail of 10m after a charge is
        # shorter than the 30m min partial → snap back to end of charge (1.5h).
        snapped = _snap_to_cycle_boundary(
            int(1.6667 * 3600), 3600, 1800, 30 * 60
        )
        assert snapped == pytest.approx(1.5 * 3600, abs=60)

    def test_search_aware_snap_and_phase_projection_trim_short_mow_tail(self):
        cycle_data = {
            "avg_mow_h": 1.0,
            "avg_search_h": 0.25,
            "avg_chg_h": 0.5,
            "source": "samples",
            "observation_count": 3,
        }
        session_sec = 3600 + 900 + 1800 + 600
        snapped = _snap_to_cycle_boundary(
            session_sec, 3600, 1800, 1800, search_sec=900
        )
        projection = _project_cycle_phases(session_sec, cycle_data)

        assert snapped == 3600 + 900 + 1800
        assert projection["duration_s"] == snapped
        assert projection["source"] == "samples"
        assert projection["observation_count"] == 3
        assert projection["segments"] == [
            {"kind": "mowing", "duration_s": 3600},
            {"kind": "searching", "duration_s": 900},
            {"kind": "charging", "duration_s": 1800},
        ]

    def test_cycle_plan_sizes_window_and_projection_with_search_time(self):
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        config = _cfg(
            available_windows=[{
                "day": tomorrow.weekday(),
                "start_hour": 8,
                "end_hour": 20,
            }],
            max_duration_minutes=180,
        )
        sessions, _ = plan_schedule(
            config,
            _good_forecast(),
            cycle_data={
                "avg_mow_h": 1.0,
                "avg_search_h": 0.25,
                "avg_chg_h": 0.5,
                "source": "statistics",
            },
        )

        assert sessions
        session = sessions[0]
        assert session["duration_sec"] == 2 * 3600 + 1800 + 900
        assert session["mowing_sec"] == 2 * 3600
        assert session["phase_projection"]["segments"] == [
            {"kind": "mowing", "duration_s": 3600},
            {"kind": "searching", "duration_s": 900},
            {"kind": "charging", "duration_s": 1800},
            {"kind": "mowing", "duration_s": 3600},
        ]

    def test_cycle_plan_separates_window_and_cutting_seconds(self):
        sessions, log = plan_schedule(
            _cfg(max_duration_minutes=180),
            _good_forecast(),
            cycle_data={"avg_mow_h": 1.0, "avg_chg_h": 0.5},
        )
        assert sessions
        assert any(s["duration_sec"] > s["mowing_sec"] for s in sessions)
        for entry in (entry for entry in log if entry["decision"] == "session"):
            assert entry["detail"]["scheduled_window_s"] >= entry["detail"]["scheduled_mowing_s"]


# ─── parse_forecast ───────────────────────────────────────────────────────────
class TestParseForecast:
    def test_parses_open_meteo_payload(self):
        data = {
            "utc_offset_seconds": 7200,
            "hourly": {
                "time": ["2026-06-25T08:00", "2026-06-25T09:00"],
                "temperature_2m": [15.0, 17.0],
                "precipitation": [0.0, 0.2],
                "windspeed_10m": [3.0, 4.0],
                "weathercode": [0, 61],
                "dew_point_2m": [9.0, 10.0],
                "relative_humidity_2m": [55, 60],
            },
        }
        periods = parse_forecast(data)
        assert len(periods) == 2
        assert periods[0]["temp_c"] == 15.0
        assert periods[0]["description"] == "clear sky"
        assert periods[1]["description"] == "light rain"
        assert periods[0]["dt"].utcoffset() == dt.timedelta(hours=2)

    def test_handles_missing_fields(self):
        periods = parse_forecast({"hourly": {"time": ["2026-06-25T08:00"]}})
        assert len(periods) == 1
        assert periods[0]["temp_c"] == 20.0  # default
        assert periods[0]["rain_mm"] == 0.0


# ─── Planner runtime freshness ────────────────────────────────────────────────
class TestPlannerRuntimeFreshness:
    async def test_statistics_cycle_data_includes_searching(self, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        config = {
            **planner.DEFAULT_CONFIG,
            "available_windows": _all_day_windows(),
        }
        monkeypatch.setattr(planner, "load_config", lambda: dict(config))
        monkeypatch.setattr(planner, "save_config", lambda *_a, **_k: None)
        monkeypatch.setattr(planner, "save_plan_log", lambda *_a, **_k: None)
        monkeypatch.setattr(planner, "save_planned_sessions", lambda *_a, **_k: None)
        monkeypatch.setattr(
            planner,
            "fetch_forecast",
            AsyncMock(return_value={"timezone": "UTC", "hourly": {}, "daily": {}}),
        )

        stats = {
            "numberOfChargingCycles": 3,
            "totalCuttingTime": 6 * 3600,
            "totalSearchingTime": 90 * 60,
            "totalChargingTime": 3 * 3600,
        }
        mower = MagicMock()
        mower.is_connected.return_value = True
        mower.command = AsyncMock(return_value=stats)
        agent = planner.PlannerAgent()
        agent.set_mower_provider(lambda: mower)
        agent._install_placeholder_if_needed = AsyncMock()

        await agent.run_once()

        assert agent._cycle_data_used == {
            "avg_mow_h": 2.0,
            "avg_search_h": 0.5,
            "avg_chg_h": 1.0,
            "observation_count": 3,
            "source": "statistics",
        }

    async def test_placeholder_write_backs_up_legacy_calendar_first(self):
        from automower_ble.protocol import TaskInformation
        from unittest.mock import AsyncMock, MagicMock

        user_task = TaskInformation(
            next_start_time=36000,
            duration_in_seconds=7200,
            on_monday=True,
            on_tuesday=False,
            on_wednesday=True,
            on_thursday=False,
            on_friday=False,
            on_saturday=False,
            on_sunday=False,
        )
        mower = MagicMock()
        mower.get_all_tasks = AsyncMock(
            side_effect=[[user_task], planner.placeholder_schedule()]
        )
        mower.set_schedule = AsyncMock()

        agent = planner.PlannerAgent()
        await agent._install_placeholder_if_needed(mower)

        backup = store.latest_schedule_backup()
        assert backup is not None
        assert backup["reason"] == "smart_start_recovery"
        assert backup["tasks"][0]["start_seconds"] == 36000
        assert backup["tasks"][0]["wednesday"] is True
        written = mower.set_schedule.await_args.args[0]
        assert planner.is_placeholder_schedule(written)

    async def test_successful_run_records_forecast_time_and_timezone(
        self, monkeypatch
    ):
        cfg = {
            **planner.DEFAULT_CONFIG,
            "available_windows": _all_day_windows(),
        }
        monkeypatch.setattr(planner, "load_config", lambda: dict(cfg))
        monkeypatch.setattr(planner, "save_config", lambda *_a, **_k: None)
        monkeypatch.setattr(planner, "save_plan_log", lambda *_a, **_k: None)
        monkeypatch.setattr(planner, "save_planned_sessions", lambda *_a, **_k: None)

        async def fetch(*_args, **_kwargs):
            return {"timezone": "Europe/Berlin", "hourly": {}, "daily": {}}

        monkeypatch.setattr(planner, "fetch_forecast", fetch)
        agent = planner.PlannerAgent()
        await agent.run_once()

        assert agent.last_forecast_at is not None
        assert agent.last_forecast_error is None
        assert agent.last_timezone == "Europe/Berlin"

    async def test_failed_refresh_keeps_previous_forecast(self, monkeypatch):
        cfg = {
            **planner.DEFAULT_CONFIG,
            "available_windows": _all_day_windows(),
        }
        monkeypatch.setattr(planner, "load_config", lambda: dict(cfg))

        async def fail(*_args, **_kwargs):
            raise RuntimeError("offline")

        monkeypatch.setattr(planner, "fetch_forecast", fail)
        agent = planner.PlannerAgent()
        agent.last_forecast = [{"dt": "2026-11-30T10:00:00+01:00"}]
        agent.last_forecast_at = "2026-11-30T09:00:00+01:00"
        result = await agent.run_once()

        assert "offline" in result
        assert agent.last_forecast_error == "offline"
        assert agent.last_forecast_at == "2026-11-30T09:00:00+01:00"
        assert len(agent.last_forecast) == 1


# ─── Winter mode ──────────────────────────────────────────────────────────────
class TestWinterMode:
    async def test_run_once_is_paused_and_fetches_nothing(self, monkeypatch):
        async def _boom(*_a, **_k):
            raise AssertionError("no forecast fetch in winter mode")

        monkeypatch.setattr(planner, "load_config", lambda: {"winter_mode": True})
        monkeypatch.setattr(planner, "fetch_forecast", _boom)
        agent = planner.PlannerAgent()
        assert "Winter mode" in await agent.run_once()
        event = store.list_events(source="planner")["items"][0]
        assert event["kind"] == "planner_run"
        assert event["result"] == "observed"
        assert "Winter mode" in event["detail"]

    def test_clear_sessions_drops_planned_and_active(self, monkeypatch):
        monkeypatch.setattr(planner, "save_planned_sessions", lambda *_a, **_k: None, raising=False)
        agent = planner.PlannerAgent()
        agent._planned_sessions = [{"start_dt": dt.datetime.now(), "duration_sec": 60}]
        agent._active_session = {"start_dt": dt.datetime.now(), "duration_sec": 60}
        agent.clear_sessions()
        assert agent._planned_sessions == []
        assert agent._active_session is None


# ─── Mow history round-trip ───────────────────────────────────────────────────
class TestMowHistory:
    def test_record_and_read_today(self, tmp_history):
        assert get_mow_sec_today() == 0
        record_mowing_day(dt.date.today(), 1800)
        assert get_mow_sec_today() == 1800

    def test_records_are_additive(self, tmp_history):
        record_mowing_day(dt.date.today(), 600)
        record_mowing_day(dt.date.today(), 900)
        assert get_mow_sec_today() == 1500

    def test_zero_is_ignored(self, tmp_history):
        record_mowing_day(dt.date.today(), 0)
        assert get_mow_sec_today() == 0

    def test_last_mow_date(self, tmp_history):
        yesterday = dt.date.today() - dt.timedelta(days=1)
        record_mowing_day(yesterday, 1200)
        assert get_last_mow_date() == yesterday
