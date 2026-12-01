"""Regression tests for review fixes in the conversational check-in and the AI controls (fake clients only)."""

import hashlib
import hmac
from types import SimpleNamespace

import pytest

import config
from agents import ai_audit, llm_assist
from agents.conversation_agent import question_is_safe, safe_acknowledgment
from agents.llm_assist import AIAssist, AnswerTriage, ReviewResult, TriageResult, build_client
from agents.markers import EMERGENCY_MARKER, VOLUNTEERED_MARKER
from agents.patient_agent import _ACK_PHRASES
from agents.summary_agent import SummaryAgent, _detect_flags
from data.models import CheckInResponse, DoctorQuestions
from tests.test_conversation_agent import ScriptedClient, plan, run_to_end, start
from tests.test_llm_assist import fake_client


# ── 1. a deflected medical question is kept ────────────────────────────────

def test_deflected_message_is_recorded_so_the_rules_see_it(db):
    msg = "Should I take an extra water pill? My legs are more swollen and I fell this morning"
    a = start(db, ScriptedClient(plan(intent="patient_question")), pid="patient_002")
    question = a._current[0]
    reply, _ = a.respond(msg)
    assert reply.startswith("That's a good question for your care team") and reply.endswith(question)
    assert [r.answer for r in a.responses if r.question == VOLUNTEERED_MARKER] == [msg]
    run_to_end(a, "No")
    summary = SummaryAgent("patient_002", db, AIAssist(None)).generate()
    assert summary.recommended_action != "Routine review"
    assert any("swollen" in f for f in summary.flagged_items)


# ── 2. follow-up answers keep their topic ──────────────────────────────────

def _spo2_follow_up(db):
    a = start(db, ScriptedClient(plan(next_id="spo2"),
                                 plan(follow_up="What number does the oximeter show right now?")))
    a.respond("Same as yesterday")
    reply, _ = a.respond("I did, let me look at it")
    assert reply.endswith("What number does the oximeter show right now?")
    return a


def test_emergency_reading_in_a_follow_up_answer_ends_the_checkin(db):
    a = _spo2_follow_up(db)
    reply, done = a.respond("It says 84")
    assert done and a.ended_early and "call 911" in reply
    assert a.responses[-1].question == EMERGENCY_MARKER


def test_follow_up_answer_is_stored_under_the_parent_topic(db):
    a = _spo2_follow_up(db)
    _, done = a.respond("It says 91")
    assert not done
    saved = a.responses[-1]
    assert saved.question == "What number does the oximeter show right now?" and saved.topic == "spo2"
    run_to_end(a, "No")
    assert SummaryAgent("patient_001", db, AIAssist(None)).generate().recommended_action == "Schedule visit"


# ── 3. skipping a topic needs a real quote, and is checked like an answer ──

def test_skipped_reading_gets_the_emergency_check_and_the_full_reply_is_stored(db):
    reply_text = "Cough is the same for 3 days and my oxygen was 84"
    a = start(db, ScriptedClient(plan(covered=[("spo2", "oxygen was 84")])))
    reply, done = a.respond(reply_text)
    assert done and a.ended_early and "call 911" in reply
    spo2 = next(t for t in a.topics if t.id == "spo2")
    assert any(r.question == spo2.canonical and r.answer == reply_text and r.topic == "spo2" for r in a.responses)


@pytest.mark.parametrize("evidence", [
    "3 days",              # a number, but not an oxygen reading
    "oxygen was 8",        # cuts a number in half
    "e",                   # too short to mean anything
    "1",
])
def test_weak_evidence_does_not_skip_a_reading(db, evidence):
    a = start(db, ScriptedClient(plan(covered=[("spo2", evidence)])))
    _, done = a.respond("Cough is the same for 3 days and my oxygen was 84 yesterday, 95 now")
    assert not done and "spo2" in [t.id for t in a.remaining]


