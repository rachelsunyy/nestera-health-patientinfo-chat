"""Numeric vital-sign checks on patient answers.

The check-in asks patients for readings (SpO2, temperature, blood pressure,
blood glucose, breathing rate). This module pulls the numbers out of the free
text answer and compares them to the thresholds below.

IMPORTANT: these thresholds are conservative general-purpose DEMO values. They
must be reviewed and set by the clinical team before any real-world use, and
should ideally be personalized per patient (e.g. a COPD patient's SpO2 baseline
is lower than the default here).
"""

from __future__ import annotations
import re
from dataclasses import dataclass

SCHEDULE = "Schedule visit"
ESCALATE = "Escalate"

# ── Thresholds (edit here) ─────────────────────────────────────────────────
SPO2_ESCALATE_BELOW = 90        # %
SPO2_SCHEDULE_BELOW = 92        # %
TEMP_SCHEDULE_F = 100.4         # °F  (38.0 °C)
TEMP_ESCALATE_F = 103.0         # °F  (39.44 °C, so 39.4 °C is below it and 39.5 °C escalates)
TEMP_LOW_SCHEDULE_F = 95.0      # °F  (35.0 °C)
BP_ESCALATE_SYS, BP_ESCALATE_DIA = 180, 120
BP_SCHEDULE_SYS, BP_SCHEDULE_DIA = 160, 100
BP_LOW_ESCALATE_SYS = 80
BP_LOW_SCHEDULE_SYS = 90
GLUCOSE_ESCALATE_LOW, GLUCOSE_SCHEDULE_LOW = 54, 70       # mg/dL
GLUCOSE_SCHEDULE_HIGH, GLUCOSE_ESCALATE_HIGH = 250, 300   # mg/dL
RESP_SCHEDULE_ABOVE, RESP_ESCALATE_ABOVE = 24, 30         # breaths/min

_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_BP = re.compile(r"\b(\d{2,3})\s*(?:/|over)\s*(\d{2,3})\b")
_BP_PAIR = re.compile(r"\b(\d{2,3})\s*(?:/|over|-|–)\s*(\d{2,3})\b")     # also "185-115"
_SLASHED = re.compile(r"\b\d+\s*/\s*\d+\b")                              # dates like 11/29, or a BP pair
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent)")

# Numbers that are not the reading being asked about: clock times, and quantities with their
# own unit or label ("pulse 72", "24 units", "60 seconds", "3 days").
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\b\.?)?|\b\d{1,2}\s*[ap]\.?m\b\.?")
_OTHER_QUANTITY = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:units?|mg(?!\s*/\s*dl)|mcg|ml|cc|liters?|litres?|lpm|seconds?|secs?|minutes?|mins?|"
    r"hours?|hrs?|days?|weeks?|months?|years?|yrs?|times|pounds?|lbs?|kg|bpm|steps|puffs?|doses?|pills?|tablets?)\b"
    r"|\b(?:pulse(?!\s*ox)|heart\s*rate|heartbeat|hr|weight|weighed|weigh)\b\D{0,6}\d+(?:\.\d+)?"
)

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
         "sixteen seventeen eighteen nineteen").split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_WORD_NUMBER = re.compile(
    rf"\b(?:(?P<h>one|a)\s+hundred(?:\s+and)?\s*)?"
    rf"(?:(?P<t>{'|'.join(_TENS)})(?:[\s-]+(?P<u>{'|'.join(_ONES[1:10])}))?|(?P<o>{'|'.join(_ONES)}))?"
    rf"(?:\s+point\s+(?P<d>{'|'.join(_ONES[:10])}))?\b"
)


@dataclass
class VitalFlag:
    message: str
    severity: str


def _f_to_c(f: float) -> float:
    return (f - 32) * 5 / 9


def _numbers(text: str, low: float, high: float) -> list[float]:
    return [v for v in (float(m) for m in _NUMBER.findall(text)) if low <= v <= high]


def _words_to_digits(text: str) -> str:
    """'eighty eight percent' -> '88 percent', 'one hundred two point four' -> '102.4'."""
    def convert(m: re.Match) -> str:
        if not (m.group("t") or m.group("o") or m.group("h")):
            return m.group(0)
        value = 100 if m.group("h") else 0
        if m.group("t"):
            value += 20 + 10 * _TENS.index(m.group("t")) + (_ONES.index(m.group("u")) if m.group("u") else 0)
        elif m.group("o"):
            value += _ONES.index(m.group("o"))
        out = str(value)
        if m.group("d"):
            out += "." + str(_ONES.index(m.group("d")))
        return out + (" " if m.group(0).endswith(" ") else "")
    return _WORD_NUMBER.sub(convert, text)


def _clean(text: str) -> str:
    """Lower-cased answer with spelled-out numbers converted and unrelated numbers removed."""
    text = _words_to_digits(text.lower())
    text = _CLOCK.sub(" ", text)
    return _OTHER_QUANTITY.sub(" ", text)


