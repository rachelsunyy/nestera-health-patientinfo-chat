"""Clinician-facing summary agent.

Builds a structured clinical note directly from the patient's actual check-in
responses. No LLM required — the summary is derived entirely from what the
patient said, so it is always accurate and never fabricated.

Concerns are flagged two ways: keyword matching on free-text answers (with
negation handling) and numeric threshold checks on reported vital signs
(see agents/vitals.py).
"""

from __future__ import annotations
import re
from datetime import date

from agents.llm_assist import AIAssist, AIOutcome
from agents.markers import EMERGENCY_MARKER
from agents.vitals import check_vitals
from data.models import PatientRecord, DailyCheckIn, ClinicalSummary
from agents.trends import INSUFFICIENT, WINDOW, TrendReport, assess_trend
from database.patient_db import PatientDatabase


# Keywords that warrant clinician attention
_CONCERN_PATTERNS = [
    ("worse", "Schedule visit"),
    ("worsening", "Schedule visit"),
    ("more swollen", "Schedule visit"),
    ("short of breath", "Schedule visit"),
    ("shortness of breath", "Schedule visit"),
    ("can't breathe", "Escalate"),
    ("cannot breathe", "Escalate"),
    ("chest pain", "Escalate"),
    ("chest tightness", "Escalate"),
    ("passed out", "Escalate"),
    ("fainted", "Escalate"),
    ("didn't take", "Schedule visit"),
    ("did not take", "Schedule visit"),
    ("forgot", "Schedule visit"),
    ("skipped", "Schedule visit"),
    ("fell", "Schedule visit"),
    ("fall", "Schedule visit"),
    ("falls", "Schedule visit"),
    ("fallen", "Schedule visit"),
    ("very dizzy", "Schedule visit"),
    ("confused", "Schedule visit"),
    ("confusion", "Schedule visit"),
    ("bleeding", "Escalate"),
]

# Phrases that name an action rather than a symptom: a comma ends their negation scope,
# so "No fever, fell twice" still flags the fall.
_VERB_PATTERNS = {"didn't take", "did not take", "forgot", "skipped", "fell", "fallen", "fainted", "passed out",
                  "can't breathe", "cannot breathe"}

# Everyday phrases that contain a concern word but are not a concern.
_BENIGN = re.compile(
    r"\b(?:fell|fall|falls|falling|fallen) asleep\b|\bleaves (?:fall|falling)\b|\bfall(?:ing)? leaves\b"
    r"|\bskipped (?:breakfast|lunch|dinner|a meal|meals|a nap|my nap)\b"
)

_ACTION_PRIORITY = {"Routine review": 0, "Schedule visit": 1, "Escalate": 2}


_NEGATORS = {
    "no", "not", "never", "none", "nothing", "without", "denies", "denied", "deny",
    "neither", "nor", "haven't", "havent", "hasn't", "hasnt", "isn't", "isnt", "aren't", "arent",
    "wasn't", "wasnt", "weren't", "werent", "don't", "dont", "doesn't", "doesnt", "didn't", "didnt",
}
# "I can't walk without chest pain" reports chest pain: "without" after one of these is not a denial.
_INABILITY = {"can't", "cant", "cannot", "couldn't", "couldnt", "unable"}
# Words that can sit between a negator and the symptom it denies ("haven't had any falls").
_FILLER = {
    "i", "i've", "ive", "i'm", "im", "is", "was", "have", "has", "had", "having", "any", "more", "much", "real",
    "really", "feel", "feeling", "felt", "been", "being", "get", "getting", "got", "gotten", "experienced",
    "experiencing", "noticed", "noticing", "the", "a", "an", "new", "further", "other", "recent", "signs", "sign",
    "of", "episodes", "episode", "very", "too", "so", "at", "all", "since", "today", "yesterday", "overnight",
    "last", "night", "seem", "seems", "seemed", "even", "my", "that",
}
# Symptom words that can be listed after one negator: "no chest pain, shortness of breath, or bleeding".
_LISTED = {
    "chest", "pain", "pains", "tightness", "pressure", "shortness", "short", "breath", "breathing", "trouble",
    "bleeding", "blood", "dizziness", "dizzy", "lightheaded", "confusion", "confused", "falls", "fall", "fever",
    "fevers", "chills", "cough", "coughing", "nausea", "vomiting", "swelling", "swollen", "headache", "headaches",
    "rash", "diarrhea", "fainting", "fainted", "worse", "worsening", "problems", "issues", "symptoms",
}
_CLAUSE_BREAK = re.compile(r"[;.!?:\n]|\b(?:but|however|although|though|except)\b")
_NEGATION_WINDOW = 4  # filler words allowed between a negator and the phrase


