from __future__ import annotations

import base64
import stat

import pytest

from worktracker.secrets import (
    MasterKeyMissing,
    SecretBox,
    SecretDecryptError,
    SecretError,
    SecretMismatch,
    SecretStore,
    generate_master_key,
    key_id,
    load_master_key,
    origin_of,
    read_master_key,
    write_master_key,
)


def test_encrypt_roundtrip_and_bound_context():
    box = SecretBox(generate_master_key())
    envelope = box.encrypt("sk-test", provider_id="openrouter", base_url="https://api.example.com/v1")
    assert "sk-test" not in str(envelope)
    assert box.decrypt(envelope, provider_id="openrouter", base_url="https://api.example.com") == "sk-test"
    with pytest.raises(SecretMismatch):
        box.decrypt(envelope, provider_id="other", base_url="https://api.example.com")
    with pytest.raises(SecretMismatch):
        box.decrypt(envelope, provider_id="openrouter", base_url="https://evil.example.com")


def test_origin_normalizes_default_ports():
    assert origin_of("HTTPS://Example.COM:443/v1") == "https://example.com"
    assert origin_of("http://example.com:80") == "http://example.com"
    assert origin_of("https://example.com:8443/v1") == "https://example.com:8443"


def test_master_key_file_is_private_and_loads(tmp_path):
    path = tmp_path / "master.key"
    key = generate_master_key()
    write_master_key(path, key)
    assert stat.S_IMODE(path.stat().st_mode) == 0o400
    assert read_master_key(path) == key
    loaded = load_master_key(path)
    assert loaded == (key, path)


def test_master_key_accepts_base64_and_hex(tmp_path):
    key = generate_master_key()
    b64 = tmp_path / "b64.key"
    b64.write_text(base64.b64encode(key).decode() + "\n")
    assert read_master_key(b64) == key
    hexfile = tmp_path / "hex.key"
    hexfile.write_text(key.hex())
    assert read_master_key(hexfile) == key


def test_master_key_rejects_bad_values(tmp_path):
    path = tmp_path / "bad.key"
    path.write_text("short")
    with pytest.raises(SecretError):
        read_master_key(path)
    with pytest.raises(SecretError):
        write_master_key(tmp_path / "x", b"short")


def test_store_never_returns_plaintext_and_persists(tmp_path):
    store = SecretStore(tmp_path / "state" / "provider_secrets.enc")
    box = SecretBox(generate_master_key())
    provider = "deepseek"
    base = "https://api.deepseek.com/v1"
    envelope = box.encrypt("sk-deepseek", provider_id=provider, base_url=base)
    store.set(provider, envelope)
    assert store.get(provider) == envelope
    assert store.status() == {provider: "configured"}
    raw = store.path.read_text()
    assert "sk-deepseek" not in raw
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.delete(provider) is True
    assert store.get(provider) is None


def test_reencrypt_rotates_all_envelopes(tmp_path):
    store = SecretStore(tmp_path / "provider_secrets.enc")
    old = SecretBox(generate_master_key())
    new = SecretBox(generate_master_key())
    store.set(
        "openrouter",
        old.encrypt("one", provider_id="openrouter", base_url="https://openrouter.ai/api/v1"),
    )
    store.set(
        "deepseek",
        old.encrypt("two", provider_id="deepseek", base_url="https://api.deepseek.com/v1"),
    )
    store.reencrypt(old, new)
    assert (
        new.decrypt(
            store.get("openrouter") or {},
            provider_id="openrouter",
            base_url="https://openrouter.ai/api/v1",
        )
        == "one"
    )
    with pytest.raises(SecretDecryptError):
        old.decrypt(
            store.get("deepseek") or {},
            provider_id="deepseek",
            base_url="https://api.deepseek.com/v1",
        )
    assert key_id(old.master_key) != key_id(new.master_key)


def test_missing_master_key_is_explicit(monkeypatch):
    monkeypatch.setattr("worktracker.secrets._DEFAULT_PATHS", ())
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("ROUTER_MASTER_KEY_FILE", raising=False)
    assert load_master_key("/definitely/not/a/master.key") is None
    with pytest.raises(MasterKeyMissing):
        SecretBox(b"")
