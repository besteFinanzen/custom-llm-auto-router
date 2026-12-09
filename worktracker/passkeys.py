"""WebAuthn passkey ceremonies for the single owner account.

The tracker has exactly one owner, so there is no user table to key passkeys
against.  A passkey is a second way to prove "this is the owner": the browser
signs a server challenge with a private key held by the device, and the server
checks that signature with the public key stored at registration time.

Only the public half is ever stored.  Challenges are one-shot rows in
PostgreSQL so the options and verify requests can be served by different
workers without a shared in-memory cache.
"""
from __future__ import annotations

from typing import Any

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import (
    base64url_to_bytes,
    bytes_to_base64url,
    options_to_json_dict,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

RP_NAME = "NikTrack"
OWNER_USER_ID = b"niktrack-owner"
OWNER_USER_NAME = "owner"
TIMEOUT_MS = 60_000
CHALLENGE_TTL_S = 5 * 60


class PasskeyError(ValueError):
    """Invalid or unverifiable passkey input; the API turns this into HTTP 400."""


def registration_options(rp_id: str, existing: list[dict[str, Any]]) -> tuple[bytes, dict[str, Any]]:
    """Creation options for a new passkey, plus the raw challenge to store."""
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name=RP_NAME,
        user_id=OWNER_USER_ID,
        user_name=OWNER_USER_NAME,
        user_display_name="NikTrack owner",
        timeout=TIMEOUT_MS,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(item["credential_id"]))
            for item in existing
            if item.get("credential_id")
        ],
    )
    return options.challenge, options_to_json_dict(options)


def authentication_options(rp_id: str,
                            existing: list[dict[str, Any]]) -> tuple[bytes, dict[str, Any]]:
    """Request options for a passkey sign-in, plus the raw challenge to store."""
    options = generate_authentication_options(
        rp_id=rp_id,
        timeout=TIMEOUT_MS,
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(item["credential_id"]))
            for item in existing
            if item.get("credential_id")
        ],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return options.challenge, options_to_json_dict(options)


def verify_registration(credential: Any, challenge: bytes, rp_id: str,
                        origins: list[str]):
    """Verify a browser registration response and return the verified record."""
    try:
        return verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origins,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
        raise PasskeyError(f"passkey registration failed: {exc}") from exc


def verify_authentication(credential: Any, challenge: bytes, rp_id: str,
                          origins: list[str], public_key: str, sign_count: int):
    """Verify a browser assertion against the stored public key."""
    try:
        return verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origins,
            credential_public_key=base64url_to_bytes(public_key),
            credential_current_sign_count=sign_count,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
        raise PasskeyError(f"passkey sign-in failed: {exc}") from exc


def encode_challenge(challenge: bytes) -> str:
    return bytes_to_base64url(challenge)


def decode_challenge(value: str) -> bytes:
    try:
        return base64url_to_bytes(value)
    except Exception as exc:
        raise PasskeyError("the passkey challenge is invalid") from exc


def registration_record(verified: Any, transports: list[str]) -> dict[str, Any]:
    """The storable public half of a verified registration."""
    fmt = getattr(verified.fmt, "value", verified.fmt)
    device_type = getattr(verified.credential_device_type, "value",
                          verified.credential_device_type)
    return {
        "credential_id": bytes_to_base64url(verified.credential_id),
        "public_key": bytes_to_base64url(verified.credential_public_key),
        "sign_count": int(verified.sign_count),
        "aaguid": str(verified.aaguid or ""),
        "fmt": str(fmt or ""),
        "device_type": str(device_type or ""),
        "backed_up": bool(verified.credential_backed_up),
        "user_verified": bool(verified.user_verified),
        "transports": ",".join(sorted({str(item) for item in transports if item})),
    }


def credential_transports(credential: Any) -> list[str]:
    """Transports the browser reported for a fresh registration."""
    if not isinstance(credential, dict):
        return []
    response = credential.get("response")
    if not isinstance(response, dict):
        return []
    transports = response.get("transports")
    return [str(item) for item in transports] if isinstance(transports, list) else []
