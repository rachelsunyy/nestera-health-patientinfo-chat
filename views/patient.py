"""Patient page: pick your name, sign in, then the daily check-in chat."""

import logging
from dataclasses import dataclass, field
from datetime import date

import streamlit as st

import config
import ui_theme
from views import auth
from agents.conversation_agent import ConversationalPatientAgent
from agents.patient_agent import PatientAgent
from agents.summary_agent import SummaryAgent
from views.shared import get_db, patient_names

log = logging.getLogger("views.patient")

SAVE_FAILED = "Your answers couldn't be saved — please send your last answer again."


@dataclass
class CheckinSession:
    agent: PatientAgent | ConversationalPatientAgent
    messages: list[dict] = field(default_factory=list)
    done: bool = False
    notice: str = ""     # shown once above the chat box, e.g. after an answer could not be saved


def start_checkin(patient_id: str) -> CheckinSession:
    agent_class = ConversationalPatientAgent if config.AI_CONVERSATION_ENABLED else PatientAgent
    agent = agent_class(patient_id, db)
    opening = agent.start_session()
    return CheckinSession(agent, [{"role": "assistant", "content": opening}])


def care_team_hint(patient_id: str) -> str:
    try:
        contact = db.get_patient(patient_id).care_team_contact
    except Exception:
        return "If you need to talk to someone, please call your care team."
    return f"If you need to talk to someone, please call your care team at {contact}."


def begin(patient_id: str) -> None:
    try:
        st.session_state.checkin = start_checkin(patient_id)
    except Exception:
        log.exception("Could not start a check-in for %s", patient_id)
        st.session_state.checkin = None
        st.error(
            "We couldn't start your check-in just now. Please try again in a few minutes. "
            f"{care_team_hint(patient_id)} In an emergency, call 911."
        )


def choose_another_name() -> None:
    """From the sign-in card back to the name picker, for a patient who picked the wrong name."""
    st.session_state.patient_choice = None
    st.query_params.clear()


db = get_db()
names = patient_names(db)
st.set_page_config(page_title="Daily Check-In · Nestera Health")
ui_theme.brand_header()

# The patient says who they are first (a ?patient= link does this for them), then signs in,
# and the check-in starts. Sign out clears both, so the next person starts at the name picker.
if "patient_choice" not in st.session_state:
    linked = st.query_params.get("patient")
    st.session_state.patient_choice = linked if linked in names else None
    if linked and linked not in names:
        st.info("We couldn't find that check-in link. Please choose your name below.")

choice: str | None = st.session_state.patient_choice
if choice is not None:
    auth.require_sign_in(
        "patient", subtitle=f"Checking in as {names[choice]}. Sign in to start today's check-in.",
        back=("Choose a different name", choose_another_name),
    )
if auth.is_signed_in("patient"):
    auth.sign_out_bar("patient")

if choice is not None and st.session_state.get("checkin") is None:
    begin(choice)
    if st.session_state.checkin is None:     # begin() explained why; the picker below lets them try again
        st.session_state.patient_choice = choice = None

session: CheckinSession | None = st.session_state.get("checkin")

if session is None:
    ui_theme.hero("Who is checking in today?", date.today().strftime("%A, %B %d, %Y"))
    if not names:
        st.info("No patients are registered yet. A doctor or care coordinator must register you first.")
        st.stop()
    with st.container(key="picker"):
        chosen = st.selectbox(
            "Your name", list(names), index=None, format_func=names.get, placeholder="Choose your name",
        )
        with st.container(horizontal=True, horizontal_alignment="center"):
            start = st.button("Continue", type="primary", disabled=chosen is None, key="start",
                              icon=":material/arrow_forward:")
    if start:
        st.session_state.patient_choice = chosen
        st.rerun()
    st.stop()

agent = session.agent
record = agent.record
ui_theme.hero(
    f"Daily Check-In — {record.name}",
    f"{date.today().strftime('%A, %B %d, %Y')}  ·  Care team: {record.care_team_contact}",
)
answered, total = agent.progress
if session.done:
    answered = total
st.progress(answered / total if total else 0.0, text=f"{answered} of {total} questions answered")
ui_theme.emergency_notice(record.care_team_contact)

for msg in session.messages:
    avatar = "🏥" if msg["role"] == "assistant" else "🙋"
    with st.chat_message(msg["role"], avatar=avatar):
        st.markdown(msg["content"])

if session.done:
    if getattr(agent, "ended_early", False):
        st.warning("Your check-in was ended early so you can get help. What you shared has been saved for your care team.")
    else:
        st.success(
            "✅ **Check-in complete!** Your responses have been saved "
            "and your care team will review them."
        )
new_checkin = False
if session.done:
    with st.container(horizontal=True, horizontal_alignment="center"):
        new_checkin = st.button("Start a new check-in", type="secondary", icon=":material/refresh:")
if new_checkin:
    begin(agent.patient_id)
    if st.session_state.checkin:
        st.rerun()

if not session.done:
    if session.notice:
        st.error(session.notice)
        session.notice = ""
    user_input = st.chat_input("Type your answer here and press Enter…")
    if user_input:
        with st.chat_message("user", avatar="🙋"):
            st.markdown(user_input)

        try:
            reply, done = agent.respond(user_input)
        except Exception:
            # PatientAgent undoes an answer whose save failed, so the chat drops it too and the patient sends it again
            log.exception("Could not record an answer for %s", agent.patient_id)
            session.notice = SAVE_FAILED
            st.rerun()

        with st.chat_message("assistant", avatar="🏥"):
            st.markdown(reply)
        session.messages += [{"role": "user", "content": user_input}, {"role": "assistant", "content": reply}]
        session.done = done

        if done:
            try:
                SummaryAgent(agent.patient_id, db).generate()
            except Exception:
                # The clinician page generates a missing note on demand
                log.exception("Could not generate the summary for %s", agent.patient_id)

        st.rerun()
