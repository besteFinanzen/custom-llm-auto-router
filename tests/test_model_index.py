"""Unit tests for canonical model grouping, slugs, aliases and /v1/models entries."""
from __future__ import annotations

import pathlib

from catalog import Model, Provider
from model_index import ModelIndex
from selector import Ranks
from state import State

PRESETS = {
    "low": {"max_cost": 0.0, "min_context": 0, "require_tools": False,
            "weights": {}},
    "medium": {"max_cost": 10.0, "min_context": 0, "require_tools": False,
               "weights": {}},
}


def _model(model_id: str, provider: str, upstream: str, **kw) -> Model:
    cfg = {"id": model_id, "provider": provider, "upstream": upstream,
           "cost_in": kw.pop("cost_in", 1.0), "cost_out": kw.pop("cost_out", 1.0)}
    cfg.update(kw)
    return Model(cfg)


def _index(tmp_path: pathlib.Path, models: list[Model], *,
           presets: dict | None = None,
           providers: dict | None = None,
           policy: dict | None = None) -> ModelIndex:
    return ModelIndex(
        {model.id: model for model in models},
        presets if presets is not None else PRESETS,
        Ranks(tmp_path / "ranks"),
        providers=providers,
        policy=policy,
    )


def test_groups_same_last_segment_across_providers(tmp_path):
    cheap = _model("pa/flash", "pa", "vendor/flash", cost_in=1, cost_out=1)
    pricey = _model("pb/flash", "pb", "other/flash", cost_in=2, cost_out=2)

    index = _index(tmp_path, [pricey, cheap])

    assert set(index.canonical_groups) == {"flash"}
    assert [m.id for m in index.canonical_groups["flash"]] == ["pa/flash", "pb/flash"]
    assert index.canonical_by_model == {"pa/flash": "flash", "pb/flash": "flash"}
    assert index.resolve("flash") == {"kind": "canonical", "requested": "flash",
                                      "canonical": "flash"}


def test_preset_name_collision_uses_vendor_prefix(tmp_path):
    first = _model("e-infra/coder", "e_infra", "coder")
    second = _model("f/coder", "f", "coder")

    index = _index(tmp_path, [first, second], presets={"coder": PRESETS["medium"]})

    assert "coder" not in index.canonical_groups
    assert "e_infra--coder" in index.canonical_groups
    assert index.resolve("coder")["kind"] == "preset"


def test_single_provider_model_has_no_canonical_slug(tmp_path):
    only = _model("openrouter/gpt-5", "openrouter", "openai/gpt-5")

    index = _index(tmp_path, [only])

    # Canonical routing only pays off when another provider serves the same
    # upstream model; otherwise the alias is the one and only reachable id.
    assert index.canonical_groups == {}
    assert index.canonical_by_model == {}
    assert index.resolve("openrouter/gpt-5")["kind"] == "alias"
    assert index.resolve("gpt-5") is None


def test_explicit_canonical_groups_and_encodes_path(tmp_path):
    first = _model("a/one", "a", "one", canonical="deepseek/deepseek-v4.1-flash")
    second = _model("b/two", "b", "two", canonical="deepseek/deepseek-v4.1-flash")

    index = _index(tmp_path, [first, second])

    slug = "deepseek-v4.1-flash"
    assert slug in index.canonical_groups
    assert {m.id for m in index.canonical_groups[slug]} == {"a/one", "b/two"}
    assert "/" not in slug


def test_alias_only_model_is_not_canonical(tmp_path):
    model = _model("openrouter/free", "openrouter", "openrouter/free", alias_only=True)

    index = _index(tmp_path, [model])

    assert "free" not in index.canonical_groups
    assert "openrouter/free" in index.aliases
    assert index.resolve("openrouter/free")["kind"] == "alias"


def test_alias_accepts_opencode_safe_id(tmp_path):
    model = _model("openrouter/deepseek-v4", "openrouter", "deepseek/deepseek-v4")

    index = _index(tmp_path, [model])
    resolved = index.resolve("openrouter--deepseek-v4")

    assert resolved["kind"] == "alias"
    assert resolved["alias"] == "openrouter/deepseek-v4"
    assert resolved["model"] is model


def test_candidates_order_cost_then_priority_then_seed(tmp_path):
    cheap = _model("p/cheap", "p", "vendor/flash", cost_in=1, cost_out=1, seed_rank=1)
    priority = _model("q/priority", "q", "other/flash", cost_in=1, cost_out=1, seed_rank=1)
    seeded = _model("r/seeded", "r", "third/flash", cost_in=1, cost_out=1, seed_rank=9)
    providers = {
        "p": Provider("p", {"base_url": "http://example", "priority": 0}),
        "q": Provider("q", {"base_url": "http://example", "priority": 5}),
        "r": Provider("r", {"base_url": "http://example", "priority": 0}),
    }

    index = _index(tmp_path, [cheap, priority, seeded], providers=providers)
    models, rejected = index.candidates("flash", State(tmp_path / "state"))

    assert rejected == []
    assert [m.id for m in models] == ["q/priority", "r/seeded", "p/cheap"]


