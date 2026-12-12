from __future__ import annotations

import pathlib

import pytest
import yaml

from worktracker import modelsdev
from worktracker.catalog_admin import (
    CatalogAdmin,
    CatalogAdminError,
    load_yaml,
    save_yaml,
    validate_provider,
)
from worktracker.secrets import MasterKeyMissing, SecretStore, write_master_key


def write_catalog(path: pathlib.Path) -> None:
    path.write_text(
        yaml.safe_dump({
            "providers": {
                "alpha": {
                    "base_url": "https://api.alpha.example/v1",
                    "api_key_env": "ALPHA_KEY",
                    "api_key": "legacy-plain",
                    "headers": {"X-Tenant": "secret-tenant"},
                },
                "beta": {
                    "base_url": "https://api.beta.example/v1",
                    "enabled": True,
                },
            },
            "models": [
                {"id": "alpha/one", "provider": "alpha", "cost_in": 1, "cost_out": 2},
            ],
        }),
        encoding="utf-8",
    )


@pytest.fixture()
def admin(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog.yaml"
    write_catalog(catalog)
    store = SecretStore(tmp_path / "secrets.json")
    master = tmp_path / "master.key"
    write_master_key(master, b"k" * 32)
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(master))
    return CatalogAdmin(catalog, secret_store=store, master_key_path=master)


def test_provider_views_redact_secrets_and_header_values(admin):
    providers = admin.providers(model_counts={"alpha": 1})
    alpha = next(item for item in providers if item["id"] == "alpha")
    assert alpha["has_key"] is True
    assert alpha["key_source"] == "inline"
    assert "api_key" not in alpha
    assert alpha["headers"] == ["X-Tenant"]
    assert "legacy-plain" not in str(alpha)
    assert alpha["models"] == 1


def test_upsert_preserves_other_providers_and_rejects_inline_secret(admin):
    updated = admin.upsert("gamma", {
        "base_url": "https://api.gamma.example/v1",
        "api_key_env": "GAMMA_KEY",
        "priority": 4,
    })
    assert updated["id"] == "gamma"
    assert updated["priority"] == 4
    data = load_yaml(admin.path)
    assert set(data["providers"]) == {"alpha", "beta", "gamma"}

    with pytest.raises(CatalogAdminError):
        admin.upsert("delta", {
            "base_url": "https://api.delta.example/v1",
            "api_key": "do-not-store",
        })


@pytest.mark.parametrize("payload", [
    {"base_url": "ftp://example.com"},
    {"base_url": "https://user:pass@example.com"},
    {"base_url": "https://api.example.com", "api_key_env": "not-upper"},
    {"base_url": "https://api.example.com", "priority": "high"},
    {"base_url": "https://api.example.com", "trains_on_data": "maybe"},
])
def test_invalid_provider_payloads_are_rejected(payload):
    with pytest.raises(CatalogAdminError):
        validate_provider("new", payload)


def test_trains_on_data_is_normalized_and_visible(admin, monkeypatch):
    cfg = validate_provider("new", {
        "base_url": "https://api.example.com", "trains_on_data": " NO ",
    })
    assert cfg["trains_on_data"] == "no"
    admin.upsert("beta", {"base_url": "https://api.beta.example/v1",
                          "trains_on_data": "no"})
    beta = next(item for item in admin.providers() if item["id"] == "beta")
    assert beta["trains_on_data"] == "no"
    monkeypatch.setattr("worktracker.catalog_admin.modelsdev.load_snapshot",
                        lambda _path: {"new": {
                            "name": "New", "npm": "@ai-sdk/openai-compatible",
                            "api": "https://api.new.example/v1"}})
    assert admin.prefill("new")["trains_on_data"] == "unknown"


def test_trust_reported_cost_defaults_true_and_can_be_disabled(admin):
    cfg = validate_provider("new", {
        "base_url": "https://api.example.com", "trust_reported_cost": "false",
    })
    assert cfg["trust_reported_cost"] is False
    admin.upsert("beta", {"base_url": "https://api.beta.example/v1"})
    beta = next(item for item in admin.providers() if item["id"] == "beta")
    assert beta["trust_reported_cost"] is True
    admin.upsert("gamma", {"base_url": "https://api.gamma.example/v1",
                           "trust_reported_cost": False})
    gamma = next(item for item in admin.providers() if item["id"] == "gamma")
    assert gamma["trust_reported_cost"] is False


