"""Print a request for a person to read."""

from typing import Any

from agent.coverage import load_rules


def show(state: dict[str, Any]) -> None:
    order = load_rules()[state["order_id"]]
    print(f"{order['name']} ({order['system']} {order['code']})")
    print(f"Patient {state['patient_id']}, ordered {state['order_date']}")
    print(f"Outcome: {state['outcome']}")
    if order.get("channel") == "pharmacy":
        print("Route:   pharmacy prior auth (drugs are outside CMS-0057-F and FHIR PAS)")
    for a in state["answers"]:
        print(f"\n[{a['status']}] {a['id']}: {a['question']}\n    {a['detail']}")
        for e in a["evidence"]:
            print(f"    cite: {e['ref']}  {e['display']} ({e['date']})")
            if "quote" in e:
                print(f'    quote: "{e["quote"]}"')
        for warning in a["warnings"]:
            print(f"    note: {warning}")
    for r in state["rejected"]:
        print(f"\nRejected an AI answer for {r['id']}: {r['reason']}")
    if state["usage"]:
        print(f"\nTokens: {state['usage']['input_tokens']} in, {state['usage']['output_tokens']} out")
    if "decision" in state:
        d = state["decision"]
        print(f"\n{d['action'].capitalize()} by {d['by']} at {d['at']}")
        if d["reason"]:
            print(f"    reason: {d['reason']}")
        if d["confirmed"]:
            print(f"    confirmed: {', '.join(d['confirmed'])}")
    if "insurer_answer" in state:
        show_answer(state["insurer_answer"])
    if "appeal" in state:
        show_appeal(state["appeal"])


def show_answer(answer: dict[str, Any]) -> None:
    print(f"\nInsurer: {answer['status']} (checked {answer['checked_at']})")
    if answer["authorization_number"]:
        print(f"    authorization number: {answer['authorization_number']}")
    for reason in answer["reasons"]:
        print(f"    reason: {reason}")
    for question in answer["questions"]:
        print(f"    insurer asks: {question}")


def show_appeal(appeal: dict[str, Any]) -> None:
    if "letter" in appeal:
        print(f"\n----- appeal letter -----\n{appeal['letter']}-------------------------")
        return
    print(f"\nAppeal: {appeal['status']}")
    if "problem" in appeal:
        print(f"    {appeal['problem']}")
    for a in appeal["arguments"]:
        print(f"\n    Insurer said: {a['reason']}\n    Draft reply:  {a['text']}")
        for e in a["evidence"]:
            print(f"    cite: {e['ref']}  {e['label']}")
            if e["unlinked"]:
                print("    note: the chart does not say what this was for; check before approving")
    for gap in appeal["gaps"]:
        print(f"\n    Not answered: {gap['reason']}\n    why: {gap['why']}")
