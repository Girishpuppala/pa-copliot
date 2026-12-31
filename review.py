"""Review saved requests.

    python review.py list
    python review.py show ID
    python review.py approve ID --by "Your Name" --confirm ahi
    python review.py reject ID --by "Your Name" --reason "Wrong patient"
    python review.py update ID      # ask the insurer for news, or send again after a failure

If the insurer says no:

    python review.py appeal ID --file CHART        # draft an appeal (needs ANTHROPIC_API_KEY)
    python review.py approve-appeal ID --by "Your Name"
    python review.py reject-appeal ID --by "Your Name" --reason "Too vague"

Approving sends the request to the insurer. Use --save with show to see exactly what is sent.
"""

import argparse
import json
import os
from pathlib import Path

from agent.review import (
    APPEAL_WAITING, NOT_SENT, WAITING, WITH_INSURER, ReviewError, needs_confirmation,
    open_requests,
)
from agent.notes import ClaudeReader
from agent.show import show, show_answer, show_appeal
from fhir.payer import PayerClient
from fhir.source import add_chart_options, open_chart

LETTERS = Path("data/letters")


def report(request_id: str, state: dict) -> None:
    if "problem" in state:
        print(f"Could not finish: {state['problem']}")
    if "insurer_answer" in state:
        show_answer(state["insurer_answer"])
    if state["review"] == NOT_SENT:
        print(f"Your approval is saved. To send again: python review.py update {request_id}")
    elif state["review"] == WITH_INSURER:
        print(f"To ask for news: python review.py update {request_id}")
    elif state["review"] == "approved":
        print("Nothing was sent: this request does not use the FHIR prior-auth route.")
    elif state["review"] in ("insurer_denied", "insurer_partly_approved"):
        print(f"To draft an appeal: python review.py appeal {request_id} --file CHART")


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    p = commands.add_parser("show")
    p.add_argument("id")
    p.add_argument("--save", type=Path, help="write the request for the insurer to this file")
    commands.add_parser("update").add_argument("id")
    for name in ("approve", "reject"):
        p = commands.add_parser(name)
        p.add_argument("id")
        p.add_argument("--by", required=True, help="reviewer name")
        p.add_argument("--reason", default="")
        if name == "approve":
            p.add_argument("--confirm", nargs="*", default=[], metavar="ANSWER",
                           help="flagged answers whose evidence you checked")
    p = commands.add_parser("appeal")
    p.add_argument("id")
    add_chart_options(p)
    for name in ("approve-appeal", "reject-appeal"):
        p = commands.add_parser(name)
        p.add_argument("id")
        p.add_argument("--by", required=True, help="reviewer name")
        p.add_argument("--reason", default="")
    parser.add_argument(
        "--payer", default=os.environ.get("PA_PAYER", "http://localhost:9015/fhir"),
        help="insurer address; PA_PAYER sets the default",
    )
    args = parser.parse_args()

    load_chart = reader = None
    if args.command == "appeal":
        load_chart, reader = open_chart(args)[1], ClaudeReader()
    with (
        PayerClient(args.payer) as payer,
        open_requests(load_chart=load_chart, reader=reader, payer=payer) as requests,
    ):
        try:
            if args.command == "list":
                saved = requests.all()
                for request_id, s in saved.items():
                    print(f"{request_id}  {s['order_id']:18}{s['outcome']:20}{s['review']}")
                if not saved:
                    print("No requests yet. Create one with check_order.py.")
            elif args.command == "show":
                state = requests.get(args.id)
                show(state)
                print(f"\nReview: {state['review']}")
                if state["review"] == WAITING and (ids := needs_confirmation(state)):
                    print(f"To approve, check the evidence and add: --confirm {' '.join(ids)}")
                if args.save:
                    if "insurer_request" not in state:
                        raise ReviewError("this request has nothing to send to the insurer")
                    args.save.write_text(
                        json.dumps(state["insurer_request"], indent=2), encoding="utf-8"
                    )
                    print(f"Saved the insurer request to {args.save}")
            elif args.command == "update":
                report(args.id, requests.update(args.id))
            elif args.command == "appeal":
                state = requests.draft_appeal(args.id)
                show_appeal(state["appeal"])
                if state["review"] == APPEAL_WAITING:
                    print(f"\nIf every sentence is true: python review.py approve-appeal {args.id}"
                          ' --by "Your Name"')
                else:
                    print("\nNo letter was written.")
            elif args.command in ("approve-appeal", "reject-appeal"):
                action = "approved" if args.command == "approve-appeal" else "rejected"
                state = requests.decide_appeal(args.id, action, args.by, args.reason)
                if action == "rejected":
                    print(f"Draft rejected. To try again, run the appeal command for {args.id}.")
                else:
                    show_appeal(state["appeal"])
                    LETTERS.mkdir(parents=True, exist_ok=True)
                    letter = LETTERS / f"{args.id}.txt"
                    letter.write_text(state["appeal"]["letter"], encoding="utf-8")
                    print(f"Saved to {letter}. Sending it is up to you.")
            else:
                action = {"approve": "approved", "reject": "rejected"}[args.command]
                state = requests.decide(
                    args.id, action, args.by, args.reason, getattr(args, "confirm", ())
                )
                print(f"Request {args.id} {action} by {state['decision']['by']}.")
                report(args.id, state)
        except ReviewError as error:
            raise SystemExit(f"Not done: {error}")


if __name__ == "__main__":
    main()
