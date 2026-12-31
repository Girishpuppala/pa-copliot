"""Submission tests against a stand-in insurer that behaves like the reference server."""

import json

import httpx
import pytest

from agent.review import NOT_SENT, WITH_INSURER, ReviewError, open_requests
from fhir.pas import read_response
from fhir.payer import PayerClient
from tests.test_agent import DAY, FakeClaude, ahi, load

BASE = "http://localhost:9015/fhir"
PAS = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition"


def reply(claim_id, disposition, outcome="complete", **extra):
    return {"resourceType": "Bundle", "entry": [{"resource": {
        "resourceType": "ClaimResponse", "id": claim_id, "outcome": outcome,
        "disposition": disposition, "preAuthRef": claim_id,
        "item": [{"itemSequence": 1, "extension": [
            {"url": f"{PAS}/extension-authorizationNumber", "valueString": "AUTH-1"}]}],
        **extra,
    }}]}


class FakeInsurer:
    def __init__(self, *answers):
        self.answers = list(answers) or [("Granted", "complete")]
        self.claims, self.down, self.lose_reply = [], False, False

    def __call__(self, request):
        path = request.url.path.removeprefix("/fhir")
        if self.down:
            raise httpx.ConnectError("refused")
        if path == "/auth/register":
            return httpx.Response(200, text='{ client_id: "c" }')
        if path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        assert request.headers["Authorization"] == "Bearer t"
        if path == "/Claim":
            return httpx.Response(200, json={"resourceType": "Bundle", "entry": [
                {"resource": {**c["entry"][0]["resource"], "id": f"srv-{n}"}}
                for n, c in enumerate(self.claims)
                if patient_of(c)["identifier"][0]["value"]
                == request.url.params["patient.identifier"]
            ]})
        if path == "/Claim/$submit":
            self.claims.append(json.loads(request.content))
            if self.lose_reply:
                self.lose_reply = False
                raise httpx.ReadError("connection dropped")
        else:
            assert request.url.params["identifier"] == "srv-0"
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return httpx.Response(201, json=reply("srv-0", *answer))

    def client(self):
        return PayerClient(BASE, transport=httpx.MockTransport(self))


def patient_of(bundle):
    return next(e["resource"] for e in bundle["entry"]
                if e["resource"]["resourceType"] == "Patient")


@pytest.fixture
def start(tmp_path):
    """Create a request, then hand back its ID and a way to reopen the saved file."""
    db = tmp_path / "requests.db"

    def _start(patient="knee-oa-on-naproxen", order="knee-replacement", *findings):
        chart = load(patient)
        reader = FakeClaude(*findings).reader() if findings else None
        with open_requests(db, lambda _: chart, reader) as requests:
            request_id, state = requests.start(chart.patient_id, order, DAY)
        return request_id, state, lambda insurer: open_requests(db, payer=insurer.client())

    return _start


def test_nothing_is_sent_before_approval_or_after_rejection(start):
    insurer = FakeInsurer()
    request_id, _, reopen = start()
    with reopen(insurer) as requests:
        assert insurer.claims == []
        requests.decide(request_id, "rejected", "Dr. Rao", "Wrong patient")
    assert insurer.claims == []


def test_what_is_approved_is_exactly_what_is_sent(start):
    insurer = FakeInsurer()
    request_id, state, reopen = start()
    with reopen(insurer) as requests:
        done = requests.decide(request_id, "approved", "Dr. Rao")
    assert insurer.claims == [state["insurer_request"]]
    assert done["review"] == "insurer_approved"
    assert done["insurer_answer"]["authorization_number"] == "AUTH-1"


def test_pending_waits_and_survives_a_restart(start):
    insurer = FakeInsurer(("Pending", "queued"), ("Pending", "queued"), ("Granted", "complete"))
    request_id, _, reopen = start()
    with reopen(insurer) as requests:
        done = requests.decide(request_id, "approved", "Dr. Rao")
        assert done["review"] == WITH_INSURER
        assert done["insurer_answer"]["authorization_number"] is None
    with reopen(insurer) as requests:
        assert requests.update(request_id)["review"] == WITH_INSURER
    with reopen(insurer) as requests:
        assert requests.update(request_id)["review"] == "insurer_approved"
        with pytest.raises(ReviewError, match="nothing to update"):
            requests.update(request_id)
    assert len(insurer.claims) == 1


def test_denied(start):
    request_id, _, reopen = start()
    with reopen(FakeInsurer(("Denied", "complete"))) as requests:
        done = requests.decide(request_id, "approved", "Dr. Rao")
    assert done["review"] == "insurer_denied"
    assert done["insurer_answer"]["authorization_number"] is None


