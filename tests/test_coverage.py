from datetime import date
from pathlib import Path

import pytest

from agent.coverage import (
    MET, MISSING, NEEDS_INFO, NO_PA, NOT_MET, READY, UNMET, check_order, load_rules,
)
from fhir.bundles import normalize_bundle, read_json
from fhir.chart import Chart, Item, build_chart

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = date(2026, 12, 1)
BACK_PAIN, KNEE_OA, HIP_OA = "278860009", "239873007", "239872002"


def load(name: str) -> Chart:
    return build_chart(normalize_bundle(read_json(FIXTURES / f"{name}.json")))


def chart(*items: Item) -> Chart:
    return Chart({"resourceType": "Patient", "id": "p"}, list(items))


def condition(code: str) -> Item:
    return Item("Condition/1", "condition", "dx", frozenset({code}), TODAY, "active")


def ibuprofen(day: date, status: str = "completed", reasons: tuple[str, ...] = ()) -> Item:
    return Item(
        "MedicationRequest/1", "medication", "Ibuprofen 200 MG", frozenset(), day, status,
        reasons={code: f"condition {code}" for code in reasons},
    )


def answers(result):
    return {a.id: a for a in result.answers}


@pytest.mark.parametrize(
    ("patient", "order", "outcome"),
    [
        ("back-pain-on-ibuprofen", "mri-lumbar", READY),
        ("back-pain-with-pt", "mri-lumbar", NEEDS_INFO),
        ("back-pain-untreated", "mri-lumbar", NEEDS_INFO),
        ("knee-oa-on-naproxen", "knee-replacement", READY),
        ("sleep-apnea", "cpap", NEEDS_INFO),
        ("high-ldl-on-statin", "evolocumab", READY),
        ("back-pain-untreated", "chest-xray", NO_PA),
    ],
)
def test_synthetic_patients(patient, order, outcome):
    assert check_order(load(patient), order, TODAY).outcome == outcome


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_every_met_answer_cites_a_real_record(path):
    patient = load(path.stem)
    for order in load_rules():
        for answer in check_order(patient, order, TODAY).answers:
            if answer.status in (MET, NOT_MET):
                assert answer.evidence
            for item in answer.evidence:
                assert patient.get(item.ref) == item


def test_treatment_for_another_condition_is_not_evidence():
    c = chart(condition(KNEE_OA), ibuprofen(TODAY, reasons=(HIP_OA,)))
    care = answers(check_order(c, "knee-replacement", TODAY))["conservative_care"]
    assert care.status == MISSING
    assert any("something else" in w for w in care.warnings)


def test_therapy_from_a_burn_unit_stay_is_not_back_pain_treatment():
    """The records name no condition. Only their hospital stay shows they were unrelated."""
    care = answers(check_order(load("back-pain-with-pt"), "mri-lumbar", TODAY))["conservative_care"]
    assert care.status == MISSING
    assert any("ignored 5 record(s) given for something else" in w for w in care.warnings)


def test_a_records_own_reason_beats_its_visits_reason():
    def concept(code):
        return {"coding": [{"code": code, "display": code}]}

    def build(own):
        return build_chart([
            {"resourceType": "Patient", "id": "p"},
            {"resourceType": "Encounter", "id": "e", "reasonCode": [concept(HIP_OA)]},
            {"resourceType": "Procedure", "id": "x", "code": concept("91251008"),
             "encounter": {"reference": "Encounter/e"}, "reasonCode": own},
        ]).of("procedure")[0].reasons

    assert set(build([concept(BACK_PAIN)])) == {BACK_PAIN}
    assert set(build([])) == {HIP_OA}


def test_treatment_with_no_stated_reason_is_flagged_for_the_reviewer():
    c = chart(condition(BACK_PAIN), ibuprofen(TODAY))
    care = answers(check_order(c, "mri-lumbar", TODAY))["conservative_care"]
    assert care.status == MET
    assert any("reviewer must confirm" in w for w in care.warnings)


def test_old_finished_prescription_does_not_count_but_an_active_one_does():
    old = date(2020, 1, 1)
    finished = chart(condition(BACK_PAIN), ibuprofen(old))
    active = chart(condition(BACK_PAIN), ibuprofen(old, "active"))
    care = answers(check_order(finished, "mri-lumbar", TODAY))["conservative_care"]
    assert care.status == MISSING
    assert "2020-01-01" in care.detail
    assert check_order(active, "mri-lumbar", TODAY).outcome == READY


def test_records_after_the_order_date_are_ignored():
    c = chart(condition(BACK_PAIN), ibuprofen(TODAY))
    assert check_order(c, "mri-lumbar", date(2026, 11, 1)).outcome == NEEDS_INFO


@pytest.mark.parametrize(("bmi", "status"), [(39.9, MET), (40, MET), (40.1, NOT_MET)])
def test_bmi_limit(bmi, status):
    c = chart(
        condition(KNEE_OA),
        Item("Observation/1", "observation", "BMI", frozenset({"39156-5"}), TODAY, "final", bmi),
    )
    result = check_order(c, "knee-replacement", TODAY)
    assert answers(result)["bmi"].status == status
    # Conservative care is missing in all three, but a failed limit decides the outcome.
    assert result.outcome == (UNMET if status == NOT_MET else NEEDS_INFO)


def test_drug_orders_do_not_use_the_fhir_pas_route():
    for order in load_rules().values():
        if order["requires_pa"]:
            assert (order["channel"] == "pharmacy") == (order["system"] == "RxNorm")
