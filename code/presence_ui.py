"""Streamlit side of "who is logged in" (state and rules: presence.py).

- session_id(): the id of this browser session in presence.py
- admin_page(): the admin task "Active Sessions"

Times are shown in the browser's time zone, like the maintenance notice.
"""

import datetime as dt
import uuid

import streamlit as st

import presence
from maintenance_ui import viewer_zone

SOURCE_LABELS = {presence.STREAMLIT: "Streamlit app", presence.WEB: "Web frontend"}


def session_id() -> str:
    """A random id per browser session, kept in its session state."""
    if "presence_id" not in st.session_state:
        st.session_state["presence_id"] = f"streamlit-{uuid.uuid4().hex}"
    return st.session_state["presence_id"]


def _local(value: str, zone: dt.tzinfo) -> str:
    moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(zone)
    return f"{moment.strftime('%a %d %b %Y %H:%M')} {moment.tzname() or ''}".strip()


def admin_page() -> None:
    """Admin task: the users logged in right now."""
    minutes = presence.window_minutes()
    st.header("Active Sessions")
    st.write(
        f"Users of this app and of the web frontend who were active within the last "
        f"{minutes} minutes and did not log out. Closing a browser tab is not noticed, "
        f"so a session drops out of the list {minutes} minutes after its last activity. "
        "Last activity is accurate to about a minute. The time span is the setting "
        "active_session_minutes (web frontend: Admin > Settings)."
    )
    if st.button("Refresh", icon=":material/refresh:"):
        st.rerun()
    try:
        sessions = presence.active(minutes=minutes)
    except Exception as error:
        st.error(f"The active sessions could not be read: {error}")
        return
    users = {entry["username"] for entry in sessions}
    col1, col2 = st.columns(2)
    col1.metric("Users logged in", len(users))
    col2.metric("Sessions", len(sessions))
    if not sessions:
        st.info("Nobody is logged in right now.")
        return
    zone = viewer_zone()
    st.dataframe(
        [
            {
                "User": entry["username"],
                "Interface": SOURCE_LABELS.get(entry["source"], entry["source"]),
                "Logged in since": _local(entry["login_at"], zone),
                "Last activity": _local(entry["last_seen"], zone),
            }
            for entry in sessions
        ],
        hide_index=True,
        width="stretch",
    )
