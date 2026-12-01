"""Several check-ins per day: storage keys, legacy date-keyed records, per-check-in summaries."""

import json
from datetime import date
from pathlib import Path

import pytest

import database.patient_db as patient_db
from agents.patient_agent import PatientAgent
from agents.summary_agent import SummaryAgent
from data.models import CheckInResponse, ClinicalSummary, DailyCheckIn, DoctorQuestions

SPO2 = "Did you measure your oxygen level (SpO2) today? If yes, what was the reading?"


@pytest.fixture(params=["mock", "gcs"])
def backend(request, db, tmp_path, gcs_db, fake_bucket):
    """(database, write_raw, stored) where write_raw(path, dict) stores a file exactly as an older version left it
    and stored() lists every folder and file, or every object, the backend holds."""
    if request.param == "mock":
        def write_raw(path, data):
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(json.dumps(data))
        return db, write_raw, lambda: sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    gcs_db.save_patient(db.get_patient("patient_001"))
    return (gcs_db, lambda path, data: fake_bucket.blobs.__setitem__(f"patients/{path}", json.dumps(data)),
            lambda: sorted(fake_bucket.blobs))


def checkin(timestamp, spo2="97"):
    return DailyCheckIn(patient_id="patient_001", date=timestamp[:10], timestamp=timestamp,
                        responses=[CheckInResponse(question=SPO2, answer=spo2)])


def test_two_same_day_checkins_both_persist(backend):
    database, *_ = backend
    morning, evening = checkin("2026-10-30T09:05:00.000001", "97"), checkin("2026-10-30T18:40:12.5", "93")
    database.save_checkin(morning)
    database.save_checkin(evening)
    database.save_checkin(checkin("2026-10-29T12:00:00"))

    assert [c.responses[0].answer for c in database.get_checkins_for_date("patient_001", "2026-10-30")] == ["97", "93"]
    assert [c.timestamp for c in database.get_recent_checkins("patient_001", n=3)] == [
        "2026-10-30T18:40:12.5", "2026-10-30T09:05:00.000001", "2026-10-29T12:00:00"]
    assert database.get_checkin("patient_001", morning.id).responses[0].answer == "97"


def test_legacy_date_keyed_checkin_and_summary_still_load_and_sort_first(backend):
    database, write_raw, _ = backend
    write_raw("patient_001/checkins/2026-10-30.json", {
        "patient_id": "patient_001", "date": "2026-10-30", "timestamp": "2026-10-30T20:00:00",
        "responses": [{"question": SPO2, "answer": "96"}], "free_text_concerns": ""})
    write_raw("patient_001/summaries/2026-10-30.json", {
        "patient_id": "patient_001", "date": "2026-10-30", "generated_at": "2026-10-30T20:01:00",
        "summary_markdown": "old note", "recommended_action": "Routine review"})
    later = checkin("2026-10-30T21:15:00")
    database.save_checkin(later)

    legacy, new = database.get_checkins_for_date("patient_001", "2026-10-30")
    assert legacy.id == "2026-10-30" and legacy.responses[0].answer == "96"
    assert new.id == later.id
    assert [c.id for c in database.get_recent_checkins("patient_001")] == [later.id, "2026-10-30"]
    assert database.get_checkin("patient_001", "2026-10-30").responses[0].answer == "96"
    assert database.get_summary("patient_001", "2026-10-30").summary_markdown == "old note"


def test_summaries_are_kept_per_checkin(backend):
    database, *_ = backend
    first, second = checkin("2026-10-30T09:00:00", "97"), checkin("2026-10-30T17:00:00", "88")
    database.save_checkin(first)
    database.save_checkin(second)
    agent = SummaryAgent("patient_001", database)
    agent.generate(first.id)
    agent.generate(second.id)

    assert database.get_summary("patient_001", first.id).recommended_action == "Routine review"
    assert database.get_summary("patient_001", second.id).recommended_action == "Escalate"


def test_second_checkin_today_does_not_replace_the_first(db):
    for answer in ("Doing fine", "I fell this morning"):
        agent = PatientAgent("patient_002", db)
        agent.start_session()
        done = False
        while not done:
            _, done = agent.respond(answer)

    first, second = db.get_checkins_for_date("patient_002", date.today().isoformat())
    assert first.responses[0].answer == "Doing fine" and second.responses[0].answer == "I fell this morning"
    summary = SummaryAgent("patient_002", db).generate()
    assert summary.checkin_id == second.id and summary.recommended_action == "Schedule visit"
    assert db.get_summary("patient_002", first.id) is None


