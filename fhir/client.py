"""Read charts from, and load them into, a FHIR R4 server."""

from __future__ import annotations

import time
from typing import Any

import httpx

from fhir.bundles import to_transactions
from fhir.chart import Chart, build_chart

Resource = dict[str, Any]

SEARCHES: tuple[tuple[str, dict[str, str]], ...] = (
    ("Encounter", {}),
    ("Condition", {}),
    ("MedicationRequest", {"_include": "MedicationRequest:medication"}),
    ("Procedure", {}),
    ("Observation", {}),
    ("DocumentReference", {}),
)


class FhirClient:
    def __init__(
        self,
        base_url: str = "http://localhost:8080/fhir",
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            headers={"Accept": "application/fhir+json"},
            timeout=120,
            transport=transport,
        )

    def __enter__(self) -> "FhirClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self._http.close()

    def wait_until_ready(self, seconds: int = 180) -> None:
        deadline = time.monotonic() + seconds
        while True:
            try:
                if self._http.get("metadata").is_success:
                    return
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError(f"no FHIR server at {self._http.base_url}")
            time.sleep(3)

    def search(self, resource_type: str, **params: str) -> list[Resource]:
        """Run a search and follow every page."""
        response = self._http.get(resource_type, params={"_count": "200", **params})
        found: dict[str, Resource] = {}
        while True:
            response.raise_for_status()
            page = response.json()
            for entry in page.get("entry", []):
                r = entry["resource"]
                if r["resourceType"] != "OperationOutcome":
                    found[f"{r['resourceType']}/{r['id']}"] = r
            next_url = next(
                (x["url"] for x in page.get("link", []) if x["relation"] == "next"), None
            )
            if next_url is None:
                return list(found.values())
            response = self._http.get(next_url)

    def fetch_chart(self, patient_id: str) -> Chart:
        response = self._http.get(f"Patient/{patient_id}")
        response.raise_for_status()
        resources = [response.json()]
        for resource_type, extra in SEARCHES:
            resources += self.search(resource_type, patient=patient_id, **extra)
        return build_chart(resources)

    def load(self, resources: list[Resource]) -> None:
        for transaction in to_transactions(resources):
            response = self._http.post(
                "", json=transaction, headers={"Content-Type": "application/fhir+json"}
            )
            if response.is_error:
                raise RuntimeError(f"load failed ({response.status_code}): {response.text[:800]}")