def test_write_only_key_round_trip_and_origin_change(admin):
    status = admin.set_key("beta", "super-secret")
    assert status["key_source"] == "secret"
    assert admin.secret_store.get("beta") is not None
    assert "super-secret" not in str(status)

    admin.upsert("beta", {"base_url": "https://api.beta.example/v2"})
    assert admin.secret_store.get("beta") is not None

    admin.upsert("beta", {"base_url": "https://other.example/v1"})
    assert admin.secret_store.get("beta") is None
    assert admin.key_status("beta")["key_source"] == "none"


def test_clear_key_and_delete_rules(admin):
    admin.set_key("beta", "super-secret")
    assert admin.clear_key("beta")["key_source"] == "none"

    with pytest.raises(CatalogAdminError):
        admin.delete("alpha")
    admin.delete("beta")
    assert "beta" not in load_yaml(admin.path)["providers"]


def test_broken_master_key_reports_locked_instead_of_500(tmp_path):
    from worktracker.secrets import SecretBox, generate_master_key

    catalog = tmp_path / "catalog.yaml"
    write_catalog(catalog)
    store = SecretStore(tmp_path / "secrets.json")
    good = SecretBox(generate_master_key())
    store.set("beta", good.encrypt(
        "super-secret", provider_id="beta", base_url="https://api.beta.example/v1"))

    bad = tmp_path / "bad.key"
    bad.write_text("not-a-master-key")
    admin = CatalogAdmin(catalog, secret_store=store, master_key_path=bad)

    beta = next(item for item in admin.providers() if item["id"] == "beta")
    assert beta["key_locked"] is True
    assert "master key" in beta["key_error"]

    with pytest.raises(MasterKeyMissing):
        admin.set_key("beta", "another-secret")


def test_set_key_requires_master_key(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog.yaml"
    write_catalog(catalog)
    store = SecretStore(tmp_path / "secrets.json")
    monkeypatch.setattr("worktracker.catalog_admin.load_master_key", lambda _path=None: None)
    admin = CatalogAdmin(catalog, secret_store=store, master_key_path=tmp_path / "missing")
    with pytest.raises(MasterKeyMissing):
        admin.set_key("beta", "super-secret")


def test_legacy_inline_key_can_be_migrated(admin):
    status = admin.migrate_inline_key("alpha")
    assert status["key_source"] == "secret"
    assert "api_key" not in load_yaml(admin.path)["providers"]["alpha"]
    assert admin.secret_store.get("alpha") is not None


def test_modelsdev_prefill_and_compatibility(tmp_path, admin):
    snapshot = tmp_path / "models_dev.json"
    modelsdev.write_snapshot(snapshot, {
        "compatible": {
            "name": "Compatible",
            "npm": "@ai-sdk/openai-compatible",
            "api": "https://api.compatible.example/v1",
            "env": ["COMPATIBLE_KEY"],
            "models": {
                "one": {"id": "one", "name": "One", "limit": {"context": 8000}, "cost": {}},
            },
        },
        "native": {
            "name": "Native",
            "npm": "@ai-sdk/anthropic",
            "api": "https://api.native.example",
            "env": ["NATIVE_KEY"],
            "models": {},
        },
    })
    admin.modelsdev_path = snapshot
    result = admin.prefill("compatible")
    assert result["base_url"] == "https://api.compatible.example/v1"
    assert result["api_key_env"] == "COMPATIBLE_KEY"
    assert result["models"][0]["id"] == "one"
    assert [item["id"] for item in admin.catalog("compat")] == ["compatible"]
    with pytest.raises(CatalogAdminError):
        admin.prefill("native")


def test_save_yaml_reports_unwritable_directory(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr("worktracker.catalog_admin.tempfile.mkstemp", fail)
    with pytest.raises(CatalogAdminError, match="could not write"):
        save_yaml(tmp_path / "catalog.yaml", {"providers": {}})
