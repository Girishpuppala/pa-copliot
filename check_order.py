"""Run the agent on one order for one patient and save it for review.

    python check_order.py knee-replacement --file tests/fixtures/knee-oa-on-naproxen.json --date 2026-12-01
    python check_order.py mri-lumbar --patient <id>          # reads from the HAPI server

Add --notes to let Claude search the notes for missing answers (needs ANTHROPIC_API_KEY).
"""

import argparse
import json
from datetime import date
from pathlib import Path

from agent.coverage import load_rules
from agent.notes import ClaudeReader
from agent.review import WAITING, open_requests
from agent.show import show
from fhir.source import add_chart_options, open_chart


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("order", choices=list(load_rules()))
    add_chart_options(parser)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--notes", action="store_true", help="let Claude read the notes")
    parser.add_argument("--save", type=Path, help="write the FHIR QuestionnaireResponse here")
    args = parser.parse_args()

    patient_id, load_chart = open_chart(args)
    reader = ClaudeReader() if args.notes else None
    with open_requests(load_chart=load_chart, reader=reader) as requests:
        request_id, state = requests.start(patient_id, args.order, args.date.isoformat())

    show(state)
    print(f"\nSaved as request {request_id}")
    if state["review"] == WAITING:
        print(f"Waiting for approval. Next: python review.py show {request_id}")
    if args.save and "questionnaire" in state:
        args.save.write_text(json.dumps(state["questionnaire"], indent=2))
        print(f"\nSaved {args.save}")


if __name__ == "__main__":
    main()
