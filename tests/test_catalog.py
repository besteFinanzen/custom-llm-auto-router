"""Provider catalog activation and authentication tests."""
import pathlib

from catalog import ROOT, Catalog, Provider, apply_provider_secrets, normalize_data_policy
from worktracker.secrets import SecretBox, SecretStore, generate_master_key


def test_data_policy_maps_yaml_booleans():
    assert normalize_data_policy(False) == "no"
    assert normalize_data_policy(True) == "yes"
    assert normalize_data_policy(" NO ") == "no"
    assert normalize_data_policy("maybe") == "unknown"


def test_provider_stream_usage_defaults_true_and_can_be_disabled():
    assert Provider("p", {"base_url": "http://example.invalid"}).stream_usage is True
    assert Provider(
        "p", {"base_url": "http://example.invalid", "stream_usage": False}
    ).stream_usage is False


def test_google_provider_uses_gemini_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    disabled = Catalog.load(ROOT / "catalog.yaml").providers["google"]

    assert disabled.enabled is False
    assert disabled.api_key_env == "GEMINI_API_KEY"
    assert disabled.auth_headers() == {}

    monkeypatch.setenv("GEMINI_API_KEY", "test-google-key")
    enabled = Catalog.load(ROOT / "catalog.yaml").providers["google"]

    assert enabled.enabled is True
    assert enabled.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert enabled.auth_headers() == {"Authorization": "Bearer test-google-key"}


def test_saia_provider_uses_gwdg_key_and_free_tier(monkeypatch):
    monkeypatch.delenv("SAIA_API_KEY", raising=False)
    disabled = Catalog.load(ROOT / "catalog.yaml").providers["saia"]

    assert disabled.enabled is False
    assert disabled.api_key_env == "SAIA_API_KEY"
    assert disabled.base_url == "https://saia.gwdg.de/v1"
    assert disabled.trains_on_data == "unknown"
    assert disabled.balance == {"type": "rate_only", "daily_requests": 800}
    assert disabled.auth_headers() == {}

    monkeypatch.setenv("SAIA_API_KEY", "test-saia-key")
    enabled = Catalog.load(ROOT / "catalog.yaml").providers["saia"]

    assert enabled.enabled is True
    assert enabled.auth_headers() == {"Authorization": "Bearer test-saia-key"}


def test_broken_master_key_keeps_encrypted_providers_locked(tmp_path: pathlib.Path):
    catalog = Catalog({"providers": {"beta": {"base_url": "https://api.beta.example/v1"}}})
    store = SecretStore(tmp_path / "secrets.json")
    store.set("beta", SecretBox(generate_master_key()).encrypt(
        "super-secret", provider_id="beta", base_url="https://api.beta.example/v1"))
    bad = tmp_path / "bad.key"
    bad.write_text("not-a-master-key")

    status = apply_provider_secrets(catalog, store, master_key_path=bad)

    assert catalog.providers["beta"].key_locked is True
    assert catalog.providers["beta"].enabled is False
    assert status["beta"]["locked"] is True
    assert "master key" in status["beta"]["error"]


def test_free_coding_router_is_dynamic_free_and_benchmark_ordered():
    catalog = Catalog.load(ROOT / "catalog.yaml")
    preset = catalog.presets["free-coding-router"]
    assert "candidates" not in preset
    assert preset["max_cost"] == 0.0
    assert preset["escalate"] is False
    assert preset["prefer_coverage"] is True
    assert preset["weights"] == {"aa_intelligence": 0.5, "aa_coding": 0.5}