def test_alias_candidates_are_strict(tmp_path):
    cheap = _model("pa/flash", "pa", "vendor/flash", cost_in=0, cost_out=0)
    pricey = _model("pb/flash", "pb", "other/flash", cost_in=9, cost_out=9)

    index = _index(tmp_path, [cheap, pricey])
    models, _ = index.candidates("pb/flash", State(tmp_path / "state"))

    assert index.resolve("pb/flash")["kind"] == "alias"
    assert [m.id for m in models] == ["pb/flash"]


def test_candidates_apply_context_and_tools(tmp_path):
    small = _model("a/flash", "a", "x/flash", context=8000, tools=True)
    large = _model("b/flash", "b", "y/flash", context=200000, tools=False)
    index = _index(tmp_path, [small, large])
    state = State(tmp_path / "state")

    models, rejected = index.candidates("flash", state, required_context=100000)
    assert [m.id for m in models] == ["b/flash"]
    assert any(item["id"] == "a/flash" and "context too small" in item["reason"]
               for item in rejected)

    models, rejected = index.candidates("flash", state, required_context=0,
                                        require_tools=True)
    assert [m.id for m in models] == ["a/flash"]
    assert any(item["id"] == "b/flash" and "tool" in item["reason"]
               for item in rejected)


def test_list_models_orders_and_exposes_router_metadata(tmp_path):
    paid = _model("pa/flash", "pa", "vendor/flash", cost_in=1, cost_out=1)
    pricey = _model("pb/flash", "pb", "other/flash", cost_in=2, cost_out=2)
    free = _model("openrouter/free", "openrouter", "openrouter/free", alias_only=True)
    index = _index(tmp_path, [paid, pricey, free])
    estimates = {
        "low": {"candidates": 0, "top_model": None},
        "medium": {"candidates": 1, "top_model": "pa/flash",
                   "approx_cost_per_1m": 1.0, "max_cost": 10.0,
                   "context": 131072},
    }

    data = index.list_models(State(tmp_path / "state"),
                             preset_estimates=estimates, created=7)

    ids = [entry["id"] for entry in data]
    assert ids == ["low", "medium", "flash", "openrouter/free", "pa/flash", "pb/flash"]
    assert len(ids) == len(set(ids))
    by_id = {entry["id"]: entry for entry in data}
    for entry in data:
        assert entry["object"] == "model"
        assert entry["created"] == 7
        assert entry["owned_by"]
        assert entry["router"]
    assert by_id["low"]["router"]["kind"] == "preset"
    assert by_id["low"]["router"]["available"] is False
    assert by_id["medium"]["router"]["preset_estimate"]["max_cost"] == 10.0
    assert by_id["medium"]["router"]["context"] == 131072

    canonical = by_id["flash"]["router"]
    assert canonical["kind"] == "canonical"
    assert canonical["canonical"] == "flash"
    assert canonical["provider"] == "pa"
    assert canonical["upstream"] == "vendor/flash"
    for key in ("cost_in", "cost_out", "blended_cost", "context", "output",
                "tools", "image", "source", "available"):
        assert key in canonical

    alias = by_id["openrouter/free"]["router"]
    assert alias["kind"] == "alias"
    assert alias["canonical"] is None
    assert alias["provider"] == "openrouter"


def test_preset_entries_keep_a_cooling_router_available(tmp_path):
    index = _index(tmp_path, [_model("pa/flash", "pa", "vendor/flash")])
    estimates = {
        "low": {"candidates": 0, "available": True, "cooling": True},
        "medium": {"candidates": 0, "available": False, "cooling": False},
    }

    data = index.list_models(State(tmp_path / "state"), preset_estimates=estimates)
    by_id = {entry["id"]: entry["router"] for entry in data}

    # Cooldowns are temporary: the client keeps the router selectable and the
    # models tab can label it instead of disabling it.
    assert by_id["low"]["available"] is True and by_id["low"]["cooling"] is True
    # A preset whose candidates do not fit stays unavailable.
    assert by_id["medium"]["available"] is False and by_id["medium"]["cooling"] is False


def test_model_entries_expose_reasoning_efforts(tmp_path):
    model = _model("pa/flash", "pa", "vendor/flash", alias_only=True,
                   efforts=["low", "max"])
    index = _index(tmp_path, [model], presets={
        "low": {**PRESETS["low"], "effort": "xhigh"},
        "medium": PRESETS["medium"],
    })
    by_id = {e["id"]: e for e in index.list_models(State(tmp_path / "state"))}
    assert by_id["pa/flash"]["router"]["efforts"] == ["low", "xhigh"]
    assert by_id["low"]["router"]["effort"] == "xhigh"
    # Presets accept every level; the gateway picks the nearest supported one.
    assert by_id["low"]["router"]["efforts"] == [
        "minimal", "low", "medium", "high", "xhigh"]


