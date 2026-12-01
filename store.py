"""
Session-centric persistence layer for AutoMower-BLE.

Replaces the ad-hoc JSON stores (runtime_samples.json, mow_history.json) with a
single SQLite database organised around the *mowing session* — the period from
the mower leaving the charging station until it finally parks again, including
any intermediate charge cycles.

Everything observed during a session hangs off that one entity:

    session ──┬── sample   (battery / activity time series)
              ├── segment  (observed mowing / charging / searching intervals)
              ├── fix      (GPS positions, source for the coverage heat map)
              └── event    (watchdog parks, errors, overrides, plan dispatch)

Design notes
------------
* New sampler/GPS sessions derive mowing, charging and searching rollups from
  observed ``session_segment`` rows.  Raw samples and fixes can be pruned while
  summaries, GPS coverage and ``get_mow_sec_today()`` remain stable.
* All functions are synchronous.  SQLite writes here are single-row and
  sub-millisecond under WAL, but callers on the asyncio event loop should wrap
  scanning queries in ``asyncio.to_thread()``.
* The legacy JSON files are imported once on first init and then left alone.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

from automower_ble.error_codes import ErrorCodes
from automower_ble.protocol import MowerActivity

logger = logging.getLogger(__name__)

DB_PATH = Path("automower.db")
SCHEMA_VERSION = 4

# A session is considered finished once the mower has not been MOWING for this
# long.  It must comfortably exceed a full recharge so that a mow → charge → mow
# cycle stays inside a single session.
SESSION_END_IDLE_S = 5400        # 90 minutes

# A mower sample older than this tells us nothing about the current activity,
# so GPS fixes will not infer "mowing" from it.
_SAMPLE_STALE_S = 300

# Retention for raw time-series rows.  Session summary rows are kept forever
# (they are tiny), so long-term history survives without unbounded growth.
SAMPLE_RETAIN_DAYS = 60
FIX_RETAIN_DAYS = 60
EVENT_RETAIN_DAYS = 180

# How long after a planner dispatch a newly opened session may still be
# attributed to that plan.  The mower needs a few minutes to leave the station
# and reach MOWING, which is when the sampler opens the session.
PLAN_LINK_WINDOW_S = 1800        # 30 minutes

_MOW = int(MowerActivity.MOWING)
_CHARGING = int(MowerActivity.CHARGING)
_SEARCHING = (int(MowerActivity.GOING_OUT), int(MowerActivity.GOING_HOME))

_conn: Optional[sqlite3.Connection] = None
_lock = threading.RLock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plan (
    id            INTEGER PRIMARY KEY,
    created_ts    INTEGER NOT NULL,
    start_ts      INTEGER NOT NULL,
    duration_sec  INTEGER NOT NULL,
    reason        TEXT,
    weather_json  TEXT,
    dispatched_ts INTEGER,
    outcome       TEXT
);

CREATE TABLE IF NOT EXISTS session (
    id            INTEGER PRIMARY KEY,
    started_ts    INTEGER NOT NULL,
    ended_ts      INTEGER,
    last_mow_ts   INTEGER,
    local_date    TEXT NOT NULL,
    plan_id       INTEGER REFERENCES plan(id),
    end_reason    TEXT,
    mow_sec       INTEGER NOT NULL DEFAULT 0,
    charge_sec    INTEGER NOT NULL DEFAULT 0,
    search_sec    INTEGER NOT NULL DEFAULT 0,
    battery_start INTEGER,
    battery_end   INTEGER,
    battery_min   INTEGER,
    covered_m2    REAL,
    complete      INTEGER NOT NULL DEFAULT 0,
    source        TEXT NOT NULL DEFAULT 'sampler'
);
CREATE INDEX IF NOT EXISTS idx_session_date ON session(local_date);
CREATE INDEX IF NOT EXISTS idx_session_open ON session(ended_ts);

CREATE TABLE IF NOT EXISTS session_segment (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    start_ts   INTEGER NOT NULL,
    end_ts     INTEGER NOT NULL,
    source     TEXT NOT NULL DEFAULT 'sampler'
);
CREATE INDEX IF NOT EXISTS idx_session_segment_session
    ON session_segment(session_id, start_ts);

CREATE TABLE IF NOT EXISTS sample (
    ts         INTEGER PRIMARY KEY,
    session_id INTEGER REFERENCES session(id),
    battery    INTEGER,
    activity   INTEGER,
    state      INTEGER,
    charging   INTEGER,
    error_code INTEGER
);
CREATE INDEX IF NOT EXISTS idx_sample_session ON sample(session_id, ts);

CREATE TABLE IF NOT EXISTS fix (
    ts         INTEGER PRIMARY KEY,
    session_id INTEGER REFERENCES session(id),
    lat        REAL NOT NULL,
    lon        REAL NOT NULL,
    accuracy_m REAL,
    mowing     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_fix_session ON fix(session_id, ts);

CREATE TABLE IF NOT EXISTS event (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER REFERENCES session(id),
    ts         INTEGER NOT NULL,
    source     TEXT NOT NULL DEFAULT 'mower',
    kind       TEXT NOT NULL,
    result     TEXT NOT NULL DEFAULT 'observed',
    detail     TEXT,
    command_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_event_session ON event(session_id, ts);

CREATE TABLE IF NOT EXISTS command_record (
    command_id      TEXT PRIMARY KEY,
    command         TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    expected_json   TEXT,
    state           TEXT NOT NULL,
    sent_at         INTEGER NOT NULL,
    accepted_at     INTEGER,
    observed_at     INTEGER,
    failed_at       INTEGER,
    error           TEXT,
    result_json     TEXT,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_command_pending
    ON command_record(state, sent_at);
CREATE INDEX IF NOT EXISTS idx_command_idempotency
    ON command_record(idempotency_key, state);

CREATE TABLE IF NOT EXISTS schedule_backup (
    backup_id   TEXT PRIMARY KEY,
    taken_at    INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    task_count  INTEGER NOT NULL,
    tasks_json  TEXT NOT NULL,
    restored_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_schedule_backup_taken
    ON schedule_backup(taken_at);
"""


