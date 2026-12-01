"""Numeric vital-sign thresholds."""

import pytest

from agents.summary_agent import _detect_flags
from agents.vitals import check_vitals
from data.models import CheckInResponse

SPO2 = "Did you measure your oxygen level (SpO2) today? If yes, what was the reading?"
TEMP = "Did you take your temperature today? If yes, what was the reading?"
BP = "Did you check your blood pressure today? If yes, what was the reading?"
GLUCOSE = "Did you check your blood sugar today? If yes, what were the readings?"
RESP = "Did you count or measure your breathing rate today? If yes, what was it?"
HYPO = "Have you felt any shakiness, sweating, or dizziness that might mean your blood sugar is low?"


def action_for(question: str, answer: str) -> str:
    return _detect_flags([CheckInResponse(question=question, answer=answer)])[1]


@pytest.mark.parametrize("question, answer, expected", [
    (SPO2, "88%", "Escalate"),
    (SPO2, "91", "Schedule visit"),
    (SPO2, "97 on room air", "Routine review"),
    (SPO2, "I didn't check", "Routine review"),
    (TEMP, "103.2 F", "Escalate"),
    (TEMP, "101.5", "Schedule visit"),
    (TEMP, "38.5 C", "Schedule visit"),
    (TEMP, "98.6", "Routine review"),
    (TEMP, "37", "Routine review"),
    (BP, "190/110", "Escalate"),
    (BP, "165 over 95", "Schedule visit"),
    (BP, "85/50", "Schedule visit"),
    (BP, "120/80", "Routine review"),
    (GLUCOSE, "45", "Escalate"),
    (GLUCOSE, "320", "Escalate"),
    (GLUCOSE, "260", "Schedule visit"),
    (GLUCOSE, "110 and 95", "Routine review"),
    (RESP, "28", "Schedule visit"),
    (RESP, "16", "Routine review"),
])
def test_vital_thresholds(question, answer, expected):
    assert action_for(question, answer) == expected


def test_worst_of_several_readings_is_used():
    assert action_for(GLUCOSE, "110 in the morning, 45 this afternoon") == "Escalate"


def test_numbers_in_symptom_questions_are_ignored():
    answer = "Yes, around 3 times, 100% sure"
    assert check_vitals(HYPO, answer) is None              # the numbers are not a glucose reading
    assert action_for(HYPO, answer) == "Schedule visit"    # the "yes" to low-sugar symptoms is the concern


def test_flag_message_names_the_reading():
    flagged, _ = _detect_flags([CheckInResponse(question=SPO2, answer="88%")])
    assert flagged[0].startswith("Low oxygen saturation: 88%")


# ── picking the right number ──────────────────────────────────────────────

FEVER = "Have you had any fever or chills today?"
MEDS_WITH_OXYGEN = ("Have you taken all your medications today as scheduled? "
                    "(Your medications include: Home oxygen 2 L, Aspirin 81 mg.)")


@pytest.mark.parametrize("question, answer, expected", [
    (SPO2, "96%, pulse 72", "Routine review"),                # the pulse is not the oxygen level
    (SPO2, "checked at 6:55, 97%", "Routine review"),          # nor is the clock time
    (GLUCOSE, "Checked at 6:45am, it was 112", "Routine review"),
    (GLUCOSE, "took 24 units, sugar 140", "Routine review"),
    (TEMP, "98.6 at 10:45", "Routine review"),
    (RESP, "counted for 60 seconds, 18 breaths", "Routine review"),
    (MEDS_WITH_OXYGEN, "Yes, including the 81 aspirin", "Routine review"),   # drug names don't route to SpO2
])
def test_unrelated_numbers_are_not_readings(question, answer, expected):
    assert action_for(question, answer) == expected


@pytest.mark.parametrize("question, answer, expected", [
    (SPO2, "eighty eight percent", "Escalate"),
    (SPO2, "45%", "Escalate"),
    (SPO2, "pulse ox said 88", "Escalate"),
    (BP, "My BP was 190", "Escalate"),
    (BP, "systolic 78", "Escalate"),
    (BP, "185-115", "Escalate"),
    (BP, "diastolic 105", "Schedule visit"),
    (GLUCOSE, "2.8 mmol/L", "Escalate"),
    (GLUCOSE, "15.0 mmol/L", "Schedule visit"),
    (GLUCOSE, "6.1 mmol/L (~110 mg/dL)", "Routine review"),
    (GLUCOSE, "The meter said HI", "Escalate"),
    (TEMP, "39,8 C", "Escalate"),
    (TEMP, "39.4 C", "Schedule visit"),                        # 102.9 °F, just under the 103 °F threshold
    (TEMP, "39.5 C", "Escalate"),
    (TEMP, "89.5 F", "Schedule visit"),
    (TEMP, "one hundred two point four", "Schedule visit"),
    (FEVER, "Yes, 103.5 last night", "Escalate"),             # a fever answer gets the temperature check
])
def test_readings_that_used_to_be_missed(question, answer, expected):
    assert action_for(question, answer) == expected


def test_a_doctor_question_reading_is_checked_by_its_wording():
    question = "What was your oxygen level after your walk today?"
    flag = check_vitals(question, "It was 84", topic="doctor")
    assert flag is not None and flag.severity == "Escalate"
