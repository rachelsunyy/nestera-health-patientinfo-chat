"""Keyword flagging (with negation) and the overall recommended action."""

import pytest

from agents.summary_agent import _detect_flags
from data.models import CheckInResponse

Q = "How are you feeling today?"


def action_for(answer: str, question: str = Q) -> str:
    return _detect_flags([CheckInResponse(question=question, answer=answer)])[1]


@pytest.mark.parametrize("answer", [
    "No falls, no problems",
    "I have no shortness of breath",
    "Not worse, feeling great",
    "no chest pain",
    "I have never been short of breath",
    "waterfall trip with the kids",
    "Fine",
])
def test_negated_or_benign_answers_are_routine(answer):
    assert action_for(answer) == "Routine review"


@pytest.mark.parametrize("answer, expected", [
    ("I fell yesterday", "Schedule visit"),
    ("I did not take my metformin", "Schedule visit"),
    ("I didn’t take the evening dose", "Schedule visit"),
    ("I've been short of breath", "Schedule visit"),
    ("Chest pain since this morning", "Escalate"),
    ("Chest pain since morning, no fever", "Escalate"),
    ("never short of breath but I forgot my pills", "Schedule visit"),
    ("I passed out in the bathroom", "Escalate"),
])
def test_concerning_answers_are_flagged(answer, expected):
    assert action_for(answer) == expected


def test_highest_severity_wins_across_answers():
    flagged, action = _detect_flags([
        CheckInResponse(question="Q1?", answer="I forgot my pills"),
        CheckInResponse(question="Q2?", answer="chest pain"),
    ])
    assert action == "Escalate"
    assert len(flagged) == 2


def test_flag_message_includes_question_and_answer():
    flagged, _ = _detect_flags([CheckInResponse(question="Any falls?", answer="I fell")])
    assert flagged == ['Patient said "I fell" when asked: Any falls?']


# ── negation scope ────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer, expected", [
    ("My wound won't stop bleeding", "Escalate"),                 # "won't" does not deny the bleeding
    ("Nothing helps the chest pain", "Escalate"),                 # "nothing" negates "helps", not the pain
    ("I can't walk without chest pain", "Escalate"),              # double negative reports the pain
    ("I can't lie flat without being short of breath", "Schedule visit"),
    ("No appetite and fell twice", "Schedule visit"),             # "and" ends the scope of "no"
    ("No fever, fell twice", "Schedule visit"),                   # a comma ends the scope for an action
    ("No, but I fell yesterday", "Schedule visit"),
])
def test_negation_does_not_hide_a_reported_symptom(answer, expected):
    assert action_for(answer) == expected


@pytest.mark.parametrize("answer", [
    "No chest pain, shortness of breath, or bleeding",            # one "no" covers the whole list
    "No dizziness, confusion, or falls",
    "No, I haven't fallen",
    "I walked without chest pain",
    "Cough is not any worse",
])
def test_negation_covers_lists_and_fillers(answer):
    assert action_for(answer) == "Routine review"


@pytest.mark.parametrize("answer", [
    "I fell asleep early last night",
    "I skipped breakfast",
    "Watched the leaves fall outside the window",
])
def test_everyday_phrases_are_not_concerns(answer):
    assert action_for(answer) == "Routine review"


# ── yes/no answers ────────────────────────────────────────────────────────

FALLS = "Have you had any falls, felt unsafe, or had any new concerns at home today?"
NEURO = "Have you noticed any new weakness, numbness, or difficulty speaking today?"
SWELLING = "Have you noticed any new or worsening swelling in your legs, ankles, or feet?"
MEDS = "Have you taken all your medications today as scheduled? (Your medications include: Furosemide 40 mg.)"


@pytest.mark.parametrize("question, answer, expected", [
    (FALLS, "Yes", "Schedule visit"),
    (NEURO, "Yes, my left arm is weak", "Escalate"),
    (SWELLING, "A little", "Schedule visit"),
    (MEDS, "No", "Schedule visit"),
    (MEDS, "No, I missed my evening dose", "Schedule visit"),
    (MEDS, "No problems, took them all", "Routine review"),
    (MEDS, "Yes", "Routine review"),
    (FALLS, "No", "Routine review"),
    (NEURO, "No", "Routine review"),
])
def test_yes_no_answers_carry_the_question(question, answer, expected):
    assert action_for(answer, question) == expected