def _spo2_values(answer: str) -> list[float]:
    text = _SLASHED.sub(" ", _clean(answer))
    marked = [v for v in (float(m) for m in _PERCENT.findall(text)) if 30 <= v <= 100]
    return marked or _numbers(text, 50, 100)      # a number written with % wins over any other


def _check_spo2(answer: str) -> VitalFlag | None:
    values = _spo2_values(answer)
    if not values:
        return None
    v = min(values)
    shown = f"{v:g}%"
    if v < SPO2_ESCALATE_BELOW:
        return VitalFlag(f"Low oxygen saturation: {shown} (below {SPO2_ESCALATE_BELOW}%)", ESCALATE)
    if v < SPO2_SCHEDULE_BELOW:
        return VitalFlag(f"Borderline oxygen saturation: {shown} (below {SPO2_SCHEDULE_BELOW}%)", SCHEDULE)
    return None


def _temperature_values(answer: str) -> list[float]:
    text = re.sub(r"\b(\d{2}),(\d)\b", r"\1.\2", _SLASHED.sub(" ", _clean(answer)))   # "39,8" -> 39.8
    return [v for v in _numbers(text, 30, 115) if v <= 45 or v >= 80]   # 30-45 is °C, 80-115 °F


def _check_temperature(answer: str) -> VitalFlag | None:
    # Pick the most abnormal reading; °C readings are converted to °F before the thresholds apply.
    flags: list[VitalFlag] = []
    for v in _temperature_values(answer):
        f, shown = (v * 9 / 5 + 32, f"{v:g} °C") if v <= 45 else (v, f"{v:g} °F")
        if f >= TEMP_ESCALATE_F:
            flags.append(VitalFlag(f"High fever: {shown}", ESCALATE))
        elif f >= TEMP_SCHEDULE_F:
            flags.append(VitalFlag(f"Fever: {shown}", SCHEDULE))
        elif f < TEMP_LOW_SCHEDULE_F:
            flags.append(VitalFlag(f"Low temperature: {shown}", SCHEDULE))
    return _worst(flags)


def _bp_readings(answer: str) -> list[tuple[int, int | None]]:
    """(systolic, diastolic) pairs; a lone number such as "my BP was 190" counts as systolic only."""
    text = _clean(answer)
    pairs = [(int(m.group(1)), int(m.group(2))) for m in _BP_PAIR.finditer(text)]
    pairs = [(s, d) for s, d in pairs if 50 <= s <= 300 and 30 <= d <= 200 and s > d]
    if pairs:
        return pairs
    text = _SLASHED.sub(" ", text)
    diastolic = re.search(r"\b(?:diastolic|bottom number)\D{0,10}(\d{2,3})\b", text)
    if diastolic:
        text = text.replace(diastolic.group(0), " ")
    readings: list[tuple[int, int | None]] = [(int(v), None) for v in _numbers(text, 60, 260) if v == int(v)]
    if diastolic and 30 <= int(diastolic.group(1)) <= 200:
        readings.append((0, int(diastolic.group(1))))      # 0 = systolic not given
    return readings


def _check_bp(answer: str) -> VitalFlag | None:
    flags: list[VitalFlag] = []
    for sys_, dia in _bp_readings(answer):
        shown = f"{sys_}/{dia} mmHg" if sys_ and dia else (f"systolic {sys_} mmHg" if sys_ else f"diastolic {dia} mmHg")
        high_sys = lambda limit: sys_ and sys_ >= limit
        high_dia = lambda limit: dia is not None and dia >= limit
        if high_sys(BP_ESCALATE_SYS) or high_dia(BP_ESCALATE_DIA):
            flags.append(VitalFlag(f"Severely high blood pressure: {shown}", ESCALATE))
        elif high_sys(BP_SCHEDULE_SYS) or high_dia(BP_SCHEDULE_DIA):
            flags.append(VitalFlag(f"High blood pressure: {shown}", SCHEDULE))
        elif sys_ and sys_ < BP_LOW_ESCALATE_SYS:
            flags.append(VitalFlag(f"Severely low blood pressure: {shown}", ESCALATE))
        elif sys_ and sys_ < BP_LOW_SCHEDULE_SYS:
            flags.append(VitalFlag(f"Low blood pressure: {shown}", SCHEDULE))
    return _worst(flags)


_METER_HI_LO = re.compile(r"\b(?:meter|monitor|machine|glucometer|device|screen|it)\s+(?:just\s+)?"
                          r"(?:said|says|read|reads|showed|shows|displayed|displays)\s+[\"']?(hi|lo)\b")


def _glucose_values(answer: str) -> list[float]:
    """Readings in mg/dL. Answers in mmol/L are converted (1 mmol/L = 18 mg/dL)."""
    text = _SLASHED.sub(" ", _clean(answer).replace("mg/dl", " mg_dl").replace("mmol/l", " mmol"))
    if "mmol" in text:
        return [round(v * 18) for v in _numbers(text, 1, 35)]
    return _numbers(text, 20, 700)


