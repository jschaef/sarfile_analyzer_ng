"""Streamlit side of the maintenance notice (state and rules: maintenance.py).

- banner(): the notice every visitor sees, on the login page, too
- login_refused(): the message for a login refused during a maintenance
- admin_page(): the admin task "Maintenance" to create, change and delete it

Times are entered and shown in the browser's time zone (st.context.timezone)
and stored in UTC.
"""

import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

import maintenance


def viewer_zone() -> dt.tzinfo:
    """The browser's time zone; UTC if the browser did not tell."""
    name = None
    try:
        name = st.context.timezone
    except Exception:
        pass
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return dt.timezone.utc


def _fmt(value: dt.datetime, zone: dt.tzinfo, with_date: bool = True) -> str:
    local = value.astimezone(zone)
    text = local.strftime("%a %d %b %Y %H:%M" if with_date else "%H:%M")
    return f"{text} {local.tzname() or ''}".strip()


def _window(entry: maintenance.Maintenance, zone: dt.tzinfo) -> str:
    start = entry.start.astimezone(zone)
    end = entry.end.astimezone(zone)
    same_day = start.date() == end.date()
    return f"{_fmt(entry.start, zone)} – {_fmt(entry.end, zone, with_date=not same_day)}"


def banner() -> None:
    """Show the announced maintenance; nothing when there is none."""
    try:
        entry = maintenance.current()
    except Exception:  # the notice must never break the app
        return
    if entry is None:
        return
    zone = viewer_zone()
    if entry.phase() == maintenance.ACTIVE:
        title = f"**Maintenance in progress** until {_fmt(entry.end, zone)}."
        logins = " Logins are disabled." if entry.block_logins else ""
    else:
        title = f"**Scheduled maintenance:** {_window(entry, zone)}."
        logins = " Logins will be disabled during the maintenance." if entry.block_logins else ""
    st.warning(f"{title}{logins}\n\n{entry.message}", icon=":material/construction:")


def login_refused(entry: maintenance.Maintenance) -> None:
    """Explain why the login was refused, with the planned end."""
    zone = viewer_zone()
    st.error(
        f"**Login is disabled during the maintenance.** It is planned to end on "
        f"{_fmt(entry.end, zone)}. Please try again afterwards.\n\n{entry.message}",
        icon=":material/lock_clock:",
    )


def _next_full_hour(zone: dt.tzinfo) -> dt.datetime:
    now = dt.datetime.now(zone)
    return now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)


def admin_page(username: str) -> None:
    """Admin task: create, change or delete the maintenance."""
    zone = viewer_zone()
    zone_name = getattr(zone, "key", None) or "UTC"
    stored = maintenance.load()

    st.header("Maintenance")
    st.write(
        "Announce a maintenance to all users of this app and of the web frontend. "
        "The notice shows from now until the end of the maintenance, on the login "
        "page, too. Optionally, users who are not admins cannot log in while it runs; "
        "users who are logged in already keep working."
    )
    if stored is None:
        st.info("No maintenance is announced.")
    else:
        phase = stored.phase()
        label = {
            maintenance.SCHEDULED: "scheduled",
            maintenance.ACTIVE: "in progress",
            maintenance.OVER: "over (no longer shown)",
        }[phase]
        updated = ""
        if stored.updated_at:
            updated = f" Last changed by {stored.updated_by or 'unknown'} on {_fmt(stored.updated_at, zone)}."
        st.info(f"Current maintenance: **{label}**, {_window(stored, zone)}.{updated}")

    if stored is not None:
        start_default = stored.start.astimezone(zone)
        end_default = stored.end.astimezone(zone)
    else:
        start_default = _next_full_hour(zone)
        end_default = start_default + dt.timedelta(hours=1)

    col, _ = st.columns([0.6, 0.4])
    with col.form("maintenance_form"):
        message = st.text_area(
            "Message",
            value=stored.message if stored else "",
            max_chars=maintenance.MAX_MESSAGE_LENGTH,
            placeholder="e.g. Update of the analyzer and the server OS.",
        )
        start_col, end_col = st.columns(2)
        start_date = start_col.date_input("Start date", value=start_default.date())
        start_time = start_col.time_input("Start time", value=start_default.time(), step=900)
        end_date = end_col.date_input("End date", value=end_default.date())
        end_time = end_col.time_input("End time", value=end_default.time(), step=900)
        st.caption(f"Times in your time zone: {zone_name}")
        block_logins = st.checkbox(
            "Block logins of users who are not admins during the maintenance",
            value=stored.block_logins if stored else False,
        )
        submitted = st.form_submit_button("Save maintenance", type="primary")

    if submitted:
        start = dt.datetime.combine(start_date, start_time, tzinfo=zone)
        end = dt.datetime.combine(end_date, end_time, tzinfo=zone)
        try:
            maintenance.save(message, start, end, block_logins, updated_by=username)
        except maintenance.MaintenanceError as exc:
            col.error(f"Not saved: {exc}")
        else:
            st.toast("Maintenance saved")
            st.rerun()

    if stored is not None and col.button("Delete maintenance", icon=":material/delete:"):
        maintenance.clear()
        st.toast("Maintenance deleted")
        st.rerun()
