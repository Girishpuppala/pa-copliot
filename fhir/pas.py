"""Build a Da Vinci PAS request, and read the insurer's answer."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fhir.chart import Chart

Resource = dict[str, Any]

PAS = "http://hl7.org/fhir/us/davinci-pas"
X12 = "https://codesystem.x12.org/005010"
REQUEST_SYSTEM = "http://example.org/pa-copilot/request"
CODE_SYSTEMS = {
    "CPT": "http://www.ama-assn.org/go/cpt",
    "HCPCS": "https://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets",
}
PLACE_OF_SERVICE = (
    "https://www.cms.gov/Medicare/Coding/place-of-service-codes/Place_of_Service_Code_Set"
)

# What our own code calls each answer.
APPROVED, PARTIAL, DENIED, PENDING, CANCELLED, UNKNOWN = (
    "approved", "partly_approved", "denied", "pending", "cancelled", "unclear",
)
REVIEW_ACTIONS = {
    "A1": APPROVED, "A2": PARTIAL, "A3": DENIED, "A4": PENDING, "A6": CANCELLED, "86": PENDING,
}
DISPOSITIONS = {
    "granted": APPROVED, "partial": PARTIAL, "denied": DENIED, "pending": PENDING,
    "cancelled": CANCELLED,
}


def build_request(
    request_id: str, order: dict[str, Any], order_date: str, answers: list[dict],
    questionnaire: Resource, chart: Chart,
) -> Resource:
    """Everything the insurer will receive.

    Only cited records go in, not the whole chart. A cited note is represented by its quote in
    the questionnaire: the full note holds unrelated history the insurer has no need for.
    """
    patient = _patient(chart.patient)
    form = {**questionnaire, "id": f"answers-{request_id}"}
    cited = dict.fromkeys(e["ref"] for a in answers for e in a["evidence"])
    evidence = [
        _trim(chart.resources[ref]) for ref in cited if not ref.startswith("DocumentReference/")
    ]
    coverage = {
        "resourceType": "Coverage", "id": "coverage", "status": "active",
        "subscriberId": f"DEMO-{patient['id'][:8]}",
        "beneficiary": _ref(patient),
        "relationship": {"coding": [{
            "system": "http://terminology.hl7.org/CodeSystem/subscriber-relationship",
            "code": "self",
        }]},
        "payor": [_ref(INSURER)],
    }
    claim = {
        "resourceType": "Claim", "id": request_id,
        "meta": {"profile": [f"{PAS}/StructureDefinition/profile-claim"]},
        "identifier": [{"system": REQUEST_SYSTEM, "value": request_id}],
        "status": "active",
        "type": _code("http://terminology.hl7.org/CodeSystem/claim-type", "professional"),
        "use": "preauthorization",
        "patient": _ref(patient),
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "insurer": _ref(INSURER),
        "provider": _ref(CLINIC),
        "priority": _code("http://terminology.hl7.org/CodeSystem/processpriority", "normal"),
        "insurance": [{"sequence": 1, "focal": True, "coverage": _ref(coverage)}],
        "diagnosis": [{
            "sequence": 1,
            "diagnosisCodeableConcept": _code(
                "http://hl7.org/fhir/sid/icd-10-cm", order["icd10"]
            ),
        }],
        "supportingInfo": [
            {
                "sequence": n,
                "category": _code(f"{PAS}/CodeSystem/PASTempCodes", "additionalInformation"),
                "valueReference": _ref(r),
            }
            for n, r in enumerate([form, *evidence], 1)
        ],
        "item": [{
            "extension": [
                {
                    "url": f"{PAS}/StructureDefinition/extension-serviceItemRequestType",
                    "valueCodeableConcept": _code(f"{X12}/1525", "HS"),
                },
                {
                    "url": f"{PAS}/StructureDefinition/extension-certificationType",
                    "valueCodeableConcept": _code(f"{X12}/1322", "I"),
                },
            ],
            "sequence": 1,
            "diagnosisSequence": [1],
            "category": _code(f"{X12}/1365", order["service_type"]),
            "productOrService": _code(
                CODE_SYSTEMS[order["system"]], order["code"], order["name"]
            ),
            "servicedDate": order_date,
            "locationCodeableConcept": _code(PLACE_OF_SERVICE, order["place"]),
        }],
    }
    resources = [claim, CLINIC, INSURER, coverage, patient, form, *evidence]
    return {
        "resourceType": "Bundle", "id": f"request-{request_id}",
        "meta": {"profile": [f"{PAS}/StructureDefinition/profile-pas-request-bundle"]},
        "identifier": {"system": REQUEST_SYSTEM, "value": request_id},
        "type": "collection",
        "timestamp": claim["created"],
        "entry": [
            {
                "fullUrl": f"http://example.org/fhir/{r['resourceType']}/{r['id']}",
                "resource": r,
            }
            for r in resources
        ],
    }


def read_response(bundle: Resource) -> dict[str, Any]:
    """Boil the insurer's reply down to what a person needs to act on."""
    resources = (
        [e["resource"] for e in bundle.get("entry", [])]
        if bundle.get("resourceType") == "Bundle" else [bundle]
    )
    reply = next((r for r in resources if r["resourceType"] == "ClaimResponse"), None)
    if reply is None:
        raise ValueError("no ClaimResponse in the insurer's reply")

    actions, reasons, numbers = [], [], []
    for item in reply.get("item", []):
        numbers += [
            x["valueString"] for x in item.get("extension", [])
            if x["url"].endswith("extension-authorizationNumber") and "valueString" in x
        ]
        for adjudication in item.get("adjudication", []):
            for review in adjudication.get("extension", []):
                for part in review.get("extension", []):
                    coding = (part.get("valueCodeableConcept", {}).get("coding") or [{}])[0]
                    if part["url"].endswith("extension-reviewActionCode"):
                        actions.append(coding.get("code"))
                    elif part["url"].endswith("reasonCode"):
                        reasons.append(coding.get("display") or coding.get("code"))

    reasons += [n["text"] for n in reply.get("processNote", []) if n.get("text")]
    reasons += [
        coding.get("display") or coding.get("code")
        for error in reply.get("error", [])
        for coding in error.get("code", {}).get("coding", [])[:1]
    ]
    # An insurer may pend a request to ask for more. That needs a person, not just waiting.
    questions = [
        p["contentString"]
        for r in resources if r["resourceType"] == "CommunicationRequest"
        for p in r.get("payload", []) if p.get("contentString")
    ]

    status = _status(actions, reply)
    return {
        "status": status,
        "claim_id": reply["id"],
        # Some servers send a number while still pending. It means nothing until approval.
        "authorization_number":
            (numbers or [reply.get("preAuthRef")])[0] if status in (APPROVED, PARTIAL) else None,
        "reasons": list(dict.fromkeys(r for r in reasons if r)),
        "questions": questions,
    }


