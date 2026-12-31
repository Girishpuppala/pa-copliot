"""Send HL7's own example prior-auth request to the stand-in insurer and print the reply.

    python -m scripts.submit_sample

Read the saved request and response side by side to see what each part means.
"""

import argparse
import json
from pathlib import Path

import httpx

from fhir.payer import PayerClient, PayerError

EXAMPLE = (
    "https://hl7.org/fhir/us/davinci-pas/en/"
    "Bundle-MedicalServicesAuthorizationBundleExample.json"
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--payer", default="http://localhost:9015/fhir")
    args = parser.parse_args()
    out = Path("data/sample")
    out.mkdir(parents=True, exist_ok=True)

    with PayerClient(args.payer) as payer:
        try:
            print(f"Waiting for the insurer at {args.payer} ...", flush=True)
            payer.wait_until_ready()
            example = httpx.get(EXAMPLE, follow_redirects=True, timeout=30)
            example.raise_for_status()
            request = example.json()
            (out / "request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
            print("Sending:", ", ".join(e["resource"]["resourceType"] for e in request["entry"]))
            response = payer.submit(request)
        except PayerError as error:
            raise SystemExit(f"Not sent: {error}\nLogs: docker compose logs --tail 40 payer")

    (out / "response.json").write_text(response.text, encoding="utf-8")
    print(f"HTTP {response.status_code}; full reply saved to {out / 'response.json'}")
    print(response.text[:1500])


if __name__ == "__main__":
    main()
