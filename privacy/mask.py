"""Remove this patient's identifiers from text before it goes to an LLM.

Basic on purpose: it masks what the chart says about the patient, plus common patterns.
It does NOT detect names of relatives or clinicians in free text, so it is not a complete
HIPAA de-identification. PHI-Guard is meant to replace it behind the same function.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

PATTERNS = (
    ("[SSN]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("[PHONE]", re.compile(r"(?<!\d)(?:\+?1[-. ]?)?\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}(?!\d)")),
    ("[EMAIL]", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
)
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
OTHER_DATE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
AGE_90_PLUS = re.compile(r"\b(?:9\d|1[0-2]\d)(?=[- ]years?[- ]old)", re.IGNORECASE)


class IdentifierLeak(RuntimeError):
    """Text about to leave the machine still contains an identifier."""


def mask(text: str, patient: dict[str, Any], order_date: date) -> str:
    # Longest first, so "Mary Ann" goes before "Ann".
    for label, value in sorted(_known(patient), key=lambda kv: -len(kv[1])):
        text = _word(value).sub(label, text)
    for label, pattern in PATTERNS:
        text = pattern.sub(label, text)
    text = ISO_DATE.sub(lambda m: _relative(m, order_date), text)
    text = OTHER_DATE.sub("[DATE]", text)
    return AGE_90_PLUS.sub("90+", text)


def assert_masked(text: str, patient: dict[str, Any]) -> None:
    """Last check before a request is sent. Never puts the identifier in the error."""
    for label, value in _known(patient):
        if _word(value).search(text):
            raise IdentifierLeak(f"{label} found in outgoing text")
    for label, pattern in (*PATTERNS, ("[DATE]", ISO_DATE)):
        if pattern.search(text):
            raise IdentifierLeak(f"{label} found in outgoing text")


def _known(patient: dict[str, Any]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = {("[ID]", patient["id"])}
    for name in patient.get("name", []):
        for part in (name.get("family"), *name.get("given", [])):
            if part:
                found.add(("[NAME]", part))
                # Synthea adds digits to names (Adela471); real notes would not have them.
                found.add(("[NAME]", part.rstrip("0123456789")))
    for identifier in patient.get("identifier", []):
        found.add(("[ID]", identifier.get("value", "")))
    for contact in patient.get("telecom", []):
        found.add(("[PHONE]", contact.get("value", "")))
    for address in patient.get("address", []):
        for part in (*address.get("line", []), address.get("city"), address.get("postalCode")):
            found.add(("[ADDRESS]", part or ""))
    return {(label, value) for label, value in found if len(value) > 1}


def _word(value: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(value)}(?!\w)", re.IGNORECASE)


def _relative(match: re.Match[str], order_date: date) -> str:
    """Keep how recent something was, without the calendar date."""
    try:
        days = (order_date - date(*map(int, match.groups()))).days
    except ValueError:
        return "[DATE]"
    return f"[{days} days before order]" if days >= 0 else "[after order]"
