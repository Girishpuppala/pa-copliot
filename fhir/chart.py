"""A patient chart as a flat list of citable items."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping

Resource = dict[str, Any]


@dataclass(frozen=True)
class Item:
    """One fact in the chart. `ref` is what the agent cites, e.g. "Observation/123"."""

    ref: str
    kind: str  # condition | medication | procedure | observation | visit | note
    display: str
    codes: frozenset[str] = frozenset()
    date: date | None = None
    status: str | None = None
    value: float | None = None
    unit: str | None = None
    text: str | None = None
    # What this was for: code -> name. From the record itself, or else from its visit.
    reasons: Mapping[str, str] = field(default_factory=dict, hash=False)


@dataclass
class Chart:
    patient: Resource
    items: list[Item] = field(default_factory=list)
    resources: dict[str, Resource] = field(default_factory=dict)  # original records by ref

    @property
    def patient_id(self) -> str:
        return self.patient["id"]

    def of(self, kind: str) -> list[Item]:
        """Items of one kind, newest first."""
        found = [i for i in self.items if i.kind == kind]
        return sorted(found, key=lambda i: i.date or date.min, reverse=True)

    def get(self, ref: str) -> Item | None:
        return next((i for i in self.items if i.ref == ref), None)


def build_chart(resources: Iterable[Resource]) -> Chart:
    resources = list(resources)
    by_ref = {f"{r['resourceType']}/{r['id']}": r for r in resources}
    patients = [r for r in resources if r["resourceType"] == "Patient"]
    if len(patients) != 1:
        raise ValueError(f"expected exactly one Patient, found {len(patients)}")
    items = [i for r in resources if (i := _to_item(r, by_ref)) is not None]
    return Chart(patient=patients[0], items=items, resources=by_ref)


def _to_item(r: Resource, by_ref: dict[str, Resource]) -> Item | None:
    rtype, ref = r["resourceType"], f"{r['resourceType']}/{r['id']}"

    if rtype == "Condition":
        verification = _first_code(r.get("verificationStatus"))
        if verification in ("refuted", "entered-in-error"):
            return None
        return Item(
            ref, "condition", _display(r.get("code")), _codes(r.get("code")),
            _day(r.get("onsetDateTime") or r.get("recordedDate")),
            status=_first_code(r.get("clinicalStatus")),
        )

    if rtype == "MedicationRequest":
        # Synthea names some drugs inline and others through a Medication resource.
        concept = r.get("medicationCodeableConcept")
        if concept is None:
            target = by_ref.get(r.get("medicationReference", {}).get("reference", ""))
            concept = target.get("code") if target else None
        return Item(
            ref, "medication", _display(concept), _codes(concept),
            _day(r.get("authoredOn")), status=r.get("status"), reasons=_reasons(r, by_ref),
        )

    if rtype == "Procedure":
        period = r.get("performedPeriod", {})
        return Item(
            ref, "procedure", _display(r.get("code")), _codes(r.get("code")),
            _day(r.get("performedDateTime") or period.get("start")),
            status=r.get("status"), reasons=_reasons(r, by_ref),
        )

    if rtype == "Observation":
        quantity = r.get("valueQuantity", {})
        return Item(
            ref, "observation", _display(r.get("code")), _codes(r.get("code")),
            _day(r.get("effectiveDateTime")), status=r.get("status"),
            value=quantity.get("value"), unit=quantity.get("unit"),
            text=_display(r["valueCodeableConcept"]) if "valueCodeableConcept" in r else None,
        )

    if rtype == "Encounter":
        concept = (r.get("type") or [None])[0]
        return Item(
            ref, "visit", _display(concept), _codes(concept),
            _day(r.get("period", {}).get("start")), status=r.get("status"),
        )

    if rtype == "DocumentReference":
        return Item(
            ref, "note", _display(r.get("type")), _codes(r.get("type")),
            _day(r.get("date")), status=r.get("status"), text=_note_text(r),
        )

    return None


def _codes(concept: Resource | None) -> frozenset[str]:
    return frozenset(c["code"] for c in (concept or {}).get("coding", []) if "code" in c)


def _first_code(concept: Resource | None) -> str | None:
    return next((c.get("code") for c in (concept or {}).get("coding", [])), None)


def _display(concept: Resource | None) -> str:
    concept = concept or {}
    coding = (concept.get("coding") or [{}])[0]
    return coding.get("display") or concept.get("text") or "unknown"


def _day(value: str | None) -> date | None:
    # FHIR allows partial dates (2024 or 2024-05). Those cannot prove recency, so skip them.
    return date.fromisoformat(value[:10]) if value and len(value) >= 10 else None


def _reasons(r: Resource, by_ref: dict[str, Resource]) -> dict[str, str]:
    """Why something was done. Many records leave it blank, but their visit says it.

    Without this, therapy given in a burn unit looks like therapy for back pain.
    """
    visit = by_ref.get((r.get("encounter") or {}).get("reference", ""), {})
    for source in (r, visit):
        concepts = list(source.get("reasonCode", []))
        concepts += [
            by_ref.get(x.get("reference", ""), {}).get("code") or {}
            for x in source.get("reasonReference", [])
        ]
        if found := {code: _display(c) for c in concepts for code in _codes(c)}:
            return found
    return {}


def _note_text(r: Resource) -> str:
    parts = []
    for content in r.get("content", []):
        attachment = content.get("attachment", {})
        if attachment.get("contentType", "").startswith("text/") and "data" in attachment:
            parts.append(base64.b64decode(attachment["data"]).decode("utf-8", "replace"))
    return "\n\n".join(parts).strip()
