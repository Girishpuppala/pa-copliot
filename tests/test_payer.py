"""Sign-in tests against a stand-in that checks tokens the way the reference server does."""

import json
import time
from urllib.parse import parse_qs

import httpx
import jwt
import pytest

from fhir.payer import PayerClient, PayerError

BASE = "http://localhost:9015/fhir"


class FakePayer:
    def __init__(self, expires_in=300):
        self.keys, self.tokens, self.calls, self.expires_in = {}, set(), [], expires_in

    def __call__(self, request):
        path = request.url.path.removeprefix("/fhir")
        self.calls.append(path)
        if path == "/auth/register":
            body = json.loads(request.content)
            self.keys["client-1"] = body["jwks"]["keys"][0]
            return httpx.Response(200, text='{ client_id: "client-1" }')
        if path == "/auth/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            token = form["client_assertion"]
            client = jwt.decode(token, options={"verify_signature": False})["iss"]
            key = self.keys[client]
            assert jwt.get_unverified_header(token)["kid"] == key["kid"]
            claims = jwt.decode(token, jwt.PyJWK(key).key, algorithms=["RS384"],
                                audience=f"{BASE}/auth/token")
            assert claims["sub"] == client
            assert claims["exp"] - time.time() <= 300
            assert form["grant_type"] == "client_credentials"
            self.tokens.add(f"token-{len(self.tokens)}")
            return httpx.Response(200, json={
                "access_token": f"token-{len(self.tokens) - 1}", "expires_in": self.expires_in,
            })
        sent = request.headers.get("Authorization", "").removeprefix("Bearer ")
        return httpx.Response(201 if sent in self.tokens else 401, json={})


def client(fake):
    return PayerClient(BASE, transport=httpx.MockTransport(fake))


def test_signs_in_once_and_reuses_the_token():
    fake = FakePayer()
    with client(fake) as payer:
        assert payer.submit({}).status_code == 201
        assert payer.submit({}).status_code == 201
    assert fake.calls == ["/auth/register", "/auth/token", "/Claim/$submit", "/Claim/$submit"]


def test_expired_token_is_renewed_without_registering_again():
    fake = FakePayer(expires_in=0)
    with client(fake) as payer:
        payer.submit({})
        payer.submit({})
    assert fake.calls.count("/auth/register") == 1
    assert fake.calls.count("/auth/token") == 2


def test_failed_sign_in_is_reported_clearly():
    def refuse(request):
        return httpx.Response(400, json={"error": "invalid_request"})

    with client(refuse) as payer, pytest.raises(PayerError, match="registration failed"):
        payer.submit({})