# ─── Connection management ────────────────────────────────────────────────────
def _migrate_db(current_version: int) -> None:
    """Apply in-place migrations without rebuilding session history."""
    if current_version < 2:
        columns = {
            row["name"] for row in _db().execute("PRAGMA table_info(event)")
        }
        migrations = {
            "source": "ALTER TABLE event ADD COLUMN source TEXT NOT NULL DEFAULT 'mower'",
            "result": "ALTER TABLE event ADD COLUMN result TEXT NOT NULL DEFAULT 'observed'",
            "command_id": "ALTER TABLE event ADD COLUMN command_id TEXT",
        }
        for column, statement in migrations.items():
            if column not in columns:
                _db().execute(statement)
        _db().executescript("""
            CREATE TABLE IF NOT EXISTS command_record (
                command_id      TEXT PRIMARY KEY,
                command         TEXT NOT NULL,
                payload_json    TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                expected_json   TEXT,
                state           TEXT NOT NULL,
                sent_at         INTEGER NOT NULL,
                accepted_at     INTEGER,
                observed_at     INTEGER,
                failed_at       INTEGER,
                error           TEXT,
                result_json     TEXT,
                updated_at      INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_command_pending
                ON command_record(state, sent_at);
            CREATE INDEX IF NOT EXISTS idx_command_idempotency
                ON command_record(idempotency_key, state);
            CREATE INDEX IF NOT EXISTS idx_event_source_ts
                ON event(source, ts);
        """)
    if current_version < 3:
        _db().executescript("""
            CREATE TABLE IF NOT EXISTS schedule_backup (
                backup_id   TEXT PRIMARY KEY,
                taken_at    INTEGER NOT NULL,
                reason      TEXT NOT NULL,
                task_count  INTEGER NOT NULL,
                tasks_json  TEXT NOT NULL,
                restored_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_schedule_backup_taken
                ON schedule_backup(taken_at);
        """)
    if current_version < 4:
        _db().executescript("""
            CREATE TABLE IF NOT EXISTS session_segment (
                id         INTEGER PRIMARY KEY,
                session_id INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
                kind       TEXT NOT NULL,
                start_ts   INTEGER NOT NULL,
                end_ts     INTEGER NOT NULL,
                source     TEXT NOT NULL DEFAULT 'sampler'
            );
            CREATE INDEX IF NOT EXISTS idx_session_segment_session
                ON session_segment(session_id, start_ts);
        """)

    if current_version > SCHEMA_VERSION:
        logger.warning(
            "Store schema v%d is newer than supported v%d",
            current_version,
            SCHEMA_VERSION,
        )
        return
    _db().execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def init_db(path: Path | str = DB_PATH, import_legacy: bool = True) -> None:
    """Open (creating if needed) the database and apply the schema."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = sqlite3.connect(str(path), check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode = WAL")
        _conn.execute("PRAGMA synchronous = NORMAL")
        _conn.execute("PRAGMA foreign_keys = ON")
        _conn.execute("PRAGMA busy_timeout = 5000")
        version = _conn.execute("PRAGMA user_version").fetchone()[0]
        _conn.executescript(_SCHEMA)
        _migrate_db(version)
        _conn.commit()
        logger.info("Store opened: %s (schema v%d)", path, SCHEMA_VERSION)

    if import_legacy:
        import_legacy_json()


def close_db() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def _db() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("store.init_db() has not been called")
    return _conn


def _local_date(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts).date().isoformat()


# ─── Plans ────────────────────────────────────────────────────────────────────

def record_plan(
    start_ts: int,
    duration_sec: int,
    reason: Optional[str] = None,
    weather: Optional[dict] = None,
    dispatched_ts: Optional[int] = None,
    outcome: str = "dispatched",
) -> int:
    """
    Persist a planner decision so a session can later be traced back to *why*
    the mower went out.  Returns the plan id.
    """
    now = int(dt.datetime.now().timestamp())
    with _lock:
        cur = _db().execute(
            "INSERT INTO plan (created_ts, start_ts, duration_sec, reason, "
            "weather_json, dispatched_ts, outcome) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now, start_ts, duration_sec, reason,
             json.dumps(weather) if weather else None,
             dispatched_ts if dispatched_ts is not None else now, outcome),
        )
        _db().commit()
        return int(cur.lastrowid)


def set_plan_outcome(plan_id: int, outcome: str) -> None:
    with _lock:
        _db().execute("UPDATE plan SET outcome = ? WHERE id = ?", (outcome, plan_id))
        _db().commit()


def get_plan(plan_id: int) -> Optional[dict]:
    row = _db().execute("SELECT * FROM plan WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return None
    plan = dict(row)
    if plan["weather_json"]:
        try:
            plan["weather"] = json.loads(plan["weather_json"])
        except ValueError:
            plan["weather"] = None
    else:
        plan["weather"] = None
    plan.pop("weather_json", None)
    return plan


def _unclaimed_plan_id(ts: int) -> Optional[int]:
    """
    Most recent dispatched plan that no session has claimed yet, if it was
    dispatched recently enough to plausibly have caused the session at *ts*.
    """
    row = _db().execute(
        "SELECT p.id FROM plan p "
        "LEFT JOIN session s ON s.plan_id = p.id "
        "WHERE s.id IS NULL AND p.dispatched_ts IS NOT NULL "
        "AND p.dispatched_ts <= ? AND p.dispatched_ts >= ? "
        "ORDER BY p.dispatched_ts DESC LIMIT 1",
        (ts, ts - PLAN_LINK_WINDOW_S),
    ).fetchone()
    return int(row["id"]) if row else None


# ─── Command lifecycle ────────────────────────────────────────────────────────
COMMAND_PENDING_STATES = ("sent", "accepted")
COMMAND_TERMINAL_STATES = ("observed", "failed", "timed_out")


def _decode_json(value: Optional[str], fallback):
    if value is None:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _command_from_row(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    record = dict(row)
    record["payload"] = _decode_json(record.pop("payload_json", None), {})
    record["expected"] = _decode_json(record.pop("expected_json", None), None)
    record["result"] = _decode_json(record.pop("result_json", None), None)
    return record


def find_pending_command(command: str, payload: Optional[dict] = None) -> Optional[dict]:
    """Return an equivalent sent/accepted command without creating a record."""
    payload_json = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"))
    idempotency_key = f"{command}:{payload_json}"
    with _lock:
        row = _db().execute(
            "SELECT * FROM command_record "
            "WHERE idempotency_key = ? AND state IN ('sent', 'accepted') "
            "ORDER BY sent_at DESC LIMIT 1",
            (idempotency_key,),
        ).fetchone()
        return _command_from_row(row)


def begin_command(
    command: str,
    payload: Optional[dict] = None,
    expected: Optional[dict] = None,
    sent_at: Optional[int] = None,
) -> tuple[dict, bool]:
    """Create a command record or return an equivalent pending request."""
    now = int(dt.datetime.now().timestamp()) if sent_at is None else sent_at
    payload = payload or {}
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    idempotency_key = f"{command}:{payload_json}"
    with _lock:
        existing = find_pending_command(command, payload)
        if existing is not None:
            return existing, False

        command_id = f"c-{secrets.token_hex(4)}"
        _db().execute(
            "INSERT INTO command_record "
            "(command_id, command, payload_json, idempotency_key, expected_json, "
            " state, sent_at, updated_at) VALUES (?, ?, ?, ?, ?, 'sent', ?, ?)",
            (
                command_id,
                command,
                payload_json,
                idempotency_key,
                json.dumps(expected, sort_keys=True) if expected is not None else None,
                now,
                now,
            ),
        )
        _db().commit()
        return _command_from_row(
            _db().execute(
                "SELECT * FROM command_record WHERE command_id = ?", (command_id,)
            ).fetchone()
        ), True


def get_command_record(command_id: str) -> Optional[dict]:
    return _command_from_row(
        _db().execute(
            "SELECT * FROM command_record WHERE command_id = ?", (command_id,)
        ).fetchone()
    )


def transition_command(
    command_id: str,
    state: str,
    at: Optional[int] = None,
    error: Optional[str] = None,
    result: Optional[dict] = None,
) -> Optional[dict]:
    """Advance a pending command; terminal and backwards transitions are ignored."""
    at = int(dt.datetime.now().timestamp()) if at is None else at
    allowed = {
        "sent": {"accepted", "failed", "timed_out"},
        "accepted": {"observed", "failed", "timed_out"},
    }
    with _lock:
        current = _db().execute(
            "SELECT * FROM command_record WHERE command_id = ?", (command_id,)
        ).fetchone()
        if current is None:
            return None
        if state not in allowed.get(current["state"], set()):
            return _command_from_row(current)

        timestamp_column = {
            "accepted": "accepted_at",
            "observed": "observed_at",
            "failed": "failed_at",
            "timed_out": "failed_at",
        }[state]
        _db().execute(
            f"UPDATE command_record SET state = ?, {timestamp_column} = ?, "
            "error = ?, result_json = COALESCE(?, result_json), updated_at = ? "
            "WHERE command_id = ?",
            (
                state,
                at,
                error,
                json.dumps(result, sort_keys=True) if result is not None else None,
                at,
                command_id,
            ),
        )
        _db().commit()
        return _command_from_row(
            _db().execute(
                "SELECT * FROM command_record WHERE command_id = ?", (command_id,)
            ).fetchone()
        )


def expire_pending_commands(timeout_s: int, now_ts: Optional[int] = None) -> int:
    """Mark old pending commands timed out and record their terminal events."""
    now_ts = int(dt.datetime.now().timestamp()) if now_ts is None else now_ts
    cutoff = now_ts - timeout_s
    with _lock:
        rows = _db().execute(
            "SELECT command_id, command FROM command_record "
            "WHERE state IN ('sent', 'accepted') AND sent_at <= ?",
            (cutoff,),
        ).fetchall()
        if not rows:
            return 0
        _db().execute(
            "UPDATE command_record SET state = 'timed_out', failed_at = ?, "
            "updated_at = ?, error = COALESCE(error, 'Observation timed out') "
            "WHERE state IN ('sent', 'accepted') AND sent_at <= ?",
            (now_ts, now_ts, cutoff),
        )
        _db().executemany(
            "INSERT INTO event "
            "(session_id, ts, source, kind, result, detail, command_id) "
            "VALUES (NULL, ?, 'command', ?, 'timed_out', 'Observation timed out', ?)",
            [(now_ts, row["command"], row["command_id"]) for row in rows],
        )
        _db().commit()
        return len(rows)


# ─── Schedule backups ────────────────────────────────────────────────────────
def create_schedule_backup(
    tasks: list[dict],
    reason: str = "manual",
    taken_at: Optional[int] = None,
) -> dict:
    """Persist an exact firmware calendar copy for later recovery."""
    taken_at = int(dt.datetime.now().timestamp()) if taken_at is None else taken_at
    backup_id = f"b-{secrets.token_hex(6)}"
    with _lock:
        _db().execute(
            "INSERT INTO schedule_backup "
            "(backup_id, taken_at, reason, task_count, tasks_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                backup_id,
                taken_at,
                reason,
                len(tasks),
                json.dumps(tasks, sort_keys=True, separators=(",", ":")),
            ),
        )
        _db().commit()
        return get_schedule_backup(backup_id)


def _schedule_backup_from_row(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    backup = dict(row)
    backup["tasks"] = _decode_json(backup.pop("tasks_json", None), [])
    return backup


def get_schedule_backup(backup_id: str) -> Optional[dict]:
    with _lock:
        return _schedule_backup_from_row(
            _db().execute(
                "SELECT * FROM schedule_backup WHERE backup_id = ?", (backup_id,)
            ).fetchone()
        )


def latest_schedule_backup() -> Optional[dict]:
    with _lock:
        return _schedule_backup_from_row(
            _db().execute(
                "SELECT * FROM schedule_backup ORDER BY taken_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        )


def mark_schedule_backup_restored(
    backup_id: str,
    restored_at: Optional[int] = None,
) -> Optional[dict]:
    restored_at = (
        int(dt.datetime.now().timestamp()) if restored_at is None else restored_at
    )
    with _lock:
        _db().execute(
            "UPDATE schedule_backup SET restored_at = ? WHERE backup_id = ?",
            (restored_at, backup_id),
        )
        _db().commit()
    return get_schedule_backup(backup_id)


# ─── Session lifecycle ────────────────────────────────────────────────────────

def open_session(
    started_ts: int,
    battery: Optional[int] = None,
    plan_id: Optional[int] = None,
    source: str = "sampler",
) -> int:
    """Create a new session row and return its id."""
    with _lock:
        if plan_id is None:
            plan_id = _unclaimed_plan_id(started_ts)
        cur = _db().execute(
            "INSERT INTO session "
            "(started_ts, last_mow_ts, local_date, plan_id, battery_start, "
            " battery_min, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (started_ts, started_ts, _local_date(started_ts), plan_id,
             battery, battery, source),
        )
        _db().commit()
        sid = int(cur.lastrowid)
    logger.info("Session %d opened at %s (plan %s)", sid,
                dt.datetime.fromtimestamp(started_ts), plan_id)
    return sid


def _last_session_observed_ts(session_id: int, fallback_ts: int) -> int:
    row = _db().execute(
        "SELECT MAX(end_ts) AS end_ts FROM session_segment WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return int(row["end_ts"]) if row and row["end_ts"] is not None else int(fallback_ts)


def close_session(
    session_id: int,
    ended_ts: int,
    end_reason: str = "unknown",
    battery_end: Optional[int] = None,
) -> None:
    """Mark a session finished without ending before its observed timeline."""
    with _lock:
        ended_ts = max(ended_ts, _last_session_observed_ts(session_id, ended_ts))
        _db().execute(
            "UPDATE session SET ended_ts = ?, end_reason = ?, complete = 1, "
            "battery_end = COALESCE(?, battery_end) WHERE id = ?",
            (ended_ts, end_reason, battery_end, session_id),
        )
        _db().commit()
        if fix_count(session_id):
            update_session_coverage(session_id)
    logger.info("Session %d closed (%s)", session_id, end_reason)


def open_session_row() -> Optional[dict]:
    """Return the currently open session, or None."""
    row = _db().execute(
        "SELECT * FROM session WHERE ended_ts IS NULL ORDER BY started_ts DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def close_stale_sessions(now_ts: Optional[int] = None) -> None:
    """
    Close any session left open by a crash or restart.

    Called at startup: a session whose last mowing sample is older than
    ``SESSION_END_IDLE_S`` can never be resumed, so it is closed at its last
    known mowing timestamp rather than being carried forward.
    """
    now_ts = now_ts if now_ts is not None else int(dt.datetime.now().timestamp())
    with _lock:
        rows = _db().execute(
            "SELECT id, last_mow_ts, started_ts FROM session WHERE ended_ts IS NULL"
        ).fetchall()
        for row in rows:
            last = row["last_mow_ts"] or row["started_ts"]
            if now_ts - last > SESSION_END_IDLE_S:
                ended_at = _last_session_observed_ts(row["id"], last)
                close_session(row["id"], ended_at, end_reason="interrupted")


# ─── Session segments ─────────────────────────────────────────────────────────
def _segment_kind(activity: int) -> Optional[str]:
    if activity == _MOW:
        return "mowing"
    if activity == _CHARGING:
        return "charging"
    if activity in _SEARCHING:
        return "searching"
    return None


def _refresh_segment_rollups(session_id: int) -> None:
    rows = _db().execute(
        "SELECT kind, SUM(end_ts - start_ts) AS seconds FROM session_segment "
        "WHERE session_id = ? GROUP BY kind",
        (session_id,),
    ).fetchall()
    totals = {row["kind"]: int(row["seconds"] or 0) for row in rows}
    _db().execute(
        "UPDATE session SET mow_sec = ?, charge_sec = ?, search_sec = ? "
        "WHERE id = ?",
        (
            totals.get("mowing", 0),
            totals.get("charging", 0),
            totals.get("searching", 0),
            session_id,
        ),
    )


def record_session_segment(
    session_id: int,
    kind: str,
    start_ts: int,
    end_ts: int,
    source: str = "sampler",
) -> Optional[int]:
    """Append or extend an observed contiguous session interval."""
    if kind not in {"mowing", "charging", "searching"}:
        raise ValueError(f"Unsupported session segment kind: {kind}")
    if end_ts <= start_ts:
        return None
    with _lock:
        previous = _db().execute(
            "SELECT id, kind, end_ts, source FROM session_segment "
            "WHERE session_id = ? ORDER BY end_ts DESC, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if (
            previous is not None
            and previous["kind"] == kind
            and previous["source"] == source
            and int(previous["end_ts"]) == start_ts
        ):
            segment_id = int(previous["id"])
            _db().execute(
                "UPDATE session_segment SET end_ts = ? WHERE id = ?",
                (end_ts, segment_id),
            )
        else:
            cursor = _db().execute(
                "INSERT INTO session_segment "
                "(session_id, kind, start_ts, end_ts, source) VALUES (?, ?, ?, ?, ?)",
                (session_id, kind, start_ts, end_ts, source),
            )
            segment_id = int(cursor.lastrowid)
        _refresh_segment_rollups(session_id)
        _db().commit()
        return segment_id


def session_segments(session_id: int) -> list[dict]:
    rows = _db().execute(
        "SELECT id, session_id, kind, start_ts, end_ts, source "
        "FROM session_segment WHERE session_id = ? ORDER BY start_ts, id",
        (session_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def session_segment_totals(session_id: int) -> dict:
    segments = session_segments(session_id)
    totals = {"mowing_s": 0, "charging_s": 0, "searching_s": 0}
    for segment in segments:
        totals[f"{segment['kind']}_s"] += int(segment["end_ts"] - segment["start_ts"])
    totals["elapsed_s"] = sum(totals.values())
    return totals


# ─── Samples ──────────────────────────────────────────────────────────────────

def record_sample(
    ts: int,
    battery: Optional[int],
    activity: int,
    charging: bool,
    state: Optional[int] = None,
    error_code: Optional[int] = None,
    interval_s: int = 60,
) -> Optional[int]:
    """
    Persist one sampler tick, opening/closing/updating the session as required.

    Returns the id of the session the sample belongs to (None when the mower is
    idle and no session is active).
    """
    with _lock:
        prev = _db().execute(
            "SELECT ts, session_id, activity, error_code FROM sample "
            "ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        session = open_session_row()
        sid: Optional[int] = session["id"] if session else None
        opened_now = False

        if activity == _MOW and sid is None:
            sid = open_session(ts, battery=battery)
            session = open_session_row()
            opened_now = True

        kind = _segment_kind(activity)
        elapsed = 0
        if (
            session is not None
            and sid is not None
            and not opened_now
            and prev is not None
            and prev["session_id"] == sid
        ):
            elapsed = min(max(0, ts - int(prev["ts"])), interval_s * 2)
        if sid is not None and kind is not None and elapsed:
            record_session_segment(sid, kind, ts - elapsed, ts)

        if sid is not None and battery is not None:
            _db().execute(
                "UPDATE session SET battery_start = COALESCE(battery_start, ?), "
                "battery_min = MIN(COALESCE(battery_min, ?), ?) WHERE id = ?",
                (battery, battery, battery, sid),
            )

        if sid is not None and activity == _MOW:
            _db().execute(
                "UPDATE session SET last_mow_ts = ? WHERE id = ?",
                (ts, sid),
            )
        elif sid is not None:
            # Session has been idle long enough to be considered finished.
            last_mow = session["last_mow_ts"] or session["started_ts"]
            if ts - last_mow > SESSION_END_IDLE_S:
                ended_at = _last_session_observed_ts(sid, last_mow)
                close_session(sid, ended_at, end_reason="idle", battery_end=battery)
                sid = None

        _db().execute(
            "INSERT OR REPLACE INTO sample "
            "(ts, session_id, battery, activity, state, charging, error_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, sid, battery, activity, state, int(bool(charging)), error_code),
        )
        _db().commit()

        # Turn the sample stream into a timeline: only transitions are stored,
        # so a session's event list stays readable however often we sample.
        if prev is None or prev["activity"] != activity:
            record_event("activity", _activity_name(activity), ts=ts, session_id=sid)
        if error_code and (prev is None or prev["error_code"] != error_code):
            record_event("error", _error_name(error_code), ts=ts, session_id=sid)
    return sid


def _activity_name(activity: Optional[int]) -> str:
    try:
        return MowerActivity(activity).name
    except ValueError:
        return f"UNKNOWN_{activity}"


def _error_name(code: int) -> str:
    try:
        return ErrorCodes(code).name
    except ValueError:
        return f"UNKNOWN_{code}"


def recent_samples(limit: int = 2000) -> list[dict]:
    """
    Return the most recent samples, oldest first, in the legacy dict shape
    consumed by ``_analyse_samples()`` and the runtime-estimate endpoints.
    """
    rows = _db().execute(
        "SELECT ts, battery, activity, charging FROM sample "
        "ORDER BY ts DESC LIMIT ?", (limit,),
    ).fetchall()
    return [
        {"ts": r["ts"], "battery": r["battery"],
         "activity": r["activity"], "charging": bool(r["charging"])}
        for r in reversed(rows)
    ]


def samples_for_session(session_id: int) -> list[dict]:
    rows = _db().execute(
        "SELECT ts, battery, activity, charging FROM sample "
        "WHERE session_id = ? ORDER BY ts", (session_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def clear_samples() -> None:
    """Drop all raw samples, resetting the runtime estimator's learned rates."""
    with _lock:
        _db().execute("DELETE FROM sample")
        _db().commit()


