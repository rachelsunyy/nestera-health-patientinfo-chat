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


def test_clinician_page_asks_for_sign_in_first(db, open_page):
    at = open_page("clinician", signed_in=False)
    assert "Clinician sign-in" in headings(at)
    assert "Clinician Dashboard" not in headings(at)   # nothing behind the gate renders
    assert any("Demo account" in c.value for c in at.caption)


def test_patient_picks_their_name_then_signs_in_then_the_check_in_starts(db, open_page):
    at = open_page("patient", signed_in=False)
    assert "Who is checking in today?" in headings(at)
    assert not at.text_input                            # no sign-in fields before a name is chosen
    at.selectbox[0].set_value("patient_001").run()
    at.button(key="start").click().run()
    assert "Patient sign-in" in headings(at) and "Checking in as Margaret Chen" in headings(at)
    assert any("Demo account" in c.value for c in at.caption)
    assert not at.chat_message and "checkin" not in at.session_state   # nothing starts before sign-in
    user, password = config.DEMO_ACCOUNTS["patient"]
    at = sign_in(at, "patient", user, password)
    assert "Hello Margaret!" in at.chat_message[0].markdown[0].value


def test_a_patient_who_picked_the_wrong_name_can_go_back(db, open_page):
    at = open_page("patient", signed_in=False, patient="patient_001")
    assert "Checking in as Margaret Chen" in headings(at)
    next(b for b in at.button if b.label == "Choose a different name").click().run()
    assert at.selectbox[0].label == "Your name"
    assert not at.text_input


def test_wrong_password_is_refused(db, open_page):
    at = sign_in(open_page("clinician", signed_in=False), "clinician", "clinician", "wrong")
    assert any("don't match" in e.value for e in at.error)
    assert "Clinician Dashboard" not in headings(at)


def test_clinician_demo_account_opens_the_dashboard(db, open_page):
    user, password = config.DEMO_ACCOUNTS["clinician"]
    at = sign_in(open_page("clinician", signed_in=False), "clinician", user, password)
    assert not at.exception
    assert "Clinician Dashboard" in headings(at)


def test_a_patient_link_still_works_after_sign_in(db, open_page):
    user, password = config.DEMO_ACCOUNTS["patient"]
    at = sign_in(open_page("patient", signed_in=False, patient="patient_001"), "patient", user, password)
    assert "Hello Margaret!" in at.chat_message[0].markdown[0].value


def test_accounts_are_per_role(db, open_page):
    user, password = config.DEMO_ACCOUNTS["patient"]
    at = sign_in(open_page("clinician", signed_in=False), "clinician", user, password + "x")
    assert "Clinician Dashboard" not in headings(at)


def test_sign_out_returns_to_the_name_picker_and_forgets_the_check_in(db, open_page):
    at = open_page("patient", patient="patient_001")
    assert at.session_state["checkin"] is not None
    next(b for b in at.button if b.label == "Sign out").click().run()
    assert "Who is checking in today?" in headings(at)
    assert "checkin" not in at.session_state and at.session_state["patient_choice"] is None
    assert not at.text_input


@pytest.mark.parametrize("username, password, ok", [
    ("clinician", "nestera", True), ("  Clinician ", "nestera", True), ("clinician", "Nestera", False),
    ("patient", "nestera", False), ("", "", False),
])
def test_credentials_match(monkeypatch, username, password, ok):
    monkeypatch.setattr(config, "DEMO_ACCOUNTS", {"clinician": ("clinician", "nestera"), "patient": ("patient", "nestera")})
    assert credentials_match("clinician", username, password) is ok
