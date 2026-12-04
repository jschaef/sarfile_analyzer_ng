#!/usr/bin/python3

import streamlit as st
from streamlit_option_menu import option_menu
import os
import time
import datetime
import sql_stuff
import sqlite2_polars
from config import Config
import helpers_pl as helpers
import redis_mng
import help
import info
import handle_user_status
import maintenance
import maintenance_ui
import presence
import presence_ui
import sso_login
import validation

st.set_page_config(
    page_title="Happy SAR Analyzer",
    layout='wide',
    page_icon="wiki_pictures/kisspng-penguin-download-ico-icon-penguin-5a702cc04e5fc1.8432243315173009283211.png",
)

start_time = time.perf_counter()

def local_css(file_name: str):
    with open(file_name) as f:
        st.markdown(f'<style>{f.read()}</style>', unsafe_allow_html=True)

def remote_css(url: str):
    st.markdown(f'<link href="{url}" rel="stylesheet">',
                unsafe_allow_html=True)

cur_dir = os.path.dirname(os.path.realpath(__file__))
local_css(f"{cur_dir}/style.css")
remote_css('https://fonts.googleapis.com/icon?family=Material+Icons')

# Defer loading user_status_df until needed - don't load at module level
def get_user_status_df():
    """Lazy load user status dataframe only when needed"""
    if 'user_status_df' not in st.session_state:
        st.session_state.user_status_df = handle_user_status.load_df_from_file()[0]
    return st.session_state.user_status_df

def start():
    """Sar analyzeer App"""
    st.title = "SAR Analyzer"
    # announced maintenance, for everybody and on every page incl. login
    maintenance_ui.banner()
    # Log in automatically when the support platform redirected here with a
    # valid SSO token; no-op for a normal visit.
    sso_login.handle_sso_login()
    with st.sidebar:
        choice = option_menu("Menu", ["Login", "Signup", "Help", "Logout"],
                             icons=['arrow-right-circle-fill',
                                    'pencil', 'question-square', 'arrow-left-circle-fill'],
                             menu_icon="app-indicator", default_index=0,
                             styles={
            "container": {"padding": "5!important", "background-color": "#91cfec",},
            "icon": {"color": "orange", "font-size": "25px"},
            "nav-link": {"font-size": "16px", "text-align": "left", "margin": "0px", "--hover-color": "#eee",
                         "background-color": "#91cfe"},
            "nav-link-selected": {"background-color": "#1a7c78"},
        }
        )
        # set by an admin (web frontend: Admin > Settings), empty = no link
        if Config.web_frontend_url:
            st.link_button("New web frontend", Config.web_frontend_url, icon=":material/open_in_new:",
                           width="stretch")
    
        
    cached_obj = "sql_connection_obj"
    if not st.session_state.get(cached_obj, []):
        sql_stuff.create_tables()
        helpers.set_state_key(cached_obj, value=True,
            change_key='sql_connection')
    sqlite2_polars.refresh_all_tables_once()
    config_c = helpers.configuration({})

    if choice == "Help":
        help.help()
    if choice == 'Logout':
        presence.end(st.session_state.get('presence_id'))
        if st.session_state.get('username'):
            st.session_state.pop('username')
        st.session_state.pop('auth_via_sso', None)
    elif choice == "Login" and st.session_state.get('auth_via_sso'):
        # Already authenticated through the support platform - no form needed
        main_body(st.session_state['username'], config_c)
    elif choice == "Login":
        ph_username = st.sidebar.empty()
        ph_password = st.sidebar.empty()
        ph_login = st.sidebar.empty()
        username = ph_username.text_input("Username")
        password = ph_password.text_input("Password", type='password')
        if st.session_state.get('username', None) == username:
            ph_username.empty()
            ph_password.empty()
            main_body(username, config_c)
        else:
            if ph_login.button("Login"):
                now = datetime.datetime.now()
                valid = sql_stuff.login_user(username, password)
                # admins may log in during a maintenance, others not
                blocked = valid and maintenance.login_blocked_for(sql_stuff.get_role(username))
                if blocked:
                    maintenance_ui.login_refused(blocked)
                    handle_user_status.add_record(username, now, False)
                elif valid:
                    st.session_state.username = username
                    ph_username.empty()
                    ph_password.empty()
                    ph_login.empty()
                    handle_user_status.add_record(username, now, True)
                    handle_user_status.increment_login_counter(username)
                    main_body(username, config_c)
                else:
                    st.warning("You don't exist or your password does not match")
                    handle_user_status.add_record(username, now, False)
            else:
                st.markdown("## Please login to use this app")
    elif (choice) == "Signup":
        st.subheader("Create an Account")
        col1, _ = st.columns([0.2, 0.8])
        new_user = col1.text_input("Username")
        new_password = col1.text_input("Password", type='password')
        if st.button("Signup"):
            blocked = maintenance.blocking()
            if blocked:
                maintenance_ui.login_refused(blocked)
            elif not validation.is_valid_username(new_user):
                st.warning(
                    "Invalid username. Use letters, digits and . _ @ + - "
                    "and start with a letter or digit."
                )
            elif sql_stuff.add_userdata(new_user,new_password):
                st.success("You have successfully created an valid Account")
                st.info("Goto Login Menu to login")
            else:
                st.warning(f'User {new_user} already exists')