# ─── GPS fixes ────────────────────────────────────────────────────────────────

def record_fix(
    ts: int,
    lat: float,
    lon: float,
    accuracy_m: Optional[float] = None,
    mowing: Optional[bool] = None,
) -> Optional[int]:
    """
    Persist a GPS fix, binding it to the currently open session.

    When *mowing* is not supplied it is inferred from the mower sample at or
    before *ts*, so fixes recorded during the drive out or the search phase can
    be excluded from coverage without the GPS source needing to know the state,
    and so a fix uploaded late is judged by what the mower was doing when it was
    taken.  A fix that is explicitly flagged as mowing opens a session by
    itself, which keeps coverage working while BLE is idle-suspended and no
    samples arrive.
    """
    with _lock:
        if mowing is None:
            row = _db().execute(
                "SELECT ts, activity FROM sample WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                (ts,),
            ).fetchone()
            # A stale sample says nothing about what the mower is doing now.
            mowing = bool(row and row["activity"] == _MOW
                          and ts - row["ts"] <= _SAMPLE_STALE_S)

        session = open_session_row()
        sid = session["id"] if session else None
        if sid is not None and not mowing:
            # Close a session that the sampler is not around to close, e.g. when
            # BLE is idle-suspended and GPS is the only live data source.
            last_mow = session["last_mow_ts"] or session["started_ts"]
            if ts - last_mow > SESSION_END_IDLE_S:
                ended_at = _last_session_observed_ts(sid, last_mow)
                close_session(sid, ended_at, end_reason="idle")
                sid = None
        if sid is None and mowing:
            sid = open_session(ts, source="gps")
            session = open_session_row()
        elif sid is not None and mowing and session is not None and session["source"] == "gps":
            elapsed = min(
                max(0, ts - (session["last_mow_ts"] or ts)),
                _MAX_DWELL_GAP_S,
            )
            if elapsed:
                record_session_segment(sid, "mowing", ts - elapsed, ts, source="gps")
        if sid is not None and mowing:
            _db().execute(
                "UPDATE session SET last_mow_ts = MAX(COALESCE(last_mow_ts, 0), ?) "
                "WHERE id = ?", (ts, sid),
            )

        _db().execute(
            "INSERT OR REPLACE INTO fix (ts, session_id, lat, lon, accuracy_m, mowing) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ts, sid, lat, lon, accuracy_m, int(bool(mowing))),
        )
        _db().commit()
    return sid


