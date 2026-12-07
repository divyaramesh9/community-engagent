"""Local user memory for the civic engagement agent.

Run python3 user_db.py to initialize the database. The backend can also
instantiate UserStore directly. Call the write methods only for confirmed
preferences or explicit feedback from the local user.
"""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit



_source_dir = Path(__file__).resolve().parent
DB_PATH = (_source_dir.parent if _source_dir.name == "code" else _source_dir) / "data" / "users.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(user_id)) > 0),
    preferences_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS event_feedback (
    user_id TEXT NOT NULL REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    event_id INTEGER NOT NULL CHECK (event_id > 0),
    reaction TEXT NOT NULL CHECK (reaction IN ('like', 'dismiss')),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, event_id)
);

CREATE TABLE IF NOT EXISTS feedback_actions (
    user_id TEXT NOT NULL, action_id TEXT NOT NULL, event_id INTEGER NOT NULL, reaction TEXT NOT NULL,
    PRIMARY KEY(user_id, action_id)
);

CREATE TABLE IF NOT EXISTS calendar_entries (
    entry_id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES user_profiles(user_id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
    event_id INTEGER CHECK (event_id > 0),
    location TEXT,
    source_url TEXT
);

CREATE INDEX IF NOT EXISTS calendar_by_start ON calendar_entries(user_id, starts_at);
"""


def _calendar_interval(starts_at, ends_at):
    def as_utc(value):
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("calendar times must be timezone-aware datetimes")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

    start, end = as_utc(starts_at), as_utc(ends_at)
    if end <= start:
        raise ValueError("ends_at must be after starts_at")
    return start, end


def _calendar_source_url(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("source_url must be an HTTP or HTTPS URL")
    value = value.strip()
    if not value:
        return None
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"} or not parts.hostname
        or parts.username is not None or any(char.isspace() for char in value)
    ):
        raise ValueError("source_url must be an HTTP or HTTPS URL without credentials")
    return value


class UserStore:
    """Store confirmed preferences and a user's latest reaction to each event."""

    def __init__(self, path=DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            from calendar_approval import SCHEMA as approval_schema
            db.executescript(SCHEMA + approval_schema)
            db.execute("BEGIN IMMEDIATE")
            if "dismiss_count" not in {r[1] for r in db.execute("PRAGMA table_info(event_feedback)")}:
                db.execute("ALTER TABLE event_feedback ADD COLUMN dismiss_count INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE event_feedback SET dismiss_count=1 WHERE reaction='dismiss'")
            calendar_columns = {row[1] for row in db.execute("PRAGMA table_info(calendar_entries)")}
            if "location" not in calendar_columns:
                db.execute("ALTER TABLE calendar_entries ADD COLUMN location TEXT")
            if "source_url" not in calendar_columns:
                db.execute("ALTER TABLE calendar_entries ADD COLUMN source_url TEXT")
            profiles = db.execute("SELECT user_id FROM user_profiles LIMIT 2").fetchall()
            if len(profiles) > 1:
                raise ValueError("The local user database contains more than one profile")
            # Reuse the profile and feedback saved by the earlier store.
            self._profile_id = profiles[0][0] if profiles else "local"

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def get_preferences(self):
        """Return the saved preferences, or an empty dict for a new user."""
        with self._connect() as db:
            row = db.execute(
                "SELECT preferences_json FROM user_profiles WHERE user_id = ?",
                (self._profile_id,),
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def update_preferences(self, changes):
        """Merge confirmed fields into the profile. A None value clears a field.

        For example, pass {"interests": ["housing"], "borough": "Queens",
        "transport_mode": "transit"} once the user confirms those preferences.
        Store structured preferences here and keep chat messages in session state.
        """
        if not isinstance(changes, dict) or any(
            not isinstance(key, str) or not key.strip() for key in changes
        ):
            raise ValueError("changes must be a dict with nonempty string keys")
        if not changes:
            return self.get_preferences()

        with self._connect() as db:
            # Reserve the write lock before reading so concurrent updates merge.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT preferences_json FROM user_profiles WHERE user_id = ?",
                (self._profile_id,),
            ).fetchone()
            preferences = json.loads(row[0]) if row else {}
            for key, value in changes.items():
                if value is None:
                    preferences.pop(key, None)
                else:
                    preferences[key] = value

            if row is not None or preferences:
                db.execute(
                    """
                    INSERT INTO user_profiles (user_id, preferences_json)
                    VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        preferences_json = excluded.preferences_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (self._profile_id, json.dumps(preferences, allow_nan=False)),
                )
            return preferences

    def set_event_feedback(self, event_id, reaction, *, action_id=None):
        """Save a like or dismissal for an ID from the event database."""
        if type(event_id) is not int or not 0 < event_id < 2**63:
            raise ValueError("event_id must be a positive SQLite integer")
        if reaction not in ("like", "dismiss"):
            raise ValueError("reaction must be 'like' or 'dismiss'")

        if reaction == "dismiss" or action_id is not None:
            if not isinstance(action_id, str) or not action_id.strip():
                raise ValueError("Supply one stable action_id per dismissal")
        with self._connect() as db:
            db.execute(
                "INSERT INTO user_profiles (user_id) VALUES (?) "
                "ON CONFLICT(user_id) DO NOTHING",
                (self._profile_id,),
            )
            if action_id is not None:
                inserted = db.execute("INSERT OR IGNORE INTO feedback_actions VALUES (?, ?, ?, ?)",
                                      (self._profile_id, action_id, event_id, reaction)).rowcount
                if not inserted:
                    previous = db.execute("SELECT event_id,reaction FROM feedback_actions "
                                          "WHERE user_id=? AND action_id=?", (self._profile_id, action_id)).fetchone()
                    if previous != (event_id, reaction):
                        raise ValueError("action_id already identifies a different action")
                    return
            db.execute(
                """
                INSERT INTO event_feedback (user_id, event_id, reaction, dismiss_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, event_id) DO UPDATE SET
                    reaction = excluded.reaction,
                    dismiss_count = dismiss_count + excluded.dismiss_count,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (self._profile_id, event_id, reaction, int(reaction == "dismiss")),
            )

    def clear_like(self, event_id):
        """Undo a like (the event was unsaved). Dismissals are left as they are."""
        if type(event_id) is not int:
            raise ValueError("event_id must be an integer")
        with self._connect() as db:
            db.execute("DELETE FROM event_feedback WHERE user_id=? AND event_id=? "
                       "AND reaction='like' AND dismiss_count=0", (self._profile_id, event_id))
            db.execute("UPDATE event_feedback SET reaction='dismiss' WHERE user_id=? AND event_id=? "
                       "AND reaction='like' AND dismiss_count>0", (self._profile_id, event_id))

    def clear_dismissal(self, event_id):
        """Undo "Not for me": the event shows up again. A like on it is kept."""
        if type(event_id) is not int:
            raise ValueError("event_id must be an integer")
        with self._connect() as db:
            db.execute("DELETE FROM event_feedback WHERE user_id=? AND event_id=? AND reaction='dismiss'",
                       (self._profile_id, event_id))
            db.execute("UPDATE event_feedback SET dismiss_count=0 WHERE user_id=? AND event_id=?",
                       (self._profile_id, event_id))

    def liked_event_ids(self):
        with self._connect() as db:
            return [row[0] for row in db.execute(
                "SELECT event_id FROM event_feedback WHERE user_id=? AND reaction='like'",
                (self._profile_id,))]

    def dismissal_counts(self):
        with self._connect() as db:
            return dict(db.execute("SELECT event_id,dismiss_count FROM event_feedback "
                                   "WHERE user_id=? AND dismiss_count>0", (self._profile_id,)))

    def get_event_feedback(self):
        """Return the user's latest reaction by event ID."""
        with self._connect() as db:
            return dict(db.execute(
                "SELECT event_id, reaction FROM event_feedback WHERE user_id = ?",
                (self._profile_id,),
            ))

    def list_calendar_entries(self):
        """Return saved entries in chronological order, with UTC timestamps."""
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                """
                SELECT entry_id, title, starts_at, ends_at, event_id, location, source_url
                FROM calendar_entries WHERE user_id = ? ORDER BY starts_at, entry_id
                """,
                (self._profile_id,),
            )]

    def calendar_conflicts(self, starts_at, ends_at, *, exclude_entry_id=None):
        """Return overlapping entries, optionally ignoring the one being edited."""
        start, end = _calendar_interval(starts_at, ends_at)
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                """
                SELECT entry_id, title, starts_at, ends_at, event_id, location, source_url
                FROM calendar_entries
                WHERE user_id = ? AND starts_at < ? AND ends_at > ?
                    AND entry_id IS NOT ?
                ORDER BY starts_at, entry_id
                """,
                (self._profile_id, end, start, exclude_entry_id),
            )]


if __name__ == "__main__":
    store = UserStore()
    print(f"User database ready at {store.path}")