def _is_negated(text: str, match_start: int, allow_list: bool = True) -> bool:
    """True if the phrase starting at `match_start` is denied, as in "no falls" or "haven't had any falls".

    The negator must come before the phrase with only filler words, or a list of other symptoms joined
    by commas or "or", in between. Anything else ("Nothing helps the chest pain", "won't stop bleeding",
    "No appetite and fell") ends the scope, so the phrase still counts.
    """
    clause = _CLAUSE_BREAK.split(text[:match_start])[-1]
    tokens = re.findall(r"[a-z']+|,", clause)
    fillers, in_list = 0, False
    for i in range(len(tokens) - 1, -1, -1):
        w = tokens[i]
        if w in _NEGATORS:
            return not (w == "without" and any(t in _INABILITY for t in tokens[:i]))
        if w == "," and not allow_list:
            return False
        if w in (",", "or", "nor"):
            in_list = True
        elif in_list and w in _LISTED:
            continue
        elif w in _FILLER and fillers < _NEGATION_WINDOW:
            fillers += 1
        else:
            return False
    return False


# Yes/no questions where a plain "yes" carries the concern the question asks about.
_YES_CONCERNS = [
    ("any falls, felt unsafe", "Schedule visit"),
    ("new weakness, numbness, or difficulty speaking", "Escalate"),
    ("new or worsening swelling", "Schedule visit"),
    ("any fever or chills", "Schedule visit"),
    ("shakiness, sweating, or dizziness", "Schedule visit"),
]
_MEDICATION_QUESTION = "have you taken all your medications"
_YES = re.compile(r"^\W*(?:yes|yeah|yep|yup|ya|i have|i did|i do|i am|i've|definitely|a little|a bit|some|sometimes)\b")
# A bare "no", or an answer that says a dose was missed. "No problems" is not a missed dose.
_NO = re.compile(r"^\W*(?:(?:no|nope|nah)\W*$|(?:no\W+)?(?:not all|not yet|i didn't|i did not|i haven't|i have not|"
                 r"i missed|missed|i forgot|forgot|i skipped|skipped|i ran out|ran out)\b)")
_TOOK_THEM = re.compile(r"\b(?:took|taken|take) (?:them|all|everything|every|my)\b|\byes\b")


def _yes_no_concern(question: str, answer: str) -> str | None:
    """Severity implied by a bare yes or no to a symptom or medication question, or None."""
    q, a = question.lower(), answer.lower().replace("\u2019", "'")
    if _MEDICATION_QUESTION in q:
        return "Schedule visit" if _NO.match(a) and not _TOOK_THEM.search(a) else None
    if _YES.match(a):
        for phrase, severity in _YES_CONCERNS:
            if phrase in q:
                return severity
    return None


def _detect_flags(responses: list) -> tuple[list[str], str]:
    """Scan patient answers for concerning patterns. Returns (flagged_items, action).

    Phrases are matched on word boundaries and skipped when negated
    (e.g. "no falls", "not short of breath", "not worse"). Reported vital signs
    are also checked against numeric thresholds.
    """
    flagged: list[str] = []
    action = "Routine review"

    for r in responses:
        if r.question == EMERGENCY_MARKER:
            msg = f'Emergency notice shown to patient after they said: "{r.answer}"'
            if msg not in flagged:
                flagged.append(msg)
            action = "Escalate"
            continue
        answer_lower = r.answer.lower().replace("\u2019", "'")
        # Blank out benign phrases ("fell asleep") without shifting positions.
        scan = _BENIGN.sub(lambda m: " " * len(m.group(0)), answer_lower)
        flag_msg = f"Patient said \"{r.answer}\" when asked: {r.question}"
        for pattern, severity in _CONCERN_PATTERNS:
            for m in re.finditer(rf"\b{re.escape(pattern)}\b", scan):
                if _is_negated(scan, m.start(), allow_list=pattern not in _VERB_PATTERNS):
                    continue
                if flag_msg not in flagged:
                    flagged.append(flag_msg)
                if _ACTION_PRIORITY[severity] > _ACTION_PRIORITY[action]:
                    action = severity
                break

        yes_no = _yes_no_concern(r.question, r.answer)
        if yes_no:
            if flag_msg not in flagged:
                flagged.append(flag_msg)
            if _ACTION_PRIORITY[yes_no] > _ACTION_PRIORITY[action]:
                action = yes_no

        vital = check_vitals(r.question, r.answer, r.topic)
        if vital:
            flag_msg = f"{vital.message} — patient said \"{r.answer}\""
            if flag_msg not in flagged:
                flagged.append(flag_msg)
            if _ACTION_PRIORITY[vital.severity] > _ACTION_PRIORITY[action]:
                action = vital.severity

    return flagged, action


