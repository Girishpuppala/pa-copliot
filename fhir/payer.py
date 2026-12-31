"""Talk to the insurer's prior authorization server.

Sign-in follows SMART Backend Services: register a public key once, then trade a signed,
short-lived JWT for an access token. No password or shared secret is stored anywhere.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

FHIR_JSON = "application/fhir+json"


class PayerError(RuntimeError):
    pass


class PayerClient:
    def __init__(
        self,
        base_url: str = "http://localhost:9015/fhir",
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(timeout=60, transport=transport)
        # A new key each run. The demo insurer forgets its clients when it restarts anyway.
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._key_id = uuid.uuid4().hex
        self._client_id: str | None = None
        self._token: str | None = None
        self._expires = 0.0

    def __enter__(self) -> "PayerClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self._http.close()

    def wait_until_ready(self, seconds: int = 300) -> None:
        """Docker accepts connections before the program inside is ready, so keep asking."""
        deadline = time.monotonic() + seconds
        last = "no answer"
        while time.monotonic() < deadline:
            try:
                response = self._http.get(f"{self.base_url}/metadata", timeout=10)
                if response.is_success:
                    return
                last = f"HTTP {response.status_code}"
            except httpx.TransportError as error:
                last = str(error)
            time.sleep(5)
        raise PayerError(f"the insurer did not start within {seconds} seconds (last result: {last})")

    def submit(self, bundle: dict[str, Any]) -> httpx.Response:
        return self._call("POST", "Claim/$submit", json=bundle)

    def send_request(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Submit a request once, even if an earlier try was cut off after it arrived."""
        claim = bundle["entry"][0]["resource"]
        patient = member_id(bundle)
        if earlier := self._find(claim["identifier"][0], patient):
            return self.get_answer(earlier, patient)
        return _json(self.submit(bundle), "submission")

    def get_answer(self, claim_id: str, patient: str) -> dict[str, Any]:
        """The insurer's latest answer to a request it already has."""
        response = self._call("GET", "ClaimResponse", params={
            "identifier": claim_id, "patient.identifier": patient,
        })
        return _json(response, "status check")

    def _find(self, identifier: dict[str, str], patient: str) -> str | None:
        response = self._call("GET", "Claim", params={"patient.identifier": patient})
        if response.status_code == 404:
            return None
        for entry in _json(response, "duplicate check").get("entry", []):
            claim = entry["resource"]
            if identifier in [
                {"system": i.get("system"), "value": i.get("value")}
                for i in claim.get("identifier", [])
            ]:
                return claim["id"]
        return None

    def _call(self, method: str, path: str, **options: Any) -> httpx.Response:
        headers = {"Accept": FHIR_JSON, "Authorization": f"Bearer {self._access_token()}"}
        if "json" in options:
            headers["Content-Type"] = FHIR_JSON
        return self._send(method, path, headers=headers, **options)

    def _send(self, method: str, path: str, **options: Any) -> httpx.Response:
        try:
            return self._http.request(method, f"{self.base_url}/{path}", **options)
        except httpx.TransportError as error:
            raise PayerError(f"could not reach the insurer: {error}") from error

    def _access_token(self) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        if self._client_id is None:
            self._client_id = self._register()

        url = f"{self.base_url}/auth/token"
        now = int(time.time())
        assertion = jwt.encode(
            {
                "iss": self._client_id, "sub": self._client_id, "aud": url,
                "iat": now, "exp": now + 240, "jti": uuid.uuid4().hex,
            },
            self._key, algorithm="RS384", headers={"kid": self._key_id},
        )
        response = self._send("POST", "auth/token", data={
            "scope": "system/*.read",
            "grant_type": "client_credentials",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
        })
        if response.is_error:
            raise PayerError(f"sign-in failed (HTTP {response.status_code}): {response.text[:300]}")
        reply = response.json()
        self._token = reply["access_token"]
        # Renew a little early, so a token never expires on the way.
        self._expires = time.monotonic() + reply.get("expires_in", 300) - 30
        return self._token

    def _register(self) -> str:
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key()))
        response = self._send("POST", "auth/register", json={
            "jwks": {"keys": [{**public, "kid": self._key_id, "alg": "RS384"}]},
            "organization_name": "PA-Copilot demo clinic",
            "organization_contact": "demo@example.com",
        })
        # The reply is { client_id: "..." }, without quotes around the key, so not valid JSON.
        found = re.search(r'client_id"?\s*:\s*"([^"]+)"', response.text)
        if response.is_error or not found:
            raise PayerError(
                f"registration failed (HTTP {response.status_code}): {response.text[:300]}"
            )
        return found.group(1)


def member_id(bundle: dict[str, Any]) -> str:
    """The patient identifier the insurer looks requests up by."""
    patient = next(
        e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Patient"
    )
    return patient["identifier"][0]["value"]


def _json(response: httpx.Response, what: str) -> dict[str, Any]:
    if response.is_error:
        raise PayerError(f"{what} failed (HTTP {response.status_code}): {response.text[:300]}")
    try:
        return response.json()
    except ValueError:
        raise PayerError(f"{what} returned something that is not JSON") from None
