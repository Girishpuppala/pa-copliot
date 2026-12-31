import subprocess
import sys
from pathlib import Path

import pytest

from agent.coverage import UNMET
from agent.review import WAITING, ReviewError, open_requests
from tests.test_agent import DAY, FakeClaude, ahi, load

ROOT = Path(__file__).parent.parent


@pytest.fixture
def db(tmp_path):
    return tmp_path / "requests.db"


def start(db, patient, order, *findings):
    chart = load(patient)
    reader = FakeClaude(*findings).reader() if findings else None
    with open_requests(db, lambda _: chart, reader) as requests:
        return requests.start(chart.patient_id, order, DAY)


def test_request_pauses_then_is_approved_after_reopening(db):
    request_id, state = start(db, "knee-oa-on-naproxen", "knee-replacement")
    assert state["review"] == WAITING
    assert "decision" not in state

    with open_requests(db) as requests:  # new connection, and no chart available
        done = requests.decide(request_id, "approved", "Dr. Rao")
    assert done["review"] == "approved"
    assert done["decision"]["by"] == "Dr. Rao"
    assert done["questionnaire"] == state["questionnaire"]  # what was reviewed is what is kept


def test_ai_found_answers_must_be_confirmed_one_by_one(db):
    request_id, _ = start(db, "sleep-apnea-with-ahi", "cpap", ahi())
    with open_requests(db) as requests:
        with pytest.raises(ReviewError, match="ahi"):
            requests.decide(request_id, "approved", "Dr. Rao")
        assert requests.get(request_id)["review"] == WAITING  # a refused decision changes nothing
        done = requests.decide(request_id, "approved", "Dr. Rao", confirmed=["ahi"])
    assert done["decision"]["confirmed"] == ["ahi"]


def test_treatment_with_no_stated_purpose_must_be_confirmed(db):
    request_id, _ = start(db, "back-pain-on-ibuprofen", "mri-lumbar")
    with open_requests(db) as requests:
        with pytest.raises(ReviewError, match="conservative_care"):
            requests.decide(request_id, "approved", "Dr. Rao")
        requests.decide(request_id, "approved", "Dr. Rao", confirmed=["conservative_care"])


@pytest.mark.parametrize(("action", "by", "reason"), [
    ("rejected", "Dr. Rao", " "), ("approved", " ", ""), ("submitted", "Dr. Rao", ""),
])
def test_bad_decisions_are_refused(db, action, by, reason):
    request_id, _ = start(db, "knee-oa-on-naproxen", "knee-replacement")
    with open_requests(db) as requests:
        with pytest.raises(ReviewError):
            requests.decide(request_id, action, by, reason)
        assert requests.get(request_id)["review"] == WAITING


def test_a_decision_is_final(db):
    request_id, _ = start(db, "knee-oa-on-naproxen", "knee-replacement")
    with open_requests(db) as requests:
        requests.decide(request_id, "rejected", "Dr. Rao", "Wrong patient")
        with pytest.raises(ReviewError, match="rejected"):
            requests.decide(request_id, "approved", "Dr. Rao")
        assert requests.get(request_id)["review"] == "rejected"


def test_unmet_criterion_needs_a_reason_to_go_on(db):
    low = "AHI 22.4 events"
    chart_answer = ahi(quote=low, value=22.4)
    import agent.graph as graph
    original = graph.verify
    graph.verify = lambda f, rule, n, d: original(f, {**rule, "min": 30}, n, d)
    try:
        request_id, state = start(db, "sleep-apnea-with-ahi", "cpap", chart_answer)
    finally:
        graph.verify = original
    assert state["outcome"] == UNMET
    with open_requests(db) as requests:
        with pytest.raises(ReviewError, match="reason"):
            requests.decide(request_id, "approved", "Dr. Rao", confirmed=["ahi"])
        done = requests.decide(request_id, "approved", "Dr. Rao", "Severe symptoms", ["ahi"])
    assert done["review"] == "approved"


@pytest.mark.parametrize(("patient", "order"), [
    ("back-pain-untreated", "mri-lumbar"), ("back-pain-untreated", "chest-xray"),
])
def test_nothing_to_approve(db, patient, order):
    request_id, state = start(db, patient, order)
    assert state["review"] == "not_needed"
    with open_requests(db) as requests, pytest.raises(ReviewError):
        requests.decide(request_id, "approved", "Dr. Rao")


def test_survives_a_real_restart_from_the_command_line(tmp_path):
    def run(script, *args):
        result = subprocess.run(
            [sys.executable, str(ROOT / script), *args], cwd=tmp_path,
            capture_output=True, text=True,
        )
        return result.returncode, result.stdout + result.stderr

    fixture = ROOT / "tests" / "fixtures" / "knee-oa-on-naproxen.json"
    code, out = run("check_order.py", "knee-replacement", "--file", str(fixture), "--date", DAY)
    assert code == 0, out
    request_id = out.split("Saved as request ")[1].split()[0]
    assert WAITING in run("review.py", "list")[1]
    assert run("review.py", "approve", request_id, "--by", "Dr. Rao")[0] == 0
    assert "Approved by Dr. Rao" in run("review.py", "show", request_id)[1]
    code, out = run("review.py", "approve", request_id, "--by", "Dr. Rao")
    assert code != 0 and "Not done" in out
