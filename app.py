"""FastAPI REST API: the same agents and database as the Streamlit app, without the UI.

Endpoints:
  POST /patients/register                      — register a patient record (409 if the id exists; ?overwrite=true replaces it)
  GET  /patients                               — list all patient IDs
  GET  /patients/{patient_id}                  — get a patient's record

  POST /doctor/questions/{patient_id}          — doctor adds questions to today's list (repeats are skipped)
  GET  /doctor/questions/{patient_id}          — see today's doctor questions

  POST /session/start/{patient_id}             — start a check-in session
  POST /session/respond/{session_id}           — patient sends a message
  GET  /session/{session_id}/status            — see session progress

  POST /summary/{patient_id}                   — generate the summary of today's latest check-in
  GET  /summary/{patient_id}                   — retrieve it (or ?checkin_id= for a specific check-in)
  GET  /trend/{patient_id}                     — trajectory across recent check-ins

Run locally:
  uvicorn app:app --reload --port 8080

The container image (Dockerfile) runs the Streamlit app, not this API, so the Cloud Run deployment in
DEPLOY.md does not serve these endpoints. Sessions live in this process's memory: one worker only.
"""

from __future__ import annotations
import logging
import os
import uuid
from datetime import date
from time import monotonic
from typing import Annotated

from fastapi import FastAPI, HTTPException, Body
from pydantic import BaseModel

from config import DATA_DIR
from data.models import CheckinId, PatientId, PatientRecord, DoctorQuestions, ClinicalSummary
from database.patient_db import MockPatientDatabase, GCSPatientDatabase
from agents.patient_agent import PatientAgent
from agents.summary_agent import SummaryAgent
from agents.trends import assess_trend, WINDOW

log = logging.getLogger("app")


# ── Database selection ─────────────────────────────────────────────────────
# Local dev:   no env vars → MockPatientDatabase (JSON files on disk)
# Cloud Run:   set GCS_BUCKET=hah-agent-data → GCSPatientDatabase
if os.getenv("GCS_BUCKET"):
    db = GCSPatientDatabase(bucket_name=os.environ["GCS_BUCKET"])
else:
    db = MockPatientDatabase()


# ── In-memory session store ────────────────────────────────────────────────
# Maps session_id → (PatientAgent, monotonic() of last use), least recently used first.
# Idle sessions expire and the oldest are dropped past the cap, so abandoned check-ins cannot pile up.
# For production with multiple instances, replace with Redis or a shared store.
SESSION_IDLE_SECONDS = 2 * 60 * 60
MAX_SESSIONS = 500
_sessions: dict[str, tuple[PatientAgent, float]] = {}


def _expire_sessions() -> None:
    cutoff = monotonic() - SESSION_IDLE_SECONDS
    while _sessions and (len(_sessions) > MAX_SESSIONS or next(iter(_sessions.values()))[1] < cutoff):
        del _sessions[next(iter(_sessions))]


def _session(session_id: str) -> PatientAgent | None:
    """The session's agent, marked as just used; None if it never existed, finished or expired."""
    _expire_sessions()
    entry = _sessions.pop(session_id, None)
    if entry is None:
        return None
    _sessions[session_id] = (entry[0], monotonic())
    return entry[0]


app = FastAPI(
    title="Hospital-At-Home Agent",
    description="Hospital-at-Home patient check-in collection and clinical summaries",
    version="0.1.0",
)


# ── Request/response schemas ───────────────────────────────────────────────

class MessageRequest(BaseModel):
    message: str

class SessionStartResponse(BaseModel):
    session_id: str
    opening_message: str

class SessionReplyResponse(BaseModel):
    session_id: str
    agent_message: str
    session_complete: bool

class DoctorQuestionsRequest(BaseModel):
    questions: list[str]
    added_by: str = ""


# ── Patient management ─────────────────────────────────────────────────────

@app.post("/patients/register", status_code=201)
def register_patient(record: PatientRecord, overwrite: bool = False):
    if not overwrite and db.has_patient(record.patient_id):
        raise HTTPException(409, f"Patient '{record.patient_id}' is already registered. "
                                 "Send ?overwrite=true to replace their record.")
    db.save_patient(record)
    return {"patient_id": record.patient_id, "name": record.name}

