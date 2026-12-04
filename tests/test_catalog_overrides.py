from catalog import Catalog, Model


def _catalog(overrides: dict) -> Catalog:
    return Catalog({
        "providers": {"fake": {"base_url": "https://fake.example/v1", "enabled": True}},
        "presets": {"low": {"max_cost": 0.0, "min_context": 1000}},
        "models": [{"id": "fake/one", "provider": "fake", "upstream": "one"}],
        "model_overrides": overrides,
    })


def test_model_overrides_apply_to_runtime_model():
    catalog = _catalog({
        "fake/one": {
            "cost_in": "1.5", "cost_out": 2, "context": "64000",
            "tools": False, "enabled": False, "canonical": "one",
        },
        "missing/model": {"enabled": False},
    })
    models = {"fake/one": Model({"id": "fake/one", "provider": "fake", "upstream": "one"})}

    catalog.apply_overrides(models)

    model = models["fake/one"]
    assert model.cost_in == 1.5
    assert model.cost_out == 2.0
    assert model.context == 64000
    assert model.tools is False
    assert model.enabled is False
    assert model.canonical == "one"


def test_model_overrides_ignore_unknown_fields_and_bad_values():
    catalog = _catalog({
        "fake/one": {"upstream": "evil", "provider": "other", "cost_in": "nope"},
    })
    models = {"fake/one": Model({"id": "fake/one", "provider": "fake", "upstream": "one"})}

    catalog.apply_overrides(models)

    model = models["fake/one"]
    assert model.upstream == "one"
    assert model.provider == "fake"
    assert model.cost_in == 0.0