def _status(actions: list[str | None], reply: Resource) -> str:
    found = {REVIEW_ACTIONS.get(a, UNKNOWN) for a in actions}
    if not found:
        # The reference server leaves the action codes out and says it in words instead.
        found = {DISPOSITIONS.get(reply.get("disposition", "").strip().lower(), UNKNOWN)}
        if found == {UNKNOWN} and reply.get("outcome") == "queued":
            found = {PENDING}
    if len(found) == 1:
        return found.pop()
    if UNKNOWN in found or PENDING in found:
        return PENDING if UNKNOWN not in found else UNKNOWN
    return PARTIAL


def _patient(p: Resource) -> Resource:
    """Name, birth date, sex and record number. Never the SSN, passport or driver's license."""
    record_number = next(
        (
            i for i in p.get("identifier", [])
            if any(c.get("code") == "MR" for c in i.get("type", {}).get("coding", []))
        ),
        {"system": "http://example.org/patient", "value": p["id"]},
    )
    kept = {k: p[k] for k in ("resourceType", "id", "gender", "birthDate") if k in p}
    official = [n for n in p.get("name", []) if n.get("use") == "official"] or p.get("name", [])
    return {**kept, "identifier": [record_number], "name": official[:1]}


def _trim(r: Resource) -> Resource:
    """Drop links to visits, clinicians and places that are not part of the request."""
    dropped = ("encounter", "recorder", "asserter", "requester", "performer", "location")
    return {k: v for k, v in r.items() if k not in dropped}


def _ref(r: Resource) -> dict[str, str]:
    return {"reference": f"{r['resourceType']}/{r['id']}"}


def _code(system: str, code: str, display: str | None = None) -> Resource:
    coding = {"system": system, "code": code}
    return {"coding": [{**coding, "display": display} if display else coding]}


def _organization(id: str, name: str, npi: str, kind: str) -> Resource:
    return {
        "resourceType": "Organization", "id": id, "active": True, "name": name,
        "identifier": [{"system": "http://hl7.org/fhir/sid/us-npi", "value": npi}],
        "type": [_code(f"{X12}/98", kind)],
    }


# Invented organizations. The NPIs are the ones HL7 uses in its own example.
CLINIC = _organization("clinic", "PA-Copilot Demo Clinic", "8189991234", "X3")
INSURER = _organization("insurer", "PA-Copilot Demo Insurer", "1234567893", "PR")
