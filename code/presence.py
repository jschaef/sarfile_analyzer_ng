"""Who is logged in right now: sessions with recent activity.

Neither user interface learns when a browser tab is closed, so "logged in"
means: logged in, not logged out, and active within the last
Config.active_session_minutes (an admin setting, default 15). Every request
of a logged-in session calls touch(); logout calls end().

Recorded are the two interfaces people work in: the Streamlit app (one entry
per browser session) and the web frontend via sar-web-api (one entry per
token). /api/v1 is left out on purpose - MCP agents and scripts would keep
their service accounts in the list forever.

The state lives in $UPLOAD_DIR/config/presence.sqlite, shared by all
processes. SQLite instead of a JSON file because several processes write it
often and at the same time. To keep that cheap, a session's activity is
written at most every THROTTLE_SECONDS, so "last activity" is accurate to
about a minute. Entries without activity for a day are dropped.

Recording must never break a login or a page: touch() and end() log and
swallow every error.
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing

logger = logging.getLogger(__name__)

FILE_NAME = "presence.sqlite"
THROTTLE_SECONDS = 60
KEEP_SECONDS = 24 * 3600

STREAMLIT = "streamlit"
WEB = "web"
SOURCES = (STREAMLIT, WEB)

_lock = threading.Lock()
_written = {}  # (path, session id) -> (username, time of the last write)
_ready = set()  # paths whose table exists
_PRUNE_AT = 1000  # cache size at which idle entries are dropped


def path(upload_dir: str | None = None) -> str:
    if upload_dir is None:
        from config import Config

        upload_dir = Config.upload_dir
    return os.path.join(upload_dir, "config", FILE_NAME)


def window_minutes() -> int:
    from config import Config

    return int(Config.active_session_minutes)


def _private(db_path: str) -> None:
    """Create the file with mode 0600 before SQLite opens it: SQLite gives
    its -wal and -shm files the mode of the database file."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    os.close(os.open(db_path, os.O_CREAT | os.O_WRONLY, 0o600))
    for name in (db_path, db_path + "-wal", db_path + "-shm"):
        try:
            os.chmod(name, 0o600)
        except OSError:
            pass


def _connect(db_path: str) -> sqlite3.Connection:
    with _lock:
        ready = db_path in _ready
    if not ready:
        _private(db_path)
    db = sqlite3.connect(db_path, timeout=10)
    if not ready:
        # several threads may get here at once; every statement is idempotent
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            " id TEXT PRIMARY KEY,"
            " username TEXT NOT NULL,"
            " source TEXT NOT NULL,"
            " login_at REAL NOT NULL,"
            " last_seen REAL NOT NULL)"
        )
        db.commit()
        with _lock:
            _ready.add(db_path)
    return db


def _forget_idle(now: float) -> None:
    """Drop cache entries past the throttle: they no longer hold back a write,
    and sessions whose tab was closed would otherwise stay forever. Called
    with _lock held."""
    for key in [k for k, (_, seen) in _written.items() if now - seen >= THROTTLE_SECONDS]:
        del _written[key]


def touch(session_id: str, username: str, source: str, now: float | None = None,
          upload_dir: str | None = None) -> None:
    """Record activity of a logged-in session (a new one starts its login time)."""
    if not session_id or not username or source not in SOURCES:
        return
    now = time.time() if now is None else now
    try:
        db_path = path(upload_dir)
        key = (db_path, session_id)
        with _lock:
            last = _written.get(key)
            if last and last[0] == username and now - last[1] < THROTTLE_SECONDS:
                return
            if len(_written) >= _PRUNE_AT:
                _forget_idle(now)
            _written[key] = (username, now)
        with closing(_connect(db_path)) as db, db:
            # the same session id with another user (a new login in the same
            # Streamlit tab) starts a new login time
            db.execute(
                "INSERT INTO sessions (id, username, source, login_at, last_seen)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET"
                "  login_at = CASE WHEN username = excluded.username"
                "             THEN login_at ELSE excluded.login_at END,"
                "  username = excluded.username,"
                "  last_seen = excluded.last_seen",
                (session_id, username, source, now, now),
            )
            if last is None:  # first write of this session here (or for a while)
                db.execute("DELETE FROM sessions WHERE last_seen < ?", (now - KEEP_SECONDS,))
    except Exception:
        logger.warning("Could not record the activity of %s", username, exc_info=True)


def end(session_id: str, upload_dir: str | None = None) -> None:
    """Forget a session at logout."""
    if not session_id:
        return
    try:
        db_path = path(upload_dir)
        with _lock:
            _written.pop((db_path, session_id), None)
        with closing(_connect(db_path)) as db, db:
            db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    except Exception:
        logger.warning("Could not end a session", exc_info=True)


def _iso(timestamp: float) -> str:
    moment = _dt.datetime.fromtimestamp(timestamp, _dt.timezone.utc).replace(microsecond=0)
    return moment.isoformat().replace("+00:00", "Z")


def active(now: float | None = None, minutes: int | None = None,
           upload_dir: str | None = None) -> list[dict]:
    """Sessions active within the window, most recent activity first.

    Each entry: username, source ("streamlit" or "web"), login_at and
    last_seen as ISO 8601 in UTC. The session id (for the web a token id)
    is not returned.
    """
    now = time.time() if now is None else now
    minutes = window_minutes() if minutes is None else minutes
    db_path = path(upload_dir)
    if not os.path.exists(db_path):
        return []
    with closing(_connect(db_path)) as db:
        rows = db.execute(
            "SELECT username, source, login_at, last_seen FROM sessions"
            " WHERE last_seen >= ? ORDER BY last_seen DESC, username",
            (now - minutes * 60,),
        ).fetchall()
    return [
        {"username": u, "source": s, "login_at": _iso(login), "last_seen": _iso(seen)}
        for u, s, login, seen in rows
    ]
