from __future__ import annotations

import json
import hashlib
import os
import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta

from person_tracking import ATTENTIVE_BEHAVIORS, BEHAVIOR_KEYS
from report_qualification import QUALIFICATION_TOLERANCE_SECONDS

LOGIN_IDLE_SECONDS = 7 * 24 * 60 * 60
LOGIN_ACTIVITY_INTERVAL = 60


_SESSION_METADATA_SELECT = """
    SELECT
        sessions.id,
        sessions.name,
        sessions.owner_id,
        rooms.name AS room_name,
        courses.name AS course_name,
        sessions.source_type,
        sessions.source_label,
        sessions.recording_started_at,
        sessions.recording_ended_at,
        sessions.analysis_interval_seconds,
        sessions.report_policy_json,
        sessions.created_at,
        sessions.ended_at,
        sessions.status,
        deletions.state AS deletion_state
    FROM class_sessions AS sessions
    LEFT JOIN rooms ON rooms.id = sessions.room_id
    LEFT JOIN courses ON courses.id = sessions.course_id
    LEFT JOIN manual_session_deletions AS deletions ON deletions.session_key = session_deletion_key(sessions.id)
"""


def _utc_now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean_text(value, fallback="", max_length=120):
    text = str(value or "").strip()
    return (text or fallback)[:max_length]


def validate_session_id(value):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > 160 or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Invalid analysis session ID")
    return value


