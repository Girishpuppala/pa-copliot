"""The agent, from order to insurer's answer.

    check -> read_notes -> fill -> approve -> submit -> wait -> ask_insurer
      |                     ^  |     |          |        ^          |
      +---------------------+  |     |          |        +----------+  still pending
      +-> end (not needed)     |     |          +-> end (answered straight away)
                               |     +-> end (rejected, or not sent this way)
                               +-> end (information still missing)

    denied -> offer_appeal -> draft_appeal -> review_appeal -> end (signed letter)
                   ^               |                |
                   +---------------+----------------+  no case to make, or draft rejected

`approve`, `wait`, `offer_appeal` and `review_appeal` pause until someone resumes them. The insurer request is built in `fill`,
before the pause, so what a person approves is exactly what is sent.

State holds only plain JSON values and the patient's ID, never the whole chart, so a
checkpointer can save it and a paused request survives a restart.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent import appeal
from agent.coverage import (
    MET, MISSING, NEEDS_INFO, NO_PA, NOT_MET, Answer, check_order, decide, load_rules,
)
from agent.notes import AI_WARNING, NoteReader, ReaderError, build_prompt, select_notes, verify
from agent.questionnaire import questionnaire_response
from fhir.chart import Chart
from fhir.pas import DENIED, PARTIAL, PENDING, build_request, read_response
from fhir.payer import PayerClient, member_id


class State(TypedDict, total=False):
    request_id: str
    patient_id: str
    order_id: str
    order_date: str
    outcome: str
    answers: list[dict[str, Any]]
    rejected: list[dict[str, str]]  # model proposals that failed a check, kept for evals
    usage: dict[str, int]
    questionnaire: dict[str, Any]
    decision: dict[str, Any]  # who approved or rejected, when and why
    insurer_request: dict[str, Any]
    insurer_answer: dict[str, Any]
    appeal: dict[str, Any]


def build_graph(
    load_chart: Callable[[str], Chart], reader: NoteReader | None = None, checkpointer=None,
    payer: PayerClient | None = None,
):
    """`reader=None` runs without an LLM: missing answers simply stay missing.
    `payer=None` stops after approval without sending anything."""

    def check(state: State) -> State:
        result = check_order(
            load_chart(state["patient_id"]), state["order_id"], _date(state)
        )
        return {
            "outcome": result.outcome,
            "answers": [_to_dict(a) for a in result.answers],
            "rejected": [],
            "usage": {},
        }

    def after_check(state: State) -> str:
        if state["outcome"] == NO_PA:
            return END
        return "read_notes" if reader and _open_rules(state) else "fill"

    def read_notes(state: State) -> State:
        chart, today = load_chart(state["patient_id"]), _date(state)
        order = load_rules()[state["order_id"]]
        rules = {r["id"]: r for r in _open_rules(state)}
        notes, skipped = select_notes(
            chart, today, max(r["notes_days"] for r in rules.values())
        )
        answers = {a["id"]: dict(a) for a in state["answers"]}

        def warn(message: str) -> None:
            for rule_id in rules:
                a = answers[rule_id]
                a["warnings"] = [*a["warnings"], message]

        if not notes:
            return {}
        try:
            reading = reader.read(
                build_prompt(order, list(rules.values()), notes, chart, today)
            )
        except ReaderError as error:
            warn(f"notes were not read ({error})")
            return {"answers": list(answers.values())}

        if skipped:
            warn(f"{skipped} older note(s) did not fit and were not read")
        rejected = []
        for finding in reading.findings:
            rule = rules.pop(finding.question_id, None)
            if rule is None or finding.answer == "not_documented":
                continue
            found, problem = verify(finding, rule, notes, today)
            if found is None:
                rejected.append({"id": finding.question_id, "reason": problem})
                continue
            a = answers[finding.question_id]
            a.update(found, warnings=[*a["warnings"], *found["warnings"]])
        return {
            "answers": list(answers.values()), "rejected": rejected, "usage": reading.usage,
        }

    def fill(state: State) -> State:
        chart, order = load_chart(state["patient_id"]), load_rules()[state["order_id"]]
        answers = require_citations(state["answers"], chart)
        outcome = decide(a["status"] for a in answers)
        form = questionnaire_response(
            state["patient_id"], state["order_id"], state["order_date"], answers
        )
        filled: State = {"answers": answers, "outcome": outcome, "questionnaire": form}
        if checkpointer and outcome != NEEDS_INFO and order["channel"] == "fhir-pas":
            filled["insurer_request"] = build_request(
                state["request_id"], order, state["order_date"], answers, form, chart
            )
        return filled

    def after_fill(state: State) -> str:
        # Incomplete requests go back to the clinic. Unmet ones can go on if a person says why.
        return END if checkpointer is None or state["outcome"] == NEEDS_INFO else "approve"

    def approve(state: State) -> State:
        # Pauses here. The value comes from agent/review.py, which checks it first.
        return {"decision": interrupt({"waiting_for": "approval"})}

    def after_approve(state: State) -> str:
        approved = state["decision"]["action"] == "approved"
        return "submit" if approved and payer and "insurer_request" in state else END

    def submit(state: State) -> State:
        # Safe to run again after a crash: the client looks for an earlier copy first.
        return {"insurer_answer": _answer(payer.send_request(state["insurer_request"]))}

    def wait(state: State) -> State:
        interrupt({"waiting_for": "insurer"})
        return {}

    def ask_insurer(state: State) -> State:
        claim_id = state["insurer_answer"]["claim_id"]
        reply = payer.get_answer(claim_id, member_id(state["insurer_request"]))
        # Keep asking about the original claim, whatever ID the newest answer carries.
        return {"insurer_answer": {**_answer(reply), "claim_id": claim_id}}

    def after_answer(state: State) -> str:
        status = state["insurer_answer"]["status"]
        if status == PENDING:
            return "wait"
        return "offer_appeal" if status in (DENIED, PARTIAL) else END

    def offer_appeal(state: State) -> State:
        interrupt({"waiting_for": "appeal"})
        return {}

    def draft_appeal(state: State) -> State:
        chart, today = load_chart(state["patient_id"]), _date(state)
        order, reasons = load_rules()[state["order_id"]], state["insurer_answer"]["reasons"]
        if not reasons:
            return {"appeal": _no_draft("the insurer gave no reason; ask for one first")}
        facts = appeal.gather_facts(chart, order, state["answers"], today)
        try:
            draft, usage = reader.draft(
                appeal.build_prompt(order, reasons, facts, chart, today)
            )
        except ReaderError as error:
            return {"appeal": _no_draft(str(error))}
        return {"appeal": {**appeal.make_appeal(draft, reasons, facts), "usage": usage}}

    def after_draft(state: State) -> str:
        return "review_appeal" if state["appeal"]["status"] == "drafted" else "offer_appeal"

    def review_appeal(state: State) -> State:
        decision = interrupt({"waiting_for": "appeal approval"})
        done = {**state["appeal"], "status": decision["action"], "decision": decision}
        if decision["action"] == "approved":
            done["letter"] = appeal.write_letter(state, decision["by"], decision["at"][:10])
        return {"appeal": done}

    def after_review(state: State) -> str:
        return END if state["appeal"]["status"] == "approved" else "offer_appeal"

    graph = StateGraph(State)
    graph.add_node("check", check)
    graph.add_node("read_notes", read_notes)
    graph.add_node("fill", fill)
    graph.add_node("approve", approve)
    graph.add_node("submit", submit)
    graph.add_node("wait", wait)
    graph.add_node("ask_insurer", ask_insurer)
    graph.add_node("offer_appeal", offer_appeal)
    graph.add_node("draft_appeal", draft_appeal)
    graph.add_node("review_appeal", review_appeal)
    graph.add_edge(START, "check")
    graph.add_conditional_edges("check", after_check, ["read_notes", "fill", END])
    graph.add_edge("read_notes", "fill")
    graph.add_conditional_edges("fill", after_fill, ["approve", END])
    graph.add_conditional_edges("approve", after_approve, ["submit", END])
    graph.add_conditional_edges("submit", after_answer, ["wait", "offer_appeal", END])
    graph.add_edge("wait", "ask_insurer")
    graph.add_conditional_edges("ask_insurer", after_answer, ["wait", "offer_appeal", END])
    graph.add_edge("offer_appeal", "draft_appeal")
    graph.add_conditional_edges("draft_appeal", after_draft, ["review_appeal", "offer_appeal"])
    graph.add_conditional_edges("review_appeal", after_review, ["offer_appeal", END])
    return graph.compile(checkpointer=checkpointer)


def require_citations(answers: list[dict], chart: Chart) -> list[dict]:
    """The last gate: an answer without a real chart record behind it is not an answer."""
    known = {i.ref for i in chart.items}
    checked = []
    for a in answers:
        cited = [e["ref"] for e in a["evidence"]]
        if a["status"] in (MET, NOT_MET) and not (cited and known.issuperset(cited)):
            a = {**a, "status": MISSING, "detail": "rejected: no valid citation", "evidence": []}
        checked.append(a)
    return checked


def _open_rules(state: State) -> list[dict]:
    """Criteria still missing that the rules allow notes to answer."""
    missing = {a["id"] for a in state["answers"] if a["status"] == MISSING}
    criteria = load_rules()[state["order_id"]]["criteria"]
    return [c for c in criteria if c["id"] in missing and "notes_days" in c]


def _no_draft(problem: str) -> dict[str, Any]:
    return {"status": "not_drafted", "problem": problem, "arguments": [], "gaps": []}


def _answer(reply: dict[str, Any]) -> dict[str, Any]:
    checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {**read_response(reply), "checked_at": checked}


def _date(state: State) -> date:
    return date.fromisoformat(state["order_date"])


def _to_dict(a: Answer) -> dict[str, Any]:
    return {
        "id": a.id, "question": a.question, "status": a.status, "detail": a.detail,
        "evidence": [
            {"ref": i.ref, "display": i.display, "date": i.date.isoformat() if i.date else None}
            for i in a.evidence
        ],
        "warnings": list(a.warnings),
    }