def test_insurer_down_keeps_the_approval_and_sends_later(start):
    insurer = FakeInsurer()
    insurer.down = True
    request_id, _, reopen = start()
    with reopen(insurer) as requests:
        done = requests.decide(request_id, "approved", "Dr. Rao")
        assert done["review"] == NOT_SENT
        assert "could not reach" in done["problem"]
        assert requests.update(request_id)["review"] == NOT_SENT
    insurer.down = False
    with reopen(insurer) as requests:
        assert requests.update(request_id)["review"] == "insurer_approved"
    assert len(insurer.claims) == 1


def test_lost_reply_does_not_submit_twice(start):
    insurer = FakeInsurer()
    insurer.lose_reply = True
    request_id, _, reopen = start()
    with reopen(insurer) as requests:
        assert requests.decide(request_id, "approved", "Dr. Rao")["review"] == NOT_SENT
    with reopen(insurer) as requests:
        assert requests.update(request_id)["review"] == "insurer_approved"
    assert len(insurer.claims) == 1


def test_insurer_down_during_a_status_check(start):
    insurer = FakeInsurer(("Pending", "queued"), ("Granted", "complete"))
    request_id, _, reopen = start()
    with reopen(insurer) as requests:
        requests.decide(request_id, "approved", "Dr. Rao")
        insurer.down = True
        assert "problem" in requests.update(request_id)
        insurer.down = False
        assert requests.update(request_id)["review"] == "insurer_approved"


def test_drug_orders_are_approved_but_never_sent(start):
    insurer = FakeInsurer()
    request_id, state, reopen = start("high-ldl-on-statin", "evolocumab")
    assert "insurer_request" not in state
    with reopen(insurer) as requests:
        assert requests.decide(request_id, "approved", "Dr. Rao")["review"] == "approved"
    assert insurer.claims == []


def test_only_the_minimum_leaves_the_clinic(start):
    _, state, _ = start("sleep-apnea-with-ahi", "cpap", ahi())
    chart, sent = load("sleep-apnea-with-ahi"), state["insurer_request"]
    text = json.dumps(sent)
    cited = {e["ref"] for a in state["answers"] for e in a["evidence"]}
    records = {f"{e['resource']['resourceType']}/{e['resource']['id']}" for e in sent["entry"]}
    assert {r for r in cited if not r.startswith("DocumentReference")} <= records
    assert len(records) < 12 < len(chart.items)
    assert "AHI 22.4 events per hour" in text  # the quote goes, the full note does not
    assert '"resourceType": "DocumentReference"' not in text
    kept = patient_of(sent)["identifier"]
    for identifier in chart.patient["identifier"]:
        if identifier not in kept and identifier["value"] != chart.patient_id:
            assert identifier["value"] not in text  # SSN, license, passport
    assert "address" not in patient_of(sent) and "telecom" not in patient_of(sent)


def test_every_reference_in_the_claim_is_in_the_bundle(start):
    _, state, _ = start("sleep-apnea-with-ahi", "cpap", ahi())
    entries = state["insurer_request"]["entry"]
    present = {f"{e['resource']['resourceType']}/{e['resource']['id']}" for e in entries}

    def references(node):
        if isinstance(node, dict):
            if "reference" in node:
                yield node["reference"]
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                yield from references(child)

    assert set(references(entries[0]["resource"])) <= present


def review(code, reason=None):
    parts = [{"url": f"{PAS}/extension-reviewActionCode",
              "valueCodeableConcept": {"coding": [{"code": code}]}}]
    if reason:
        parts.append({"url": "reasonCode",
                      "valueCodeableConcept": {"coding": [{"code": "x", "display": reason}]}})
    return [{"itemSequence": 1, "adjudication": [
        {"extension": [{"url": f"{PAS}/extension-reviewAction", "extension": parts}]}]}]


@pytest.mark.parametrize(("disposition", "outcome", "extra", "status"), [
    ("Partial", "partial", {}, "partly_approved"),
    ("", "queued", {}, "pending"),
    ("Something new", "complete", {}, "unclear"),
    ("Granted", "complete", {"item": review("A3")}, "denied"),  # codes beat wording
    ("", "complete", {"item": review("A1") + review("A3")}, "partly_approved"),
    ("", "complete", {"item": review("A1") + review("ZZ")}, "unclear"),
])
def test_reading_answers(disposition, outcome, extra, status):
    assert read_response(reply("1", disposition, outcome, **extra))["status"] == status


def test_reasons_and_questions_are_kept():
    bundle = reply("1", "Denied", item=review("A3", "Not medically necessary"),
                   processNote=[{"text": "Missing 6 weeks of therapy"}])
    bundle["entry"].append({"resource": {
        "resourceType": "CommunicationRequest", "payload": [{"contentString": "Send the study"}]}})
    answer = read_response(bundle)
    assert answer["reasons"] == ["Not medically necessary", "Missing 6 weeks of therapy"]
    assert answer["questions"] == ["Send the study"]
