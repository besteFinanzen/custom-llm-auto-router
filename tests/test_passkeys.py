"""Passkey registration and sign-in over the Worktracker HTTP API.

The browser ceremony is simulated with real P-256 keys and hand-built
WebAuthn payloads, so the production verifier (``webauthn``) does the same
checks it would in a browser.  These tests need PostgreSQL because challenges
and credentials are stored as rows.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import struct

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url

import worktracker.api as api_module
from tests.test_worktracker_postgres import Client
from worktracker.app import create_tracker_app

pytestmark = pytest.mark.postgres

pytest_plugins = ["tests.test_worktracker_postgres"]

ADMIN = {"authorization": "Bearer admin"}
RP_ID = "tracker"
ORIGIN = "http://tracker"


@pytest.fixture(autouse=True)
def _reset_failed_logins():
    api_module._FAILED_LOGINS.clear()
    yield
    api_module._FAILED_LOGINS.clear()


@pytest.fixture
def passkey_api(store, tmp_path):
    settings = dataclasses.replace(store.settings)
    app = create_tracker_app(settings, store, config_dir=tmp_path, state_dir=tmp_path)
    return store, Client(app)


def _b64(value: bytes) -> str:
    return bytes_to_base64url(value)


def _client_data(kind: str, challenge: str, origin: str = ORIGIN) -> bytes:
    return json.dumps({
        "type": kind,
        "challenge": challenge,
        "origin": origin,
        "crossOrigin": False,
    }).encode()


def _auth_data(rp_id: str, flags: int, sign_count: int,
               attested: bytes = b"") -> bytes:
    return (hashlib.sha256(rp_id.encode()).digest()
            + bytes([flags]) + struct.pack(">I", sign_count) + attested)


def _registration(credential_id: bytes, challenge: str, key: ec.EllipticCurvePrivateKey,
                  origin: str = ORIGIN) -> dict:
    numbers = key.public_key().public_numbers()
    cose = cbor2.dumps({
        1: 2, 3: -7, -1: 1,
        -2: numbers.x.to_bytes(32, "big"),
        -3: numbers.y.to_bytes(32, "big"),
    })
    attested = b"\x00" * 16 + struct.pack(">H", len(credential_id)) + credential_id + cose
    attestation = cbor2.dumps({
        "fmt": "none", "attStmt": {},
        "authData": _auth_data(RP_ID, 0x45, 0, attested),
    })
    return {
        "id": _b64(credential_id),
        "rawId": _b64(credential_id),
        "type": "public-key",
        "authenticatorAttachment": "platform",
        "response": {
            "clientDataJSON": _b64(_client_data("webauthn.create", challenge, origin)),
            "attestationObject": _b64(attestation),
            "transports": ["internal"],
        },
    }


def _assertion(credential_id: bytes, challenge: str,
               key: ec.EllipticCurvePrivateKey, sign_count: int = 1,
               origin: str = ORIGIN) -> dict:
    auth_data = _auth_data(RP_ID, 0x05, sign_count)
    client_data = _client_data("webauthn.get", challenge, origin)
    signature = key.sign(auth_data + hashlib.sha256(client_data).digest(),
                         ec.ECDSA(hashes.SHA256()))
    return {
        "id": _b64(credential_id),
        "rawId": _b64(credential_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": _b64(client_data),
            "authenticatorData": _b64(auth_data),
            "signature": _b64(signature),
            "userHandle": _b64(b"niktrack-owner"),
        },
    }


def _register(client, key: ec.EllipticCurvePrivateKey, label: str = "Laptop",
              origin: str = ORIGIN, credential_id: bytes | None = None):
    credential_id = credential_id or b"credential-1"
    started = client.post("/worktracker/api/auth/passkeys/register/options", headers=ADMIN)
    assert started.status_code == 200, started.text
    body = started.json()
    options = body["options"]
    assert options["rp"]["id"] == RP_ID
    assert options["challenge"]
    assert options["user"]["id"]
    response = client.post("/worktracker/api/auth/passkeys/register/verify",
                           headers=ADMIN, json={
                               "challenge_id": body["challenge_id"],
                               "label": label,
                               "credential": _registration(
                                   credential_id, options["challenge"], key, origin),
                           })
    return response, options


def test_passkey_registration_and_login_round_trip(passkey_api):
    store, client = passkey_api
    key = ec.generate_private_key(ec.SECP256R1())
    credential_id = b"credential-round-trip"

    # Administrative endpoints are closed to anonymous callers.
    assert client.get("/worktracker/api/auth/passkeys").status_code == 401
    assert client.post("/worktracker/api/auth/passkeys/register/options").status_code == 401
    assert client.delete("/worktracker/api/auth/passkeys/anything").status_code == 401

    # Sign-in options need at least one registered passkey.
    assert client.post("/worktracker/api/auth/passkeys/login/options").status_code == 409

    response, options = _register(client, key, "Pixel", credential_id=credential_id)
    assert response.status_code == 200, response.text
    registered = response.json()["passkey"]
    assert registered["label"] == "Pixel"
    assert registered["transports"] == "internal"
    assert "credential_id" not in registered
    assert "public_key" not in registered

    listed = client.get("/worktracker/api/auth/passkeys", headers=ADMIN)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["passkeys"]] == [registered["id"]]
    assert "public_key" not in listed.text and "credential_id" not in listed.text

    status = client.get("/worktracker/api/auth/status").json()
    assert status["passkeys"] is True
    assert status["passkey_count"] == 1

    # A different device can be added as a second passkey.
    second, _ = _register(client, ec.generate_private_key(ec.SECP256R1()),
                          "Tablet", credential_id=b"credential-second")
    assert second.status_code == 200, second.text
    assert len(client.get("/worktracker/api/auth/passkeys",
                          headers=ADMIN).json()["passkeys"]) == 2

    # Sign in with the assertion and use the resulting owner session.
    started = client.post("/worktracker/api/auth/passkeys/login/options")
    assert started.status_code == 200, started.text
    login = started.json()
    signed = client.post("/worktracker/api/auth/passkeys/login/verify", json={
        "challenge_id": login["challenge_id"],
        "remember": True,
        "credential": _assertion(credential_id, login["options"]["challenge"], key),
    })
    assert signed.status_code == 200, signed.text
    assert signed.json()["authenticated"] is True
    assert "niktrack_session" in signed.cookies
    whoami = client.get("/worktracker/api/whoami", cookies=signed.cookies)
    assert whoami.status_code == 200 and whoami.json()["scope"] == "admin"

    # Challenges are single-use even when the assertion itself is still valid.
    replay = client.post("/worktracker/api/auth/passkeys/login/verify", json={
        "challenge_id": login["challenge_id"],
        "credential": _assertion(credential_id, login["options"]["challenge"], key,
                                 sign_count=2),
    })
    assert replay.status_code == 400

    # Used passkeys record their sign count and last use.
    rows = store.list_passkeys()
    used = next(row for row in rows if row["label"] == "Pixel")
    assert used["sign_count"] == 1
    assert used["last_used_at"] is not None

    # Deleting a passkey is permanent; an unknown id is a 404.
    assert client.delete(f"/worktracker/api/auth/passkeys/{registered['id']}",
                         headers=ADMIN).status_code == 200
    assert client.delete(f"/worktracker/api/auth/passkeys/{registered['id']}",
                         headers=ADMIN).status_code == 404
    assert len(client.get("/worktracker/api/auth/passkeys",
                          headers=ADMIN).json()["passkeys"]) == 1


def test_passkey_registration_rejects_wrong_origin_and_expired_challenge(passkey_api):
    store, client = passkey_api
    key = ec.generate_private_key(ec.SECP256R1())

    # The browser's origin must match the relying party.
    started = client.post("/worktracker/api/auth/passkeys/register/options",
                          headers=ADMIN).json()
    wrong = client.post("/worktracker/api/auth/passkeys/register/verify", headers=ADMIN,
                        json={
                            "challenge_id": started["challenge_id"],
                            "credential": _registration(
                                b"wrong-origin", started["options"]["challenge"], key,
                                origin="https://evil.example"),
                        })
    assert wrong.status_code == 400

    # Unknown challenge ids cannot be replayed into a registration.
    missing = client.post("/worktracker/api/auth/passkeys/register/verify", headers=ADMIN,
                          json={"challenge_id": "not-a-uuid",
                                "credential": _registration(
                                    b"missing", started["options"]["challenge"], key)})
    assert missing.status_code == 400

    # An expired challenge is deleted before verification.
    expired = client.post("/worktracker/api/auth/passkeys/register/options",
                          headers=ADMIN).json()
    store._execute(
        "UPDATE tracker_passkey_challenges SET expires_at = now() - interval '1 second' "
        "WHERE id = %s", (expired["challenge_id"],))
    late = client.post("/worktracker/api/auth/passkeys/register/verify", headers=ADMIN,
                       json={
                           "challenge_id": expired["challenge_id"],
                           "credential": _registration(
                               b"expired", expired["options"]["challenge"], key),
                       })
    assert late.status_code == 400


def test_passkey_login_rejects_unknown_credential_and_bad_signature(passkey_api):
    store, client = passkey_api
    key = ec.generate_private_key(ec.SECP256R1())
    response, _ = _register(client, key, credential_id=b"known-credential")
    assert response.status_code == 200

    unknown = client.post("/worktracker/api/auth/passkeys/login/options").json()
    rejected = client.post("/worktracker/api/auth/passkeys/login/verify", json={
        "challenge_id": unknown["challenge_id"],
        "credential": _assertion(b"not-registered", unknown["options"]["challenge"], key),
    })
    assert rejected.status_code == 401

    # A valid credential id with a signature from another key is refused.
    started = client.post("/worktracker/api/auth/passkeys/login/options").json()
    other = ec.generate_private_key(ec.SECP256R1())
    forged = client.post("/worktracker/api/auth/passkeys/login/verify", json={
        "challenge_id": started["challenge_id"],
        "credential": _assertion(b"known-credential", started["options"]["challenge"], other),
    })
    assert forged.status_code == 401
    assert store.list_passkeys()[0]["last_used_at"] is None
