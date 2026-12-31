"""A small demo insurer that can say no.

    python -m demo.insurer          # http://127.0.0.1:9016/fhir

HL7's reference insurer approves everything, so denials and appeals need something else to
practise on. This one speaks the same API, with the same sign-in, but its decisions are
SCRIPTED for the demo. They are not a real policy and not a measure of request quality.
"""

from __future__ import annotations

import json
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt

PORT = 9016
PAS = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition"
PHYSICAL_THERAPY = "91251008"


def decide(bundle: dict[str, Any]) -> tuple[str, str | None]:
    """Return a review action (A1 approved, A3 denied, A4 pending) and a reason."""
    resources = [e["resource"] for e in bundle["entry"]]
    code = resources[0]["item"][0]["productOrService"]["coding"][0]["code"]
    if code == "27447":
        return "A3", "Conservative treatment lasting at least 3 months was not documented"
    if code == "72148":
        therapy = any(
            c.get("code") == PHYSICAL_THERAPY
            for r in resources if r["resourceType"] == "Procedure"
            for c in r["code"]["coding"]
        )
        if not therapy:
            return "A3", "No physical therapy in the last 12 months was documented"
    if code == "E2103":
        return "A4", None  # pending first, approved when asked again
    return "A1", None


class DemoInsurer:
    def __init__(self, base_url: str = f"http://127.0.0.1:{PORT}/fhir") -> None:
        self.base_url = base_url
        self.keys: dict[str, dict] = {}
        self.tokens: set[str] = set()
        self.claims: dict[str, dict] = {}
        self.decisions: dict[str, tuple[str, str | None]] = {}

    def handle(
        self, method: str, path: str, params: dict[str, str], token: str, body: bytes
    ) -> tuple[int, dict]:
        route = (method, path)
        if route == ("GET", "/metadata"):
            return 200, {"resourceType": "CapabilityStatement", "status": "active"}
        if route == ("POST", "/auth/register"):
            client = str(uuid.uuid4())
            self.keys[client] = json.loads(body)["jwks"]["keys"][0]
            return 200, {"client_id": client}
        if route == ("POST", "/auth/token"):
            return self._sign_in(body)
        if token not in self.tokens:
            return 401, {"error": "sign in first"}

        if route == ("POST", "/Claim/$submit"):
            bundle = json.loads(body)
            claim_id = str(uuid.uuid4())
            self.claims[claim_id] = bundle
            self.decisions[claim_id] = decide(bundle)
            return 201, self._response(claim_id)
        if route == ("GET", "/Claim"):
            return 200, {"resourceType": "Bundle", "type": "searchset", "entry": [
                {"resource": {**b["entry"][0]["resource"], "id": claim_id}}
                for claim_id, b in self.claims.items()
                if _member(b) == params.get("patient.identifier")
            ]}
        if route == ("GET", "/ClaimResponse"):
            claim_id = params.get("identifier", "")
            bundle = self.claims.get(claim_id)
            if bundle is None or _member(bundle) != params.get("patient.identifier"):
                return 404, {"error": "no such request"}
            if self.decisions[claim_id][0] == "A4":
                self.decisions[claim_id] = ("A1", None)
            return 200, self._response(claim_id)
        return 404, {"error": "not found"}

    def _sign_in(self, body: bytes) -> tuple[int, dict]:
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        try:
            assertion = form["client_assertion"]
            client = jwt.decode(assertion, options={"verify_signature": False})["iss"]
            jwt.decode(
                assertion, jwt.PyJWK(self.keys[client]).key, algorithms=["RS384"],
                audience=f"{self.base_url}/auth/token",
            )
        except (KeyError, jwt.PyJWTError):
            return 400, {"error": "invalid_client"}
        token = uuid.uuid4().hex
        self.tokens.add(token)
        return 200, {"access_token": token, "token_type": "bearer", "expires_in": 300}

    def _response(self, claim_id: str) -> dict[str, Any]:
        action, reason = self.decisions[claim_id]
        review = [{
            "url": f"{PAS}/extension-reviewActionCode",
            "valueCodeableConcept": {"coding": [
                {"system": "https://codesystem.x12.org/005010/306", "code": action}
            ]},
        }]
        item: dict[str, Any] = {"itemSequence": 1, "adjudication": [{
            "category": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/adjudication",
                "code": "submitted",
            }]},
            "extension": [{"url": f"{PAS}/extension-reviewAction", "extension": review}],
        }]}
        if action == "A1":
            item["extension"] = [{
                "url": f"{PAS}/extension-authorizationNumber",
                "valueString": f"DEMO-{claim_id[:8].upper()}",
            }]
        response = {
            "resourceType": "ClaimResponse", "id": claim_id, "status": "active",
            "use": "preauthorization",
            "outcome": "queued" if action == "A4" else "complete",
            "item": [item],
        }
        if reason:
            response["processNote"] = [{"number": 1, "text": reason}]
        return {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": response}]}


def _member(bundle: dict[str, Any]) -> str:
    return next(
        e["resource"]["identifier"][0]["value"] for e in bundle["entry"]
        if e["resource"]["resourceType"] == "Patient"
    )


def make_server(insurer: DemoInsurer, port: int = PORT) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            url = urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            params = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                status, reply = insurer.handle(
                    self.command, url.path.removeprefix("/fhir"), params, token, body
                )
            except (KeyError, IndexError, StopIteration, ValueError):
                status, reply = 400, {"error": "request could not be read"}
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/fhir+json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _reply

        def log_message(self, *args: object) -> None:
            print(f"{self.command} {urlsplit(self.path).path}", flush=True)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    print(f"Demo insurer at http://127.0.0.1:{PORT}/fhir (scripted decisions). Ctrl+C stops it.",
          flush=True)
    try:
        make_server(DemoInsurer()).serve_forever()
    except KeyboardInterrupt:
        pass
