import pytest
import yaml

from worktracker.catalog_admin import CatalogAdminError
from worktracker.router_admin import RouterAdmin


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
