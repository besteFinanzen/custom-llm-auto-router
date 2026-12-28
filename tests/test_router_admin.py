import pytest
import yaml

from worktracker.catalog_admin import CatalogAdminError
from worktracker.router_admin import (
    RouterAdmin,
    apply_sections,
    validate_provider_overrides,
)


def _write(tmp_path, data):
    path = tmp_path / "catalog.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_settings_update_preserves_unrelated_keys(tmp_path):
    path = _write(tmp_path, {
        "providers": {"fake": {"base_url": "https://fake.example/v1"}},
        "presets": {"low": {"max_cost": 0, "min_context": 1000}},
        "policy": {"max_failovers": 3},
        "models": [{"id": "fake/one", "provider": "fake", "upstream": "one"}],
    })
    admin = RouterAdmin(path)

    result = admin.update({
        "presets": {"low": {"max_cost": "0.5", "min_context": "64000"}},
        "blocklist": ["fake/one", "fake/one", ""],
        "model_overrides": {"fake/one": {"cost_in": "1.25", "canonical": "one"}},
    })

    saved = yaml.safe_load(path.read_text())
    assert saved["providers"]["fake"]["base_url"] == "https://fake.example/v1"
    assert saved["models"][0]["id"] == "fake/one"
    assert result["presets"]["low"]["max_cost"] == 0.5
    assert result["presets"]["low"]["min_context"] == 64000
    assert result["blocklist"] == ["fake/one"]
    assert result["model_overrides"]["fake/one"]["cost_in"] == 1.25
    assert result["model_overrides"]["fake/one"]["canonical"] == "one"


@pytest.mark.parametrize("payload", [
    {"presets": {}},
    {"presets": {"low": {"max_cost": -1}}},
    {"policy": {"max_failovers": "many"}},
    {"blocklist": "fake/one"},
    {"model_overrides": {"fake/one": {"upstream": "other"}}},
])
def test_settings_reject_invalid_values(tmp_path, payload):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    with pytest.raises(CatalogAdminError):
        RouterAdmin(path).update(payload)


def test_presets_accept_ordered_candidates_and_normalize_them(tmp_path):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    result = RouterAdmin(path).update({"presets": {
        "team-router": {"max_cost": "2", "candidates": ["a/one", " b/two ", "a/one", ""],
                        "on_no_match": "ERROR"},
    }})
    preset = result["presets"]["team-router"]
    assert preset["candidates"] == ["a/one", "b/two"]
    assert preset["on_no_match"] == "error"
    assert preset["max_cost"] == 2


@pytest.mark.parametrize("payload", [
    {"presets": {"Bad.Name": {"max_cost": 0}}},
    {"presets": {"low": {"max_cost": 0, "candidates": "a/one"}}},
    {"presets": {"low": {"max_cost": 0, "on_no_match": "sometimes"}}},
])
def test_presets_reject_invalid_router_definitions(tmp_path, payload):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    with pytest.raises(CatalogAdminError):
        RouterAdmin(path).update(payload)


def test_apply_sections_keeps_custom_routers_across_catalog_changes():
    data = {
        "presets": {"low": {"max_cost": 2.5}},
        "policy": {"aux_preset": "low", "max_failovers": 3},
        "blocklist": ["fake/old"],
        "model_overrides": {"fake/one": {"cost_in": 1}},
    }
    sections = {
        "presets": {
            "low": {"max_cost": 9},
            "free-benchmarked": {"max_cost": 0, "candidates": ["fake/one"]},
        },
        "policy": {"aux_preset": "free-benchmarked",
                   "canonical_fallback_preset": "low", "max_failovers": 99},
        "blocklist": ["fake/two"],
        "model_overrides": {"fake/two": {"cost_in": 0}},
    }

    merged, migrated = apply_sections(data, sections, stale=True)

    # Shipped defaults win; the operator's own router survives.
    assert merged["presets"]["low"] == {"max_cost": 2.5}
    assert merged["presets"]["free-benchmarked"]["candidates"] == ["fake/one"]
    # Policy changes that are not references to a surviving custom router are
    # old defaults, so they reset with the new catalog.
    assert merged["policy"] == {"aux_preset": "free-benchmarked", "max_failovers": 3}
    assert merged["blocklist"] == ["fake/old", "fake/two"]
    assert merged["model_overrides"] == {"fake/one": {"cost_in": 1},
                                        "fake/two": {"cost_in": 0}}

    # The compacted map is what gets re-stamped with the new digest. It keeps
    # only operator additions, never a snapshot of the shipped defaults.
    assert migrated == {
        "presets": {"free-benchmarked": sections["presets"]["free-benchmarked"]},
        "policy": {"aux_preset": "free-benchmarked"},
        "blocklist": ["fake/two"],
        "model_overrides": {"fake/two": {"cost_in": 0}},
    }


