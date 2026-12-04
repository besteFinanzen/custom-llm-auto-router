"""Owner password, browser sessions and cookie helpers.

The tracker keeps two independent credential paths:

* **API tokens** (``Authorization: Bearer``/``Basic`` and ``X-API-Key``) for the
  router, hooks, editors and scripts.  These are unchanged.
* **Browser sessions** for a human: one owner password, hashed with scrypt
  (stdlib only), exchanged for a random session token that is stored hashed in
  PostgreSQL and sent as an HttpOnly cookie.

Only one owner account exists.  That is deliberate: the product is a personal
tracker, so there is no user table, no roles and no invitation flow.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from typing import Any

SESSION_COOKIE = "niktrack_session"
#: ``__Host-`` scoped cookie used when the deployment is served over HTTPS.
#: It cannot be set with a Domain attribute and must be Secure + Path=/, which
#: browsers enforce, so a subdomain cannot shadow it.
HOST_SESSION_COOKIE = "__Host-" + SESSION_COOKIE
SESSION_DAYS = 30


def secure_cookie_name(secure: bool) -> str:
    """The cookie name to use, preferring the ``__Host-`` prefix over HTTPS."""
    return HOST_SESSION_COOKIE if secure else SESSION_COOKIE

# scrypt parameters.  memory use is 128 * N * r bytes (16 MiB here), which is
# fine on the small hosts this runs on and still expensive to brute force.
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_LEN = 32


def hash_password(password: str) -> str:
    """Return a self-describing scrypt hash: ``scrypt$n$r$p$salt$digest``."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N,
                            r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_LEN)
    return "$".join(("scrypt", str(_SCRYPT_N), str(_SCRYPT_R), str(_SCRYPT_P),
                     _b64(salt), _b64(digest)))


def verify_password(password: str, encoded: str | None) -> bool:
    if not password or not encoded:
        return False
    try:
        scheme, n, r, p, salt, digest = encoded.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=_unb64(salt),
                                n=int(n), r=int(r), p=int(p), dklen=len(expected))
    except (ValueError, TypeError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


def password_problem(password: str) -> str | None:
    """Human-readable reason a password is too weak, or ``None``."""
    if len(password) < 10:
        return "use at least 10 characters"
    if password.lower() in {"password12", "1234567890", "qwertyuiop"}:
        return "that password is too common"
    return None


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def session_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mask_token(token: str) -> str:
    return token[:11] + "…" if len(token) > 12 else "…"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def is_secure_request(scheme: str, forwarded_proto: str | None) -> bool:
    proto = (forwarded_proto or "").split(",")[0].strip().lower()
    return scheme == "https" or proto == "https"


def session_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Public representation of a web session (never includes the hash)."""
    return {
        "id": str(row.get("id")),
        "created_at": row.get("created_at"),
        "last_seen_at": row.get("last_seen_at"),
        "expires_at": row.get("expires_at"),
        "user_agent": row.get("user_agent"),
        "ip": row.get("ip"),
        "current": False,
    }