def deletion_key(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _parse_recording_start(value):
    text = _clean_text(value, max_length=40)
    if not text:
        return datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.now().astimezone().isoformat(timespec="seconds")
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.isoformat(timespec="seconds")


def _decode_session_metadata(row):
    result = dict(row)
    result["report_policy"] = json.loads(result.pop("report_policy_json") or "null")
    result["deletion_pending"] = result.pop("deletion_state", None) == "pending"
    return result


class SessionDatabase:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._write_lock = threading.RLock()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.create_function("session_deletion_key", 1, deletion_key, deterministic=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self):
        with self._write_lock, self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE
                );

                CREATE TABLE IF NOT EXISTS courses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE
                );

                CREATE TABLE IF NOT EXISTS class_sessions (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_id TEXT,
                    room_id INTEGER,
                    course_id INTEGER,
                    source_type TEXT,
                    source_label TEXT,
                    recording_started_at TEXT NOT NULL,
                    recording_ended_at TEXT,
                    analysis_interval_seconds INTEGER NOT NULL DEFAULT 30,
                    created_at TEXT NOT NULL,
                    ended_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    FOREIGN KEY (room_id) REFERENCES rooms(id),
                    FOREIGN KEY (course_id) REFERENCES courses(id)
                );

                CREATE TABLE IF NOT EXISTS session_tracks (
                    session_id TEXT NOT NULL,
                    track_id INTEGER NOT NULL,
                    first_seen_seconds REAL NOT NULL,
                    last_seen_seconds REAL NOT NULL,
                    visible_seconds REAL NOT NULL,
                    attention_rate REAL NOT NULL,
                    current_behavior TEXT NOT NULL,
                    behavior_seconds_json TEXT NOT NULL,
                    event_counts_json TEXT NOT NULL,
                    active INTEGER NOT NULL,
                    PRIMARY KEY (session_id, track_id),
                    FOREIGN KEY (session_id)
                        REFERENCES class_sessions(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS behavior_events (
                    session_id TEXT NOT NULL,
                    track_id INTEGER NOT NULL,
                    event_index INTEGER NOT NULL,
                    behavior TEXT NOT NULL,
                    start_seconds REAL NOT NULL,
                    end_seconds REAL NOT NULL,
                    duration_seconds REAL NOT NULL,
                    avg_confidence REAL NOT NULL,
                    PRIMARY KEY (session_id, track_id, event_index),
                    FOREIGN KEY (session_id, track_id)
                        REFERENCES session_tracks(session_id, track_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS evidence_images (
                    session_id TEXT NOT NULL,
                    track_id INTEGER NOT NULL,
                    evidence_key TEXT NOT NULL,
                    event_index INTEGER,
                    kind TEXT NOT NULL,
                    behavior TEXT NOT NULL,
                    captured_seconds REAL NOT NULL,
                    filename TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    file_size INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (session_id, track_id, evidence_key),
                    FOREIGN KEY (session_id, track_id)
                        REFERENCES session_tracks(session_id, track_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS track_time_buckets (
                    session_id TEXT NOT NULL,
                    track_id INTEGER NOT NULL,
                    bucket_start_seconds REAL NOT NULL,
                    visible_seconds REAL NOT NULL,
                    behavior_seconds_json TEXT NOT NULL,
                    event_counts_json TEXT NOT NULL,
                    PRIMARY KEY (
                        session_id,
                        track_id,
                        bucket_start_seconds
                    ),
                    FOREIGN KEY (session_id, track_id)
                        REFERENCES session_tracks(session_id, track_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_room_course
                    ON class_sessions(room_id, course_id);
                CREATE INDEX IF NOT EXISTS idx_events_session_time
                    ON behavior_events(session_id, start_seconds);
                CREATE INDEX IF NOT EXISTS idx_evidence_session_time
                    ON evidence_images(session_id, captured_seconds);
                CREATE INDEX IF NOT EXISTS idx_buckets_session_time
                    ON track_time_buckets(session_id, bucket_start_seconds);

                CREATE TABLE IF NOT EXISTS video_uploads (
                    upload_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    path_key TEXT NOT NULL UNIQUE,
                    path TEXT NOT NULL,
                    identity_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS manual_session_deletions (
                    session_key TEXT PRIMARY KEY,
                    owner_key TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS login_sessions (
                    id TEXT NOT NULL PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    last_activity INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('active', 'expired', 'revoked'))
                );
                """
            )
            previous_deletion_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(session_deletions)")
            }
            # Only the earlier manual-delete schema belongs to this feature.
            # The unrelated retention draft has different ownership/required fields.
            if {"session_key", "owner_key", "state", "created_at"} <= previous_deletion_columns:
                connection.execute(
                    "INSERT OR IGNORE INTO manual_session_deletions(session_key, owner_key, state, created_at) "
                    "SELECT session_key, owner_key, state, created_at FROM session_deletions"
                )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(class_sessions)")
            }
            for name, definition in (
                ("owner_id", "TEXT"),
                ("recording_ended_at", "TEXT"),
                ("analysis_interval_seconds", "INTEGER NOT NULL DEFAULT 30"),
                ("report_policy_json", "TEXT"),
                ("video_source_json", "TEXT"),
            ):
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE class_sessions ADD COLUMN {name} {definition}"
                    )
            event_columns = {row["name"] for row in connection.execute("PRAGMA table_info(behavior_events)")}
            if "observed_segments_json" not in event_columns:
                connection.execute("ALTER TABLE behavior_events ADD COLUMN observed_segments_json TEXT NOT NULL DEFAULT '[]'")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_owner_created "
                "ON class_sessions(owner_id, created_at)"
            )

    @staticmethod
    def _login_session_state(connection, login_id, owner_id, now):
        row = connection.execute(
            "SELECT owner_id, last_activity, state FROM login_sessions WHERE id = ?",
            (login_id,),
        ).fetchone()
        if not row:
            return "missing", None
        if row["owner_id"] != owner_id:
            return "invalid", None
        deadline = row["last_activity"] + LOGIN_IDLE_SECONDS
        if row["state"] != "active":
            return row["state"], deadline
        return ("due" if now >= deadline else "active"), deadline

    def login_session_status(self, login_id, owner_id, now):
        with self._connection() as connection:
            state, deadline = self._login_session_state(connection, login_id, owner_id, now)
        if state == "due":
            return self.update_login_session(login_id, owner_id, now)
        return state, deadline

    def update_login_session(self, login_id, owner_id, now, *, allow_create=False, activity=False):
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state, deadline = self._login_session_state(connection, login_id, owner_id, now)
            if state == "missing" and allow_create:
                connection.execute(
                    "INSERT INTO login_sessions (id, owner_id, last_activity, state) VALUES (?, ?, ?, 'active')",
                    (login_id, owner_id, now),
                )
                return "active", now + LOGIN_IDLE_SECONDS
            if state == "due":
                connection.execute("UPDATE login_sessions SET state = 'expired' WHERE id = ?", (login_id,))
                return "expired", deadline
            if state == "active" and activity and now >= deadline - LOGIN_IDLE_SECONDS + LOGIN_ACTIVITY_INTERVAL:
                connection.execute("UPDATE login_sessions SET last_activity = ? WHERE id = ?", (now, login_id))
                return "active", now + LOGIN_IDLE_SECONDS
            return state, deadline

    def revoke_login_session(self, login_id, owner_id, now):
        with self._write_lock, self._connection() as connection:
            connection.execute(
                "INSERT INTO login_sessions (id, owner_id, last_activity, state) VALUES (?, ?, ?, 'revoked') "
                "ON CONFLICT (id) DO UPDATE SET state = 'revoked' "
                "WHERE login_sessions.owner_id = excluded.owner_id AND login_sessions.state = 'active'",
                (login_id, owner_id, now),
            )

    def initialize_local_accounts(self):
        with self._write_lock, self._connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS local_account (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    id TEXT NOT NULL UNIQUE,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    credential_version INTEGER NOT NULL DEFAULT 1,
                    attempt_window INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0
                )
            """)

    def has_local_account(self):
        with self._connection() as connection:
            return connection.execute("SELECT 1 FROM local_account WHERE slot = 1").fetchone() is not None

    def create_local_account(self, user_id, username, password_hash):
        with self._write_lock, self._connection() as connection:
            return connection.execute(
                "INSERT INTO local_account (slot, id, username, password_hash) VALUES (1, ?, ?, ?) "
                "ON CONFLICT (slot) DO NOTHING", (user_id, username, password_hash),
            ).rowcount == 1

    def reserve_local_login_attempt(self, now):
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = connection.execute("SELECT * FROM local_account WHERE slot = 1").fetchone()
            if not account:
                return None, 0
            elapsed = now - account["attempt_window"]
            if 0 <= elapsed < 60:
                if account["attempts"] >= 5:
                    return None, 60 - elapsed
                connection.execute("UPDATE local_account SET attempts = attempts + 1 WHERE slot = 1")
            else:
                connection.execute("UPDATE local_account SET attempt_window = ?, attempts = 1 WHERE slot = 1", (now,))
            return dict(account), 0

    def start_local_login(self, login_id, user_id, credential_version, now):
        with self._write_lock, self._connection() as connection:
            return connection.execute(
                "INSERT INTO login_sessions (id, owner_id, last_activity, state) "
                "SELECT ?, id, ?, 'active' FROM local_account WHERE id = ? AND credential_version = ?",
                (login_id, now, user_id, credential_version),
            ).rowcount == 1

    def reset_local_password(self, password_hash):
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE local_account SET password_hash = ?, credential_version = credential_version + 1, "
                "attempt_window = 0, attempts = 0 WHERE slot = 1", (password_hash,),
            ).rowcount == 1
            if changed:
                connection.execute(
                    "UPDATE login_sessions SET state = 'revoked' "
                    "WHERE owner_id = (SELECT id FROM local_account WHERE slot = 1) AND state = 'active'",
                )
            return changed

    def _catalog_id(self, connection, table, name):
        clean_name = _clean_text(name, "ไม่ระบุ", 100)
        connection.execute(
            f"INSERT OR IGNORE INTO {table}(name) VALUES (?)",
            (clean_name,),
        )
        row = connection.execute(
            f"SELECT id FROM {table} WHERE name = ?",
            (clean_name,),
        ).fetchone()
        return int(row["id"])

    def upsert_session(
        self,
        session_id,
        *,
        name,
        room_name,
        course_name,
        source_type,
        source_label,
        owner_id=None,
        analysis_interval_seconds=30,
        recording_started_at=None,
        reset_tracking=False,
        report_policy=None,
        video_source_binding=None,
    ):
        session_id = validate_session_id(session_id)
        owner_id = _clean_text(owner_id, max_length=64) or None
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM manual_session_deletions WHERE session_key = ?",
                                  (deletion_key(session_id),)).fetchone():
                raise ValueError("Analysis session is not available")
            existing = connection.execute(
                "SELECT owner_id FROM class_sessions WHERE id = ?", (session_id,),
            ).fetchone()
            if existing and existing["owner_id"] != owner_id:
                raise ValueError("Analysis session is not available")
            room_id = self._catalog_id(connection, "rooms", room_name)
            course_id = self._catalog_id(connection, "courses", course_name)
            connection.execute(
                """
                INSERT INTO class_sessions(
                    id, name, owner_id, room_id, course_id, source_type,
                    source_label, recording_started_at, recording_ended_at,
                    analysis_interval_seconds, created_at, ended_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 'active')
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    owner_id = excluded.owner_id,
                    room_id = excluded.room_id,
                    course_id = excluded.course_id,
                    source_type = excluded.source_type,
                    source_label = excluded.source_label,
                    recording_started_at = excluded.recording_started_at,
                    recording_ended_at = NULL,
                    analysis_interval_seconds = excluded.analysis_interval_seconds,
                    ended_at = NULL,
                    status = 'active'
                """,
                (
                    session_id,
                    _clean_text(name, session_id, 120),
                    owner_id,
                    room_id,
                    course_id,
                    _clean_text(source_type, max_length=20),
                    _clean_text(source_label, max_length=260),
                    _parse_recording_start(recording_started_at),
                    max(15, min(300, int(analysis_interval_seconds))),
                    _utc_now(),
                ),
            )
            if reset_tracking:
                connection.execute(
                    "DELETE FROM session_tracks WHERE session_id = ?",
                    (session_id,),
                )
            if report_policy is not None:
                connection.execute(
                    "UPDATE class_sessions SET report_policy_json = ? WHERE id = ?",
                    (json.dumps(report_policy), session_id),
                )
            if reset_tracking or video_source_binding is not None:
                connection.execute(
                    "UPDATE class_sessions SET video_source_json = ? WHERE id = ?",
                    (json.dumps(video_source_binding) if video_source_binding else None, session_id),
                )

    def register_video_upload(self, upload_id, owner_id, binding):
        path = os.path.realpath(binding["path"])
        with self._write_lock, self._connection() as connection:
            connection.execute(
                "INSERT INTO video_uploads(upload_id, owner_id, path_key, path, identity_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (upload_id, owner_id, os.path.normcase(path), path,
                 json.dumps(binding["identity"]), _utc_now()),
            )

    def video_upload(self, *, upload_id=None, path=None):
        if upload_id is not None:
            query, value = "upload_id = ?", upload_id
        elif path is not None:
            query, value = "path_key = ?", os.path.normcase(os.path.realpath(path))
        else:
            return None
        with self._connection() as connection:
            row = connection.execute(
                f"SELECT upload_id, owner_id, path, identity_json FROM video_uploads WHERE {query}",
                (value,),
            ).fetchone()
        if row is None:
            return None
        return {"upload_id": row["upload_id"], "owner_id": row["owner_id"],
                "binding": {"path": row["path"], "identity": json.loads(row["identity_json"])}}

    def video_source_binding(self, session_id):
        with self._connection() as connection:
            row = connection.execute(
                "SELECT video_source_json FROM class_sessions WHERE id = ?", (session_id,),
            ).fetchone()
        return json.loads(row["video_source_json"]) if row and row["video_source_json"] else None

    def deletion_record(self, session_id):
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM manual_session_deletions WHERE session_key = ?",
                                     (deletion_key(session_id),)).fetchone()
        return dict(row) if row else None

    def deletion_keys(self):
        with self._connection() as connection:
            return {row[0] for row in connection.execute("SELECT session_key FROM manual_session_deletions")}

    def begin_session_deletion(self, session_id, owner_id):
        validate_session_id(session_id)
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute("SELECT owner_key FROM manual_session_deletions WHERE session_key = ?",
                                          (deletion_key(session_id),)).fetchone()
            stored = connection.execute("SELECT owner_id FROM class_sessions WHERE id = ?", (session_id,)).fetchone()
            if (previous and previous["owner_key"] != deletion_key(owner_id)) or (
                    not previous and (stored is None or stored["owner_id"] != owner_id)):
                raise LookupError("Analysis session not found")
            connection.execute(
                "INSERT OR IGNORE INTO manual_session_deletions(session_key, owner_key, state, created_at) VALUES (?, ?, 'pending', ?)",
                (deletion_key(session_id), deletion_key(owner_id), _utc_now()),
            )

    def complete_session_deletion(self, session_id, owner_id):
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record = connection.execute("SELECT owner_key FROM manual_session_deletions WHERE session_key = ?",
                                        (deletion_key(session_id),)).fetchone()
            if record is None or record["owner_key"] != deletion_key(owner_id):
                raise LookupError("Analysis session not found")
            connection.execute("DELETE FROM class_sessions WHERE id = ?", (session_id,))
            connection.execute("UPDATE manual_session_deletions SET state = 'complete' WHERE session_key = ?",
                               (deletion_key(session_id),))

    def sync_tracking(self, session_id, tracks):
        if not tracks:
            return
        with self._write_lock, self._connection() as connection:
            for track in tracks:
                track_id = int(track["track_id"])
                connection.execute(
                    """
                    INSERT INTO session_tracks(
                        session_id, track_id, first_seen_seconds,
                        last_seen_seconds, visible_seconds, attention_rate,
                        current_behavior, behavior_seconds_json,
                        event_counts_json, active
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, track_id) DO UPDATE SET
                        first_seen_seconds = excluded.first_seen_seconds,
                        last_seen_seconds = excluded.last_seen_seconds,
                        visible_seconds = excluded.visible_seconds,
                        attention_rate = excluded.attention_rate,
                        current_behavior = excluded.current_behavior,
                        behavior_seconds_json = excluded.behavior_seconds_json,
                        event_counts_json = excluded.event_counts_json,
                        active = excluded.active
                    """,
                    (
                        session_id,
                        track_id,
                        track["first_seen_seconds"],
                        track["last_seen_seconds"],
                        track["visible_seconds"],
                        track["attention_rate"],
                        track["current_behavior"],
                        json.dumps(track["behavior_seconds"]),
                        json.dumps(track["event_counts"]),
                        1 if track.get("active") else 0,
                    ),
                )
                for event in track.get("events", []):
                    connection.execute(
                        """
                        INSERT INTO behavior_events(
                            session_id, track_id, event_index, behavior,
                            start_seconds, end_seconds, duration_seconds,
                            avg_confidence, observed_segments_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id, track_id, event_index)
                        DO UPDATE SET
                            behavior = excluded.behavior,
                            start_seconds = excluded.start_seconds,
                            end_seconds = excluded.end_seconds,
                            duration_seconds = excluded.duration_seconds,
                            avg_confidence = excluded.avg_confidence,
                            observed_segments_json = excluded.observed_segments_json
                        """,
                        (
                            session_id,
                            track_id,
                            event["event_index"],
                            event["behavior"],
                            event["start_seconds"],
                            event["end_seconds"],
                            event["duration_seconds"],
                            event["avg_confidence"],
                            json.dumps(event.get("observed_segments", [])),
                        ),
                    )
                for bucket in track.get("buckets", []):
                    connection.execute(
                        """
                        INSERT INTO track_time_buckets(
                            session_id, track_id, bucket_start_seconds,
                            visible_seconds, behavior_seconds_json,
                            event_counts_json
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(
                            session_id, track_id, bucket_start_seconds
                        ) DO UPDATE SET
                            visible_seconds = excluded.visible_seconds,
                            behavior_seconds_json =
                                excluded.behavior_seconds_json,
                            event_counts_json = excluded.event_counts_json
                        """,
                        (
                            session_id,
                            track_id,
                            bucket["bucket_start_seconds"],
                            bucket["visible_seconds"],
                            json.dumps(bucket["behavior_seconds"]),
                            json.dumps(bucket["event_counts"]),
                        ),
                    )

    def add_evidence(
        self,
        session_id,
        *,
        track_id,
        evidence_key,
        event_index,
        kind,
        behavior,
        captured_seconds,
        filename,
        width,
        height,
        file_size,
    ):
        with self._write_lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO evidence_images(
                    session_id, track_id, evidence_key, event_index, kind,
                    behavior, captured_seconds, filename, width, height,
                    file_size, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, track_id, evidence_key)
                DO UPDATE SET
                    event_index = excluded.event_index,
                    kind = excluded.kind,
                    behavior = excluded.behavior,
                    captured_seconds = excluded.captured_seconds,
                    filename = excluded.filename,
                    width = excluded.width,
                    height = excluded.height,
                    file_size = excluded.file_size
                """,
                (
                    session_id,
                    int(track_id),
                    _clean_text(evidence_key, max_length=80),
                    int(event_index) if event_index is not None else None,
                    _clean_text(kind, max_length=20),
                    _clean_text(behavior, "unknown", 40),
                    max(0.0, float(captured_seconds or 0)),
                    os.path.basename(str(filename or "")),
                    max(1, int(width)),
                    max(1, int(height)),
                    max(0, int(file_size)),
                    _utc_now(),
                ),
            )

    def finish_session(self, session_id, duration_seconds=None, status="completed"):
        if status not in {"completed", "cancelled"}:
            raise ValueError("Invalid session status")
        with self._write_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT source_type, recording_started_at FROM class_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            recording_end = _utc_now()
            if row["source_type"] == "video" and duration_seconds is not None:
                recording_end = (
                    datetime.fromisoformat(row["recording_started_at"])
                    + timedelta(seconds=max(0, float(duration_seconds)))
                ).isoformat(timespec="seconds")
            connection.execute(
                """
                UPDATE class_sessions
                SET status = ?, ended_at = ?, recording_ended_at = ?
                WHERE id = ?
                """,
                (status, _utc_now(), recording_end, session_id),
            )

    def get_session(self, session_id):
        with self._connection() as connection:
            return self._session_metadata(connection, session_id)

    def list_sessions(self, owner_id=None):
        with self._connection() as connection:
            where = "WHERE sessions.owner_id = ? " if owner_id is not None else ""
            rows = connection.execute(
                _SESSION_METADATA_SELECT + where + "ORDER BY sessions.created_at DESC",
                (owner_id,) if owner_id is not None else (),
            ).fetchall()
            return [_decode_session_metadata(row) for row in rows]

    def qualified_attention_rates(self, owner_id=None):
        """Read report attention for all owned rounds without materializing reports."""
        attentive = sorted(ATTENTIVE_BEHAVIORS)
        placeholders = ",".join("?" for _ in attentive)
        where = "AND sessions.owner_id = ?" if owner_id is not None else ""
        parameters = [*attentive, QUALIFICATION_TOLERANCE_SECONDS, float("inf")]
        if owner_id is not None:
            parameters.append(owner_id)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT sessions.id,
                    COALESCE(SUM(events.duration_seconds), 0) AS qualified_seconds,
                    COALESCE(SUM(CASE WHEN events.behavior IN ({placeholders})
                        THEN events.duration_seconds ELSE 0 END), 0) AS attention_seconds
                FROM class_sessions AS sessions
                LEFT JOIN behavior_events AS events
                    ON events.session_id = sessions.id
                    AND events.duration_seconds + ? >= CAST(COALESCE(
                        CASE WHEN json_extract(sessions.report_policy_json, '$.version') >= 3
                        THEN json_extract(sessions.report_policy_json,
                            '$.minimum_behavior_seconds_by_behavior.' || events.behavior) END,
                        json_extract(sessions.report_policy_json, '$.minimum_behavior_seconds')
                    ) AS REAL)
                    AND events.duration_seconds < ?
                    AND json_array_length(events.observed_segments_json) > 0
                WHERE sessions.report_policy_json IS NOT NULL {where}
                GROUP BY sessions.id
                """,
                parameters,
            ).fetchall()
        return {
            row["id"]: round(row["attention_seconds"] / row["qualified_seconds"] * 100, 1)
            if row["qualified_seconds"] > 0 else None
            for row in rows
        }

    def archive_rows(self, session_id):
        with self._connection() as connection:
            tables = {}
            for table in (
                "session_tracks", "behavior_events", "track_time_buckets",
                "evidence_images",
            ):
                rows = connection.execute(
                    f"SELECT * FROM {table} WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
                items = [dict(row) for row in rows]
                for item in items:
                    for key in ("behavior_seconds", "event_counts"):
                        encoded = item.pop(f"{key}_json", None)
                        if encoded is not None:
                            item[key] = json.loads(encoded)
                    if table == "session_tracks":
                        item["active"] = bool(item["active"])
                    item.pop("created_at", None)
                    item.pop("observed_segments_json", None)
                tables[table] = items
            return tables

    def _session_metadata(self, connection, session_id):
        row = connection.execute(
            _SESSION_METADATA_SELECT + "WHERE sessions.id = ?",
            (session_id,),
        ).fetchone()
        return _decode_session_metadata(row) if row is not None else None

    def _empty_totals(self):
        return {
            "visible_seconds": 0.0,
            "behavior_seconds": {key: 0.0 for key in BEHAVIOR_KEYS},
            "event_counts": {key: 0 for key in BEHAVIOR_KEYS},
        }

    def _add_bucket(self, totals, row):
        totals["visible_seconds"] += float(row["visible_seconds"] or 0)
        behavior_seconds = json.loads(row["behavior_seconds_json"])
        event_counts = json.loads(row["event_counts_json"])
        for key in BEHAVIOR_KEYS:
            totals["behavior_seconds"][key] += float(
                behavior_seconds.get(key, 0),
            )
            totals["event_counts"][key] += int(event_counts.get(key, 0))

    def _summary(self, track_id, totals, current_behavior=None):
        visible = totals["visible_seconds"]
        attentive = sum(
            totals["behavior_seconds"][key]
            for key in ATTENTIVE_BEHAVIORS
        )
        return {
            "track_id": int(track_id),
            "current_behavior": current_behavior,
            "visible_seconds": round(visible, 1),
            "attention_seconds": round(attentive, 1),
            "attention_rate": round(
                (attentive / visible) * 100,
                1,
            ) if visible > 0 else 0.0,
            "behavior_seconds": {
                key: round(totals["behavior_seconds"][key], 1)
                for key in BEHAVIOR_KEYS
            },
            "event_counts": dict(totals["event_counts"]),
        }

    def _period_label(self, recording_start, start_seconds, end_seconds):
        try:
            base = datetime.fromisoformat(recording_start)
        except (TypeError, ValueError):
            base = None
        if base is not None:
            start = base + timedelta(seconds=start_seconds)
            end = base + timedelta(seconds=end_seconds)
            return f"{start:%H:%M} - {end:%H:%M}"

        def format_offset(value):
            total = max(0, int(value))
            hours, remainder = divmod(total, 3600)
            minutes, seconds = divmod(remainder, 60)
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

        return f"{format_offset(start_seconds)} - {format_offset(end_seconds)}"

    def _timestamp_label(self, recording_start, seconds):
        try:
            base = datetime.fromisoformat(recording_start)
        except (TypeError, ValueError):
            base = None
        if base is not None:
            value = base + timedelta(seconds=float(seconds or 0))
            return value.strftime("%H:%M:%S")

        total = max(0, int(float(seconds or 0)))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"

    def tracking_report(self, session_id, period_seconds=3600):
        period_seconds = max(60, min(86400, int(period_seconds)))
        with self._connection() as connection:
            metadata = self._session_metadata(connection, session_id)
            if metadata is None:
                return {
                    "session": None,
                    "tracks": [],
                    "period_seconds": period_seconds,
                    "periods": [],
                    "events": [],
                    "evidence": [],
                    "representative_evidence": [],
                }
            track_rows = connection.execute(
                """
                SELECT track_id, current_behavior
                FROM session_tracks
                WHERE session_id = ?
                ORDER BY track_id
                """,
                (session_id,),
            ).fetchall()
            bucket_rows = connection.execute(
                """
                SELECT *
                FROM track_time_buckets
                WHERE session_id = ?
                ORDER BY bucket_start_seconds, track_id
                """,
                (session_id,),
            ).fetchall()
            event_rows = connection.execute(
                """
                SELECT *
                FROM behavior_events
                WHERE session_id = ?
                ORDER BY track_id, start_seconds, event_index
                """,
                (session_id,),
            ).fetchall()
            evidence_rows = connection.execute(
                """
                SELECT
                    evidence.*,
                    events.start_seconds AS event_start_seconds,
                    events.end_seconds AS event_end_seconds,
                    events.duration_seconds AS event_duration_seconds,
                    events.avg_confidence AS event_avg_confidence
                FROM evidence_images AS evidence
                LEFT JOIN behavior_events AS events
                    ON events.session_id = evidence.session_id
                    AND events.track_id = evidence.track_id
                    AND events.event_index = evidence.event_index
                WHERE evidence.session_id = ?
                ORDER BY
                    evidence.track_id,
                    CASE evidence.kind
                        WHEN 'reference' THEN 0
                        ELSE 1
                    END,
                    evidence.captured_seconds
                """,
                (session_id,),
            ).fetchall()

        current_behaviors = {
            int(row["track_id"]): row["current_behavior"]
            for row in track_rows
        }
        overall = defaultdict(self._empty_totals)
        grouped = defaultdict(lambda: defaultdict(self._empty_totals))
        for row in bucket_rows:
            track_id = int(row["track_id"])
            period_index = int(
                float(row["bucket_start_seconds"]) // period_seconds,
            )
            self._add_bucket(overall[track_id], row)
            self._add_bucket(grouped[period_index][track_id], row)

        tracks = [
            self._summary(
                track_id,
                totals,
                current_behaviors.get(track_id),
            )
            for track_id, totals in sorted(overall.items())
        ]
        periods = []
        for period_index, track_totals in sorted(grouped.items()):
            start_seconds = period_index * period_seconds
            end_seconds = start_seconds + period_seconds
            periods.append({
                "start_seconds": start_seconds,
                "end_seconds": end_seconds,
                "label": self._period_label(
                    metadata["recording_started_at"],
                    start_seconds,
                    end_seconds,
                ),
                "tracks": [
                    self._summary(track_id, totals)
                    for track_id, totals in sorted(track_totals.items())
                ],
            })

        events = [
            {
                "track_id": int(row["track_id"]),
                "event_index": int(row["event_index"]),
                "behavior": row["behavior"],
                "start_seconds": round(float(row["start_seconds"]), 3),
                "end_seconds": round(float(row["end_seconds"]), 3),
                "start_time": self._timestamp_label(
                    metadata["recording_started_at"],
                    row["start_seconds"],
                ),
                "end_time": self._timestamp_label(
                    metadata["recording_started_at"],
                    row["end_seconds"],
                ),
                "duration_seconds": round(
                    float(row["duration_seconds"]),
                    1,
                ),
                "avg_confidence": round(
                    float(row["avg_confidence"]),
                    1,
                ),
                "observed_duration_seconds": float(row["duration_seconds"]),
                "observed_segments": json.loads(row["observed_segments_json"]),
            }
            for row in event_rows
        ]

        evidence = []
        for row in evidence_rows:
            item = {
                "track_id": int(row["track_id"]),
                "evidence_key": row["evidence_key"],
                "event_index": row["event_index"],
                "kind": row["kind"],
                "behavior": row["behavior"],
                "captured_seconds": round(
                    float(row["captured_seconds"]),
                    3,
                ),
                "captured_time": self._timestamp_label(
                    metadata["recording_started_at"],
                    row["captured_seconds"],
                ),
                "filename": row["filename"],
                "width": int(row["width"]),
                "height": int(row["height"]),
                "file_size": int(row["file_size"]),
            }
            if row["event_index"] is not None:
                item["event"] = {
                    "start_seconds": round(
                        float(row["event_start_seconds"] or 0),
                        3,
                    ),
                    "end_seconds": round(
                        float(row["event_end_seconds"] or 0),
                        3,
                    ),
                    "duration_seconds": round(
                        float(row["event_duration_seconds"] or 0),
                        3,
                    ),
                    "avg_confidence": round(
                        float(row["event_avg_confidence"] or 0),
                        1,
                    ),
                }
            evidence.append(item)

        representative_evidence = []
        portraits = {item["track_id"]: item for item in evidence if item["evidence_key"] == "portrait"}
        represented_tracks = set()
        for item in evidence:
            track_id = item["track_id"]
            if item["evidence_key"] == "portrait":
                continue
            if track_id in represented_tracks:
                continue
            represented_tracks.add(track_id)
            representative_evidence.append({
                **item,
                "thumbnail_filename": portraits.get(track_id, {}).get("filename"),
            })
        for track_id, item in portraits.items():
            if track_id not in represented_tracks:
                representative_evidence.append({**item, "thumbnail_filename": item["filename"]})
        representative_evidence.sort(key=lambda item: item["track_id"])

        return {
            "session": metadata,
            "tracks": tracks,
            "period_seconds": period_seconds,
            "periods": periods,
            "events": events,
            "evidence": evidence,
            "representative_evidence": representative_evidence,
        }
