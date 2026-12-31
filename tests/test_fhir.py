"""Client tests against a tiny in-memory FHIR server that pages its results."""

import json
from pathlib import Path

import httpx

from fhir.bundles import normalize_bundle, read_json
from fhir.chart import build_chart
from fhir.client import FhirClient

FIXTURE = Path(__file__).parent / "fixtures" / "back-pain-with-pt.json"
PAGE = 50


class FakeServer:
    def __init__(self):
        self.store = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.removeprefix("/fhir").strip("/").split("/")
        if request.method == "POST":
            for entry in json.loads(request.content)["entry"]:
                self.store[entry["request"]["url"]] = entry["resource"]
            return httpx.Response(200, json={"resourceType": "Bundle"})
        if len(parts) == 2:
            return httpx.Response(200, json=self.store["/".join(parts)])

        params = request.url.params
        patient = f"Patient/{params['patient']}"
        hits = [
            r for r in self.store.values()
            if r["resourceType"] == parts[0] and r.get("subject", {}).get("reference") == patient
        ]
        start = int(params.get("offset", 0))
        page = hits[start : start + PAGE]
        if "_include" in params:
            page = page + [
                self.store[r["medicationReference"]["reference"]]
                for r in page if "medicationReference" in r
            ]
        links = []
        if start + PAGE < len(hits):
            links = [{"relation": "next",
                      "url": str(request.url.copy_set_param("offset", start + PAGE))}]
        return httpx.Response(200, json={"entry": [{"resource": r} for r in page], "link": links})


def test_chart_is_the_same_from_a_file_and_from_a_server():
    resources = normalize_bundle(read_json(FIXTURE))
    from_file = build_chart(resources)
    server = FakeServer()
    with FhirClient("http://test/fhir", transport=httpx.MockTransport(server)) as client:
        client.load(resources)
        client.load(resources)  # loading twice changes nothing
        from_server = client.fetch_chart(from_file.patient_id)

    assert len(from_file.items) > PAGE  # so paging is really exercised
    assert sorted(from_server.items, key=lambda i: i.ref) == sorted(
        from_file.items, key=lambda i: i.ref
    )


def test_normalize_rewrites_references_and_names_every_drug():
    raw = {"entry": [
        {"resource": {"resourceType": "Patient", "id": "p"}},
        {"resource": {"resourceType": "Medication", "id": "m",
                      "code": {"coding": [{"code": "1", "display": "Epoetin"}]}}},
        {"resource": {"resourceType": "MedicationRequest", "id": "r", "status": "active",
                      "subject": {"reference": "urn:uuid:p"},
                      "medicationReference": {"reference": "urn:uuid:m"},
                      "requester": {"reference": "Practitioner?identifier=x", "display": "Dr A"}}},
        {"resource": {"resourceType": "Claim", "id": "c"}},
    ]}
    resources = normalize_bundle(raw)
    request = resources[2]
    assert [r["resourceType"] for r in resources] == ["Patient", "Medication", "MedicationRequest"]
    assert request["subject"] == {"reference": "Patient/p"}
    assert request["requester"] == {"display": "Dr A"}
    assert build_chart(resources).of("medication")[0].display == "Epoetin"