def test_model_entries_expose_the_provider_data_policy(tmp_path):
    model = _model("pa/flash", "pa", "vendor/flash", alias_only=True)
    providers = {"pa": Provider("pa", {"base_url": "https://pa.example",
                                       "trains_on_data": "no"})}
    index = _index(tmp_path, [model], providers=providers)
    by_id = {e["id"]: e for e in index.list_models(State(tmp_path / "state"))}
    assert by_id["pa/flash"]["router"]["trains_on_data"] == "no"

    undeclared = _index(tmp_path / "b", [model],
                        providers={"pa": Provider("pa", {"base_url": "https://pa.example"})})
    entry = {e["id"]: e for e in undeclared.list_models(State(tmp_path / "b" / "state"))}
    assert entry["pa/flash"]["router"]["trains_on_data"] == "unknown"


def test_presets_are_marked_no_train_when_the_policy_is_on(tmp_path):
    index = _index(tmp_path, [], policy={"only_no_train": True})
    by_id = {e["id"]: e for e in index.list_models(State(tmp_path / "state"))}
    assert by_id["low"]["router"]["trains_on_data"] == "no"

    off = _index(tmp_path / "b", [], policy={"only_no_train": False})
    entry = {e["id"]: e for e in off.list_models(State(tmp_path / "b" / "state"))}
    assert entry["low"]["router"]["trains_on_data"] is None


def test_resolve_tilde_prefixed_latest_alias(tmp_path):
    model = _model("openrouter/~Latest", "openrouter", "~vendor/Latest")

    index = _index(tmp_path, [model])

    for requested in ("~Latest", "openrouter--~Latest"):
        resolved = index.resolve(requested)
        assert resolved["kind"] == "alias"
        assert resolved["alias"] == "openrouter/~Latest"
        assert resolved["model"] is model


def test_resolve_precedence_and_unknown(tmp_path):
    model = _model("pa/low", "pa", "low")
    index = _index(tmp_path, [model], presets={"low": PRESETS["low"]})

    assert index.resolve("low")["kind"] == "preset"
    assert index.resolve("router/low")["kind"] == "preset"
    assert index.resolve("direct/pa/up")["kind"] == "direct"
    assert index.resolve("nope") is None


def test_real_catalog_leaves_the_model_pool_to_discovery():
    import tempfile

    from catalog import Catalog

    root = pathlib.Path(__file__).resolve().parents[1]
    catalog = Catalog.load(root / "catalog.yaml")
    # Discovery supplies every model; catalog entries are deliberate exceptions
    # (pinned id, forced price, rank veto). Adding one should be a conscious
    # decision, so this assertion is meant to fail loudly.
    assert not catalog.models
    assert catalog.presets

    index = ModelIndex(catalog.models, catalog.presets, Ranks(pathlib.Path(tempfile.mkdtemp())),
                       providers=catalog.providers, policy=catalog.policy,
                       blocklist=catalog.blocklist)
    assert index.aliases == {} and index.canonical_groups == {}
    # Canonical slugs would only exist for upstreams served by several
    # providers; every such group must still avoid slashes/preset names.
    for slug, group in index.canonical_groups.items():
        assert "/" not in slug
        assert slug not in catalog.presets
        assert len({model.provider for model in group}) >= 2


def test_ordered_preset_exposes_pinned_candidates(tmp_path):
    model = _model("pa/flash", "pa", "vendor/flash")
    presets = {
        "team": {"max_cost": 1.0, "min_context": 0, "require_tools": False,
                 "weights": {}, "candidates": ["pa/flash"], "on_no_match": "error"},
    }
    index = _index(tmp_path, [model], presets=presets)
    router = {e["id"]: e for e in index.list_models(State(tmp_path / "state"))}["team"]["router"]
    assert router["ordered"] is True
    assert router["candidate_ids"] == ["pa/flash"]
    assert router["on_no_match"] == "error"
    # Use a different preset for the "not ordered" check
    index_no_pinned = _index(pathlib.Path("/tmp"), [model], presets={"low": {"max_cost": 1.0}})
    scored = {e["id"]: e for e in index_no_pinned.list_models(State(pathlib.Path("/tmp/state")))}["low"]["router"]
    assert "candidate_ids" not in scored
    assert scored["on_no_match"] == "fallback"

def test_preset_entries_expose_discussion_mode_and_config(tmp_path):
    index = _index(tmp_path, [_model("pa/flash", "pa", "vendor/flash")], presets={
        "low": PRESETS["low"],
        "debate": {
            **PRESETS["medium"], "mode": "discussion",
            "discussion": {"participants": 4, "rounds": 3, "judge": "auto",
                           "show_thinking": False},
        },
    })

    by_id = {e["id"]: e for e in index.list_models(State(tmp_path / "state"))}

    assert by_id["low"]["router"]["mode"] == "standard"
    assert "discussion" not in by_id["low"]["router"]
    debate = by_id["debate"]["router"]
    assert debate["mode"] == "discussion"
    assert debate["discussion"] == {
        "participants": 4, "rounds": 3, "judge": "auto", "show_thinking": False,
    }

