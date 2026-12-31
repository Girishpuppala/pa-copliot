"""Write the answers as a FHIR R4 QuestionnaireResponse, with citations as references."""

from __future__ import annotations

from typing import Any

from agent.coverage import MET, MISSING


def questionnaire_response(
    patient_id: str, order_id: str, order_date: str, answers: list[dict[str, Any]]
) -> dict[str, Any]:
    complete = all(a["status"] != MISSING for a in answers)
    return {
        "resourceType": "QuestionnaireResponse",
        # Demo questionnaires. A real insurer supplies its own through Da Vinci DTR.
        "questionnaire": f"http://example.org/pa-copilot/Questionnaire/{order_id}",
        "status": "completed" if complete else "in-progress",
        "subject": {"reference": f"Patient/{patient_id}"},
        "authored": order_date,
        "item": [_item(a) for a in answers],
    }


def _item(a: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {"linkId": a["id"], "text": a["question"]}
    if a["status"] == MISSING:
        return item  # left unanswered, never guessed
    item["answer"] = [{
        "valueBoolean": a["status"] == MET,
        "item": [{
            "linkId": f"{a['id']}.evidence",
            "text": "Evidence",
            "answer": [
                {"valueReference": {
                    "reference": e["ref"],
                    "display": e.get("quote") or e["display"],
                }}
                for e in a["evidence"]
            ],
        }],
    }]
    return item
