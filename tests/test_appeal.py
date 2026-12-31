"""Denials and appeals, against the demo insurer with its real sign-in checks."""

import json
import threading
from urllib.parse import parse_qs

import httpx
import pytest

from agent.review import APPEAL_READY, APPEAL_WAITING, ReviewError, open_requests
from demo.insurer import DemoInsurer, make_server
from fhir.payer import PayerClient
from tests.test_agent import DAY, FakeClaude, ahi, load

BASE = "http://127.0.0.1:9016/fhir"
GOOD = "The patient has been on naproxen, which was started 1156 days before this order."


def argue(text=GOOD, facts=("F2",), addressed=True, reason_id="R1"):
    return {"reason_id": reason_id, "addressed": addressed, "argument": text, "facts": list(facts)}


class FakeWriter(FakeClaude):
    def __init__(self, *arguments, **options):
        super().__init__(**options)
        self.body = json.dumps({"arguments": arguments})


def client(insurer):
    def handler(request):
        status, reply = insurer.handle(
            request.method, request.url.path.removeprefix("/fhir"),
            {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()},
            request.headers.get("Authorization", "").removeprefix("Bearer "), request.content,
        )
        return httpx.Response(status, json=reply)

    return PayerClient(BASE, transport=httpx.MockTransport(handler))


@pytest.fixture
def submitted(tmp_path):
    """Approve and send a request, then hand back a way to reopen it with a chart and writer."""
    def _submitted(patient="knee-oa-on-naproxen", order="knee-replacement", confirm=(), *findings):
        chart, db, insurer = load(patient), tmp_path / "requests.db", DemoInsurer()
        reader = FakeClaude(*findings).reader() if findings else None
        with open_requests(db, lambda _: chart, reader, client(insurer)) as requests:
            request_id, _ = requests.start(chart.patient_id, order, DAY)
            state = requests.decide(request_id, "approved", "Dr. Rao", confirmed=confirm)

        def reopen(writer=None, load_chart=lambda _: chart):
            return open_requests(
                db, load_chart, writer.reader() if writer else None, client(insurer)
            )
        return request_id, state, reopen

    return _submitted


def test_denied_then_appealed_then_signed(submitted):
    request_id, state, reopen = submitted()
    assert state["review"] == "insurer_denied"
    assert state["insurer_answer"]["reasons"] == [
        "Conservative treatment lasting at least 3 months was not documented"]

    with reopen(FakeWriter(argue())) as requests:
        drafted = requests.draft_appeal(request_id)
    assert drafted["review"] == APPEAL_WAITING
    assert "letter" not in drafted["appeal"]  # nothing is final before a person signs

    with reopen() as requests:
        done = requests.decide_appeal(request_id, "approved", "Dr. Rao")
    assert done["review"] == APPEAL_READY
    letter = done["appeal"]["letter"]
    assert GOOD in letter
    assert "Naproxen sodium 220 MG Oral Tablet, 2023-10-02 (MedicationRequest/" in letter
    assert letter.rstrip().endswith("Dr. Rao")


@pytest.mark.parametrize(("argument", "why"), [
    (argue("Naproxen was used for 40 weeks."), "numbers not in its facts: 40"),
    (argue("Naproxen was used for six months."), "numbers not in its facts: 6"),
    (argue(facts=["F99"]), "do not exist: F99"),
    (argue(facts=[]), "cites no facts"),
    (argue(""), "empty"),
    (argue("[NAME] has been on naproxen."), "placeholder"),
    (argue(None, [], addressed=False), "nothing that answers this"),
    (argue(reason_id="R7"), "nothing that answers this"),
])
def test_no_letter_without_a_sound_argument(submitted, argument, why):
    request_id, _, reopen = submitted()
    with reopen(FakeWriter(argument)) as requests:
        state = requests.draft_appeal(request_id)
        assert state["review"] == "insurer_denied"
        assert why in state["appeal"]["gaps"][0]["why"]
        with pytest.raises(ReviewError):
            requests.decide_appeal(request_id, "approved", "Dr. Rao")


