import datetime as dt

import pytest

from automower_ble.protocol import MowerActivity, MowerState, TaskInformation
from web_dto import (
    command_public,
    daily_target_status,
    planner_public_inhibit,
    planner_public_state,
    session_summary,
    smart_context_text,
    status_activity,
    task_object,
    task_public,
)


DEFAULTS = {
    "enabled": True,
    "winter_mode": False,
    "available_windows": [{"day": 0, "start_hour": 8, "end_hour": 18}],
    "location_lat": 52.52,
    "location_lon": 13.4,
    "adaptive_enabled": False,
    "target_hours_per_day": 2,
}


@pytest.mark.parametrize(
    ("activity", "state", "error_code", "expected"),
    [
        (MowerActivity.MOWING, MowerState.IN_OPERATION, 0, "mowing"),
        (MowerActivity.CHARGING, MowerState.IN_OPERATION, 0, "charging"),
        (MowerActivity.PARKED, MowerState.IN_OPERATION, 0, "parked"),
        (MowerActivity.STOPPED_IN_GARDEN, MowerState.IN_OPERATION, 0, "paused"),
        (MowerActivity.MOWING, MowerState.ERROR, 0, "error"),
        (MowerActivity.MOWING, MowerState.IN_OPERATION, 12, "error"),
    ],
)
def test_status_activity_uses_public_vocabulary(
    activity, state, error_code, expected
):
    assert status_activity(activity, state, error_code) == expected


def test_planner_state_distinguishes_running_zero_and_invalid():
    assert planner_public_state(
        DEFAULTS, DEFAULTS, "Planned 2 sessions", True
    ) == "running"
    assert planner_public_state(
        DEFAULTS, DEFAULTS, "Planned 0 sessions", False
    ) == "zero_sessions"
    assert planner_public_state(
        {**DEFAULTS, "available_windows": []},
        DEFAULTS,
        "Planned 2 sessions",
        False,
    ) == "invalid_setup"


def test_planner_inhibit_and_daily_target_are_explicit():
    inhibit = planner_public_inhibit(
        DEFAULTS,
        DEFAULTS,
        user_inhibited=True,
        user_inhibit_reason="parked_until_resumed",
        user_inhibit_until=None,
        parked_by_watchdog=False,
    )
    assert inhibit == "parked_until_resumed"
    target = daily_target_status(
        {**DEFAULTS, "adaptive_enabled": True},
        DEFAULTS,
        {"backlog_h": 1.5, "trigger_h": 2.0},
    )
    assert target == {
        "mode": "adaptive",
        "target_s": 5400,
        "growth": {
            "owed_s": 5400,
            "threshold_s": 7200,
            "informational": False,
        },
    }


def test_smart_context_uses_supplied_clock_and_plan_snapshot():
    now = dt.datetime(2026, 12, 1, 10, 0)
    text = smart_context_text(
        dt.datetime(2026, 12, 1, 11, 15),
        MowerActivity.CHARGING,
        20,
        next_planned=None,
        user_inhibited=False,
        now=now,
    )
    assert text == "Charging until ~10:20 — mowing until 11:15"


def test_command_public_keeps_only_public_result_fields():
    result = command_public(
        {
            "command_id": "c-1",
            "command": "mow",
            "state": "accepted",
            "sent_at": 1_700_000_000,
            "accepted_at": 1_700_000_001,
            "observed_at": None,
            "expected": {"activity": "mowing"},
            "error": None,
            "result": {
                "action": "mow",
                "message": "Mowing",
                "pin": "not-public",
            },
        }
    )
    assert result["action"] == "mow"
    assert result["message"] == "Mowing"
    assert "pin" not in result


def test_schedule_task_round_trip_preserves_display_contract():
    task = task_object(
        {
            "start_seconds": 25 * 3600 + 5 * 60,
            "duration_seconds": 2 * 3600 + 5 * 60,
            "monday": True,
        }
    )
    assert isinstance(task, TaskInformation)
    assert task_public(task, 2) == {
        "start_seconds": 90_300,
        "start_time": "01:05",
        "duration_seconds": 7_500,
        "duration_str": "2h 05m",
        "monday": True,
        "tuesday": False,
        "wednesday": False,
        "thursday": False,
        "friday": False,
        "saturday": False,
        "sunday": False,
        "task_id": 2,
    }


def test_session_summary_keeps_unobserved_categories_unavailable():
    result = session_summary(
        {
            "id": 1,
            "started_ts": 1_700_000_000,
            "ended_ts": 1_700_000_060,
            "local_date": "2023-11-14",
            "mow_sec": 60,
            "charge_sec": 60,
            "search_sec": 0,
            "segments": [
                {
                    "kind": "mowing",
                    "start_ts": 1_700_000_000,
                    "end_ts": 1_700_000_060,
                    "source": "gps",
                }
            ],
            "source": "gps",
            "battery_start": None,
            "battery_end": None,
            "battery_min": None,
            "covered_m2": 2.5,
            "fix_count": 2,
            "end_reason": "complete",
        }
    )
    assert result["elapsed_s"] == 60
    assert result["charging_s"] is None
    assert result["searching_s"] is None
    assert result["record_state"] == "incomplete"
