"""Saved requests and the decisions people make about them.

Each request is one LangGraph thread in a SQLite file, so a paused request is still there
after the program, or the computer, restarts.
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from agent.coverage import MISSING, UNLINKED_WARNING, UNMET
from agent.graph import AI_WARNING, build_graph
from agent.notes import NoteReader
from fhir.chart import Chart
from fhir.payer import PayerClient, PayerError

DB = Path("data/requests.db")

WAITING = "waiting_for_approval"
NOT_SENT = "approved_not_sent"
WITH_INSURER = "waiting_for_insurer"
APPEAL_WAITING = "appeal_waiting_for_approval"
APPEAL_READY = "appeal_approved"


class ReviewError(ValueError):
    """The decision cannot be accepted. The request stays exactly as it was."""


class Requests:
    def __init__(self, saver: SqliteSaver, load_chart=None, reader: NoteReader | None = None,
                 payer: PayerClient | None = None):
        self._saver, self._reader = saver, reader
        self._load_chart = load_chart or _no_chart
        self._graph = build_graph(self._load_chart, reader, saver, payer)

    def start(self, patient_id: str, order_id: str, order_date: str) -> tuple[str, dict]:
        request_id = uuid.uuid4().hex[:8]
        self._graph.invoke(
            {
                "request_id": request_id, "patient_id": patient_id,
                "order_id": order_id, "order_date": order_date,
            },
            _config(request_id),
        )
        return request_id, self.get(request_id)

    def get(self, request_id: str) -> dict[str, Any]:
        snapshot = self._graph.get_state(_config(request_id))
        if not snapshot.values:
            raise ReviewError(f"no request {request_id}")
        state = dict(snapshot.values)
        if "approve" in snapshot.next:
            state["review"] = WAITING
        elif "submit" in snapshot.next:
            state["review"] = NOT_SENT
        elif {"wait", "ask_insurer"} & set(snapshot.next):
            state["review"] = WITH_INSURER
        elif "review_appeal" in snapshot.next:
            state["review"] = APPEAL_WAITING
        elif state.get("appeal", {}).get("status") == "approved":
            state["review"] = APPEAL_READY
        elif "insurer_answer" in state:
            state["review"] = f"insurer_{state['insurer_answer']['status']}"
        elif "decision" in state:
            state["review"] = state["decision"]["action"]
        else:
            state["review"] = "stopped" if snapshot.next else "not_needed"
        return state

    def all(self) -> dict[str, dict[str, Any]]:
        ids = dict.fromkeys(
            c.config["configurable"]["thread_id"] for c in self._saver.list(None)
        )
        return {i: self.get(i) for i in ids}

    def decide(
        self, request_id: str, action: str, by: str, reason: str = "", confirmed=()
    ) -> dict[str, Any]:
        """Check the decision first, then resume. A bad decision never reaches the graph."""
        state = self.get(request_id)
        if state["review"] != WAITING:
            raise ReviewError(f"request {request_id} is not waiting for approval ({state['review']})")
        decision = _decision(action, by, reason, confirmed)
        reason, confirmed = decision["reason"], decision["confirmed"]
        if action == "approved":
            if unconfirmed := set(needs_confirmation(state)) - set(confirmed):
                raise ReviewError(
                    f"check the evidence, then confirm: {', '.join(sorted(unconfirmed))}"
                )
            if state["outcome"] == UNMET and not reason:
                raise ReviewError("a criterion is not met; approving anyway needs a reason")
        try:
            self._graph.invoke(Command(resume=decision), _config(request_id))
        except PayerError as error:
            # The approval is already saved. Only the sending has to be tried again.
            return {**self.get(request_id), "problem": str(error)}
        return self.get(request_id)

    def update(self, request_id: str) -> dict[str, Any]:
        """Send an approved request that has not gone out, or ask the insurer for news."""
        state = self.get(request_id)
        if state["review"] not in (NOT_SENT, WITH_INSURER):
            raise ReviewError(f"nothing to update for request {request_id} ({state['review']})")
        waiting = "wait" in self._graph.get_state(_config(request_id)).next
        try:
            self._graph.invoke(Command(resume=True) if waiting else None, _config(request_id))
        except PayerError as error:
            return {**self.get(request_id), "problem": str(error)}
        return self.get(request_id)


    def draft_appeal(self, request_id: str) -> dict[str, Any]:
        """Draft, or draft again, an appeal for a denied request. Needs a chart and a reader."""
        state = self.get(request_id)
        if "offer_appeal" not in self._graph.get_state(_config(request_id)).next:
            raise ReviewError(f"request {request_id} has no denial to appeal ({state['review']})")
        if self._reader is None:
            raise ReviewError("drafting an appeal needs Claude")
        try:
            self._load_chart(state["patient_id"])  # fail before resuming, not halfway through
        except ValueError as error:
            raise ReviewError(str(error)) from None
        self._graph.invoke(Command(resume=True), _config(request_id))
        return self.get(request_id)

    def decide_appeal(
        self, request_id: str, action: str, by: str, reason: str = ""
    ) -> dict[str, Any]:
        state = self.get(request_id)
        if state["review"] != APPEAL_WAITING:
            raise ReviewError(f"request {request_id} has no draft appeal ({state['review']})")
        decision = _decision(action, by, reason)
        self._graph.invoke(Command(resume=decision), _config(request_id))
        return self.get(request_id)


def _decision(action: str, by: str, reason: str = "", confirmed=()) -> dict[str, Any]:
    by, reason = by.strip(), reason.strip()
    if action not in ("approved", "rejected"):
        raise ReviewError(f"unknown action {action!r}")
    if not by:
        raise ReviewError("a reviewer name is required")
    if action == "rejected" and not reason:
        raise ReviewError("rejecting needs a reason")
    return {
        "action": action, "by": by, "reason": reason, "confirmed": sorted(set(confirmed)),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def needs_confirmation(state: dict[str, Any]) -> list[str]:
    """Met or failed answers whose evidence only a person can vouch for: found by the AI in a
    note, or a treatment the chart does not tie to any condition."""
    unsure = {AI_WARNING, UNLINKED_WARNING}
    return [
        a["id"] for a in state["answers"]
        if a["status"] != MISSING and unsure & set(a["warnings"])
    ]


@contextmanager
def open_requests(
    path: Path = DB,
    load_chart: Callable[[str], Chart] | None = None,
    reader: NoteReader | None = None,
    payer: PayerClient | None = None,
) -> Iterator[Requests]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, check_same_thread=False)) as connection:
        yield Requests(SqliteSaver(connection), load_chart, reader, payer)


def _config(request_id: str) -> dict:
    return {"configurable": {"thread_id": request_id}}


def _no_chart(patient_id: str) -> Chart:
    raise RuntimeError("the chart is not needed to review a saved request")