# ── Unregistered ids, merged doctor questions, file-name ids, atomic writes ─

def test_reading_an_unknown_patient_stores_nothing(backend):
    database, _, stored = backend
    before = stored()
    with pytest.raises(FileNotFoundError):
        database.get_patient("patient_999")
    assert database.get_doctor_questions("patient_999", "2026-11-01") == []
    assert database.get_checkin("patient_999", "2026-11-01") is None
    assert database.get_checkins_for_date("patient_999", "2026-11-01") == []
    assert database.get_recent_checkins("patient_999") == []
    assert database.get_summary("patient_999", "2026-11-01") is None
    assert not database.has_patient("patient_999")
    assert stored() == before
    assert "patient_999" not in database.list_patient_ids()


def test_only_ids_with_a_record_are_listed(backend):
    database, write_raw, _ = backend
    # A folder an older version created when someone looked up a mistyped id
    write_raw("typo_id/doctor_questions/2026-11-01.json", {"patient_id": "typo_id", "questions": ["q"]})
    assert "typo_id" not in database.list_patient_ids()
    assert "patient_001" in database.list_patient_ids()


def test_nothing_is_written_for_an_unregistered_patient(backend):
    database, _, stored = backend
    before = stored()
    writes = [
        lambda: database.save_doctor_questions(DoctorQuestions(patient_id="typo_id", questions=["q"])),
        lambda: database.add_doctor_questions(DoctorQuestions(patient_id="typo_id", questions=["q"])),
        lambda: database.add_doctor_questions(DoctorQuestions(patient_id="typo_id", questions=[])),
        lambda: database.save_checkin(DailyCheckIn(patient_id="typo_id")),
        lambda: database.save_summary(ClinicalSummary(patient_id="typo_id", date="2026-11-01", summary_markdown="")),
    ]
    for write in writes:
        with pytest.raises(FileNotFoundError, match="typo_id"):
            write()
    assert stored() == before


def test_added_questions_join_the_days_list_without_repeats(backend):
    database, *_ = backend
    add = lambda questions, by: database.add_doctor_questions(
        DoctorQuestions(patient_id="patient_001", date="2026-11-01", questions=questions, added_by=by))

    assert add(["Any swelling?", "Any fever?", "Any swelling?"], "Dr. A") == ["Any swelling?", "Any fever?"]
    assert add(["Any fever?", "Did you weigh yourself?"], "Dr. B") == ["Did you weigh yourself?"]
    assert add(["Any swelling?"], "Dr. C") == []

    saved = database.load_doctor_questions("patient_001", "2026-11-01")
    assert saved.questions == ["Any swelling?", "Any fever?", "Did you weigh yourself?"]
    assert saved.added_by == "Dr. A, Dr. B"
    assert database.get_doctor_questions("patient_001", "2026-11-02") == []


def test_a_stored_checkin_takes_its_id_from_its_file_name(backend):
    database, write_raw, _ = backend
    write_raw("patient_001/checkins/2026-10-30T09-00-00.json", {
        "patient_id": "patient_001", "id": "../../../escaped", "date": "2026-10-30",
        "timestamp": "2026-10-30T09:00:00", "responses": [{"question": SPO2, "answer": "96"}]})
    loaded = database.get_checkin("patient_001", "2026-10-30T09-00-00")
    assert loaded.id == "2026-10-30T09-00-00"
    assert [c.id for c in database.get_recent_checkins("patient_001")] == ["2026-10-30T09-00-00"]


def test_a_failed_local_write_keeps_the_old_file_and_leaves_no_temp_file(db, tmp_path, monkeypatch):
    original = db.get_patient("patient_001")
    seen = []

    def replace_fails(src, dst):
        seen.append((Path(src).parent, Path(dst).read_text()))
        raise OSError("disk full")

    monkeypatch.setattr(patient_db.os, "replace", replace_fails)
    with pytest.raises(OSError):
        db.save_patient(original.model_copy(update={"name": "Half Written"}))

    # The new text went to a temp file beside the record; the record was never opened for writing
    assert seen == [(tmp_path / "patient_001", (tmp_path / "patient_001" / "record.json").read_text())]
    assert db.get_patient("patient_001") == original
    assert sorted(p.name for p in (tmp_path / "patient_001").iterdir()) == ["record.json"]
