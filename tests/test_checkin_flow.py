"""Question building, the check-in session, and summary generation end to end."""

from datetime import date

from agents.patient_agent import PatientAgent
from agents.summary_agent import SummaryAgent
from data.models import DoctorQuestions


def run_checkin(agent: PatientAgent, answer="Doing fine") -> None:
    done = False
    while not done:
        _, done = agent.respond(answer)


def test_questions_are_personalised_and_capped(db):
    agent = PatientAgent("patient_001", db)  # pneumonia + diabetes + hypertension
    agent.start_session()
    qs = " ".join(agent.questions).lower()
    assert "cough" in qs and "blood sugar" in qs and "blood pressure" in qs
    assert "any falls" in qs and "anything else" in qs     # trimming never drops the safety questions
    assert 1 <= len(agent.questions) <= 12
    assert len(set(agent.questions)) == len(agent.questions)


def test_doctor_questions_come_first(db):
    db.save_doctor_questions(DoctorQuestions(
        patient_id="patient_001", questions=["Did you sleep well?"], added_by="Dr. Test"))
    agent = PatientAgent("patient_001", db)
    agent.start_session()
    assert agent.questions[0] == "Did you sleep well?"


def test_checkin_saves_and_reports_progress(db):
    agent = PatientAgent("patient_001", db)
    agent.start_session()
    total = len(agent.questions)
    assert agent.progress == (0, total)
    agent.respond("Better")
    assert agent.progress == (1, total)
    run_checkin(agent)
    [saved] = db.get_checkins_for_date("patient_001", date.today().isoformat())
    assert len(saved.responses) == total


def test_healthy_checkin_is_routine_review(db):
    agent = PatientAgent("patient_002", db)
    agent.start_session()
    run_checkin(agent, "No problems, feeling fine")
    summary = SummaryAgent("patient_002", db).generate()
    assert summary.recommended_action == "Routine review"
    assert summary.flagged_items == []


def test_concerning_checkin_is_flagged_and_saved(db):
    agent = PatientAgent("patient_001", db)
    agent.start_session()
    agent.respond("I fell yesterday")
    run_checkin(agent, "Fine")
    summary = SummaryAgent("patient_001", db).generate()
    assert summary.recommended_action == "Schedule visit"
    [checkin] = db.get_checkins_for_date("patient_001", date.today().isoformat())
    assert db.get_summary("patient_001", checkin.id) == summary
    assert "Items Requiring Attention" in summary.summary_markdown


def test_summary_without_checkin_raises(db):
    import pytest
    with pytest.raises(ValueError):
        SummaryAgent("patient_003", db).generate()


def test_three_doctor_questions_keep_every_reading_and_the_safety_question(db):
    db.save_doctor_questions(DoctorQuestions(
        patient_id="patient_001", questions=["Q one?", "Q two?", "Q three?"], added_by="Dr. Test"))
    agent = PatientAgent("patient_001", db)
    agent.start_session()
    qs = " ".join(agent.questions).lower()
    for topic in ("temperature", "breathing rate", "oxygen", "blood sugar", "blood pressure",
                  "medications", "any falls", "anything else"):
        assert topic in qs, topic


def _sample(db, **changes):
    return db.get_patient("patient_001").model_copy(update=changes)


def test_blood_pressure_monitoring_gets_a_question(db):
    from agents.patient_agent import _build_questions
    record = _sample(db, primary_diagnosis="Sepsis", conditions=[], monitoring_parameters=["Blood pressure"])
    assert any("blood pressure" in q.lower() for q in _build_questions(record, []))


def test_tia_matches_only_the_whole_word(db):
    from agents.patient_agent import _build_questions, _STROKE_QUESTION
    from data.models import Condition
    conditions = [Condition(**{**db.get_patient("patient_001").conditions[0].model_dump(), "name": n})
                  for n in ("Essential hypertension", "Dementia")]
    assert _STROKE_QUESTION not in _build_questions(_sample(db, conditions=conditions), [])
    tia = [Condition(**{**conditions[0].model_dump(), "name": "TIA"})]
    assert _STROKE_QUESTION in _build_questions(_sample(db, conditions=tia), [])


def test_a_failed_save_keeps_the_answers(db, monkeypatch, tmp_path):
    import pytest
    from database import patient_db
    agent = PatientAgent("patient_001", db)
    agent.start_session()
    for _ in range(len(agent.questions) - 1):
        agent.respond("Fine")
    # Fail the first save only. Don't use monkeypatch.undo(): it would also undo the fixture that points
    # the database at tmp_path, and the retried save would land in the real patient_data folder.
    real_save, failing = db.save_checkin, [True]
    def flaky_save(checkin):
        if failing.pop() if failing else False:
            raise OSError("disk full")
        return real_save(checkin)
    monkeypatch.setattr(db, "save_checkin", flaky_save)
    with pytest.raises(OSError):
        agent.respond("Last answer")
    assert len(agent.responses) == len(agent.questions) - 1      # the last answer was rolled back
    _, done = agent.respond("Last answer")                        # resending it completes and saves
    assert done and db.get_checkins_for_date("patient_001", date.today().isoformat())
    assert patient_db.DATA_DIR == tmp_path                        # still writing to the test folder
