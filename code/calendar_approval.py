"""Backend-only calendar workflow. Register only CalendarTools with the agent."""
import hashlib
import json
import secrets
import sqlite3
import time
from datetime import datetime

from user_db import _calendar_interval, _calendar_source_url

FIELDS = ("title", "location", "starts_at", "ends_at", "event_id", "source_url")
SCHEMA = """
CREATE TABLE IF NOT EXISTS calendar_proposals (
    preview_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, mutation TEXT NOT NULL,
    expires REAL NOT NULL, token_hash TEXT
);
CREATE TABLE IF NOT EXISTS calendar_history (
    id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, mutation TEXT NOT NULL,
    committed_at REAL NOT NULL
);
"""


class DuplicateEntry(ValueError):
    """The change would leave two identical entries (same title, start and end) on the calendar."""


def _duplicate_of(db, user, after, entry_id):
    rows = db.execute("SELECT entry_id, title FROM calendar_entries WHERE user_id=? AND starts_at=? "
                      "AND ends_at=? AND entry_id IS NOT ?",
                      (user, after["starts_at"], after["ends_at"], entry_id)).fetchall()
    key = " ".join(after["title"].split()).casefold()
    return next((row[0] for row in rows if " ".join((row[1] or "").split()).casefold() == key), None)


def _proposal(db, user, action, entry_id, changes):
    if action not in {"add", "edit", "remove"} or set(changes) - set(FIELDS):
        raise ValueError("Unknown action or calendar field")
    before = None
    if action == "add":
        if entry_id is not None:
            raise ValueError("add assigns its own entry ID")
    else:
        if type(entry_id) is not int or not 0 < entry_id < 2**63:
            raise ValueError("Invalid calendar entry ID")
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM calendar_entries WHERE user_id=? AND entry_id=?",
                         (user, entry_id)).fetchone()
        if row is None:
            raise ValueError("Calendar entry not found")
        before = {key: row[key] for key in FIELDS}
    after = None
    if action == "remove":
        if changes:
            raise ValueError("remove takes only an entry ID")
    else:
        if action == "edit" and (not changes or "event_id" in changes):
            raise ValueError("edit needs editable fields")
        after = dict.fromkeys(FIELDS) if before is None else before.copy()
        after.update(changes)
        for key in ("title", "location"):
            if action == "edit" and key not in changes:
                continue
            if key == "location" and after[key] is None:
                continue  # manual busy periods and unlocated listings stay unlocated
            if not isinstance(after[key], str) or not after[key].strip():
                if key == "location":
                    after[key] = None
                    continue
                raise ValueError(f"{key} is required")
            after[key] = after[key].strip()
        eid = after["event_id"]
        if eid is not None and (type(eid) is not int or not 0 < eid < 2**63):
            raise ValueError("Invalid event ID")
        if not all(isinstance(after[k], str) for k in ("starts_at", "ends_at")):
            raise ValueError("Calendar times are required")
        after["starts_at"], after["ends_at"] = _calendar_interval(
            datetime.fromisoformat(after["starts_at"]), datetime.fromisoformat(after["ends_at"]))
        after["source_url"] = _calendar_source_url(after["source_url"])
        if _duplicate_of(db, user, after, entry_id) is not None:
            raise DuplicateEntry("that event is already on your calendar at the same time")
    return dict(action=action, entry_id=entry_id, before=before, after=after, changes=changes)


def _history_tip(db, user):
    row = db.execute("SELECT id, mutation FROM calendar_history WHERE user_id=? "
                     "ORDER BY id DESC LIMIT 1", (user,)).fetchone()
    return dict(json.loads(row[1]), revision=row[0]) if row else None


def _check_history(db, user, history):
    latest = _history_tip(db, user)
    if latest is None or latest["revision"] != history["revision"]:
        raise PermissionError("Calendar history changed. Prepare a new preview.")


