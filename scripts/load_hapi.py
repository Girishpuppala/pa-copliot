"""Load the generated patients into HAPI. Safe to run again.

    python -m scripts.load_hapi
"""

import argparse
from pathlib import Path

from fhir.bundles import normalize_bundle, patient_files, read_json
from fhir.client import FhirClient


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", type=Path, default=Path("data/synthea/fhir"))
    parser.add_argument("--server", default="http://localhost:8080/fhir")
    args = parser.parse_args()

    files = patient_files(args.folder)
    if not files:
        raise SystemExit(f"No patients in {args.folder}. Run scripts/generate_patients.sh first.")

    with FhirClient(args.server) as client:
        print("Waiting for the FHIR server...")
        client.wait_until_ready()
        for n, path in enumerate(files, 1):
            client.load(normalize_bundle(read_json(path)))
            print(f"\rLoaded {n}/{len(files)}", end="", flush=True)
    print()


if __name__ == "__main__":
    main()
