"""Show how every order comes out across all patients who have the matching diagnosis.

Use it to pick the 30 eval cases in Week 3.

    python -m scripts.survey
"""

import argparse
from collections import defaultdict
from datetime import date
from pathlib import Path

from agent.coverage import check_order, load_rules
from fhir.bundles import normalize_bundle, patient_files, read_json
from fhir.chart import build_chart


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", type=Path, default=Path("data/synthea/fhir"))
    parser.add_argument("--date", type=date.fromisoformat, default=date(2026, 12, 1))
    args = parser.parse_args()

    table: dict[tuple[str, str], list[str]] = defaultdict(list)
    for path in patient_files(args.folder):
        chart = build_chart(normalize_bundle(read_json(path)))
        for order_id, order in load_rules().items():
            if not order["requires_pa"]:
                continue
            result = check_order(chart, order_id, args.date)
            if result.answers[0].status == "met":  # has the diagnosis
                table[order_id, result.outcome].append(chart.patient_id)

    for (order_id, outcome), patients in sorted(table.items()):
        print(f"{order_id:18}{outcome:20}{len(patients):3}  e.g. {patients[0]}")


if __name__ == "__main__":
    main()