def record_fixes(batch: Iterable[tuple]) -> tuple[int, Optional[int]]:
    """
    Record several ``(ts, lat, lon, accuracy_m, mowing)`` fixes in time order.

    Returns ``(count, session_id of the last fix)``.
    """
    count = 0
    sid: Optional[int] = None
    with _lock:
        for ts, lat, lon, accuracy_m, mowing in sorted(batch, key=lambda f: f[0]):
            sid = record_fix(ts, lat, lon, accuracy_m, mowing)
            count += 1
    return count, sid


def fixes(
    session_id: Optional[int] = None,
    mowing_only: bool = False,
    limit: Optional[int] = None,
) -> list[dict]:
    """
    Return fixes, oldest first.  *session_id* None means all sessions.

    With *limit*, a longer result is thinned by an even stride so the whole
    track stays visible; the newest fix is always kept.
    """
    where: list[str] = []
    params: list[Any] = []
    if session_id is not None:
        where.append("session_id = ?")
        params.append(session_id)
    if mowing_only:
        where.append("mowing = 1")
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    total = _db().execute(f"SELECT COUNT(*) FROM fix {clause}", params).fetchone()[0]
    if limit and total > limit:
        step = -(-total // limit)
        rows = _db().execute(
            f"SELECT ts, session_id, lat, lon, accuracy_m, mowing FROM ("
            f"SELECT ts, session_id, lat, lon, accuracy_m, mowing, "
            f"ROW_NUMBER() OVER (ORDER BY ts) AS rn FROM fix {clause}) "
            f"WHERE (rn - 1) % ? = 0 OR rn = ? ORDER BY ts",
            (*params, step, total),
        ).fetchall()
    else:
        rows = _db().execute(
            f"SELECT ts, session_id, lat, lon, accuracy_m, mowing FROM fix "
            f"{clause} ORDER BY ts", params,
        ).fetchall()
    return [dict(r) for r in rows]


def latest_fix() -> Optional[dict]:
    row = _db().execute(
        "SELECT ts, session_id, lat, lon, accuracy_m, mowing FROM fix "
        "ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def fix_count(session_id: Optional[int] = None) -> int:
    if session_id is None:
        return int(_db().execute("SELECT COUNT(*) FROM fix").fetchone()[0])
    return int(_db().execute(
        "SELECT COUNT(*) FROM fix WHERE session_id = ?", (session_id,)
    ).fetchone()[0])


def delete_fixes(session_id: Optional[int] = None) -> None:
    with _lock:
        if session_id is None:
            _db().execute("DELETE FROM fix")
        else:
            _db().execute("DELETE FROM fix WHERE session_id = ?", (session_id,))
        _db().commit()


# ─── Coverage ─────────────────────────────────────────────────────────────────

_M_PER_DEG_LAT = 111320.0

# Cap on the time credited to a single fix.  Without it a GPS dropout would
# dump the whole outage into whichever cell the mower happened to be in.
_MAX_DWELL_GAP_S = 30


def coverage_grid(
    session_id: Optional[int] = None,
    cell_m: float = 1.0,
    max_accuracy_m: Optional[float] = None,
) -> dict:
    """
    Bin the mowing fixes of *session_id* (or all sessions) into a metric grid,
    accumulating dwell time per cell.

    Dwell time rather than fix count is used because the GPS reporting rate is
    not guaranteed to be constant — counting fixes would make a slow reporter
    look like sparse coverage.
    """
    points = fixes(session_id=session_id, mowing_only=True)
    if max_accuracy_m is not None:
        points = [p for p in points
                  if p["accuracy_m"] is None or p["accuracy_m"] <= max_accuracy_m]
    if not points:
        return {"cells": [], "cell_size_m": cell_m, "cell_deg": None,
                "covered_m2": 0.0, "peak_sec": 0.0, "fix_count": 0, "bounds": None}

    ref_lat = points[0]["lat"]
    m_per_deg_lon = _M_PER_DEG_LAT * math.cos(math.radians(ref_lat))
    if m_per_deg_lon <= 0:                      # degenerate near the poles
        m_per_deg_lon = _M_PER_DEG_LAT

    grid: dict[tuple[int, int], float] = {}
    for i, p in enumerate(points):
        if i + 1 >= len(points):
            break
        gap = points[i + 1]["ts"] - p["ts"]
        if gap <= 0:
            continue
        key = (math.floor(p["lat"] * _M_PER_DEG_LAT / cell_m),
               math.floor(p["lon"] * m_per_deg_lon / cell_m))
        grid[key] = grid.get(key, 0.0) + min(gap, _MAX_DWELL_GAP_S)

    if not grid:
        return {"cells": [], "cell_size_m": cell_m, "cell_deg": None,
                "covered_m2": 0.0, "peak_sec": 0.0,
                "fix_count": len(points), "bounds": None}

    peak = max(grid.values())
    cells = [
        {
            "lat": (ix + 0.5) * cell_m / _M_PER_DEG_LAT,
            "lon": (iy + 0.5) * cell_m / m_per_deg_lon,
            "sec": round(sec, 1),
            "w": round(sec / peak, 4),
        }
        for (ix, iy), sec in grid.items()
    ]
    lats = [c["lat"] for c in cells]
    lons = [c["lon"] for c in cells]
    d_lat = cell_m / _M_PER_DEG_LAT
    d_lon = cell_m / m_per_deg_lon
    return {
        "cells": cells,
        "cell_size_m": cell_m,
        # Cell extent in degrees, so the map can draw true-to-scale rectangles
        # instead of fixed-pixel blobs that lie about the area covered.
        "cell_deg": [d_lat, d_lon],
        "covered_m2": round(len(grid) * cell_m ** 2, 1),
        "peak_sec": round(peak, 1),
        "fix_count": len(points),
        # Outer edges of the outermost cells, not their centres.
        "bounds": [[min(lats) - d_lat / 2, min(lons) - d_lon / 2],
                   [max(lats) + d_lat / 2, max(lons) + d_lon / 2]],
    }


def update_session_coverage(session_id: int, cell_m: float = 1.0) -> float:
    """Recompute and persist a session's covered area, returning it in m²."""
    covered = coverage_grid(session_id, cell_m=cell_m)["covered_m2"]
    with _lock:
        _db().execute("UPDATE session SET covered_m2 = ? WHERE id = ?",
                      (covered, session_id))
        _db().commit()
    return covered


# ─── Events ───────────────────────────────────────────────────────────────────
_MAC_PATTERN = re.compile(r"(?i)(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
_PIN_PATTERN = re.compile(r"(?i)(\bpin\b\s*[:=]?\s*)[0-9]+")


def _redact_event_detail(detail: Any) -> str:
    text = str(detail or "")
    text = _MAC_PATTERN.sub("[redacted-address]", text)
    return _PIN_PATTERN.sub(r"\1[redacted]", text)


def record_event(
    kind: str,
    detail: str = "",
    ts: Optional[int] = None,
    session_id: Optional[int] = None,
    source: str = "mower",
    result: str = "observed",
    command_id: Optional[str] = None,
) -> int:
    """Append a sourced timeline event and return its database id."""
    ts = ts if ts is not None else int(dt.datetime.now().timestamp())
    with _lock:
        if session_id is None:
            session = open_session_row()
            session_id = session["id"] if session else None
        cursor = _db().execute(
            "INSERT INTO event "
            "(session_id, ts, source, kind, result, detail, command_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                ts,
                source,
                kind,
                result,
                _redact_event_detail(detail),
                command_id,
            ),
        )
        _db().commit()
        return int(cursor.lastrowid)


def events_for_session(session_id: int) -> list[dict]:
    rows = _db().execute(
        "SELECT id, ts, source, kind, result, detail, command_id FROM event "
        "WHERE session_id = ? ORDER BY ts, id",
        (session_id,),
    ).fetchall()
    return [
        {**dict(row), "detail": _redact_event_detail(row["detail"])}
        for row in rows
    ]


def list_events(
    limit: int = 50,
    source: Optional[str] = None,
    since_ts: Optional[int] = None,
    cursor: Optional[int] = None,
) -> dict:
    """Return a bounded, newest-first page of sourced activity events."""
    clauses: list[str] = []
    params: list[Any] = []
    if source:
        clauses.append("source = ?")
        params.append(source)
    if since_ts is not None:
        clauses.append("ts > ?")
        params.append(since_ts)
    if cursor is not None:
        clauses.append("id < ?")
        params.append(cursor)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = _db().execute(
        "SELECT id, ts, session_id, source, kind, result, detail, command_id "
        f"FROM event {where} ORDER BY id DESC LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [
        {**dict(row), "detail": _redact_event_detail(row["detail"])}
        for row in page_rows
    ]
    return {
        "items": items,
        "next": str(page_rows[-1]["id"]) if has_more and page_rows else None,
    }


def recent_events(limit: int = 200) -> list[dict]:
    """Latest events across all sessions, newest first."""
    return list_events(limit=limit)["items"]


# ─── Session queries ──────────────────────────────────────────────────────────

def list_sessions(limit: int = 50, with_fixes_only: bool = False) -> list[dict]:
    """Return recent sessions, newest first, with their fix counts."""
    having = "HAVING fix_count > 0" if with_fixes_only else ""
    rows = _db().execute(
        f"""
        SELECT s.*, COUNT(f.ts) AS fix_count
        FROM session s
        LEFT JOIN fix f ON f.session_id = s.id AND f.mowing = 1
        GROUP BY s.id
        {having}
        ORDER BY s.started_ts DESC
        LIMIT ?
        """, (limit,),
    ).fetchall()
    sessions = [dict(r) for r in rows]
    for session in sessions:
        session["segments"] = session_segments(session["id"])
    return sessions


def get_session(session_id: int) -> Optional[dict]:
    row = _db().execute("SELECT * FROM session WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def session_detail(session_id: int) -> Optional[dict]:
    """Everything needed to render one session's history page."""
    session = get_session(session_id)
    if session is None:
        return None
    session["fix_count"] = fix_count(session_id)
    session["segments"] = session_segments(session_id)
    samples = [
        {**s, "activity_name": _activity_name(s["activity"])}
        for s in samples_for_session(session_id)
    ]
    return {
        "session": session,
        "plan": get_plan(session["plan_id"]) if session["plan_id"] else None,
        "samples": samples,
        "events": events_for_session(session_id),
    }


def latest_session_id() -> Optional[int]:
    """Id of the open session, or of the most recent one when nothing is running."""
    row = _db().execute(
        "SELECT id FROM session ORDER BY (ended_ts IS NULL) DESC, started_ts DESC LIMIT 1"
    ).fetchone()
    return int(row["id"]) if row else None


def delete_session(session_id: int) -> None:
    with _lock:
        _db().execute("DELETE FROM fix WHERE session_id = ?", (session_id,))
        _db().execute("DELETE FROM event WHERE session_id = ?", (session_id,))
        _db().execute("DELETE FROM session_segment WHERE session_id = ?", (session_id,))
        _db().execute("UPDATE sample SET session_id = NULL WHERE session_id = ?",
                      (session_id,))
        _db().execute("DELETE FROM session WHERE id = ?", (session_id,))
        _db().commit()


# ─── Mow-history compatibility layer ──────────────────────────────────────────
# These mirror the signatures previously provided by planner.py so callers do
# not need to change.  mow_history is now a projection of the session table.

def load_mow_history() -> dict:
    """Return {date_str: {mow_sec, complete, last_updated}} derived from sessions."""
    rows = _db().execute(
        "SELECT local_date, SUM(mow_sec) AS mow_sec, MIN(complete) AS complete, "
        "MAX(COALESCE(ended_ts, last_mow_ts, started_ts)) AS updated "
        "FROM session GROUP BY local_date"
    ).fetchall()
    return {
        r["local_date"]: {
            "mow_sec": int(r["mow_sec"] or 0),
            "complete": bool(r["complete"]),
            "last_updated": dt.datetime.fromtimestamp(
                r["updated"]).isoformat(timespec="seconds") if r["updated"] else None,
        }
        for r in rows
        if (r["mow_sec"] or 0) > 0
    }


def record_mowing_day(date: dt.date, mow_sec: int, complete: bool = True) -> None:
    """
    Legacy entry point: attribute *mow_sec* to *date* without a live session.

    The sampler no longer needs this — it maintains the session rollup directly —
    but it is kept so external callers and the importer can inject history.
    """
    if mow_sec <= 0:
        return
    date_str = date.isoformat()
    with _lock:
        row = _db().execute(
            "SELECT id FROM session WHERE local_date = ? AND source = 'legacy'",
            (date_str,),
        ).fetchone()
        if row:
            _db().execute(
                "UPDATE session SET mow_sec = mow_sec + ?, complete = ? WHERE id = ?",
                (mow_sec, int(complete), row["id"]),
            )
        else:
            noon = int(dt.datetime.combine(date, dt.time(12, 0)).timestamp())
            _db().execute(
                "INSERT INTO session (started_ts, ended_ts, last_mow_ts, local_date, "
                "mow_sec, complete, source, end_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, 'legacy', 'imported')",
                (noon, noon + mow_sec, noon + mow_sec, date_str, mow_sec, int(complete)),
            )
        _db().commit()


def get_last_mow_date(days_back: int = 60) -> Optional[dt.date]:
    """Most recent date before today with recorded mowing activity."""
    today = dt.date.today().isoformat()
    cutoff = (dt.date.today() - dt.timedelta(days=days_back)).isoformat()
    row = _db().execute(
        "SELECT local_date FROM session WHERE local_date < ? AND local_date >= ? "
        "AND mow_sec > 0 ORDER BY local_date DESC LIMIT 1",
        (today, cutoff),
    ).fetchone()
    return dt.date.fromisoformat(row["local_date"]) if row else None


def get_mow_sec_today() -> int:
    """Total mowing seconds recorded for today, including any open session."""
    row = _db().execute(
        "SELECT COALESCE(SUM(mow_sec), 0) FROM session WHERE local_date = ?",
        (dt.date.today().isoformat(),),
    ).fetchone()
    return int(row[0])


# ─── Retention ────────────────────────────────────────────────────────────────

def prune(sample_days: int = SAMPLE_RETAIN_DAYS,
          fix_days: int = FIX_RETAIN_DAYS,
          event_days: int = EVENT_RETAIN_DAYS) -> None:
    """Drop raw time-series rows older than the retention window."""
    now = int(dt.datetime.now().timestamp())
    with _lock:
        _db().execute("DELETE FROM sample WHERE ts < ?", (now - sample_days * 86400,))
        _db().execute("DELETE FROM fix WHERE ts < ?", (now - fix_days * 86400,))
        event_cutoff = now - event_days * 86400
        _db().execute("DELETE FROM event WHERE ts < ?", (event_cutoff,))
        _db().execute(
            "DELETE FROM command_record WHERE state IN ('observed', 'failed', 'timed_out') "
            "AND sent_at < ?",
            (event_cutoff,),
        )
        _db().commit()


# ─── Legacy JSON import ───────────────────────────────────────────────────────

_LEGACY_SAMPLES = Path("runtime_samples.json")
_LEGACY_HISTORY = Path("mow_history.json")


def import_legacy_json(
    samples_path: Path = _LEGACY_SAMPLES,
    history_path: Path = _LEGACY_HISTORY,
) -> None:
    """
    One-shot import of the old JSON stores.  Idempotent: the guard is the
    presence of imported *sessions*, not samples, because ``prune()`` legitimately
    empties the sample table once the imported data ages past the retention
    window — re-importing then would duplicate every session.
    """
    already = _db().execute(
        "SELECT COUNT(*) FROM session WHERE source = 'import'"
    ).fetchone()[0]
    if not already:
        _import_samples(samples_path)
    _import_history(history_path)


def _import_samples(path: Path) -> None:
    if not path.exists():
        return
    try:
        samples = json.loads(path.read_text()).get("samples", [])
    except Exception as exc:
        logger.warning("Could not import %s: %s", path, exc)
        return
    if not samples:
        return

    samples = sorted(samples, key=lambda s: s["ts"])
    sessions = _reconstruct_sessions(samples)

    with _lock:
        sid_by_index: dict[int, int] = {}
        for idx, sess in enumerate(sessions):
            cur = _db().execute(
                "INSERT INTO session (started_ts, ended_ts, last_mow_ts, local_date, "
                "mow_sec, charge_sec, search_sec, battery_start, battery_end, "
                "battery_min, complete, source, end_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'import', 'reconstructed')",
                (sess["started_ts"], sess["ended_ts"], sess["last_mow_ts"],
                 _local_date(sess["started_ts"]), sess["mow_sec"], sess["charge_sec"],
                 sess["search_sec"], sess["battery_start"], sess["battery_end"],
                 sess["battery_min"]),
            )
            sid_by_index[idx] = int(cur.lastrowid)

        for s in samples:
            sid = None
            for idx, sess in enumerate(sessions):
                if sess["started_ts"] <= s["ts"] <= sess["ended_ts"]:
                    sid = sid_by_index[idx]
                    break
            _db().execute(
                "INSERT OR IGNORE INTO sample "
                "(ts, session_id, battery, activity, charging) VALUES (?, ?, ?, ?, ?)",
                (s["ts"], sid, s.get("battery"), s.get("activity"),
                 int(bool(s.get("charging")))),
            )
        _db().commit()
    logger.info("Imported %d samples and %d reconstructed sessions from %s",
                len(samples), len(sessions), path)


def _reconstruct_sessions(samples: Iterable[dict]) -> list[dict]:
    """
    Group historical samples into sessions using the same idle-gap rule the
    live sampler applies, so imported history is comparable with new data.
    """
    sessions: list[dict] = []
    cur: Optional[dict] = None
    prev_ts: Optional[int] = None

    for s in samples:
        ts, act, batt = s["ts"], s.get("activity"), s.get("battery")
        interval = min(ts - prev_ts, 300) if prev_ts is not None else 0
        prev_ts = ts

        if act == _MOW:
            if cur is None:
                cur = {"started_ts": ts, "last_mow_ts": ts, "ended_ts": ts,
                       "mow_sec": 0, "charge_sec": 0, "search_sec": 0,
                       "battery_start": batt, "battery_end": batt,
                       "battery_min": batt}
            else:
                cur["mow_sec"] += max(0, min(ts - cur["last_mow_ts"], 300))
            cur["last_mow_ts"] = ts
            cur["ended_ts"] = ts
            if batt is not None:
                cur["battery_min"] = batt if cur["battery_min"] is None \
                    else min(cur["battery_min"], batt)
                cur["battery_end"] = batt
        elif cur is not None:
            if act == _CHARGING:
                cur["charge_sec"] += interval
            elif act in _SEARCHING:
                cur["search_sec"] += interval
            if ts - cur["last_mow_ts"] > SESSION_END_IDLE_S:
                cur["ended_ts"] = cur["last_mow_ts"]
                sessions.append(cur)
                cur = None

    if cur is not None:
        cur["ended_ts"] = cur["last_mow_ts"]
        sessions.append(cur)
    return [s for s in sessions if s["mow_sec"] > 0]


def _import_history(path: Path) -> None:
    """Import daily totals for days the sample import did not already cover."""
    if not path.exists():
        return
    try:
        history = json.loads(path.read_text())
    except Exception as exc:
        logger.warning("Could not import %s: %s", path, exc)
        return

    covered = {
        r["local_date"] for r in
        _db().execute("SELECT DISTINCT local_date FROM session").fetchall()
    }
    imported = 0
    for date_str, entry in history.items():
        if date_str in covered:
            continue
        mow_sec = int(entry.get("mow_sec", 0))
        if mow_sec <= 0:
            continue
        try:
            record_mowing_day(dt.date.fromisoformat(date_str), mow_sec,
                              complete=bool(entry.get("complete", False)))
            imported += 1
        except ValueError:
            continue
    if imported:
        logger.info("Imported %d legacy mow-history days from %s", imported, path)