@app.get("/patients")
def list_patients():
    return {"patient_ids": db.list_patient_ids()}

@app.get("/patients/{patient_id}")
def get_patient(patient_id: PatientId):
    try:
        return db.get_patient(patient_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


# ── Doctor questions ───────────────────────────────────────────────────────

@app.post("/doctor/questions/{patient_id}", status_code=201)
def add_doctor_questions(patient_id: PatientId, body: DoctorQuestionsRequest):
    today = date.today().isoformat()
    dq = DoctorQuestions(
        patient_id=patient_id,
        date=today,
        questions=body.questions,
        added_by=body.added_by,
    )
    try:
        added = db.add_doctor_questions(dq)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    return {"patient_id": patient_id, "date": today, "questions_saved": len(added)}

@app.get("/doctor/questions/{patient_id}")
def get_doctor_questions(patient_id: PatientId):
    today = date.today().isoformat()
    questions = db.get_doctor_questions(patient_id, today)
    return {"patient_id": patient_id, "date": today, "questions": questions}


# ── Check-in sessions ──────────────────────────────────────────────────────

@app.post("/session/start/{patient_id}", response_model=SessionStartResponse)
def start_session(patient_id: PatientId):
    agent = PatientAgent(patient_id, db)
    try:
        opening = agent.start_session()
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))

    session_id = str(uuid.uuid4())
    _sessions[session_id] = (agent, monotonic())
    _expire_sessions()
    return SessionStartResponse(session_id=session_id, opening_message=opening)

@app.post("/session/respond/{session_id}", response_model=SessionReplyResponse)
def respond(session_id: str, body: MessageRequest):
    agent = _session(session_id)
    if agent is None:
        raise HTTPException(404, f"Session '{session_id}' not found, expired or already completed")

    try:
        reply, done = agent.respond(body.message)
    except Exception:
        # The session stays open, so the client can send the same answer again
        log.exception("Could not record an answer in session %s", session_id)
        raise HTTPException(503, "Your answers couldn't be saved — please send your last answer again.")
    if done:
        del _sessions[session_id]

    return SessionReplyResponse(
        session_id=session_id,
        agent_message=reply,
        session_complete=done,
    )

@app.get("/session/{session_id}/status")
def session_status(session_id: str):
    agent = _session(session_id)
    if agent is None:
        return {"session_id": session_id, "active": False}
    answered, total = agent.progress
    return {
        "session_id": session_id,
        "active": True,
        "questions_total": total,
        "questions_answered": answered,
    }


# ── Clinical summaries ─────────────────────────────────────────────────────

@app.post("/summary/{patient_id}", response_model=ClinicalSummary)
def generate_summary(patient_id: PatientId):
    try:
        summary = SummaryAgent(patient_id, db).generate()
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(404, str(e))
    return summary

@app.get("/summary/{patient_id}")
def get_summary(patient_id: PatientId, checkin_id: CheckinId | None = None):
    if checkin_id is None:
        today = date.today().isoformat()
        todays = db.get_checkins_for_date(patient_id, today)
        if not todays:
            raise HTTPException(404, f"No check-in for {patient_id} on {today}")
        checkin_id = todays[-1].id
    summary = db.get_summary(patient_id, checkin_id)
    if summary is None:
        raise HTTPException(404, f"No summary for {patient_id} check-in {checkin_id}")
    return summary


@app.get("/trend/{patient_id}")
def get_trend(patient_id: PatientId):
    """Improving / Stable / Worsening across the patient's recent check-ins, with the reasons."""
    try:
        db.get_patient(patient_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    report = assess_trend(db.get_recent_checkins(patient_id, n=WINDOW + 5))
    return {
        "patient_id": patient_id,
        "status": report.status,
        "reasons": report.reasons,
        "points": [
            {"date": p.date, "label": p.label, "action": p.action, "vitals": p.vitals, "worse": p.worse, "better": p.better}
            for p in report.points
        ],
    }


# ── Health check ───────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok"}
