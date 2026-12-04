"""Encrypted provider-secret storage.

The master key is deliberately kept outside the router state volume. It is read
from a Docker/systemd secret, a conventional root-owned file, or an explicit
path. Values at rest are AES-256-GCM envelopes; there is no plaintext fallback.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import tempfile
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MASTER_KEY_BYTES = 32
ENVELOPE_VERSION = 1
ENVELOPE_ALG = "A256GCM"
_HKDF_SALT = b"llm-auto-router/provider-secrets/v1"
_HKDF_INFO = b"aes-256-gcm"
_AAD_PREFIX = b"llm-auto-router/provider-secret/v1\0"
_DEFAULT_PATHS = (
    pathlib.Path("/run/secrets/router_master_key"),
    pathlib.Path("/etc/llm-auto-router/master.key"),
)


class SecretError(RuntimeError):
    """Base class for secret handling failures."""


class MasterKeyMissing(SecretError):
    """No master key is configured."""


class SecretDecryptError(SecretError):
    """An envelope cannot be decrypted with the current master key."""


class SecretMismatch(SecretDecryptError):
    """The envelope is bound to a different provider or base URL."""


def _decode_key(raw: bytes) -> bytes:
    raw = raw.strip()
    if len(raw) == MASTER_KEY_BYTES:
        return raw
    for decoder in (base64.b64decode, bytes.fromhex):
        try:
            value = decoder(raw.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            continue
        if len(value) == MASTER_KEY_BYTES:
            return value
    raise SecretError("master key must be 32 raw bytes, base64, or hex")


def read_master_key(path: pathlib.Path) -> bytes:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SecretError(f"cannot read master key at {path}: {exc}") from exc
    return _decode_key(raw)


def master_key_paths(explicit: str | os.PathLike[str] | None = None) -> list[pathlib.Path]:
    paths: list[pathlib.Path] = []
    if explicit:
        paths.append(pathlib.Path(explicit))
    env_path = os.environ.get("ROUTER_MASTER_KEY_FILE")
    if env_path:
        paths.append(pathlib.Path(env_path))
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if credentials:
        paths.append(pathlib.Path(credentials) / "router_master_key")
    paths.extend(_DEFAULT_PATHS)
    return paths


def load_master_key(
    explicit: str | os.PathLike[str] | None = None,
) -> tuple[bytes, pathlib.Path] | None:
    """Return the first readable master key and its path, or None."""
    for path in master_key_paths(explicit):
        if path.is_file():
            return read_master_key(path), path
    return None


def generate_master_key() -> bytes:
    return os.urandom(MASTER_KEY_BYTES)


def write_master_key(path: pathlib.Path, key: bytes, *, mode: int = 0o400) -> None:
    if len(key) != MASTER_KEY_BYTES:
        raise SecretError("master key must be 32 bytes")
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".master-", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(base64.b64encode(key) + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, mode)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:12]


def origin_of(base_url: str) -> str:
    parts = urlsplit(base_url.strip())
    if not parts.scheme or not parts.hostname:
        raise SecretError("provider base_url must be an absolute URL")
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    port = parts.port
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def _derive(master_key: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(master_key)


def _aad(provider_id: str, base_url: str) -> bytes:
    return _AAD_PREFIX + provider_id.encode() + b"\0" + origin_of(base_url).encode()


@dataclass(frozen=True)
class SecretBox:
    master_key: bytes

    def __post_init__(self) -> None:
        if not self.master_key:
            raise MasterKeyMissing("master key is not configured")
        if len(self.master_key) != MASTER_KEY_BYTES:
            raise SecretError("master key must be 32 bytes")

    def encrypt(self, plaintext: str, *, provider_id: str, base_url: str) -> dict[str, Any]:
        if not plaintext:
            raise SecretError("secret must not be empty")
        nonce = os.urandom(12)
        ciphertext = AESGCM(_derive(self.master_key)).encrypt(
            nonce, plaintext.encode(), _aad(provider_id, base_url)
        )
        return {
            "v": ENVELOPE_VERSION,
            "alg": ENVELOPE_ALG,
            "provider": provider_id,
            "origin": origin_of(base_url),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ciphertext).decode("ascii"),
        }

    def decrypt(self, envelope: dict[str, Any], *, provider_id: str, base_url: str) -> str:
        if envelope.get("v") != ENVELOPE_VERSION or envelope.get("alg") != ENVELOPE_ALG:
            raise SecretDecryptError("unsupported secret envelope")
        if envelope.get("provider") != provider_id:
            raise SecretMismatch("secret is bound to a different provider")
        if envelope.get("origin") != origin_of(base_url):
            raise SecretMismatch("secret is bound to a different provider origin")
        try:
            nonce = base64.b64decode(envelope["nonce"])
            ciphertext = base64.b64decode(envelope["ct"])
            plaintext = AESGCM(_derive(self.master_key)).decrypt(
                nonce, ciphertext, _aad(provider_id, base_url)
            )
        except Exception as exc:
            raise SecretDecryptError("provider secret could not be decrypted") from exc
        return plaintext.decode()


class SecretStore:
    """Atomic JSON envelope store with 0600 permissions."""

    def __init__(self, path: pathlib.Path | str):
        self.path = pathlib.Path(path)
        self.lock = threading.Lock()

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise SecretError("provider secret store is unreadable") from exc
        if not isinstance(data, dict) or data.get("v") != 1:
            raise SecretError("unsupported provider secret store")
        secrets = data.get("secrets")
        if not isinstance(secrets, dict):
            raise SecretError("unsupported provider secret store")
        return secrets

    def _write(self, secrets: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {"v": 1, "secrets": secrets}
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".secrets-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def set(self, provider_id: str, envelope: dict[str, Any]) -> None:
        with self.lock:
            secrets = self._read()
            secrets[provider_id] = envelope
            self._write(secrets)

    def get(self, provider_id: str) -> dict[str, Any] | None:
        with self.lock:
            return self._read().get(provider_id)

    def delete(self, provider_id: str) -> bool:
        with self.lock:
            secrets = self._read()
            if provider_id not in secrets:
                return False
            del secrets[provider_id]
            self._write(secrets)
            return True

    def status(self) -> dict[str, str]:
        """Provider id -> configured/locked. Never returns ciphertext."""
        with self.lock:
            return dict.fromkeys(self._read(), "configured")

    def reencrypt(self, old: SecretBox, new: SecretBox) -> None:
        """Re-encrypt every envelope with a new master key."""
        with self.lock:
            secrets = self._read()
            updated: dict[str, dict[str, Any]] = {}
            for provider_id, envelope in secrets.items():
                base_url = str(envelope.get("origin") or "")
                if not base_url.startswith(("http://", "https://")):
                    raise SecretDecryptError("secret envelope is missing its origin")
                plaintext = old.decrypt(envelope, provider_id=provider_id, base_url=base_url)
                updated[provider_id] = new.encrypt(
                    plaintext, provider_id=provider_id, base_url=base_url
                )
            self._write(updated)
