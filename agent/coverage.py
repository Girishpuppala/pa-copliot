"""Check an order against its coverage rules, citing the chart for every answer.

This is plain code on purpose. Anything that can be decided from structured data is decided
here, the same way every time. The LLM only reads the notes for whatever is left.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import yaml

from fhir.chart import Chart, Item

RULES_FILE = Path(__file__).with_name("coverage_rules.yaml")

MET, NOT_MET, MISSING = "met", "not_met", "missing"

UNLINKED_WARNING = "chart does not say what this was for; reviewer must confirm"

NO_PA = "no_pa_required"
READY = "ready_for_review"  # every criterion met; a person still approves before submission
UNMET = "criteria_not_met"
NEEDS_INFO = "needs_information"


@dataclass
class Answer:
    id: str
    question: str
    status: str
    detail: str
    evidence: list[Item] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Result:
    order_id: str
    order: dict[str, Any]
    outcome: str
    answers: list[Answer] = field(default_factory=list)


@lru_cache
def load_rules() -> dict[str, dict[str, Any]]:
    return yaml.safe_load(RULES_FILE.read_text(encoding="utf-8"))["orders"]


def check_order(chart: Chart, order_id: str, order_date: date) -> Result:
    rules = load_rules()
    if order_id not in rules:
        raise KeyError(f"unknown order {order_id!r}; choose from {', '.join(rules)}")
    order = rules[order_id]
    if not order["requires_pa"]:
        return Result(order_id, order, NO_PA)

    diagnosis = frozenset(order["diagnosis_codes"])
    answers = [_answer(chart, c, diagnosis, order_date) for c in order["criteria"]]
    return Result(order_id, order, decide(a.status for a in answers), answers)


def decide(statuses: Iterable[str]) -> str:
    """A failed criterion decides the outcome even when something else is still missing."""
    statuses = set(statuses)
    return UNMET if NOT_MET in statuses else NEEDS_INFO if MISSING in statuses else READY


def _answer(chart: Chart, rule: dict, diagnosis: frozenset[str], today: date) -> Answer:
    def answer(status: str, detail: str, evidence=(), warnings=()) -> Answer:
        return Answer(
            rule["id"], rule["question"], status, detail, list(evidence), list(warnings)
        )

    if "any_of" in rule:
        options = [_answer(chart, r, diagnosis, today) for r in rule["any_of"]]
        met = [o for o in options if o.status == MET]
        if met:
            return answer(
                MET,
                "; ".join(o.detail for o in met),
                [e for o in met for e in o.evidence],
                [w for o in met for w in o.warnings],
            )
        return answer(
            MISSING,
            "; ".join(o.detail for o in options),
            warnings=[w for o in options for w in o.warnings],
        )

    if rule["kind"] == "manual":
        return answer(MISSING, "not available as structured data; check notes or ask the clinic")

    matches = [i for i in chart.of(rule["kind"]) if _matches(i, rule, today)]
    warnings = []
    if rule.get("for_diagnosis"):
        # A record that says it was for something else is not evidence for this order.
        other = [i for i in matches if i.reasons and not diagnosis & i.reasons.keys()]
        matches = [i for i in matches if i not in other]
        if other:
            why = "; ".join(sorted({name for i in other for name in i.reasons.values()}))
            warnings.append(f"ignored {len(other)} record(s) given for something else: {why}")
        if any(not i.reasons for i in matches):
            warnings.append(UNLINKED_WARNING)

    if not matches:
        # Silence in the chart is a gap to chase, not proof that the answer is no.
        return answer(MISSING, _why_missing(chart, rule, today), warnings=warnings)

    if "min" in rule or "max" in rule:
        newest = matches[0]
        shown = f"{newest.value:g} {newest.unit or ''}".strip() + f" on {newest.date}"
        ok = rule.get("min", float("-inf")) <= newest.value <= rule.get("max", float("inf"))
        return answer(MET if ok else NOT_MET, shown, [newest], warnings)

    needed = rule.get("min_count", 1)
    if len(matches) < needed:
        return answer(
            MISSING, f"found {len(matches)}, need {needed}", matches, warnings
        )
    cited = matches[: max(needed, 1)]
    return answer(MET, f"{cited[0].display} ({cited[0].date})", cited, warnings)


def find_records(
    chart: Chart, rule: dict, diagnosis: frozenset[str], today: date
) -> list[Item]:
    """Records of the kind a rule asks for, however old, but never for another condition."""
    if rule["kind"] == "manual":
        return []
    loose = {k: v for k, v in rule.items() if k not in ("within_days", "status")}
    return [
        i for i in chart.of(rule["kind"])
        if _matches(i, loose, today)
        and not (rule.get("for_diagnosis") and i.reasons and not diagnosis & i.reasons.keys())
    ]


def _why_missing(chart: Chart, rule: dict, today: date) -> str:
    """Tell "never recorded" apart from "recorded, but too long ago"."""
    if "within_days" in rule:
        any_age = {k: v for k, v in rule.items() if k != "within_days"}
        old = [i for i in chart.of(rule["kind"]) if i.date and _matches(i, any_age, today)]
        if old and old[0].date < today - timedelta(days=rule["within_days"]):
            return f"latest record is {old[0].date}, older than {rule['within_days']} days"
    return "nothing found in the chart"


def _matches(item: Item, rule: dict, today: date) -> bool:
    if item.date and item.date > today:
        return False  # not yet known when the order was written
    # A prescription that is still active counts as current however long ago it was written.
    ongoing = item.kind == "medication" and item.status == "active"
    if "within_days" in rule and not ongoing:
        if item.date is None or item.date < today - timedelta(days=rule["within_days"]):
            return False
    if "status" in rule and item.status not in rule["status"]:
        return False
    if item.status in ("entered-in-error", "cancelled", "not-done"):
        return False
    if ("min" in rule or "max" in rule) and item.value is None:
        return False
    if "codes" not in rule and "text" not in rule:
        return True
    name = item.display.lower()
    return bool(item.codes & set(rule.get("codes", ()))) or any(
        word in name for word in rule.get("text", ())
    )