def test_rejected_draft_can_be_drafted_again(submitted):
    request_id, _, reopen = submitted()
    with reopen(FakeWriter(argue())) as requests:
        requests.draft_appeal(request_id)
        with pytest.raises(ReviewError, match="reason"):
            requests.decide_appeal(request_id, "rejected", "Dr. Rao")
        assert requests.decide_appeal(
            request_id, "rejected", "Dr. Rao", "Too vague")["review"] == "insurer_denied"
        assert requests.draft_appeal(request_id)["review"] == APPEAL_WAITING


def test_cut_off_draft_can_be_retried(submitted):
    request_id, _, reopen = submitted()
    with reopen(FakeWriter(argue(), stop_reason="max_tokens")) as requests:
        state = requests.draft_appeal(request_id)
        assert state["appeal"]["status"] == "not_drafted"
    with reopen(FakeWriter(argue())) as requests:
        assert requests.draft_appeal(request_id)["review"] == APPEAL_WAITING


def test_wrong_patients_chart_is_refused(submitted):
    request_id, _, reopen = submitted()

    def wrong(patient_id):
        raise ValueError("that file is a different patient's chart")

    with reopen(FakeWriter(argue()), wrong) as requests:
        with pytest.raises(ReviewError, match="different patient"):
            requests.draft_appeal(request_id)
    with reopen(FakeWriter(argue())) as requests:  # and nothing was damaged
        assert requests.draft_appeal(request_id)["review"] == APPEAL_WAITING


def test_no_identifier_or_date_reaches_the_model(submitted):
    request_id, _, reopen = submitted()
    writer = FakeWriter(argue())
    with reopen(writer) as requests:
        requests.draft_appeal(request_id)
    body, patient = writer.sent[0].lower(), load("knee-oa-on-naproxen").patient
    name = patient["name"][0]
    for secret in [patient["id"], patient["birthDate"], name["family"], *name["given"],
                   "2023-10-02", *(i["value"] for i in patient["identifier"])]:
        assert secret.lower() not in body


def test_unexplained_treatment_is_flagged_in_the_draft(submitted):
    request_id, state, reopen = submitted(
        "back-pain-on-ibuprofen", "mri-lumbar", ["conservative_care"])
    assert state["review"] == "insurer_denied"
    writer = FakeWriter(argue(None, [], addressed=False))
    with reopen(writer) as requests:
        assert requests.draft_appeal(request_id)["appeal"]["status"] == "no_case"
    assert "purpose not stated in the chart" in writer.sent[0]


def test_approved_request_has_nothing_to_appeal(submitted):
    request_id, state, reopen = submitted("sleep-apnea-with-ahi", "cpap", ["ahi"], ahi())
    assert state["review"] == "insurer_approved"
    with reopen(FakeWriter(argue())) as requests, pytest.raises(ReviewError, match="no denial"):
        requests.draft_appeal(request_id)


def test_demo_insurer_over_a_real_connection():
    insurer = DemoInsurer()
    server = make_server(insurer, port=0)
    url = f"http://127.0.0.1:{server.server_port}/fhir"
    insurer.base_url = url
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert httpx.post(f"{url}/Claim/$submit", json={}).status_code == 401
        with PayerClient(url) as payer:
            payer.wait_until_ready(10)
            assert payer.submit({"entry": []}).status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_pending_then_approved(tmp_path):
    from fhir.pas import read_response
    insurer = DemoInsurer()
    insurer.claims["c"] = {"entry": [{"resource": {
        "resourceType": "Patient", "identifier": [{"value": "m"}]}}]}
    insurer.decisions["c"] = ("A4", None)
    assert read_response(insurer._response("c"))["status"] == "pending"
    with client(insurer) as payer:
        assert read_response(payer.get_answer("c", "m"))["status"] == "approved"