def main_body(username: str, config_c: helpers.configuration) :
    # Lazy import heavy modules only when needed
    import mng_sar
    import analyze_pl
    import db_mng
    import todo
    import self_service
    from sqlite2_polars import get_table_df
    
    upload_dir = f'{Config.upload_dir}/{username}'
    os.makedirs(upload_dir, exist_ok=True)
    sar_files = os.listdir(upload_dir)
    st.sidebar.success(f"Logged in as {username}")
    # admin task "Active Sessions": this browser session is active
    presence.touch(presence_ui.session_id(), username, presence.STREAMLIT)
    
    # Handle programmatic navigation override via signal
    if st.session_state.get('nav_top'):
        st.session_state['top_choice'] = st.session_state.pop('nav_top')

    col1, col2 = st.columns(2)
    config_c.update_conf({'username': username, 'upload_dir': upload_dir,
        'sar_files':sar_files, 'cols':[col1, col2]})
    
    tasks_admin = ["Analyze Data", "Manage Sar Files", "DB Management",
            "Redis Management", "TODO", "Self Service", "User Management",
            "Active Sessions", "Maintenance", "Info"]
    tasks_user = ["Analyze Data", "Manage Sar Files", "Self Service", "Info"]
    
    if sql_stuff.get_role(username) == "admin":
        tasks = tasks_admin
        icons = ['calculator', 'receipt', 'bank', 'hdd-stack','clipboard','person', 'people',
                 'activity', 'tools', 'info-circle']
    else:
        tasks = tasks_user
        icons = ['calculator', 'receipt', 'person', 'info-circle']

    # Sync state
    if 'top_choice' not in st.session_state:
        st.session_state['top_choice'] = tasks[0]
    
    try:
        d_idx = tasks.index(st.session_state['top_choice'])
    except ValueError:
        d_idx = 0

    # Render menu WITHOUT key to ensure manual control is respected
    top_choice = option_menu("Tasks", tasks,
                 icons=icons,
                 menu_icon="yin-yang", default_index=d_idx, orientation="horizontal",
            styles={
                "container": {"padding": "0px 5px !important", "background-color": "#91cfec", "margin": "0px !important"},
                "icon": {"color": "orange", "font-size": "12px"},
                "nav-link": {"font-size": "12px", "text-align": "left", "margin": "0px", "--hover-color": "#eee"},
                "nav-link-selected": {"background-color": "#1a7c78"},
            }
        )
    
    # Force update and rerun if manually changed via widget
    if top_choice != st.session_state['top_choice']:
        st.session_state['top_choice'] = top_choice
        st.rerun()
    
    if top_choice == "Manage Sar Files":
        mng_sar.file_mng(upload_dir, username)
    elif top_choice == "Analyze Data":
        analyze_pl.analyze(config_c, username)
    elif top_choice == "DB Management":
        headings_df = get_table_df('headingstable')
        metrics_df = get_table_df('metric')
        db_mng.db_mgmt(headings_df, metrics_df)
    elif top_choice == "TODO":
        todo.todo()
    elif top_choice == "Redis Management":
        try:
            redis_mng.redis_tasks(col2)
        except Exception as e:
            st.warning(f"Exception: {e} recieved")
    elif top_choice == "Info":
        info.info()
        info.usage()
        info.code()
    elif top_choice == 'Self Service':
        self_service.self_service(username)
    elif top_choice == 'User Management':
        self_service.admin_service()
    elif top_choice == 'Active Sessions':
        presence_ui.admin_page()
    elif top_choice == 'Maintenance':
        maintenance_ui.admin_page(username)

if __name__ == "__main__":
    start()
    end = time.perf_counter()
    st.write(f'process_time: {round(end-start_time, 4)}')
    with st.bottom:
        # Official "Made with Streamlit" badge (Streamlit's own CDN asset,
        # intended for this trademark/attribution use), centered and small.
        st.markdown(
            """
            <div style="text-align: center; padding: 0.25rem 0;">
                <a href="https://streamlit.io" target="_blank" rel="noopener noreferrer">
                    <img src="https://static.streamlit.io/badges/streamlit_badge_black_red.svg"
                         alt="Made with Streamlit" height="16">
                </a>
            </div>
            """,
            unsafe_allow_html=True,
        )