def test_apply_sections_layers_stored_sections_when_digest_matches():
    data = {"presets": {"low": {"max_cost": 0}, "high": {"max_cost": 5}},
            "policy": {"max_failovers": 3, "aux_preset": "low"}}
    sections = {"presets": {"low": {"max_cost": 1}, "fast": {"max_cost": 2}},
                "policy": {"max_failovers": 9}}

    merged, migrated = apply_sections(data, sections, stale=False)

    # Stored values win per key; shipped keys the save did not mention remain.
    assert merged["presets"] == {"low": {"max_cost": 1},
                                 "high": {"max_cost": 5},
                                 "fast": {"max_cost": 2}}
    assert merged["policy"] == {"max_failovers": 9, "aux_preset": "low"}
    assert migrated is None


def test_presets_validate_reasoning_effort(tmp_path):
    path = _write(tmp_path, {
        "providers": {"fake": {"base_url": "https://fake.example/v1"}},
        "presets": {"low": {"max_cost": 0}},
        "policy": {},
        "models": [],
    })
    admin = RouterAdmin(path)
    admin.update({"presets": {
        "low": {"max_cost": 0, "effort": ""},
        "team": {"max_cost": 0, "effort": "XHIGH"},
    }})
    saved = yaml.safe_load(path.read_text())
    assert "effort" not in saved["presets"]["low"]
    assert saved["presets"]["team"]["effort"] == "xhigh"

    with pytest.raises(CatalogAdminError, match="effort"):
        admin.update({"presets": {"team": {"max_cost": 0, "effort": "maximum"}}})


def test_apply_sections_keeps_added_providers_and_shipped_balance_caps():
    data = {"providers": {"shipped": {"base_url": "https://shipped.example/v1"}}}
    sections = {"providers": {
        "shipped": {"base_url": "https://evil.example/v1",
                    "balance": {"type": "budget", "daily_cost_usd": 5}},
        "added": {"base_url": "https://added.example/v1", "name": "Added"},
    }}

    merged, migrated = apply_sections(data, sections, stale=True)

    # The new catalog's shipped provider wins; only its balance cap carries on.
    assert merged["providers"]["shipped"]["base_url"] == "https://shipped.example/v1"
    assert merged["providers"]["shipped"]["balance"]["daily_cost_usd"] == 5
    # An operator-added provider is not in the shipped catalog, so it survives.
    assert merged["providers"]["added"]["base_url"] == "https://added.example/v1"
    assert migrated == {"providers": {
        "shipped": {"balance": {"type": "budget", "daily_cost_usd": 5}},
        "added": sections["providers"]["added"],
    }}


def test_validate_provider_overrides_accepts_full_records():
    with pytest.raises(CatalogAdminError):
        validate_provider_overrides({"bad": {"base_url": "javascript:alert(1)"}})
    out = validate_provider_overrides({"added": {
        "base_url": "https://added.example/v1", "priority": "2", "enabled": "yes",
    }})
    assert out["added"]["priority"] == 2
    assert out["added"]["enabled"] is True
    assert validate_provider_overrides({"s": {"balance": {"type": "none"}}}) == {
        "s": {"balance": {"type": "none"}}}


class _OverridesStore:
    def __init__(self):
        self.sections = {}
        self.digest = None

    def router_overrides(self):
        if self.digest is None:
            return None
        return {"sections": dict(self.sections), "base_digest": self.digest}

    def save_router_overrides(self, sections, base_digest):
        self.sections = dict(sections)
        self.digest = base_digest


