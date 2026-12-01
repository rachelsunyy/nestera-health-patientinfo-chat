"""The placeholder sign-in in front of the patient and clinician pages (views/auth.py)."""

import pytest

import config
from views.auth import credentials_match


def sign_in(at, role, username, password):
    at.text_input(key=f"sign_in_user_{role}").input(username)
    at.text_input(key=f"sign_in_password_{role}").input(password)
    next(b for b in at.button if b.label == "Sign in").click().run()
    return at


def headings(at):
    return " ".join(m.value for m in at.markdown)


@pytest.mark.parametrize("page, title", [("patient", "Patient sign-in"), ("clinician", "Clinician sign-in")])
def test_pages_ask_for_sign_in_first(db, open_page, page, title):
    at = open_page(page, signed_in=False)
    assert title in headings(at)
    assert not at.selectbox and "Clinician Dashboard" not in headings(at)   # nothing behind the gate renders
    assert any("Demo account" in c.value for c in at.caption)


def test_wrong_password_is_refused(db, open_page):
    at = sign_in(open_page("clinician", signed_in=False), "clinician", "clinician", "wrong")
    assert any("don't match" in e.value for e in at.error)
    assert "Clinician Dashboard" not in headings(at)


def test_clinician_demo_account_opens_the_dashboard(db, open_page):
    user, password = config.DEMO_ACCOUNTS["clinician"]
    at = sign_in(open_page("clinician", signed_in=False), "clinician", user, password)
    assert not at.exception
    assert "Clinician Dashboard" in headings(at)


def test_patient_demo_account_opens_the_name_picker(db, open_page):
    user, password = config.DEMO_ACCOUNTS["patient"]
    at = sign_in(open_page("patient", signed_in=False), "patient", user, password)
    assert at.selectbox[0].label == "Your name"


def test_a_patient_link_still_works_after_sign_in(db, open_page):
    user, password = config.DEMO_ACCOUNTS["patient"]
    at = sign_in(open_page("patient", signed_in=False, patient="patient_001"), "patient", user, password)
    assert "Hello Margaret!" in at.chat_message[0].markdown[0].value


def test_accounts_are_per_role(db, open_page):
    user, password = config.DEMO_ACCOUNTS["patient"]
    at = sign_in(open_page("clinician", signed_in=False), "clinician", user, password + "x")
    assert "Clinician Dashboard" not in headings(at)


def test_sign_out_returns_to_the_sign_in_page_and_forgets_the_check_in(db, open_page):
    at = open_page("patient", patient="patient_001")
    assert at.session_state["checkin"] is not None
    next(b for b in at.button if b.label == "Sign out").click().run()
    assert "Patient sign-in" in headings(at)
    assert "checkin" not in at.session_state


@pytest.mark.parametrize("username, password, ok", [
    ("clinician", "nestera", True), ("  Clinician ", "nestera", True), ("clinician", "Nestera", False),
    ("patient", "nestera", False), ("", "", False),
])
def test_credentials_match(monkeypatch, username, password, ok):
    monkeypatch.setattr(config, "DEMO_ACCOUNTS", {"clinician": ("clinician", "nestera"), "patient": ("patient", "nestera")})
    assert credentials_match("clinician", username, password) is ok