def preview(store, action, entry_id=None, *, history=None, **changes):
    """Persist the exact proposal. The authenticated UI renders before and after."""
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        mutation = _proposal(db, store._profile_id, action, entry_id, changes)
        if history is not None:
            _check_history(db, store._profile_id, history)
            mutation["history"] = history
        ref = secrets.token_urlsafe(32)
        now = time.time()
        db.execute("DELETE FROM calendar_proposals WHERE expires <= ?", (now,))
        db.execute("INSERT INTO calendar_proposals VALUES (?, ?, ?, ?, NULL)",
                   (ref, store._profile_id, json.dumps(mutation, sort_keys=True), now + 300))
    return ref


def read_preview(store, preview_id):
    with store._connect() as db:
        row = db.execute("SELECT mutation FROM calendar_proposals WHERE preview_id=? "
                         "AND user_id=? AND expires>?", (preview_id, store._profile_id, time.time())).fetchone()
    if not row:
        raise PermissionError("Invalid or expired preview")
    return json.loads(row[0])


def cancel_preview(store, preview_id):
    """Invalidate a pending preview without changing the calendar."""
    with store._connect() as db:
        return db.execute(
            "DELETE FROM calendar_proposals WHERE preview_id=? AND user_id=?",
            (preview_id, store._profile_id)).rowcount


def confirm_preview(store, preview_id):
    """Call ONLY from the authenticated handler after explicit user confirmation."""
    token = secrets.token_urlsafe(32)
    with store._connect() as db:
        now = time.time()
        changed = db.execute("UPDATE calendar_proposals SET token_hash=?, expires=min(expires, ?) "
                             "WHERE preview_id=? AND user_id=? AND expires>? AND token_hash IS NULL",
                             (_digest(token), now + 120, preview_id, store._profile_id, now)).rowcount
        if not changed:
            raise PermissionError("Invalid, expired or previously confirmed preview")
    return token


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def apply(store, token, action, entry_id=None, **changes):
    if not isinstance(token, str) or not token:
        raise PermissionError("Calendar approval required")
    user = store._profile_id
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT preview_id, mutation FROM calendar_proposals WHERE "
                         "user_id=? AND token_hash=? AND expires>?", (user, _digest(token), time.time())).fetchone()
        if not row:
            raise PermissionError("Invalid, expired or used calendar approval")
        approved = json.loads(row[1])
        if (action, entry_id, changes) != (approved["action"], approved["entry_id"], approved["changes"]):
            raise PermissionError("Mutation differs from preview")
        mutation = _proposal(db, user, action, entry_id, changes)
        history = approved.get("history")
        if history is not None:
            _check_history(db, user, history)
            mutation["history"] = history
        if mutation != approved:
            raise PermissionError("Entry changed since preview")
        values = dict(mutation["after"] or {}, user_id=user, entry_id=entry_id)
        if action == "add":
            db.execute("INSERT OR IGNORE INTO user_profiles(user_id) VALUES (?)", (user,))
            entry_id = db.execute("INSERT INTO calendar_entries(user_id,title,location,starts_at,"
                                  "ends_at,event_id,source_url) VALUES (:user_id,:title,:location,"
                                  ":starts_at,:ends_at,:event_id,:source_url)", values).lastrowid
        elif action == "edit":
            db.execute("UPDATE calendar_entries SET title=:title,location=:location,"
                       "starts_at=:starts_at,ends_at=:ends_at,source_url=:source_url "
                       "WHERE user_id=:user_id AND entry_id=:entry_id", values)
        else:
            db.execute("DELETE FROM calendar_entries WHERE user_id=? AND entry_id=?", (user, entry_id))
        db.execute("DELETE FROM calendar_proposals WHERE preview_id=?", (row[0],))
        # The committed mutation is recorded with its final entry ID so a
        # later conversational undo can construct the exact inverse change.
        # A confirmed undo can be redone until another change is committed.
        record = dict(mutation, entry_id=entry_id)
        db.execute("INSERT INTO calendar_history(user_id, mutation, committed_at) "
                   "VALUES (?, ?, ?)", (user, json.dumps(record, sort_keys=True), time.time()))
    return {"status": {"add": "added", "edit": "edited", "remove": "removed"}[action], "entry_id": entry_id}


def last_committed_change(store):
    """The most recent committed calendar mutation, or None when there is none."""
    with store._connect() as db:
        try:
            return _history_tip(db, store._profile_id)
        except ValueError:
            return None