def test_junk_evidence_cannot_skip_every_topic(db):
    a = start(db, ScriptedClient(), pid="patient_002")
    remaining = list(a.remaining)
    a.ai.client.plans = [plan(covered=[(t.id, "1" if t.numeric else "e") for t in remaining])]
    _, done = a.respond("I weighed 181 this morning")
    assert not done and len(a.remaining) == len(remaining) - 1      # only the next question left the list


def test_quote_is_matched_case_insensitively_on_whole_words(db):
    a = start(db, ScriptedClient(plan(covered=[("spo2", "My Oxygen Was 95")])))
    a.respond("Cough same. my oxygen was 95 this morning")
    assert "spo2" in a.covered_ids


def test_doctor_questions_are_never_skipped_and_are_stored_verbatim(db):
    first, second = "Did you sleep well last night?", "Have you been able to walk to the kitchen today?"
    db.save_doctor_questions(DoctorQuestions(patient_id="patient_001", questions=[first, second], added_by="Dr. T"))
    a = start(db, ScriptedClient(plan(covered=[("doctor_2", "walked to the kitchen today")],
                                      next_id="doctor_2", next_text="Could you get to the kitchen today?")))
    reply, _ = a.respond("Yes, slept fine and I walked to the kitchen today")
    assert reply.endswith(second) and a._current == (second, "doctor_2")   # asked anyway, word for word
    a.respond("Yes")
    assert [(r.question, r.topic) for r in a.responses[:2]] == [(first, "doctor"), (second, "doctor")]


# ── 4. advice, reassurance and question checks ─────────────────────────────

@pytest.mark.parametrize("ack, reply", [
    ("Elevating your legs can help with that.", "my ankles are swollen"),
    ("Please lie down and use your inhaler now.", "I'm wheezing a lot"),
    ("Thanks, 92 is a healthy oxygen level.", "my oxygen is 92"),
    ("That reading looks good.", "my oxygen is 92"),
    ("Thanks, your oxygen of ninety-one is noted.", "not sure"),
    ("Okay, take it easy and rest today.", "tired"),
    ("Resting should help with that.", "tired"),
    ("Got it, and did you also feel dizzy.", "fine"),
])
def test_advice_and_reassurance_in_acknowledgments_are_replaced(ack, reply):
    assert safe_acknowledgment(ack, reply) in _ACK_PHRASES


@pytest.mark.parametrize("ack, reply", [
    ("Thanks, I've noted that.", "fine"),
    ("I'm sorry to hear your cough is worse.", "my cough is worse"),
    ("Thanks, ninety-one is noted.", "it said ninety-one"),
])
def test_plain_acknowledgments_are_kept(ack, reply):
    assert safe_acknowledgment(ack, reply) == ack


@pytest.mark.parametrize("q", [
    "Please use your inhaler first. Did that help your breathing?",
    "How is the swelling and when did you first notice it?",      # two questions, one "?"
    "Is it worse. When did you notice it?",
    "Is that a normal level for you?",
    "Is your oxygen above ninety?",
])
def test_unsafe_questions_are_rejected(q):
    assert not question_is_safe(q, set())


@pytest.mark.parametrize("q", [
    "Is the cough better, worse or the same?",
    "Since your breathing feels tight, what does your pulse oximeter say your oxygen level is?",
    "How many times did you use your inhaler today?",
    "What number does the oximeter show right now?",
])
def test_ordinary_questions_pass(q):
    assert question_is_safe(q, set())


def test_second_medical_question_on_a_topic_also_gets_the_fixed_deflection(db):
    a = start(db, ScriptedClient(plan("patient_question"),
                                 plan("patient_question", ack="Doubling it is usually fine.")))
    a.respond("Should I double my antibiotic dose?")
    reply, done = a.respond("But is it safe to double it?")
    assert not done and a.progress[0] == 1
    assert reply.startswith("That's a good question for your care team") and "usually fine" not in reply
    assert reply.endswith(a.topics[1].canonical)


# ── 5. an AI triage flag is not hidden by an unrelated rule flag ───────────

