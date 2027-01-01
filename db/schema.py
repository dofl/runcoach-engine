"""SQLite schema definition and versioned migrations for RunCoach."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 9

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS athletes (
    athlete_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sex TEXT NOT NULL DEFAULT 'female',
    watch_platform TEXT NOT NULL DEFAULT 'garmin',
    watch_model TEXT NOT NULL DEFAULT 'Garmin Forerunner 165',
    active INTEGER NOT NULL DEFAULT 1,
    shadow_mode INTEGER NOT NULL DEFAULT 0,
    hr_max INTEGER NOT NULL DEFAULT 190,
    hr_rest INTEGER NOT NULL DEFAULT 55,
    lthr INTEGER,
    watch_hr_json TEXT NOT NULL DEFAULT '{}',
    vdot REAL NOT NULL DEFAULT 38.0,
    vdot_updated_at TEXT,
    last_6min_assessment TEXT,
    last_economy_assessment TEXT,
    baseline_efficiency REAL,
    telegram_chat_id TEXT,
    telegram_conversation_id TEXT,
    ics_token TEXT NOT NULL,
    external_calendar_ics_url TEXT NOT NULL DEFAULT '',
    intervals_athlete_id TEXT NOT NULL DEFAULT '',
    intervals_api_key TEXT NOT NULL DEFAULT '',
    garmin_api_key TEXT NOT NULL DEFAULT '',
    weather_lat REAL NOT NULL DEFAULT 52.0907,
    weather_lon REAL NOT NULL DEFAULT 5.1214,
    weather_location TEXT NOT NULL DEFAULT '',
    preferences_json TEXT NOT NULL DEFAULT '{}',
    twin_profile_json TEXT NOT NULL DEFAULT '{}',
    last_optimization_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    athlete_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL DEFAULT '',
    expires_at INTEGER NOT NULL DEFAULT 0,
    external_athlete_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, provider),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activities (
    activity_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    start_time TEXT NOT NULL,
    sport_type TEXT NOT NULL,
    distance_m REAL NOT NULL,
    moving_time_sec INTEGER NOT NULL,
    elapsed_time_sec INTEGER NOT NULL,
    avg_hr REAL,
    max_hr REAL,
    elevation_gain_m REAL NOT NULL DEFAULT 0,
    avg_cadence REAL,
    perceived_effort INTEGER,
    trimp REAL NOT NULL DEFAULT 0,
    rtss REAL NOT NULL DEFAULT 0,
    training_load REAL NOT NULL DEFAULT 0,
    mech_load REAL NOT NULL DEFAULT 0,
    efficiency_factor REAL,
    name TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (athlete_id, source, external_id),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_activities_athlete_time
    ON activities(athlete_id, start_time);

CREATE TABLE IF NOT EXISTS planned_workouts (
    workout_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    workout_type TEXT NOT NULL,
    title TEXT NOT NULL,
    phase TEXT NOT NULL,
    intensity_bucket TEXT NOT NULL,
    total_duration_sec INTEGER NOT NULL,
    estimated_distance_m INTEGER NOT NULL,
    estimated_load REAL NOT NULL,
    steps_json TEXT NOT NULL,
    reasoning TEXT NOT NULL,
    weather_note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    external_sync_id TEXT,
    locked_by_user INTEGER NOT NULL DEFAULT 0,
    physiological_purpose TEXT NOT NULL DEFAULT '',
    rpe_target TEXT NOT NULL DEFAULT '',
    estimated_mech_load REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (athlete_id, scheduled_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_planned_athlete_date
    ON planned_workouts(athlete_id, scheduled_date);

CREATE TABLE IF NOT EXISTS wellness_daily (
    athlete_id TEXT NOT NULL,
    wellness_date TEXT NOT NULL,
    resting_hr REAL,
    hrv_ms REAL,
    hrv_type TEXT NOT NULL DEFAULT '',
    sleep_secs INTEGER,
    respiration_rpm REAL,
    spo2_pct REAL,
    steps INTEGER,
    weight_kg REAL,
    vo2max REAL,
    source TEXT NOT NULL DEFAULT 'intervals',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, wellness_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_wellness_athlete_date
    ON wellness_daily(athlete_id, wellness_date);

CREATE TABLE IF NOT EXISTS readiness_checkins (
    athlete_id TEXT NOT NULL,
    checkin_date TEXT NOT NULL,
    energy INTEGER NOT NULL DEFAULT 4,
    soreness INTEGER NOT NULL DEFAULT 0,
    sleep_quality INTEGER NOT NULL DEFAULT 4,
    sick INTEGER NOT NULL DEFAULT 0,
    resting_hr INTEGER,
    hrv_ms REAL,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, checkin_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS day_overrides (
    athlete_id TEXT NOT NULL,
    override_date TEXT NOT NULL,
    blocked INTEGER NOT NULL DEFAULT 0,
    preferred INTEGER NOT NULL DEFAULT 0,
    max_minutes INTEGER,
    min_minutes INTEGER,
    requested_workout_type TEXT,
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, override_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garmin_pushes (
    athlete_id TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    workout_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    schedule_id TEXT NOT NULL DEFAULT '',
    pushed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, scheduled_date)
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT,
    component TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    duration_ms INTEGER
);

-- Last result per connection (athlete_id '' = not per runner) and per scheduled job ('job:<name>')
CREATE TABLE IF NOT EXISTS service_status (
    service TEXT NOT NULL,
    athlete_id TEXT NOT NULL DEFAULT '',
    ok_at TEXT,
    error_at TEXT,
    error TEXT NOT NULL DEFAULT '',
    limited_since TEXT,
    limited_until TEXT,
    paused_until TEXT,
    duration_ms INTEGER,
    note TEXT,
    PRIMARY KEY (service, athlete_id)
);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    -- '' = the random first password, 'temporary' = given by the admin and must be replaced, 'own'
    password_state TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sessions (
    session_token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
);

-- One row per pair; db/workouts.py keeps every runner in at most one pair per day
CREATE TABLE IF NOT EXISTS joint_run_days (
    run_date TEXT NOT NULL,
    partner_a TEXT NOT NULL,
    partner_b TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (run_date, partner_a)
);

-- Ids of deleted users: never used again, and a late save of a running job can't bring them back
CREATE TABLE IF NOT EXISTS deleted_athletes (
    athlete_id TEXT PRIMARY KEY
);

-- What a joint run replaced on a runner's day, so cancelling can put it back
CREATE TABLE IF NOT EXISTS joint_run_priors (
    run_date TEXT NOT NULL,
    athlete_id TEXT NOT NULL,
    prior_json TEXT NOT NULL,
    PRIMARY KEY (run_date, athlete_id),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL DEFAULT '',
    auth TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS coach_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS app_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '/?tab=notifications',
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS workout_routes (
    route_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    option_index INTEGER NOT NULL DEFAULT 0,
    label TEXT NOT NULL,
    compass_dir TEXT NOT NULL DEFAULT '',
    bearing_deg REAL NOT NULL DEFAULT 0,
    costing TEXT NOT NULL DEFAULT 'pedestrian',
    distance_m REAL NOT NULL,
    target_distance_m REAL NOT NULL,
    elevation_gain_m REAL NOT NULL DEFAULT 0,
    quality_score REAL NOT NULL DEFAULT 0,
    start_lat REAL NOT NULL,
    start_lon REAL NOT NULL,
    start_name TEXT NOT NULL DEFAULT '',
    track_json TEXT NOT NULL,
    waypoints_json TEXT NOT NULL,
    encoded_path TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    rungo_route_id TEXT NOT NULL DEFAULT '',
    rungo_url TEXT NOT NULL DEFAULT '',
    garmin_course_id TEXT NOT NULL DEFAULT '',
    garmin_course_url TEXT NOT NULL DEFAULT '',
    is_selected INTEGER NOT NULL DEFAULT 0,
    is_favorite INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_workout_routes_athlete_date
    ON workout_routes(athlete_id, scheduled_date);

-- GPS history for the local route planner (opt-in). `path` is a Polyline5 string, '' = run without usable GPS
CREATE TABLE IF NOT EXISTS run_tracks (
    athlete_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY (athlete_id, external_id),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);
"""

