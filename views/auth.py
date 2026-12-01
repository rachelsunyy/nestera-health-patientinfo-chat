"""Placeholder sign-in for the demo: one sample account for patients and one for clinicians.

This is NOT authentication. The accounts are shared, their passwords are shown on the sign-in page,
and "signed in" lives only in this browser session. It exists so the demo has a sign-in step. Before
any real patient data, replace it with real identity and per-user roles, for example st.login with
the organization's identity provider, or Identity-Aware Proxy in front of Cloud Run.
"""

from __future__ import annotations

import hmac
from typing import Callable

import streamlit as st

import config
import ui_theme

_TITLES = {
    "patient": ("Patient sign-in", "Sign in to start today's check-in."),
    "clinician": ("Clinician sign-in", "Sign in to see today's check-ins for your patients."),
}
# Per-role state cleared at sign-out, so the next person starts fresh
_ROLE_STATE = {"patient": ("checkin", "patient_choice"), "clinician": ("clinician_patient_id",)}


def _flag(role: str) -> str:
    return f"signed_in_{role}"


def is_signed_in(role: str) -> bool:
    return bool(st.session_state.get(_flag(role)))


def credentials_match(role: str, username: str, password: str) -> bool:
    expected_user, expected_password = config.DEMO_ACCOUNTS[role]
    return (hmac.compare_digest(username.strip().lower(), expected_user.lower())
            and hmac.compare_digest(password, expected_password))


def require_sign_in(role: str, subtitle: str | None = None,
                    back: tuple[str, Callable[[], None]] | None = None) -> None:
    """Show the sign-in card and stop the page until the demo account for `role` signs in.

    `subtitle` replaces the line under the title. `back` is (label, callback) for a button that
    replaces the "Back to start" link, such as returning a patient to the name picker.
    """
    if is_signed_in(role):
        return
    title, default_subtitle = _TITLES[role]
    ui_theme.hero(title, subtitle or default_subtitle)
    username, password = config.DEMO_ACCOUNTS[role]
    with st.container(key="sign_in_card", border=True):
        with st.form(f"sign_in_{role}", border=False):
            user = st.text_input("Username", key=f"sign_in_user_{role}", autocomplete="username")
            secret = st.text_input("Password", type="password", key=f"sign_in_password_{role}",
                                   autocomplete="current-password")
            submitted = st.form_submit_button("Sign in", type="primary", icon=":material/login:", width="stretch")
        if submitted:
            if credentials_match(role, user, secret):
                st.session_state[_flag(role)] = True
                st.rerun()
            st.error("That username and password don't match the demo account.")
        st.caption(f"Demo account: username **{username}**, password **{password}**. "
                   "This placeholder sign-in is for the prototype only and is not secure.")
    with st.container(horizontal=True, horizontal_alignment="center"):
        if back:
            label, on_click = back
            st.button(label, icon=":material/arrow_back:", type="tertiary", key=f"sign_in_back_{role}", on_click=on_click)
        else:
            st.page_link("views/landing.py", label="Back to start", icon=":material/arrow_back:")
    st.stop()


def sign_out(role: str) -> None:
    st.session_state[_flag(role)] = False
    for key in _ROLE_STATE[role]:
        st.session_state.pop(key, None)
    st.query_params.clear()


def sign_out_bar(role: str) -> None:
    """A right-aligned Sign out button under the brand bar."""
    with st.container(horizontal=True, horizontal_alignment="right", key=f"sign_out_bar_{role}"):
        st.button("Sign out", icon=":material/logout:", type="tertiary", key=f"sign_out_{role}",
                  on_click=sign_out, args=(role,))
