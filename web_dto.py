"""Pure serializers for the web API's persisted and protocol data."""

import datetime as dt

from automower_ble.protocol import MowerActivity, MowerState, TaskInformation


def epoch_iso(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return dt.datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def seconds_to_hhmm(seconds: int) -> str:
    hours = (seconds // 3600) % 24
    minutes = (seconds % 3600) // 60
    return f"{hours:02d}:{minutes:02d}"


def seconds_to_duration_str(seconds: int) -> str:
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours and minutes:
        return f"{hours}h {minutes:02d}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def status_activity(
    activity: MowerActivity | None,
    state: MowerState | None,
    error_code: int | None,
) -> str:
    if error_code not in (None, 0) or state in (
        MowerState.FATAL_ERROR,
        MowerState.ERROR,
    ):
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


def planner_last_result(
    config: dict,
    default_config: dict,
    last_result: str | None,
) -> str:
    merged = {**default_config, **config}
    if last_result and last_result != "Never run":
        return last_result
    return str(merged.get("last_plan_result") or "Never run")


def planner_public_state(
    config: dict,
    default_config: dict,
    last_result: str | None,
    planning: bool,
) -> str:
    merged = {**default_config, **config}
    if merged.get("winter_mode"):
        return "winter"
    if not merged.get("enabled"):
        return "idle"
    if planning:
        return "running"
    if (
        not merged.get("available_windows")
        or merged.get("location_lat") is None
        or merged.get("location_lon") is None
    ):
        return "invalid_setup"

    lowered = planner_last_result(
        merged, default_config, last_result
    ).lower()
    if "never run" in lowered:
        return "idle"
    if "no available time windows" in lowered:
        return "invalid_setup"
    if "failed" in lowered or lowered.startswith("error:"):
        return "failed"
    if "planned 0 session" in lowered or "no upcoming sessions" in lowered:
        return "zero_sessions"
    return "ok"


def planner_public_inhibit(
    config: dict,
    default_config: dict,
    *,
    user_inhibited: bool,
    user_inhibit_reason: str | None,
    user_inhibit_until: dt.datetime | None,
    parked_by_watchdog: bool,
    now: dt.datetime | None = None,
) -> str | None:
    merged = {**default_config, **config}
    if merged.get("winter_mode"):
        return "winter"
    if user_inhibited:
        if user_inhibit_reason in {
            "paused_by_user",
            "parked_until_resumed",
            "parked_until",
        }:
            now = now or dt.datetime.now()
            if user_inhibit_reason != "parked_until" or (
                user_inhibit_until and user_inhibit_until > now
            ):
                return user_inhibit_reason
        return "paused_by_user"
    if parked_by_watchdog:
        return "weather_hold"
    return None


def daily_target_status(config: dict, default_config: dict, growth: dict) -> dict:
    merged = {**default_config, **config}
    owed_s = (
        int(round(float(growth["backlog_h"]) * 3600))
        if "backlog_h" in growth
        else None
    )
    threshold_s = (
        int(round(float(growth["trigger_h"]) * 3600))
        if "trigger_h" in growth
        else None
    )
    adaptive = bool(merged.get("adaptive_enabled"))
    target_s = (
        owed_s
        if adaptive
        else int(round(float(merged.get("target_hours_per_day", 2.0)) * 3600))
    )
    return {
        "mode": "adaptive" if adaptive else "fixed",
        "target_s": target_s,
        "growth": {
            "owed_s": owed_s,
            "threshold_s": threshold_s,
            "informational": not adaptive,
        },
    }


def smart_context_text(
    active_end_dt: dt.datetime | None,
    activity: MowerActivity | None,
    remaining_charging_min: float | None,
    *,
    next_planned: dict | None,
    user_inhibited: bool,
    now: dt.datetime | None = None,
) -> str:
    now = now or dt.datetime.now()
    if user_inhibited:
        when = (
            next_planned["start_dt"].strftime("%a %-d %b at %H:%M")
            if next_planned
            else "no sessions planned"
        )
        return (
            f"Parked by user — next session ({when}) will be skipped until you Resume"
        )
    if active_end_dt is not None:
        mins_left = max(0, int((active_end_dt - now).total_seconds() / 60))
        if activity == MowerActivity.CHARGING:
            if remaining_charging_min is not None:
                resume_dt = now + dt.timedelta(minutes=remaining_charging_min)
                return (
                    f"Charging until ~{resume_dt.strftime('%H:%M')}"
                    f" — mowing until {active_end_dt.strftime('%H:%M')}"
                )
            return f"Charging — mowing until {active_end_dt.strftime('%H:%M')}"
        return (
            f"Mowing until {active_end_dt.strftime('%H:%M')} "
            f"({mins_left} min left)"
        )
    if next_planned:
        start = next_planned["start_dt"]
        return (
            f"Next: {next_planned['dow_name']} {start.strftime('%-d %b')}"
            f" at {start.strftime('%H:%M')}"
            f" ({next_planned['duration_sec'] // 60} min)"
        )
    return "No sessions planned — run planner"


def command_public(record: dict) -> dict:
    response = {
        "command_id": record["command_id"],
        "command": record["command"],
        "state": record["state"],
        "sent_at": epoch_iso(record["sent_at"]),
        "accepted_at": epoch_iso(record.get("accepted_at")),
        "observed_at": epoch_iso(record.get("observed_at")),
        "expected": record.get("expected"),
        "error": record.get("error"),
    }
    result = record.get("result") or {}
    if isinstance(result, dict):
        for key in ("action", "control_mode", "message"):
            if key in result:
                response[key] = result[key]
    return response


def command_event_detail(command: str, payload: dict) -> str:
    if command in {"mow", "park_duration"}:
        return f"{command} duration_hours={payload.get('duration_hours')}"
    return command


def task_object(task: dict) -> TaskInformation:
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


def task_public(task: TaskInformation, index: int | None = None) -> dict:
    data = {
        "start_seconds": int(task.next_start_time),
        "start_time": seconds_to_hhmm(task.next_start_time),
        "duration_seconds": int(task.duration_in_seconds),
        "duration_str": seconds_to_duration_str(task.duration_in_seconds),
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


def backup_public(backup: dict) -> dict:
    return {
        "backup_id": backup["backup_id"],
        "taken_at": epoch_iso(backup["taken_at"]),
        "reason": backup["reason"],
        "task_count": int(backup["task_count"]),
        "tasks": backup["tasks"],
        "restored_at": epoch_iso(backup.get("restored_at")),
    }


def session_summary(record: dict) -> dict:
    """Serialize one session from its observed segment timeline when available."""
    started, ended = record["started_ts"], record["ended_ts"]
    raw_segments = record.get("segments") or []
    totals = {"mowing_s": 0, "charging_s": 0, "searching_s": 0}
    for segment in raw_segments:
        totals[f"{segment['kind']}_s"] += int(
            segment["end_ts"] - segment["start_ts"]
        )

    if raw_segments:
        mowing_s = totals["mowing_s"]
        charging_s: int | None = totals["charging_s"]
        searching_s: int | None = totals["searching_s"]
        elapsed_s: int | None = sum(totals.values())
    else:
        mowing_s = int(record["mow_sec"])
        charging_s = int(record["charge_sec"])
        searching_s = int(record["search_sec"])
        elapsed_s = None

    if record["source"] == "gps":
        charging_s = None
        searching_s = None

    if record["source"] in {"legacy", "import"}:
        record_state = "imported"
    elif ended is None:
        record_state = "live"
    elif raw_segments and record["source"] == "sampler":
        record_state = "complete"
    else:
        record_state = "incomplete"

    segments = [
        {
            "kind": segment["kind"],
            "start": epoch_iso(segment["start_ts"]),
            "end": epoch_iso(segment["end_ts"]),
            "source": segment["source"],
        }
        for segment in raw_segments
    ]
    return {
        "id": record["id"],
        "started": epoch_iso(started),
        "ended": epoch_iso(ended),
        "date": record["local_date"],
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
        "battery_start": record["battery_start"],
        "battery_end": record["battery_end"],
        "battery_min": record["battery_min"],
        "covered_m2": record["covered_m2"],
        "fix_count": record.get("fix_count", 0),
        "end_reason": record["end_reason"],
        "source": record["source"],
        "active": ended is None,
    }
