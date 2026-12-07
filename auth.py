import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import streamlit as st

USERS_FILE = Path(__file__).with_name("users.json")


def hash_password(password: str, iterations: int = 200_000) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    stored = str(stored)
    parts = stored.split("$")
    # Hashed format: iterations$salt$hash
    if len(parts) == 3 and parts[0].isdigit():
        try:
            iterations, salt, dk = parts
            test = hashlib.pbkdf2_hmac(
                "sha256", password.encode(), base64.b64decode(salt), int(iterations)
            )
            return hmac.compare_digest(test, base64.b64decode(dk))
        except Exception:
            return False
    # Otherwise treat the stored value as a plain-text password (Secrets only)
    return hmac.compare_digest(password.encode(), stored.encode())


def load_users() -> dict:
    """Users come from Streamlit Secrets ([auth_users]) and/or users.json."""
    users = {}
    if USERS_FILE.exists():
        users.update(json.loads(USERS_FILE.read_text("utf-8")))
    try:
        if "auth_users" in st.secrets:
            users.update({str(k): str(v) for k, v in st.secrets["auth_users"].items()})
    except Exception:
        pass  # no secrets file / not on Streamlit Cloud
    return users


def require_login():
    """Call right after st.set_page_config(). Stops the app until logged in."""
    if st.session_state.get("auth_user"):
        with st.sidebar:
            st.caption(f"Signed in as **{st.session_state['auth_user']}**")
            if st.button("Log out"):
                st.session_state.clear()
                st.rerun()
        return

    st.title("🔐 Login")

    if not load_users():
        st.warning("No users configured. Add [auth_users] in App settings > Secrets, or run add_user.py.")

    with st.form("login_form"):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in")

    if submitted:
        users = load_users()
        stored = users.get(username.strip())
        if stored and verify_password(password, stored):
            st.session_state["auth_user"] = username.strip()
            st.rerun()
        else:
            time.sleep(1)  # slow down password guessing
            st.error("Wrong username or password.")
    st.stop()