def _build_clinical_note(record: PatientRecord, checkin: DailyCheckIn,
                         flagged: list[str], action: str, ai: AIOutcome | None = None,
                         trend: TrendReport | None = None) -> str:
    conditions = (
        ", ".join(c.name for c in record.conditions)
        if record.conditions else record.primary_diagnosis
    )
    meds = (
        ", ".join(f"{m.name} {m.dose}" for m in record.medications)
        if record.medications else "not documented"
    )

    lines = [
        f"## Daily Check-In Summary — {record.name}",
        f"**Date:** {checkin.date}  ",
        f"**Primary Diagnosis:** {record.primary_diagnosis}  ",
        f"**Conditions:** {conditions}  ",
        f"**Medications:** {meds}  ",
        "",
    ]

    if flagged:
        lines += [
            "### ⚠️ Items Requiring Attention",
            "",
        ]
        for item in flagged:
            lines.append(f"- {item}")
        lines.append("")

    lines += [f"### Recommended Action: {action}", ""]

    if trend and trend.status != INSUFFICIENT:
        lines += [f"### Trend over recent check-ins: {trend.status}", ""]
        lines += [f"- {reason}" for reason in trend.reasons]
        lines.append("")

    if ai and ai.overview:
        lines += ["### AI-assisted overview", "", ai.overview, ""]
    if ai and ai.review:
        lines += ["### AI second review", "", ai.review, ""]
    if ai and ai.models:
        lines += [
            "*AI-assisted content is a decision aid for the care team and was generated by: "
            + ", ".join(ai.models) + ". Clinicians make the final decision.*",
            "",
        ]

    lines += [
        "---",
        "",
        "### Full Patient Responses",
        "",
        "| Question | Patient's Response |",
        "| --- | --- |",
    ]

    for r in checkin.responses:
        q = r.question.replace("|", "/").replace("\n", " ")
        a = r.answer.replace("|", "/").replace("\n", " ")
        lines.append(f"| {q} | {a} |")

    lines += [
        "",
        "---",
        "*This note was generated from the patient's check-in responses. "
        "All content above reflects exactly what the patient reported.*",
    ]

    return "\n".join(lines)


class SummaryAgent:

    def __init__(self, patient_id: str, db: PatientDatabase, ai: AIAssist | None = None) -> None:
        self.patient_id = patient_id
        self.db = db
        self.ai = ai if ai is not None else AIAssist()

    def generate(self, checkin_id: str | None = None) -> ClinicalSummary:
        """Summarise one check-in, by default the patient's latest one today."""
        record = self.db.get_patient(self.patient_id)
        if checkin_id is None:
            today = date.today().isoformat()
            todays = self.db.get_checkins_for_date(self.patient_id, today)
            if not todays:
                raise ValueError(f"No check-in found for {self.patient_id} on {today}")
            checkin = todays[-1]
        else:
            checkin = self.db.get_checkin(self.patient_id, checkin_id)
            if checkin is None:
                raise ValueError(f"No check-in {checkin_id} found for {self.patient_id}")

        flagged, action = _detect_flags(checkin.responses)

        # Optional AI tiers run on top of the rules; they can only raise the action.
        ai = self.ai.assist(
            [c.name for c in record.conditions] or [record.primary_diagnosis],
            checkin.responses, flagged, action,
            patient_id=self.patient_id, known_names=(record.name,),
        )
        flagged = flagged + ai.flags
        if _ACTION_PRIORITY[ai.action] > _ACTION_PRIORITY[action]:
            action = ai.action

        # Trend tracking compares this check-in with earlier ones. A worsening trend can raise a
        # routine check-in to "Schedule visit", but never lowers anything.
        history = [c for c in self.db.get_recent_checkins(self.patient_id, n=WINDOW + 5) if c.id <= checkin.id]
        trend = assess_trend(history)
        if trend.actionable:
            flagged = flagged + ["Worsening trend: " + "; ".join(trend.reasons)]
            if action == "Routine review":
                action = "Schedule visit"

        note_md = _build_clinical_note(record, checkin, flagged, action, ai, trend)

        summary = ClinicalSummary(
            patient_id=self.patient_id,
            date=checkin.date,
            checkin_id=checkin.id,
            summary_markdown=note_md,
            flagged_items=flagged,
            recommended_action=action,
            ai_models=ai.models,
            trend_status=trend.status,
        )
        self.db.save_summary(summary)
        return summary