_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("athletes", "telegram_conversation_id", "TEXT"),
    ("athletes", "twin_profile_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("athletes", "last_optimization_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("athletes", "weather_location", "TEXT NOT NULL DEFAULT ''"),
    ("athletes", "garmin_api_key", "TEXT NOT NULL DEFAULT ''"),
    ("athletes", "watch_hr_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("garmin_pushes", "schedule_id", "TEXT NOT NULL DEFAULT ''"),
    ("activities", "mech_load", "REAL NOT NULL DEFAULT 0"),
    ("planned_workouts", "physiological_purpose", "TEXT NOT NULL DEFAULT ''"),
    ("planned_workouts", "rpe_target", "TEXT NOT NULL DEFAULT ''"),
    ("planned_workouts", "estimated_mech_load", "REAL NOT NULL DEFAULT 0"),
    ("workout_routes", "garmin_course_id", "TEXT NOT NULL DEFAULT ''"),
    ("workout_routes", "garmin_course_url", "TEXT NOT NULL DEFAULT ''"),
    ("day_overrides", "min_minutes", "INTEGER"),
    ("sync_logs", "duration_ms", "INTEGER"),
    ("service_status", "note", "TEXT"),
    ("users", "password_state", "TEXT NOT NULL DEFAULT ''"),
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _missing_columns(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    columns = {table: _table_columns(conn, table) for table in {t for t, _c, _d in _COLUMN_MIGRATIONS}}
    return [(t, c, d) for t, c, d in _COLUMN_MIGRATIONS if columns[t] and c not in columns[t]]


def _one_joint_run_a_day(conn: sqlite3.Connection) -> bool:
    """True for the old joint_run_days table, keyed on the date alone."""
    return [row["name"] for row in conn.execute("PRAGMA table_info(joint_run_days)") if row["pk"]] == ["run_date"]


# The app looked for the sent course in the wrong place and logged these warnings for routes that were queued.
# What is left is true for every one of them. Newer warnings have another text and stay.
_FALSE_WATCH_WARNINGS = (
    "component = 'garmin_push' AND status = 'warning' AND ("
    "message LIKE 'Route staat in Garmin Connect, maar is niet naar je horloge gestuurd.%'"
    " OR message LIKE 'Route staat in Garmin Connect. Versturen naar je horloge is niet te controleren.%')"
)


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Create schema if absent and apply idempotent versioned migrations."""
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(SCHEMA_SQL)

    # Missing columns are added whatever the version says: a database from another branch can carry a higher number
    # and would otherwise skip them. The version is never lowered.
    if _missing_columns(conn):
        conn.execute("BEGIN IMMEDIATE")  # one process at a time: web, bot and scheduler start together
        for table, column, col_def in _missing_columns(conn):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")
            # Tied to adding the column, not to user_version: databases with the same number can differ
            if (table, column) == ("users", "password_state"):  # a password that was ever changed is known to somebody
                conn.execute("UPDATE users SET password_state = 'own' WHERE updated_at <> created_at")
    # One joint run per day for everyone -> one per pair. Decided by the table itself, not by user_version
    if _one_joint_run_a_day(conn):
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if _one_joint_run_a_day(conn):  # another process may just have done it
            conn.execute("ALTER TABLE joint_run_days RENAME TO joint_run_days_old")
            conn.execute(
                "CREATE TABLE joint_run_days (run_date TEXT NOT NULL, partner_a TEXT NOT NULL, partner_b TEXT NOT NULL,"
                " created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (run_date, partner_a))"
            )
            conn.execute("INSERT INTO joint_run_days SELECT run_date, partner_a, partner_b, created_at FROM joint_run_days_old")
            conn.execute("DROP TABLE joint_run_days_old")
    if conn.execute(f"SELECT 1 FROM sync_logs WHERE {_FALSE_WATCH_WARNINGS} LIMIT 1").fetchone():
        conn.execute(
            f"UPDATE sync_logs SET status = 'ok', message = 'Route staat in Garmin Connect.' WHERE {_FALSE_WATCH_WARNINGS}"
        )
    if int(conn.execute("PRAGMA user_version").fetchone()[0]) < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
