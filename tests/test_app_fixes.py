"""REST API (app.py) and terminal (cli.py): unknown ids, re-registration, added questions, sessions, failed saves."""

import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
import cli
from database.patient_db import MockPatientDatabase

SAMPLE = json.loads((Path(__file__).parent.parent / "sample_data" / "patient_001.json").read_text())


def tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(app, "db", db)
    monkeypatch.setattr(app, "_sessions", {})
    return TestClient(app.app)


def save_fails_once(monkeypatch) -> list:
    real, failures = MockPatientDatabase.save_checkin, []

    def save_checkin(self, checkin):
        if not failures:
            failures.append(checkin)
            raise OSError("storage unavailable")
        return real(self, checkin)

    monkeypatch.setattr(MockPatientDatabase, "save_checkin", save_checkin)
    return failures


# ── REST API ───────────────────────────────────────────────────────────────

def test_looking_up_an_unknown_patient_leaves_no_trace(client, tmp_path):
    before = tree(tmp_path)
    assert client.get("/patients/patient_999").status_code == 404
    assert client.get("/doctor/questions/patient_999").json()["questions"] == []
    assert client.get("/summary/patient_999").status_code == 404
    assert client.post("/summary/patient_999").status_code == 404
    assert client.get("/trend/patient_999").status_code == 404
    assert client.post("/session/start/patient_999").status_code == 404
    assert tree(tmp_path) == before
    assert sorted(client.get("/patients").json()["patient_ids"]) == ["patient_001", "patient_002", "patient_003"]


def test_questions_for_an_unregistered_patient_are_refused(client, tmp_path):
    before = tree(tmp_path)
    response = client.post("/doctor/questions/typo_id", json={"questions": ["Any fever?"], "added_by": "Dr. A"})
    assert response.status_code == 404
    assert tree(tmp_path) == before


def test_registering_an_existing_id_needs_an_explicit_overwrite(client, db):
    changed = {**SAMPLE, "name": "Someone Else", "care_team_contact": "call 555-0000"}
    response = client.post("/patients/register", json=changed)
    assert response.status_code == 409
    assert "overwrite=true" in response.json()["detail"]
    assert db.get_patient("patient_001").care_team_contact == SAMPLE["care_team_contact"]

    assert client.post("/patients/register?overwrite=true", json=changed).status_code == 201
    assert db.get_patient("patient_001").care_team_contact == "call 555-0000"
    assert client.post("/patients/register", json={**SAMPLE, "patient_id": "p_new"}).status_code == 201


def test_posting_questions_twice_keeps_both(client, db):
    client.post("/doctor/questions/patient_001", json={"questions": ["Q1 from Dr A"], "added_by": "A"})
    response = client.post("/doctor/questions/patient_001", json={"questions": ["Q1 from Dr A", "Q2 from Dr B"],
                                                                  "added_by": "B"})
    assert response.json()["questions_saved"] == 1
    assert client.get("/doctor/questions/patient_001").json()["questions"] == ["Q1 from Dr A", "Q2 from Dr B"]
    assert db.load_doctor_questions("patient_001", date.today().isoformat()).added_by == "A, B"


def test_session_status_counts_answers_from_zero(client):
    sid = client.post("/session/start/patient_001").json()["session_id"]
    status = client.get(f"/session/{sid}/status").json()
    assert status["active"] and status["questions_answered"] == 0 and status["questions_total"] > 0
    client.post(f"/session/respond/{sid}", json={"message": "fine"})
    assert client.get(f"/session/{sid}/status").json()["questions_answered"] == 1


def test_sessions_expire_when_idle_and_the_least_recently_used_go_past_the_cap(client, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(app, "monotonic", lambda: clock[0])
    monkeypatch.setattr(app, "MAX_SESSIONS", 2)
    start = lambda: client.post("/session/start/patient_001").json()["session_id"]

    first, second = start(), start()
    clock[0] += 1
    assert client.get(f"/session/{first}/status").json()["active"]   # using a session keeps it
    third = start()
    assert list(app._sessions) == [first, third]

    clock[0] += app.SESSION_IDLE_SECONDS + 1
    assert client.get(f"/session/{third}/status").json() == {"session_id": third, "active": False}
    assert app._sessions == {}
    assert client.post(f"/session/respond/{first}", json={"message": "fine"}).status_code == 404


def test_a_failed_save_keeps_the_session_so_the_answer_can_be_sent_again(client, db, monkeypatch):
    sid = client.post("/session/start/patient_001").json()["session_id"]
    total = client.get(f"/session/{sid}/status").json()["questions_total"]
    for _ in range(total - 1):
        client.post(f"/session/respond/{sid}", json={"message": "fine"})
    save_fails_once(monkeypatch)

    response = client.post(f"/session/respond/{sid}", json={"message": "last"})
    assert response.status_code == 503
    assert response.json()["detail"] == "Your answers couldn't be saved — please send your last answer again."
    assert client.get(f"/session/{sid}/status").json()["questions_answered"] == total - 1

    assert client.post(f"/session/respond/{sid}", json={"message": "last"}).json()["session_complete"]
    [saved] = db.get_recent_checkins("patient_001")
    assert saved.responses[-1].answer == "last" and len(saved.responses) == total


# ── CLI ────────────────────────────────────────────────────────────────────

def run_cli(monkeypatch, *argv: str) -> None:
    monkeypatch.setattr("sys.argv", ["cli.py", *argv])
    cli.main()


def test_cli_add_questions_appends_and_refuses_an_unregistered_patient(db, tmp_path, monkeypatch, capsys):
    run_cli(monkeypatch, "add-questions", "--patient", "patient_001", "--questions", "Any fever?")
    run_cli(monkeypatch, "add-questions", "--patient", "patient_001", "--questions", "Any fever?", "Any cough?")
    assert "1 question(s) added" in capsys.readouterr().out
    assert db.get_doctor_questions("patient_001", date.today().isoformat()) == ["Any fever?", "Any cough?"]

    before = tree(tmp_path)
    with pytest.raises(SystemExit) as exit_:
        run_cli(monkeypatch, "add-questions", "--patient", "typo_id", "--questions", "Any fever?")
    assert exit_.value.code == 1
    assert "No patient record found for ID 'typo_id'" in capsys.readouterr().out
    assert tree(tmp_path) == before


def test_cli_summary_of_an_unknown_patient_creates_nothing(db, tmp_path, monkeypatch, capsys):
    before = tree(tmp_path)
    run_cli(monkeypatch, "summary", "--patient", "patient_999")
    assert "No patient record found" in capsys.readouterr().out
    assert tree(tmp_path) == before
    assert "patient_999" not in db.list_patient_ids()


def test_cli_checkin_asks_again_when_the_last_answer_cannot_be_saved(db, monkeypatch, capsys):
    failures = save_fails_once(monkeypatch)
    answers = iter(["fine"] * 30)    # bounded, so a check-in that never completes fails instead of hanging

    def ask(prompt, **_):
        return "n" if "summary" in prompt else next(answers)

    monkeypatch.setattr(cli.Prompt, "ask", ask)
    run_cli(monkeypatch, "checkin", "--patient", "patient_002")

    out = capsys.readouterr().out
    assert len(failures) == 1
    assert "Your answers couldn't be saved — please send your last answer again." in out
    assert "Check-in saved." in out
    [saved] = db.get_recent_checkins("patient_002")
    assert len(saved.responses) == len(failures[0].responses)
