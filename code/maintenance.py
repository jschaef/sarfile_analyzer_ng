"""Maintenance notice: the one announced maintenance window.

An admin announces a maintenance with a message, a start and an end, and
decides whether logins are blocked while it runs. From the moment it is saved
until its end every user sees a notice - before the maintenance as
"scheduled", during it as "in progress". If logins are blocked, users who are
not admins cannot log in (or sign up) between start and end; sessions that
already exist keep working. After the end the notice disappears by itself;
the stored entry stays until an admin deletes or replaces it.

The state lives in $UPLOAD_DIR/config/maintenance.json, the shared state of
all processes. Streamlit, the REST API (/api/v1) and sar-web-api (/api/v2 of
sarfile_analyzer_web) all read and write it through this module, so there is
exactly one source. The file is re-read when its modification time changes,
so a change applies without a restart.

Times are stored and returned as ISO 8601 in UTC; every user interface shows
them in the viewer's own time zone.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import tempfile
from dataclasses import dataclass

logger = logging.getLogger(__name__)

FILE_NAME = "maintenance.json"
MAX_MESSAGE_LENGTH = 1000

SCHEDULED = "scheduled"
ACTIVE = "active"
OVER = "over"

_cache = {}  # path -> ((mtime_ns, size), Maintenance | None)


class MaintenanceError(ValueError):
    """Invalid maintenance data."""


@dataclass(frozen=True)
class Maintenance:
    message: str
    start: _dt.datetime  # aware, UTC
    end: _dt.datetime  # aware, UTC
    block_logins: bool
    updated_by: str = ""
    updated_at: _dt.datetime | None = None

    def phase(self, now: _dt.datetime | None = None) -> str:
        now = now or utcnow()
        if now >= self.end:
            return OVER
        if now >= self.start:
            return ACTIVE
        return SCHEDULED

    def logins_blocked(self, now: _dt.datetime | None = None) -> bool:
        return self.block_logins and self.phase(now) == ACTIVE

    def to_dict(self, now: _dt.datetime | None = None) -> dict:
        phase = self.phase(now)
        return {
            "message": self.message,
            "start": format_time(self.start),
            "end": format_time(self.end),
            "block_logins": self.block_logins,
            "phase": phase,
            "logins_blocked": self.block_logins and phase == ACTIVE,
            "updated_by": self.updated_by,
            "updated_at": format_time(self.updated_at) if self.updated_at else None,
        }


def utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def format_time(value: _dt.datetime) -> str:
    """ISO 8601 in UTC with a Z, to the second: 2026-12-05T17:00:00Z."""
    return value.astimezone(_dt.timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def parse_time(value, name: str = "time") -> _dt.datetime:
    """A datetime or ISO 8601 text with a time zone, converted to UTC.

    A value without a time zone is refused: it would be read differently by
    the browser, the Streamlit server and the API.
    """
    if isinstance(value, _dt.datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = _dt.datetime.fromisoformat(text)
        except ValueError:
            raise MaintenanceError(f"{name}: not an ISO 8601 date and time") from None
    else:
        raise MaintenanceError(f"{name}: date and time expected")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise MaintenanceError(f"{name}: a time zone is required (e.g. 'Z' for UTC)")
    return parsed.astimezone(_dt.timezone.utc).replace(microsecond=0)


def path(upload_dir: str | None = None) -> str:
    if upload_dir is None:
        from config import Config

        upload_dir = Config.upload_dir
    return os.path.join(upload_dir, "config", FILE_NAME)


def _from_dict(values: dict) -> Maintenance:
    updated_at = values.get("updated_at")
    return Maintenance(
        message=str(values["message"]),
        start=parse_time(values["start"], "start"),
        end=parse_time(values["end"], "end"),
        block_logins=bool(values.get("block_logins", False)),
        updated_by=str(values.get("updated_by") or ""),
        updated_at=parse_time(updated_at, "updated_at") if updated_at else None,
    )


def load(upload_dir: str | None = None) -> Maintenance | None:
    """The stored maintenance, also when it is over; None if there is none."""
    file_path = path(upload_dir)
    try:
        stat = os.stat(file_path)
    except OSError:
        return None
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _cache.get(file_path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        with open(file_path) as handle:
            maintenance = _from_dict(json.load(handle))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("ignoring unreadable maintenance file %s", file_path)
        maintenance = None
    _cache[file_path] = (key, maintenance)
    return maintenance


def current(now: _dt.datetime | None = None, upload_dir: str | None = None) -> Maintenance | None:
    """The maintenance to announce: scheduled or in progress, not over."""
    maintenance = load(upload_dir)
    if maintenance is None or maintenance.phase(now) == OVER:
        return None
    return maintenance


def blocking(now: _dt.datetime | None = None, upload_dir: str | None = None) -> Maintenance | None:
    """The maintenance that blocks logins right now, or None."""
    maintenance = load(upload_dir)
    if maintenance is not None and maintenance.logins_blocked(now):
        return maintenance
    return None


def login_blocked_for(role: str | None, now: _dt.datetime | None = None,
                      upload_dir: str | None = None) -> Maintenance | None:
    """The blocking maintenance if a user of this role may not log in now.

    Admins are never blocked, so they can still log in to do the maintenance
    or to end it early.
    """
    if role == "admin":
        return None
    return blocking(now, upload_dir)


def blocked_message(maintenance: Maintenance) -> str:
    """The text shown to a user whose login was refused."""
    end = maintenance.end.strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"Login is disabled during maintenance until {end} "
        f"(scheduled end). {maintenance.message}"
    )


def status(now: _dt.datetime | None = None, upload_dir: str | None = None) -> dict:
    """The public view: {"maintenance": {...}} or {"maintenance": None}."""
    maintenance = current(now, upload_dir)
    return {"maintenance": maintenance.to_dict(now) if maintenance else None}


def save(message: str, start, end, block_logins: bool = False, updated_by: str = "",
         now: _dt.datetime | None = None, upload_dir: str | None = None) -> Maintenance:
    """Create or replace the maintenance; MaintenanceError if it is invalid.

    The end must lie after the start and in the future - an announcement that
    is over already would never be shown.
    """
    if not isinstance(message, str):
        raise MaintenanceError("message: text expected")
    message = message.strip()
    if not message:
        raise MaintenanceError("message: must not be empty")
    if len(message) > MAX_MESSAGE_LENGTH:
        raise MaintenanceError(f"message: at most {MAX_MESSAGE_LENGTH} characters")
    if not isinstance(block_logins, bool):
        raise MaintenanceError("block_logins: true or false expected")
    start_utc = parse_time(start, "start")
    end_utc = parse_time(end, "end")
    if end_utc <= start_utc:
        raise MaintenanceError("end: must be after the start")
    now = now or utcnow()
    if end_utc <= now:
        raise MaintenanceError("end: must be in the future")
    maintenance = Maintenance(
        message=message,
        start=start_utc,
        end=end_utc,
        block_logins=block_logins,
        updated_by=str(updated_by or ""),
        updated_at=now.astimezone(_dt.timezone.utc).replace(microsecond=0),
    )
    stored = maintenance.to_dict(now)
    for derived in ("phase", "logins_blocked"):
        stored.pop(derived)
    _write(stored, path(upload_dir))
    return maintenance


def clear(upload_dir: str | None = None) -> bool:
    """Delete the maintenance; False if there was none."""
    try:
        os.unlink(path(upload_dir))
    except FileNotFoundError:
        return False
    return True


def _write(values: dict, file_path: str) -> None:
    """Replace the file atomically, readable by the owner only.

    The temporary file gets a unique name: Streamlit serves every browser
    session in a thread of one process, so a name built from the pid alone
    would be shared by two admins saving at the same time. mkstemp creates it
    with mode 0600, like settings.json.
    """
    directory = os.path.dirname(file_path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{FILE_NAME}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(values, handle, indent=2, sort_keys=True)
        os.replace(tmp, file_path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
