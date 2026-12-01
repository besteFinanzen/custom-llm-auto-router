"""Provider catalog activation and authentication tests."""
from catalog import ROOT, Catalog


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


def test_auto_preset_and_policy_routing_are_declared():
    catalog = Catalog.load(ROOT / "catalog.yaml")

    assert "auto" in catalog.presets
    assert catalog.presets["auto"]["allow_paid"] is True
    assert catalog.presets["low"]["max_cost"] == 0.0
    assert "allow_paid" not in catalog.presets["low"]  # stays free-only

    routing = catalog.policy["routing"]
    assert routing["enabled"] is True
    assert routing["shadow"] is True
    assert routing["traffic_pct"] == 0.0
    assert routing["hard"]["min_prompt_tokens"] > 0

    # e-Infra meta-routers are blocked in both provider spellings.
    assert "e_infra/auto-llm" in catalog.blocklist
    assert "e-infra/auto-llm" in catalog.blocklist
