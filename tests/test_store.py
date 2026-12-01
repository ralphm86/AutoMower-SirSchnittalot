"""
Unit tests for the session store (store.py).

Cover the two things the rest of the app relies on: sessions being opened,
rolled up and closed correctly from sampler ticks, and GPS fixes being turned
into a dwell-time coverage grid.
"""

import datetime as dt

import pytest

import store
from automower_ble.protocol import MowerActivity

MOW = int(MowerActivity.MOWING)
CHARGING = int(MowerActivity.CHARGING)
PARKED = int(MowerActivity.PARKED)
GOING_HOME = int(MowerActivity.GOING_HOME)


def _tick(ts, activity, battery=80, charging=False):
    return store.record_sample(ts, battery, activity, charging, interval_s=60)


# ─── Session lifecycle ────────────────────────────────────────────────────────
class TestSessionLifecycle:
    def test_mowing_opens_a_session(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW, battery=95)
        assert sid is not None
        assert store.open_session_row()["id"] == sid

    def test_mow_seconds_accumulate(self):
        t0 = int(dt.datetime.now().timestamp())
        for i in range(5):
            _tick(t0 + i * 60, MOW)
        # 4 intervals credited between 5 samples
        assert store.get_session(store.latest_session_id())["mow_sec"] == 240

    def test_idle_does_not_open_a_session(self):
        t0 = int(dt.datetime.now().timestamp())
        _tick(t0, PARKED)
        assert store.open_session_row() is None

    def test_charge_cycle_stays_in_one_session(self):
        """A mow → charge → mow cycle must not be split into two sessions."""
        t0 = int(dt.datetime.now().timestamp())
        for i in range(10):                       # 10 min mowing
            _tick(t0 + i * 60, MOW)
        for i in range(10, 50):                   # 40 min charging
            _tick(t0 + i * 60, CHARGING, charging=True)
        for i in range(50, 60):                   # 10 min mowing again
            _tick(t0 + i * 60, MOW)

        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["charge_sec"] == 40 * 60

    def test_long_idle_closes_the_session(self):
        t0 = int(dt.datetime.now().timestamp())
        _tick(t0, MOW)
        _tick(t0 + 60, MOW)
        _tick(t0 + 60 + store.SESSION_END_IDLE_S + 60, PARKED)

        assert store.open_session_row() is None
        session = store.list_sessions()[0]
        assert session["complete"] == 1
        assert session["end_reason"] == "idle"
        assert session["ended_ts"] == t0 + 60      # closed at the last mow tick

    def test_battery_range_is_tracked(self):
        t0 = int(dt.datetime.now().timestamp())
        _tick(t0, MOW, battery=100)
        _tick(t0 + 60, MOW, battery=60)
        _tick(t0 + 120, MOW, battery=75)
        session = store.get_session(store.latest_session_id())
        assert session["battery_start"] == 100
        assert session["battery_min"] == 60

    def test_close_stale_sessions_recovers_after_a_crash(self):
        t0 = int(dt.datetime.now().timestamp()) - store.SESSION_END_IDLE_S - 3600
        _tick(t0, MOW)
        assert store.open_session_row() is not None
        store.close_stale_sessions()
        assert store.open_session_row() is None
        assert store.list_sessions()[0]["end_reason"] == "interrupted"

    def test_segments_merge_contiguous_activity_and_drive_rollups(self):
        t0 = int(dt.datetime.now().timestamp())
        samples = [
            (0, MOW, False),
            (60, MOW, False),
            (120, CHARGING, True),
            (180, CHARGING, True),
            (240, GOING_HOME, False),
            (300, MOW, False),
        ]
        sid = None
        for offset, activity, charging in samples:
            sid = _tick(t0 + offset, activity, charging=charging)

        segments = store.session_segments(sid)
        assert [
            (segment["kind"], segment["start_ts"] - t0, segment["end_ts"] - t0)
            for segment in segments
        ] == [
            ("mowing", 0, 60),
            ("charging", 60, 180),
            ("searching", 180, 240),
            ("mowing", 240, 300),
        ]
        session = store.get_session(sid)
        assert session["mow_sec"] == 120
        assert session["charge_sec"] == 120
        assert session["search_sec"] == 60
        totals = store.session_segment_totals(sid)
        assert totals == {
            "mowing_s": 120,
            "charging_s": 120,
            "searching_s": 60,
            "elapsed_s": 300,
        }

    def test_stale_close_uses_last_observed_segment(self):
        t0 = int(dt.datetime.now().timestamp()) - 10000
        sid = _tick(t0, MOW)
        _tick(t0 + 60, CHARGING, charging=True)
        store.close_stale_sessions(now_ts=t0 + 10000)
        session = store.get_session(sid)
        assert session["ended_ts"] == t0 + 60
        assert session["end_reason"] == "interrupted"

    def test_segment_gap_is_capped_instead_of_fabricating_elapsed_time(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        _tick(t0 + 600, MOW)
        segments = store.session_segments(sid)
        assert len(segments) == 1
        assert segments[0]["start_ts"] == t0 + 480
        assert segments[0]["end_ts"] == t0 + 600
        assert store.session_segment_totals(sid)["elapsed_s"] == 120

    def test_gps_segments_follow_capped_observed_dwell(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = store.record_fix(t0, 52.52, 13.405, mowing=True)
        store.record_fix(t0 + 10, 52.52, 13.405, mowing=True)
        store.record_fix(t0 + 70, 52.53, 13.415, mowing=True)
        segments = store.session_segments(sid)
        assert sum(s["end_ts"] - s["start_ts"] for s in segments) == 40
        assert store.session_segment_totals(sid)["mowing_s"] == 40

    def test_cross_midnight_segment_keeps_start_date_attribution(self):
        t0 = int(dt.datetime(2026, 1, 1, 23, 59).timestamp())
        sid = _tick(t0, MOW)
        _tick(t0 + 60, MOW)
        session = store.get_session(sid)
        segment = store.session_segments(sid)[0]
        assert session["local_date"] == "2026-01-01"
        assert segment["end_ts"] == t0 + 60
        assert dt.datetime.fromtimestamp(segment["end_ts"]).date().isoformat() == "2026-01-02"
        assert store.session_segment_totals(sid)["elapsed_s"] == 60


# ─── Mow-history projection ───────────────────────────────────────────────────
class TestMowHistoryProjection:
    def test_today_includes_the_open_session(self):
        t0 = int(dt.datetime.now().timestamp())
        _tick(t0, MOW)
        _tick(t0 + 60, MOW)
        _tick(t0 + 120, MOW)
        # Still mowing, yet the total is already visible to the planner.
        assert store.open_session_row() is not None
        assert store.get_mow_sec_today() == 120

    def test_legacy_record_creates_a_day_row(self):
        yesterday = dt.date.today() - dt.timedelta(days=1)
        store.record_mowing_day(yesterday, 1800)
        assert store.get_last_mow_date() == yesterday
        assert store.load_mow_history()[yesterday.isoformat()]["mow_sec"] == 1800

    def test_legacy_records_are_additive(self):
        today = dt.date.today()
        store.record_mowing_day(today, 600)
        store.record_mowing_day(today, 900)
        assert store.get_mow_sec_today() == 1500


# ─── Plans and events ─────────────────────────────────────────────────────────
class TestPlansAndEvents:
    def test_v1_schema_migrates_command_and_event_contracts(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "v1.db"
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
                CREATE TABLE event (
                    id INTEGER PRIMARY KEY,
                    session_id INTEGER,
                    ts INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT
                );
                INSERT INTO event (session_id, ts, kind, detail)
                VALUES (NULL, 1700000000, 'activity', 'MOWING');
                PRAGMA user_version = 1;
            """)

        store.init_db(db_path, import_legacy=False)

        assert store._db().execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
        event_columns = {
            row["name"] for row in store._db().execute("PRAGMA table_info(event)")
        }
        assert {"source", "result", "command_id"} <= event_columns
        command_columns = {
            row["name"]
            for row in store._db().execute("PRAGMA table_info(command_record)")
        }
        assert {"command_id", "command", "state", "expected_json", "sent_at"} <= command_columns
        existing = store._db().execute(
            "SELECT source, result, detail FROM event"
        ).fetchone()
        assert dict(existing) == {
            "source": "mower",
            "result": "observed",
            "detail": "MOWING",
        }

    def test_v3_schema_migrates_session_segments_without_loss(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "v3.db"
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
                CREATE TABLE session (
                    id INTEGER PRIMARY KEY,
                    started_ts INTEGER NOT NULL,
                    ended_ts INTEGER,
                    last_mow_ts INTEGER,
                    local_date TEXT NOT NULL,
                    mow_sec INTEGER NOT NULL DEFAULT 0,
                    charge_sec INTEGER NOT NULL DEFAULT 0,
                    search_sec INTEGER NOT NULL DEFAULT 0,
                    complete INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'sampler'
                );
                INSERT INTO session (
                    id, started_ts, ended_ts, last_mow_ts, local_date,
                    mow_sec, complete, source
                ) VALUES (1, 1700000000, 1700003600, 1700003600,
                          '2023-11-14', 3600, 1, 'sampler');
                PRAGMA user_version = 3;
            """)

        store.init_db(db_path, import_legacy=False)
        assert store._db().execute("PRAGMA user_version").fetchone()[0] == 4
        assert store.session_segments(1) == []
        columns = {
            row["name"]
            for row in store._db().execute("PRAGMA table_info(session_segment)")
        }
        assert {"session_id", "kind", "start_ts", "end_ts", "source"} <= columns
        assert store._db().execute("SELECT mow_sec FROM session WHERE id = 1").fetchone()[0] == 3600

    def test_v2_schema_migrates_calendar_backups_without_loss(self, tmp_path):
        import sqlite3

        db_path = tmp_path / "v2.db"
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
                CREATE TABLE event (
                    id INTEGER PRIMARY KEY,
                    session_id INTEGER,
                    ts INTEGER NOT NULL,
                    source TEXT NOT NULL DEFAULT 'mower',
                    kind TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT 'observed',
                    detail TEXT,
                    command_id TEXT
                );
                INSERT INTO event (session_id, ts, source, kind, result, detail)
                VALUES (NULL, 1700000000, 'planner', 'planner_run', 'observed', 'ok');
                CREATE TABLE command_record (
                    command_id TEXT PRIMARY KEY,
                    command TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    expected_json TEXT,
                    state TEXT NOT NULL,
                    sent_at INTEGER NOT NULL,
                    accepted_at INTEGER,
                    observed_at INTEGER,
                    failed_at INTEGER,
                    error TEXT,
                    result_json TEXT,
                    updated_at INTEGER NOT NULL
                );
                PRAGMA user_version = 2;
            """)

        store.init_db(db_path, import_legacy=False)
        assert store._db().execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
        tables = {
            row["name"]
            for row in store._db().execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "schedule_backup" in tables
        assert store.list_events(source="planner")["items"][0]["kind"] == "planner_run"

        backup_columns = {
            row["name"]
            for row in store._db().execute("PRAGMA table_info(schedule_backup)")
        }
        assert {"backup_id", "taken_at", "tasks_json", "task_count", "restored_at"} <= backup_columns

    def test_session_claims_a_recent_plan(self):
        t0 = int(dt.datetime.now().timestamp())
        plan_id = store.record_plan(t0, 3600, reason="interval due", dispatched_ts=t0 - 300)
        sid = _tick(t0, MOW)
        assert store.get_session(sid)["plan_id"] == plan_id
        assert store.get_plan(plan_id)["reason"] == "interval due"

    def test_stale_plan_is_not_claimed(self):
        t0 = int(dt.datetime.now().timestamp())
        store.record_plan(t0, 3600, dispatched_ts=t0 - store.PLAN_LINK_WINDOW_S - 1)
        sid = _tick(t0, MOW)
        assert store.get_session(sid)["plan_id"] is None

    def test_a_plan_is_claimed_only_once(self):
        t0 = int(dt.datetime.now().timestamp())
        plan_id = store.record_plan(t0, 3600, dispatched_ts=t0)
        first = _tick(t0, MOW)
        store.close_session(first, t0 + 60)
        second = _tick(t0 + 120, MOW)
        assert store.get_session(first)["plan_id"] == plan_id
        assert store.get_session(second)["plan_id"] is None

    def test_plan_weather_round_trips(self):
        plan_id = store.record_plan(0, 60, weather={"rain": 0.2})
        assert store.get_plan(plan_id)["weather"] == {"rain": 0.2}

    def test_only_activity_transitions_are_recorded(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        _tick(t0 + 60, MOW)
        _tick(t0 + 120, MOW)
        _tick(t0 + 180, GOING_HOME)
        details = [e["detail"] for e in store.events_for_session(sid)]
        assert details == ["MOWING", "GOING_HOME"]

    def test_error_codes_become_events(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = store.record_sample(t0, 80, MOW, False, error_code=1)
        store.record_sample(t0 + 60, 80, MOW, False, error_code=1)
        kinds = [(e["kind"], e["detail"]) for e in store.events_for_session(sid)]
        # Repeats of the same error must not spam the timeline.
        assert kinds.count(("error", store._error_name(1))) == 1

    def test_session_detail_bundles_everything(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW, battery=90)
        _tick(t0 + 60, CHARGING, battery=85)
        detail = store.session_detail(sid)
        assert detail["session"]["id"] == sid
        assert [s["battery"] for s in detail["samples"]] == [90, 85]
        assert detail["samples"][0]["activity_name"] == "MOWING"
        assert len(detail["events"]) == 2

    def test_session_detail_is_none_for_unknown_id(self):
        assert store.session_detail(999) is None

    def test_calendar_backup_round_trips_latest_and_restore_marker(self):
        tasks = [{
            "start_seconds": 36000,
            "duration_seconds": 7200,
            "monday": True,
            "tuesday": False,
            "wednesday": True,
            "thursday": False,
            "friday": False,
            "saturday": False,
            "sunday": False,
        }]
        first = store.create_schedule_backup(tasks, reason="smart_transition", taken_at=100)
        store.create_schedule_backup([], reason="manual", taken_at=200)
        assert first["task_count"] == 1
        assert first["tasks"] == tasks
        assert store.get_schedule_backup(first["backup_id"]) == first
        latest = store.latest_schedule_backup()
        assert latest["taken_at"] == 200
        restored = store.mark_schedule_backup_restored(
            first["backup_id"], restored_at=300
        )
        assert restored["restored_at"] == 300


class TestCommandRecordsAndEvents:
    def test_command_lifecycle_persists_and_reuses_pending_request(self):
        record, created = store.begin_command(
            "mow",
            {"duration_hours": 1.5},
            {"activity": "mowing"},
            sent_at=1_700_000_000,
        )
        duplicate, duplicate_created = store.begin_command(
            "mow",
            {"duration_hours": 1.5},
            {"activity": "mowing"},
            sent_at=1_700_000_005,
        )
        assert created is True
        assert duplicate_created is False
        assert duplicate["command_id"] == record["command_id"]

        accepted = store.transition_command(
            record["command_id"],
            "accepted",
            at=1_700_000_001,
            result={"action": "mow", "message": "Mowing"},
        )
        assert accepted["state"] == "accepted"
        assert accepted["accepted_at"] == 1_700_000_001
        assert accepted["result"] == {"action": "mow", "message": "Mowing"}

        observed = store.transition_command(
            record["command_id"], "observed", at=1_700_000_004
        )
        assert observed["state"] == "observed"
        assert observed["observed_at"] == 1_700_000_004
        assert store.get_command_record(record["command_id"])["state"] == "observed"

        changed = store.transition_command(
            record["command_id"], "failed", at=1_700_000_010, error="late failure"
        )
        assert changed["state"] == "observed"
        assert changed["error"] is None

    def test_terminal_command_allows_a_new_idempotency_key_use(self):
        first, _ = store.begin_command("pause", {}, {"activity": "paused"})
        store.transition_command(first["command_id"], "failed", error="busy")
        second, created = store.begin_command("pause", {}, {"activity": "paused"})
        assert created is True
        assert second["command_id"] != first["command_id"]

    def test_old_pending_commands_expire(self):
        record, _ = store.begin_command(
            "pause", {}, {"activity": "paused"}, sent_at=1000
        )
        assert store.expire_pending_commands(120, now_ts=1121) == 1
        expired = store.get_command_record(record["command_id"])
        assert expired["state"] == "timed_out"
        assert expired["failed_at"] == 1121
        assert "timed out" in expired["error"].lower()
        event = store.list_events(source="command")["items"][0]
        assert event["command_id"] == record["command_id"]
        assert event["result"] == "timed_out"

    def test_terminal_commands_are_pruned_with_events(self, tmp_path):
        db_path = tmp_path / "prune.db"
        store.init_db(db_path, import_legacy=False)
        sent = int(dt.datetime.now().timestamp()) - 10 * 86400
        record, _ = store.begin_command("pause", {}, sent_at=sent)
        store.transition_command(record["command_id"], "failed", at=sent + 1)
        store.prune(event_days=1, sample_days=1, fix_days=1)
        assert store.get_command_record(record["command_id"]) is None

    def test_command_survives_store_reopen(self, tmp_path):
        db_path = tmp_path / "commands.db"
        store.init_db(db_path, import_legacy=False)
        record, _ = store.begin_command("resume", {}, {"mode": "AUTO"})
        store.transition_command(record["command_id"], "accepted")
        command_id = record["command_id"]

        store.close_db()
        store.init_db(db_path, import_legacy=False)

        persisted = store.get_command_record(command_id)
        assert persisted["command"] == "resume"
        assert persisted["state"] == "accepted"

    def test_events_support_source_filter_cursor_and_redaction(self):
        t0 = 1_700_000_000
        store.record_event(
            "mow",
            "duration=1h address=AA:BB:CC:DD:EE:FF pin=1234",
            ts=t0,
            source="command",
            result="sent",
            command_id="c-1",
        )
        store.record_event("plan", "Planned 2 sessions", ts=t0 + 1, source="planner")
        store.record_event("MOWING", "MOWING", ts=t0 + 2, source="mower")

        page = store.list_events(limit=1, source="command")
        assert len(page["items"]) == 1
        assert page["items"][0]["source"] == "command"
        assert page["items"][0]["result"] == "sent"
        assert "AA:BB:CC:DD:EE:FF" not in page["items"][0]["detail"]
        assert "1234" not in page["items"][0]["detail"]
        assert page["next"] is None

        all_events = store.list_events(limit=2)
        assert [item["source"] for item in all_events["items"]] == ["mower", "planner"]
        assert all_events["next"] is not None
        next_page = store.list_events(limit=2, cursor=int(all_events["next"]))
        assert [item["source"] for item in next_page["items"]] == ["command"]

    def test_since_filter_excludes_older_events(self):
        store.record_event("old", ts=1_700_000_000, source="planner")
        store.record_event("new", ts=1_700_003_600, source="planner")
        page = store.list_events(since_ts=1_700_001_800, limit=10, source="planner")
        assert [item["kind"] for item in page["items"]] == ["new"]

    def test_migrated_raw_event_is_redacted_on_read(self):
        store._db().execute(
            "INSERT INTO event (ts, source, kind, result, detail) "
            "VALUES (?, 'mower', 'legacy', 'observed', ?)",
            (1_700_000_000, "address=AA:BB:CC:DD:EE:FF pin=9876"),
        )
        store._db().commit()
        detail = store.list_events(limit=1)["items"][0]["detail"]
        assert "AA:BB:CC:DD:EE:FF" not in detail
        assert "9876" not in detail


# ─── GPS fixes and coverage ───────────────────────────────────────────────────
class TestCoverage:
    def test_fix_binds_to_the_open_session(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        assert store.record_fix(t0 + 1, 52.5200, 13.4050) == sid

    def test_explicit_mowing_fix_opens_a_session(self):
        """GPS alone must be able to start a session while BLE is asleep."""
        t0 = int(dt.datetime.now().timestamp())
        sid = store.record_fix(t0, 52.52, 13.405, mowing=True)
        assert sid is not None
        assert store.open_session_row()["source"] == "gps"

    def test_gps_only_session_accumulates_mow_time(self):
        t0 = int(dt.datetime.now().timestamp())
        for i in range(4):
            store.record_fix(t0 + i * 10, 52.52, 13.405, mowing=True)
        assert store.get_session(store.latest_session_id())["mow_sec"] == 30

    def test_sampler_session_is_not_double_counted(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        _tick(t0 + 60, MOW)
        for i in range(6):
            store.record_fix(t0 + i * 10, 52.52, 13.405, mowing=True)
        assert store.get_session(sid)["mow_sec"] == 60

    def test_gps_idle_close_keeps_last_observed_segment_end(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        _tick(t0 + 60, CHARGING, charging=True)
        store.record_fix(
            t0 + store.SESSION_END_IDLE_S + 120,
            52.52,
            13.405,
            mowing=False,
        )
        session = store.get_session(sid)
        assert session["ended_ts"] == t0 + 60
        assert session["end_reason"] == "idle"

    def test_stale_sample_does_not_imply_mowing(self):
        t0 = int(dt.datetime.now().timestamp())
        _tick(t0, MOW)
        store.close_session(store.latest_session_id(), t0, "manual")
        fix_ts = t0 + store._SAMPLE_STALE_S + 60
        store.record_fix(fix_ts, 52.52, 13.405)
        assert store.fixes(mowing_only=True) == []

    def test_late_fix_is_judged_by_the_sample_at_its_own_time(self):
        t0 = int(dt.datetime.now().timestamp())
        _tick(t0, MOW)
        _tick(t0 + 60, CHARGING, charging=True)
        store.record_fix(t0 + 90, 52.52, 13.405)    # charging: not coverage
        store.record_fix(t0 + 30, 52.52, 13.405)    # uploaded late, was mowing
        assert [f["ts"] for f in store.fixes(mowing_only=True)] == [t0 + 30]

    def test_record_fixes_sorts_by_time(self):
        t0 = int(dt.datetime.now().timestamp())
        count, sid = store.record_fixes(
            [(t0 + 20, 52.52, 13.405, None, True),
             (t0, 52.52, 13.405, None, True),
             (t0 + 10, 52.52, 13.405, None, True)])
        assert count == 3
        assert sid == store.latest_session_id()
        assert store.get_session(sid)["mow_sec"] == 20

    def test_fixes_limit_thins_evenly_and_keeps_the_newest(self):
        t0 = int(dt.datetime.now().timestamp())
        store.record_fixes([(t0 + i, 52.52, 13.405, None, True) for i in range(100)])
        thinned = store.fixes(limit=10)
        assert len(thinned) <= 11
        assert thinned[0]["ts"] == t0 and thinned[-1]["ts"] == t0 + 99
        assert len(store.fixes(limit=500)) == 100

    def test_grid_accumulates_dwell_time(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        # Three fixes 10 s apart in the same square metre.
        for i in range(3):
            store.record_fix(t0 + i * 10, 52.5200000, 13.4050000, mowing=True)

        grid = store.coverage_grid(sid, cell_m=1.0)
        assert len(grid["cells"]) == 1
        assert grid["cells"][0]["sec"] == 20      # 2 gaps × 10 s
        assert grid["covered_m2"] == 1.0

    def test_separate_cells_for_separate_ground(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        # ~5 m apart in latitude → different 1 m cells.  The final fix has no
        # successor so it contributes no dwell time and no cell.
        for i in range(4):
            store.record_fix(t0 + i * 10, 52.5200000 + i * 0.000045, 13.4050000,
                             mowing=True)

        grid = store.coverage_grid(sid, cell_m=1.0)
        assert len(grid["cells"]) == 3
        assert grid["covered_m2"] == 3.0

    def test_non_mowing_fixes_are_excluded(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        store.record_fix(t0, 52.52, 13.405, mowing=True)
        store.record_fix(t0 + 10, 52.52, 13.405, mowing=True)
        store.record_fix(t0 + 20, 52.53, 13.415, mowing=False)

        grid = store.coverage_grid(sid, cell_m=1.0)
        assert grid["fix_count"] == 2

    def test_gps_dropout_is_not_credited(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        store.record_fix(t0, 52.52, 13.405, mowing=True)
        store.record_fix(t0 + 3600, 52.52, 13.405, mowing=True)   # 1 h gap
        grid = store.coverage_grid(sid, cell_m=1.0)
        assert grid["cells"][0]["sec"] == store._MAX_DWELL_GAP_S

    def test_accuracy_filter(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        store.record_fix(t0, 52.52, 13.405, accuracy_m=1.0, mowing=True)
        store.record_fix(t0 + 10, 52.52, 13.405, accuracy_m=25.0, mowing=True)
        store.record_fix(t0 + 20, 52.52, 13.405, accuracy_m=2.0, mowing=True)

        assert store.coverage_grid(sid, max_accuracy_m=5.0)["fix_count"] == 2

    def test_empty_grid_is_well_formed(self):
        grid = store.coverage_grid(None)
        assert grid["cells"] == []
        assert grid["covered_m2"] == 0.0
        assert grid["bounds"] is None

    def test_coverage_is_persisted_on_close(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        store.record_fix(t0, 52.52, 13.405, mowing=True)
        store.record_fix(t0 + 10, 52.52, 13.405, mowing=True)
        store.close_session(sid, t0 + 20, "manual")
        assert store.get_session(sid)["covered_m2"] == 1.0

    def test_delete_session_removes_its_fixes_and_segments(self):
        t0 = int(dt.datetime.now().timestamp())
        sid = _tick(t0, MOW)
        _tick(t0 + 60, MOW)
        store.record_fix(t0, 52.52, 13.405, mowing=True)
        assert store.session_segments(sid)
        store.delete_session(sid)
        assert store.get_session(sid) is None
        assert store.session_segments(sid) == []
        assert store.fix_count() == 0


# ─── Legacy import ────────────────────────────────────────────────────────────
class TestLegacyImport:
    def test_reconstructs_sessions_from_samples(self, tmp_path):
        import json

        t0 = int(dt.datetime(2026, 6, 1, 10, 0).timestamp())
        samples = (
            [{"ts": t0 + i * 60, "battery": 100 - i, "activity": MOW,
              "charging": False} for i in range(30)]
            + [{"ts": t0 + i * 60, "battery": 70, "activity": GOING_HOME,
                "charging": False} for i in range(30, 35)]
            + [{"ts": t0 + i * 60, "battery": 70 + i, "activity": CHARGING,
                "charging": True} for i in range(35, 100)]
        )
        p = tmp_path / "runtime_samples.json"
        p.write_text(json.dumps({"samples": samples}))

        store.import_legacy_json(p, tmp_path / "missing.json")

        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["mow_sec"] == 29 * 60
        assert sessions[0]["search_sec"] == 5 * 60
        assert sessions[0]["source"] == "import"
        assert len(store.recent_samples()) == len(samples)

    def test_history_days_already_covered_are_skipped(self, tmp_path):
        import json

        t0 = int(dt.datetime(2026, 6, 1, 10, 0).timestamp())
        samples = [{"ts": t0 + i * 60, "battery": 90, "activity": MOW,
                    "charging": False} for i in range(10)]
        (tmp_path / "s.json").write_text(json.dumps({"samples": samples}))
        (tmp_path / "h.json").write_text(json.dumps({
            "2026-06-01": {"mow_sec": 99999, "complete": True},
            "2026-05-30": {"mow_sec": 1800, "complete": True},
        }))

        store.import_legacy_json(tmp_path / "s.json", tmp_path / "h.json")

        history = store.load_mow_history()
        assert history["2026-06-01"]["mow_sec"] == 9 * 60   # samples win
        assert history["2026-05-30"]["mow_sec"] == 1800     # gap filled

    def test_import_is_idempotent(self, tmp_path):
        import json

        t0 = int(dt.datetime(2026, 6, 1, 10, 0).timestamp())
        samples = [{"ts": t0 + i * 60, "battery": 90, "activity": MOW,
                    "charging": False} for i in range(10)]
        p = tmp_path / "runtime_samples.json"
        p.write_text(json.dumps({"samples": samples}))

        store.import_legacy_json(p, tmp_path / "missing.json")
        store.import_legacy_json(p, tmp_path / "missing.json")

        assert len(store.list_sessions()) == 1

    def test_import_is_not_repeated_after_the_samples_are_pruned(self, tmp_path):
        """
        prune() legitimately empties the sample table once imported data ages
        out, which must not make the importer think it has work to do again.
        """
        import json

        t0 = int(dt.datetime(2026, 6, 1, 10, 0).timestamp())
        samples = [{"ts": t0 + i * 60, "battery": 90, "activity": MOW,
                    "charging": False} for i in range(10)]
        p = tmp_path / "runtime_samples.json"
        p.write_text(json.dumps({"samples": samples}))

        store.import_legacy_json(p, tmp_path / "missing.json")
        store.prune(sample_days=0, fix_days=0)
        assert store.recent_samples() == []

        store.import_legacy_json(p, tmp_path / "missing.json")
        assert len(store.list_sessions()) == 1
