"""Turn raw Synthea bundles into small, stable chart bundles.

Two things happen here that the rest of the project depends on:

1. Only the resource types the agent reads are kept. This drops claims, billing and
   the like, which are most of a Synthea export.
2. Resources keep their Synthea UUID as their server ID (PUT, not POST). Citations such as
   "Observation/abc" are therefore identical offline, on HAPI, and in the eval cases.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

Resource = dict[str, Any]

CHART_TYPES = (
    "Patient",
    "Encounter",
    "Condition",
    "Medication",
    "MedicationRequest",
    "Procedure",
    "Observation",
    "DocumentReference",
)


def normalize_bundle(raw: Resource) -> list[Resource]:
    """Return the chart resources of one Synthea bundle with server-style references."""
    resources = [e["resource"] for e in raw.get("entry", [])]
    types = {r["id"]: r["resourceType"] for r in resources}
    return [
        _rewrite(r, types) for r in resources if r["resourceType"] in CHART_TYPES
    ]


def _rewrite(node: Any, types: dict[str, str]) -> Any:
    if isinstance(node, list):
        return [_rewrite(n, types) for n in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key == "reference" and isinstance(value, str):
            if value.startswith("urn:uuid:"):
                rid = value.removeprefix("urn:uuid:")
                if rid in types:
                    out[key] = f"{types[rid]}/{rid}"
                    continue
            if "?" in value:
                # Conditional reference (Practitioner?identifier=...). The target is not
                # loaded, and HAPI would reject the write, so keep only the display name.
                continue
        if key == "text" and isinstance(value, dict) and "div" in value:
            continue  # generated HTML narrative
        out[key] = _rewrite(value, types)
    return out


def to_transactions(resources: list[Resource], size: int = 500) -> Iterator[Resource]:
    """Yield PUT transaction bundles, so loading twice is harmless."""
    for start in range(0, len(resources), size):
        yield {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": [
                {
                    "resource": r,
                    "request": {"method": "PUT", "url": f"{r['resourceType']}/{r['id']}"},
                }
                for r in resources[start : start + size]
            ],
        }


def patient_files(folder: Path) -> list[Path]:
    """Synthea patient bundles, without the hospital and practitioner directories."""
    return [
        p
        for p in sorted(folder.glob("*.json"))
        if not p.name.startswith(("hospitalInformation", "practitionerInformation"))
    ]


def read_json(path: Path) -> Resource:
    return json.loads(path.read_text(encoding="utf-8"))