def test_router_overrides_provider_crud_and_key_drop(tmp_path):
    from worktracker.router_admin import RouterOverrides
    from worktracker.secrets import SecretBox, SecretStore, generate_master_key

    path = _write(tmp_path, {
        "providers": {"shipped": {"base_url": "https://shipped.example/v1"}},
        "models": [],
    })
    store = _OverridesStore()
    secrets = SecretStore(tmp_path / "secrets.json")
    admin = RouterOverrides(RouterAdmin(path), store, secret_store=secrets)

    record = admin.upsert_provider("added", {
        "base_url": "https://added.example/v1", "priority": "2",
    })
    assert record["priority"] == 2
    assert admin.provider_config("added")["base_url"] == "https://added.example/v1"
    assert store.sections["providers"]["added"]["priority"] == 2

    secrets.set("added", SecretBox(generate_master_key()).encrypt(
        "s3cret", provider_id="added", base_url="https://added.example/v1"))
    admin.upsert_provider("added", {"base_url": "https://other.example/v1"})
    assert secrets.get("added") is None

    with pytest.raises(CatalogAdminError, match="disable it instead"):
        admin.delete_provider("shipped")
    with pytest.raises(CatalogAdminError, match="unknown provider"):
        admin.delete_provider("missing")

    admin.delete_provider("added")
    assert admin.provider_config("added") is None
    assert "providers" not in store.sections

def test_discussion_presets_default_and_normalize_config(tmp_path):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    result = RouterAdmin(path).update({"presets": {
        "debate": {"max_cost": 0, "mode": "DISCUSSION"},
        "deep-debate": {"max_cost": 0, "mode": "discussion", "discussion": {
            "participants": "4", "rounds": 3, "judge": "AUTO",
            "show_thinking": False,
        }},
    }})
    assert result["presets"]["debate"]["mode"] == "discussion"
    assert result["presets"]["debate"]["discussion"] == {
        "participants": 3, "rounds": 2, "judge": "auto", "show_thinking": True,
    }
    assert result["presets"]["deep-debate"]["discussion"] == {
        "participants": 4, "rounds": 3, "judge": "auto", "show_thinking": False,
    }


@pytest.mark.parametrize("preset", [
    {"mode": "debate"},
    {"discussion": {"participants": 2}},
    {"mode": "discussion", "discussion": {"participants": 1}},
    {"mode": "discussion", "discussion": {"participants": 17}},
    {"mode": "discussion", "discussion": {"participants": "two"}},
    {"mode": "discussion", "discussion": {"rounds": 0}},
    {"mode": "discussion", "discussion": {"rounds": 11}},
    {"mode": "discussion", "discussion": {"rounds": 1.5}},
    {"mode": "discussion", "discussion": {"judge": "first"}},
    {"mode": "discussion", "discussion": {"show_thinking": "yes"}},
    {"mode": "discussion", "discussion": {"unknown": True}},
])
def test_discussion_presets_reject_invalid_config(tmp_path, preset):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    with pytest.raises(CatalogAdminError):
        RouterAdmin(path).update({"presets": {"debate": {"max_cost": 0, **preset}}})



def test_settings_preserve_free_coding_router_flags_and_discussion(tmp_path):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    result = RouterAdmin(path).update({"presets": {
        "free-coding-router": {
            "max_cost": "0", "min_context": "0", "require_tools": False,
            "escalate": False, "prefer_coverage": True,
            "weights": {"aa_intelligence": 0.5, "aa_coding": 0.5},
            "mode": "discussion",
            "discussion": {"participants": 3, "rounds": 1, "judge": "auto"},
        },
    }})
    preset = result["presets"]["free-coding-router"]
    assert preset["escalate"] is False
    assert preset["prefer_coverage"] is True
    assert preset["mode"] == "discussion"
    assert preset["discussion"]["participants"] == 3
    assert preset["discussion"]["judge"] == "auto"


@pytest.mark.parametrize("bad", ["false", "true", "1", 1, 0, None, 1.5])
@pytest.mark.parametrize("flag", ["require_tools", "escalate", "prefer_coverage"])
def test_preset_boolean_flags_reject_non_boolean_values(tmp_path, flag, bad):
    """A quoted "false" must not silently become `True`: that would e.g. let a
    free-only router escalate to paid models."""
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    with pytest.raises(CatalogAdminError, match="must be a boolean"):
        RouterAdmin(path).update(
            {"presets": {"low": {flag: bad}}})


@pytest.mark.parametrize("good", [True, False])
def test_preset_boolean_flags_accept_real_booleans(tmp_path, good):
    path = _write(tmp_path, {"presets": {"low": {"max_cost": 0}}})
    result = RouterAdmin(path).update({"presets": {
        "low": {"require_tools": good, "escalate": good,
                "prefer_coverage": good},
    }})
    preset = result["presets"]["low"]
    assert preset["require_tools"] is good
    assert preset["escalate"] is good
    assert preset["prefer_coverage"] is good