@pytest.mark.parametrize("question, answer", [
    ("Have you needed to use your rescue inhaler today? If yes, how many times?", "Yes"),   # a substring of the fall flag
    ("Have you noticed any new weakness, numbness, or difficulty speaking today?", ""),     # empty matched every flag
])
def test_triage_flag_is_matched_to_rule_flags_by_response(question, answer):
    responses = [
        CheckInResponse(question="Have you had any falls, felt unsafe, or had any new concerns at home today?",
                        answer="Yes, I fell"),
        CheckInResponse(question=question, answer=answer),
    ]
    flags, action = _detect_flags(responses)
    assert len(flags) == 1                                     # only the fall is a rule flag
    client = fake_client(
        triage=TriageResult(items=[AnswerTriage(index=1, concern="moderate", reason="Fall at home"),
                                   AnswerTriage(index=2, concern="urgent", reason="Needs a closer look")]),
        review=ReviewResult(recommended_action="Escalate", rationale="ok", missed_concerns=[]),
    )
    out = AIAssist(client).assist([], responses, flags, action)
    assert len(out.flags) == 1 and "Needs a closer look" in out.flags[0]   # the fall was already a rule flag
    assert out.action == "Escalate"


# ── 6. AI_PROVIDER is validated ────────────────────────────────────────────

@pytest.fixture
def fake_sdk(monkeypatch):
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: "direct")
    monkeypatch.setattr(anthropic, "AnthropicVertex", lambda **kw: "vertex")
    monkeypatch.setattr(config, "AI_ASSIST_ENABLED", True)
    monkeypatch.setattr(config, "AI_DATA_MODE", "synthetic")
    monkeypatch.setattr(config, "GCP_PROJECT", "proj")


@pytest.mark.parametrize("provider, expected", [
    ("vertex", "vertex"), ("Vertex", "vertex"), ("VERTEX ", "vertex"), (" anthropic", "direct"),
])
def test_provider_name_is_normalized(fake_sdk, monkeypatch, provider, expected):
    monkeypatch.setattr(config, "AI_PROVIDER", provider)
    assert build_client() == expected


@pytest.mark.parametrize("provider", ["gcp", "vertx", ""])
def test_unknown_provider_is_a_configuration_error(fake_sdk, monkeypatch, provider):
    monkeypatch.setattr(config, "AI_PROVIDER", provider)
    with pytest.raises(config.ConfigError, match="AI_PROVIDER"):
        build_client()


# ── 7. the audit log's patient reference is a keyed hash ───────────────────

def test_patient_ref_is_an_hmac_of_the_secret_key(monkeypatch):
    monkeypatch.setenv("AI_AUDIT_SALT", "s3cret")
    ref = ai_audit.patient_ref("patient_001")
    assert ref == hmac.new(b"s3cret", b"patient_001", hashlib.sha256).hexdigest()[:16]
    assert ref != hashlib.sha256(b"s3cret:patient_001").hexdigest()[:16]
    monkeypatch.setenv("AI_AUDIT_SALT", "other")
    assert ai_audit.patient_ref("patient_001") != ref


def test_phi_mode_refuses_to_run_without_an_audit_key(fake_sdk, monkeypatch):
    monkeypatch.setattr(config, "AI_DATA_MODE", "phi")
    monkeypatch.setattr(config, "AI_BAA_CONFIRMED", True)
    monkeypatch.setattr(config, "AI_PROVIDER", "anthropic")
    monkeypatch.delenv("AI_AUDIT_SALT", raising=False)
    with pytest.raises(config.ConfigError, match="AI_AUDIT_SALT"):
        build_client()
    with pytest.raises(config.ConfigError):
        ai_audit.patient_ref("patient_001")
    monkeypatch.setenv("AI_AUDIT_SALT", "s3cret")
    assert build_client() == "direct"


def test_synthetic_mode_keeps_a_default_key(monkeypatch):
    monkeypatch.setattr(config, "AI_DATA_MODE", "synthetic")
    monkeypatch.delenv("AI_AUDIT_SALT", raising=False)
    assert len(ai_audit.patient_ref("patient_001")) == 16