def _check_glucose(answer: str) -> VitalFlag | None:
    flags: list[VitalFlag] = []
    meter = _METER_HI_LO.search(answer.lower())
    if meter:
        level = "above" if meter.group(1) == "hi" else "below"
        flags.append(VitalFlag(f"Blood sugar {level} the meter's range (meter showed {meter.group(1).upper()})", ESCALATE))
    for v in _glucose_values(answer):
        shown = f"{v:g} mg/dL"
        if v < GLUCOSE_ESCALATE_LOW:
            flags.append(VitalFlag(f"Severely low blood sugar: {shown}", ESCALATE))
        elif v < GLUCOSE_SCHEDULE_LOW:
            flags.append(VitalFlag(f"Low blood sugar: {shown}", SCHEDULE))
        elif v > GLUCOSE_ESCALATE_HIGH:
            flags.append(VitalFlag(f"Severely high blood sugar: {shown}", ESCALATE))
        elif v > GLUCOSE_SCHEDULE_HIGH:
            flags.append(VitalFlag(f"High blood sugar: {shown}", SCHEDULE))
    return _worst(flags)


def _check_resp_rate(answer: str) -> VitalFlag | None:
    flags: list[VitalFlag] = []
    for v in _numbers(_SLASHED.sub(" ", _clean(answer)), 4, 80):
        shown = f"{v:g} breaths/min"
        if v > RESP_ESCALATE_ABOVE:
            flags.append(VitalFlag(f"Very fast breathing rate: {shown}", ESCALATE))
        elif v > RESP_SCHEDULE_ABOVE:
            flags.append(VitalFlag(f"Fast breathing rate: {shown}", SCHEDULE))
    return _worst(flags)


def _worst(flags: list[VitalFlag]) -> VitalFlag | None:
    if not flags:
        return None
    return max(flags, key=lambda f: f.severity == ESCALATE)


# (question keywords, checker). First rule whose keyword appears in the question wins.
_RULES = [
    (("spo2", "oxygen"), _check_spo2),
    (("temperature", "fever"), _check_temperature),
    (("blood pressure",), _check_bp),
    (("check your blood sugar", "glucose"), _check_glucose),
    (("breathing rate", "respiratory rate"), _check_resp_rate),
]


_TOPIC_RULES = {
    "spo2": _check_spo2,
    "temperature": _check_temperature,
    "blood_pressure": _check_bp,
    "blood_sugar_reading": _check_glucose,
    "resp_rate": _check_resp_rate,
}


def _routing_text(question: str) -> str:
    # The medication question lists drug names ("Home oxygen"), which must not route it to a vital check.
    return re.sub(r"\(your medications include:.*?\)", " ", question.lower())


def check_vitals(question: str, answer: str, topic: str = "") -> VitalFlag | None:
    """Return a flag if the answer to a vital-sign question is out of range.

    A vital-sign `topic` (set by the conversational check-in) is authoritative, because the
    question text may have been reworded. Any other topic, such as a doctor-written question,
    falls back to the question wording.
    """
    a = answer.lower().replace("\u00b0", " ")
    if topic in _TOPIC_RULES:
        return _TOPIC_RULES[topic](a)
    q = _routing_text(question)
    for keywords, checker in _RULES:
        if any(k in q for k in keywords):
            return checker(a)
    return None


# ── Numeric readings (used for trend tracking) ─────────────────────────────

_KEY_RULES = [
    (("spo2", "oxygen"), "spo2"),
    (("temperature", "fever"), "temperature"),
    (("blood pressure",), "blood_pressure"),
    (("check your blood sugar", "glucose"), "blood_sugar_reading"),
    (("breathing rate", "respiratory rate"), "resp_rate"),
]


def vital_key(question: str, topic: str = "") -> str | None:
    """Which vital sign a question asks about (same resolution rules as `check_vitals`)."""
    if topic in _TOPIC_RULES:
        return topic
    q = _routing_text(question)
    for keywords, key in _KEY_RULES:
        if any(k in q for k in keywords):
            return key
    return None


def vital_reading(key: str, answer: str) -> float | None:
    """The single most concerning number in an answer, or None if no usable reading.

    Units: SpO2 %, temperature °F (°C answers are converted), blood pressure = systolic
    mmHg, blood sugar mg/dL, breathing rate breaths/min. When an answer holds several
    numbers, SpO2 takes the lowest, temperature the one furthest from 98.6 °F, and the
    others the highest, matching how the threshold checks pick their worst value.
    """
    a = answer.lower().replace("°", " ")
    if key == "spo2":
        values = _spo2_values(a)
        return min(values) if values else None
    if key == "temperature":
        fahrenheit = [v * 9 / 5 + 32 if v <= 45 else v for v in _temperature_values(a)]
        return max(fahrenheit, key=lambda f: abs(f - 98.6)) if fahrenheit else None
    if key == "blood_pressure":
        systolic = [s for s, _ in _bp_readings(a) if s]
        return float(max(systolic)) if systolic else None
    if key == "blood_sugar_reading":
        values = _glucose_values(a)
        return float(max(values)) if values else None
    if key == "resp_rate":
        values = _numbers(_SLASHED.sub(" ", _clean(a)), 4, 80)
        return max(values) if values else None
    return None
