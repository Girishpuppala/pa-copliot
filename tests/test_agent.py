"""Agent tests. No network: Claude's replies are faked at the HTTP level, so the real SDK runs."""

import json
from datetime import date
from pathlib import Path

import anthropic
import httpx2
import pytest

from agent.coverage import MET, MISSING, NEEDS_INFO, NO_PA, NOT_MET, READY, UNMET
from agent.graph import build_graph, require_citations
from agent.notes import ClaudeReader
from fhir.bundles import normalize_bundle, read_json
from fhir.chart import build_chart
from privacy.mask import IdentifierLeak, assert_masked, mask

FIXTURES = Path(__file__).parent / "fixtures"
DAY = "2026-12-01"
QUOTE = "Overnight sleep study result: AHI 22.4 events per hour, moderate obstructive sleep apnea."


def load(name):
    return build_chart(normalize_bundle(read_json(FIXTURES / f"{name}.json")))


class FakeClaude:
    """Replies with fixed findings and keeps every request body."""

    def __init__(self, *findings, stop_reason="end_turn"):
        self.stop_reason, self.sent = stop_reason, []
        self.body = json.dumps({"findings": findings})

    def __call__(self, request):
        self.sent.append(request.content.decode())
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "fake",
            "content": [{"type": "text", "text": self.body}],
            "stop_reason": self.stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    def reader(self):
        http = httpx2.Client(transport=httpx2.MockTransport(self))
        return ClaudeReader(anthropic.Anthropic(api_key="test", http_client=http))


def run(patient, order, claude=None):
    chart = load(patient) if isinstance(patient, str) else patient
    graph = build_graph(lambda _: chart, claude.reader() if claude else None)
    state = graph.invoke({"patient_id": chart.patient_id, "order_id": order, "order_date": DAY})
    return state, {a["id"]: a for a in state["answers"]}


def ahi(**changes):
    return {"question_id": "ahi", "answer": "yes", "note_id": "N1", "quote": QUOTE,
            "value": 22.4, **changes}


def test_answer_found_in_a_note_is_cited_and_flagged():
    state, answers = run("sleep-apnea-with-ahi", "cpap", FakeClaude(ahi()))
    assert state["outcome"] == READY
    evidence = answers["ahi"]["evidence"][0]
    assert evidence["ref"].startswith("DocumentReference/")
    assert evidence["quote"] == QUOTE
    assert any("reviewer must confirm" in w for w in answers["ahi"]["warnings"])


@pytest.mark.parametrize(("changes", "reason"), [
    ({"quote": "AHI 31 events per hour", "value": 31}, "does not appear in the cited note"),
    ({"value": 45}, "value does not appear"),
    ({"value": None}, "no value"),
    ({"note_id": "N99"}, "not provided"),
    ({"quote": None}, "too short"),
    ({"quote": "sleep"}, "too short"),
])
def test_unsupported_answers_are_rejected(changes, reason):
    state, answers = run("sleep-apnea-with-ahi", "cpap", FakeClaude(ahi(**changes)))
    assert state["outcome"] == NEEDS_INFO
    assert answers["ahi"]["status"] == MISSING
    assert reason in state["rejected"][0]["reason"]


def test_the_number_decides_not_the_models_yes(monkeypatch):
    import agent.notes as notes
    original = notes.verify
    monkeypatch.setattr("agent.graph.verify",
                        lambda f, rule, n, d: original(f, {**rule, "min": 30}, n, d))
    state, answers = run("sleep-apnea-with-ahi", "cpap", FakeClaude(ahi(answer="yes")))
    assert answers["ahi"]["status"] == NOT_MET
    assert state["outcome"] == UNMET


def test_incomplete_reply_leaves_the_question_open():
    state, answers = run("sleep-apnea-with-ahi", "cpap", FakeClaude(stop_reason="refusal"))
    assert state["outcome"] == NEEDS_INFO
    assert any("not read" in w for w in answers["ahi"]["warnings"])


def test_reply_cut_off_mid_answer_leaves_the_question_open():
    fake = FakeClaude(stop_reason="max_tokens")
    fake.body = '{"findings": [{"question_id": "ah'
    state, answers = run("sleep-apnea-with-ahi", "cpap", fake)
    assert state["outcome"] == NEEDS_INFO
    assert any("not read" in w for w in answers["ahi"]["warnings"])


def test_model_cannot_answer_a_question_it_was_not_asked():
    fake = FakeClaude(ahi(), ahi(question_id="diagnosis", answer="no"))
    _, answers = run("sleep-apnea-with-ahi", "cpap", fake)
    assert answers["diagnosis"]["status"] == MET


@pytest.mark.parametrize(("patient", "order", "outcome"), [
    ("back-pain-untreated", "chest-xray", NO_PA),
    ("knee-oa-on-naproxen", "knee-replacement", READY),
])
def test_claude_is_not_called_when_code_can_decide(patient, order, outcome):
    fake = FakeClaude()
    state, _ = run(patient, order, fake)
    assert state["outcome"] == outcome
    assert fake.sent == []


@pytest.mark.parametrize(("patient", "order"), [
    ("sleep-apnea", "cpap"), ("sleep-apnea-with-ahi", "cpap"), ("back-pain-untreated", "mri-lumbar"),
])
def test_no_identifier_leaves_the_machine(patient, order):
    fake = FakeClaude()
    run(patient, order, fake)
    body = fake.sent[0].lower()
    p = load(patient).patient
    secrets = [p["id"], p["birthDate"], p["telecom"][0]["value"], p["address"][0]["line"][0]]
    secrets += [i["value"] for i in p["identifier"]]
    for name in p["name"]:
        secrets += [name["family"], *name["given"]]
    assert "[name]" in body  # the notes really did contain a name
    for secret in secrets:
        assert secret.lower() not in body


def test_masking_keeps_recency_and_hides_the_rest():
    patient = {"id": "p1", "name": [{"family": "Bustos920", "given": ["Adela471"]}],
               "address": [{"line": ["822 Main St"], "city": "Boston", "postalCode": "02119"}]}
    text = ("2026-11-21 Adela Bustos (Adela471), 93 year-old, of Boston. "
            "Call (555) 927-9283, SSN 999-20-6584, a@b.org, seen 3/4/2026. BMI 31.2")
    masked = mask(text, patient, date(2026, 12, 1))
    assert masked == ("[10 days before order] [NAME] [NAME] ([NAME]), 90+ year-old, of [ADDRESS]. "
                      "Call [PHONE], SSN [SSN], [EMAIL], seen [DATE]. BMI 31.2")
    assert_masked(masked, patient)
    with pytest.raises(IdentifierLeak) as error:
        assert_masked(text, patient)
    assert "Adela" not in str(error.value)


def test_answers_without_a_real_citation_are_dropped():
    chart = load("sleep-apnea")
    base = {"id": "x", "question": "?", "status": MET, "detail": "", "warnings": []}
    for evidence in ([], [{"ref": "Condition/invented"}]):
        assert require_citations([{**base, "evidence": evidence}], chart)[0]["status"] == MISSING


def test_questionnaire_response_leaves_gaps_blank():
    state, _ = run("sleep-apnea", "cpap")
    form = state["questionnaire"]
    items = {i["linkId"]: i for i in form["item"]}
    assert form["status"] == "in-progress"
    assert "answer" not in items["ahi"]
    evidence = items["diagnosis"]["answer"][0]["item"][0]["answer"][0]["valueReference"]
    assert evidence["reference"].startswith("Condition/")
    json.dumps(state)  # state must stay plain JSON for checkpointing
