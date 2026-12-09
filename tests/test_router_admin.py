import pytest
import yaml

from worktracker.catalog_admin import CatalogAdminError
from worktracker.router_admin import RouterAdmin, apply_sections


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
