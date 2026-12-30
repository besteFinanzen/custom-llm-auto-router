"""Pure selector logic: ceilings, floors, cooldowns, balances, overrides, scoring."""
from __future__ import annotations

import copy
import json

import pytest

from catalog import Catalog, Model
from selector import (
    Ranks,
    cache_input_cost,
    context_requirement,
    effective,
    efforts_for,
    fit_context_requirement,
    nearest_effort,
    preset_estimate,
    rank_candidates,
    rank_for_request,
    score,
    transient_rejection,
)
from state import State

RAW = {
    "policy": {},
    "providers": {
        "p1": {"base_url": "http://x/v1", "api_key_env": None},
        "p2": {"base_url": "http://y/v1", "api_key_env": None},
    },
    "presets": {
        "low": {"max_cost": 0.0, "min_context": 0, "require_tools": False,
                "weights": {"aa_intelligence": 1}},
        "high": {"max_cost": 5.0, "min_context": 0, "require_tools": False,
                 "weights": {"aa_intelligence": 1}},
    },
    "models": [
        {"id": "p1/free", "provider": "p1", "upstream": "free", "cost_in": 0, "cost_out": 0,
         "seed_rank": 40, "context": 100000, "tools": True},
        {"id": "p1/paid", "provider": "p1", "upstream": "paid", "cost_in": 3, "cost_out": 3,
         "seed_rank": 92, "context": 100000, "tools": True},
        {"id": "p2/small", "provider": "p2", "upstream": "small", "cost_in": 0, "cost_out": 0,
         "seed_rank": 70, "context": 8000, "tools": False},
    ],
}


@pytest.fixture
def cat():
    # Deep-copy so per-test mutations (presets/policy) never leak into RAW or
    # between tests.
    return Catalog(copy.deepcopy(RAW))


@pytest.fixture
def st(tmp_path):
    return State(tmp_path)


@pytest.fixture
def rk(tmp_path):
    return Ranks(tmp_path)


def test_cost_ceiling(cat, st, rk):
    cands, rej = rank_candidates(cat, "low", rk, st)
    ids = [m.id for m in cands]
    assert "p1/free" in ids and "p1/paid" not in ids
    assert any(r["id"] == "p1/paid" and "cost ceiling" in r["reason"] for r in rej)


def test_min_context_floor(cat, st, rk):
    cat.presets["low"]["min_context"] = 50000
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert [m.id for m in cands] == ["p1/free"]
    assert any(r["id"] == "p2/small" and "context too small" in r["reason"] for r in rej)


def test_dynamic_context_tiers(cat, st, rk):
    """A small prompt may use a small-context model; a large one cannot."""
    cat.policy["context_tiers"] = [
        {"max_prompt": 1000, "floor": 8000},
        {"max_prompt": 100000, "floor": 100000},
    ]
    small = context_requirement(cat.presets["low"], cat.policy,
                                {"messages": [{"role": "user", "content": "hi"}]})
    big = context_requirement(cat.presets["low"], cat.policy,
                              {"messages": [{"role": "user", "content": "x" * 40000}]})
    assert small["required_context"] == 8000
    assert big["required_context"] == 100000
    # small prompt -> 8k floor, so p2/small (8k) is eligible
    cands, _ = rank_candidates(cat, "low", rk, st,
                               required_context=small["required_context"])
    assert "p2/small" in [m.id for m in cands]
    # big prompt -> 100k floor, p2/small (8k) is too small
    cands, rej = rank_candidates(cat, "low", rk, st,
                                 required_context=big["required_context"])
    assert "p2/small" not in [m.id for m in cands]
    assert any(r["id"] == "p2/small" and "context too small" in r["reason"] for r in rej)


def test_fit_context_requirement_clamps_reserve_keeps_headroom():
    """The reported case: 98977 prompt + 32000 reserve fits 131072 once the
    reserve is shrunk while the 1.1 safety headroom is kept."""
    req = {"prompt_tokens": 98977, "output_reserve": 32000, "headroom": 1.1,
           "required_context": 140875}
    fitted = fit_context_requirement(req, 131072)
    assert fitted is not None
    assert fitted["clamped"] is True
    # ceil(98977 * 1.1) = 108875; largest window leaves 22197 for output.
    assert fitted["headroom"] == 1.1
    assert fitted["output_reserve"] == 22197
    assert fitted["required_context"] == 131072
    assert fitted["requested_output_reserve"] == 32000
    assert fitted["requested_required_context"] == 140875


def test_fit_context_requirement_drops_headroom_when_padding_does_not_fit():
    req = {"prompt_tokens": 98977, "output_reserve": 32000, "headroom": 1.1,
           "required_context": 140875}
    # Window fits the prompt (98977 + 512) but not the padded prompt plus any output.
    fitted = fit_context_requirement(req, 108000)
    assert fitted["headroom"] == 1.0
    assert fitted["output_reserve"] == 9023  # 108000 - 98977
    assert fitted["required_context"] == 108000
    assert fitted["clamped"] is True


def test_fit_context_requirement_no_clamp_when_it_already_fits():
    req = {"prompt_tokens": 1000, "output_reserve": 512, "headroom": 1.1,
           "required_context": 1612}
    fitted = fit_context_requirement(req, 100000)
    assert "clamped" not in fitted
    assert fitted["output_reserve"] == 512
    assert fitted["headroom"] == 1.1
    assert fitted["required_context"] == 1612


def test_fit_context_requirement_returns_none_when_prompt_does_not_fit():
    req = {"prompt_tokens": 98977, "output_reserve": 32000, "headroom": 1.1,
           "required_context": 140875}
    assert fit_context_requirement(req, 90000) is None        # prompt + 512 won't fit
    assert fit_context_requirement(req, 131072, floor=200000) is None  # floor too big
    assert fit_context_requirement(req, 0) is None            # no usable context
    assert fit_context_requirement({}, 131072) is None        # no prompt estimate


def test_job_min_context_is_a_hard_floor(cat, st, rk):
    """A job's min_context wins over a smaller dynamic tier floor."""
    cat.policy["context_tiers"] = [{"max_prompt": 1000, "floor": 8000}]
    cat.presets["low"]["min_context"] = 200000
    body = {"messages": [{"role": "user", "content": "hi"}]}
    req = context_requirement(cat.presets["low"], cat.policy, body)
    cands, rej = rank_candidates(cat, "low", rk, st,
                                 required_context=req["required_context"],
                                 job={"min_context": 90000})
    assert "p2/small" not in [m.id for m in cands]
    assert any(r["id"] == "p2/small" and "context too small" in r["reason"] for r in rej)


def test_require_tools(cat, st, rk):
    cat.presets["low"]["require_tools"] = True
    cands, _ = rank_candidates(cat, "low", rk, st)
    assert [m.id for m in cands] == ["p1/free"]


TOOLS_BODY = {"messages": [{"role": "user", "content": "hi"}],
              "tools": [{"type": "function", "function": {"name": "read"}}]}


def test_tool_request_skips_models_that_cannot_call_tools(cat, st, rk):
    # `low` tolerates tools but does not demand them; the request does.
    ranked = rank_for_request(cat, "low", rk, st, None, TOOLS_BODY)
    assert "p2/small" not in [m.id for m in ranked["candidates"]]
    assert ranked["tools_relaxed"] is False
    assert any(r["id"] == "p2/small" and "no tool calling" in r["reason"]
               for r in ranked["rejected"])


def test_tool_request_relaxes_when_no_model_can_call_tools(cat, st, rk):
    for model in cat.models.values():
        model.tools = False
    ranked = rank_for_request(cat, "low", rk, st, None, TOOLS_BODY)
    # Serving the call without tools beats failing it outright.
    assert ranked["tools_relaxed"] is True
    assert {m.id for m in ranked["candidates"]} == {"p1/free", "p2/small"}


def test_explicit_tool_preset_never_relaxes(cat, st, rk):
    cat.presets["low"]["require_tools"] = True
    for model in cat.models.values():
        model.tools = False
    ranked = rank_for_request(cat, "low", rk, st, None, TOOLS_BODY)
    assert ranked["candidates"] == []
    assert ranked["tools_relaxed"] is False


def test_cooldown_excluded(cat, st, rk):
    st.data["cooldowns"]["p1/free"] = 9e12  # far future
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert "p1/free" not in [m.id for m in cands]
    assert any("cooling down" in r["reason"] for r in rej)


def test_balance_exhausted_excluded(cat, st, rk):
    st.data["balances"]["p1"] = {"ts": 0, "ok": False}
    # note: selector reads cached balance flags; gateway refreshes them beforehand
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert "p1/free" not in [m.id for m in cands]
    assert any("balance exhausted" in r["reason"] for r in rej)


def test_preset_estimate_advertises_the_configured_min_context(cat, st, rk):
    cat.presets["high"]["min_context"] = 131072
    est = preset_estimate(cat, "high", rk, st)
    assert est["context"] == 131072


def test_preset_estimate_keeps_a_cooling_router_available(cat, st, rk):
    """A router with nothing but cooling candidates must not vanish from the
    model list: clients would disable it exactly when it is about to recover."""
    for model_id in ("p1/free", "p1/paid", "p2/small"):
        st.data["cooldowns"][model_id] = 9e12
    est = preset_estimate(cat, "high", rk, st)
    assert est["candidates"] == 0
    assert est["available"] is True
    assert est["cooling"] is True


def test_preset_estimate_hides_a_router_whose_candidates_do_not_fit(cat, st, rk):
    """Mismatches are permanent until the preset changes, so the router really is
    unavailable and should not be advertised as merely cooling."""
    cat.presets["low"]["min_context"] = 10 ** 9
    est = preset_estimate(cat, "low", rk, st)
    assert est["candidates"] == 0
    assert est["available"] is False
    assert est["cooling"] is False


def test_transient_rejection_matches_only_self_clearing_reasons():
    assert transient_rejection("cooling down (42s left)") is True
    assert transient_rejection("model excluded after consecutive failures") is True
    assert transient_rejection("provider p1 excluded after consecutive failures") is True
    assert transient_rejection("daily token budget reached (60/60)") is True
    assert transient_rejection("over cost ceiling (3.00 > 0)") is False
    assert transient_rejection("no tool calling") is False
    assert transient_rejection("balance exhausted") is False
    assert transient_rejection(None) is False


def test_budget_cap_excludes_provider(cat, st, rk):
    """A provider over its local daily token cap is ineligible, so the model list
    and the routing loop agree instead of only the loop enforcing the cap."""
    cat.providers["p1"].balance = {"type": "budget", "daily_tokens": 100}
    st.data["usage"][st._today()] = {"p1": {"in": 60, "out": 60, "reqs": 2, "cost": 0.0}}
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert "p1/free" not in [m.id for m in cands]
    assert any(r["id"] == "p1/free" and "daily token budget" in r["reason"] for r in rej)


def test_budget_cap_under_limit_is_eligible(cat, st, rk):
    cat.providers["p1"].balance = {"type": "budget", "daily_tokens": 100}
    st.data["usage"][st._today()] = {"p1": {"in": 10, "out": 10, "reqs": 1, "cost": 0.0}}
    cands, _ = rank_candidates(cat, "low", rk, st)
    assert "p1/free" in [m.id for m in cands]


def test_rate_only_cap_excludes_provider(cat, st, rk):
    cat.providers["p1"].balance = {"type": "rate_only", "daily_requests": 1}
    st.data["usage"][st._today()] = {"p1": {"in": 0, "out": 0, "reqs": 1, "cost": 0.0}}
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert "p1/free" not in [m.id for m in cands]
    assert any(r["id"] == "p1/free" and "daily request cap" in r["reason"] for r in rej)


def test_rank_sorting_and_override(cat, st, rk):
    cands, _ = rank_candidates(cat, "high", rk, st)
    assert [m.id for m in cands][:3] == ["p1/paid", "p2/small", "p1/free"]  # seed 92 > 70 > 40
    cat.models["p1/free"].rank_override = 99
    cands, _ = rank_candidates(cat, "low", rk, st)
    assert cands[0].id == "p1/free"


def test_ranks_json_overrides_seed(cat, st, rk, tmp_path):
    (tmp_path / "ranks.json").write_text(json.dumps({"models": {
        "p1/free": {"aa_intelligence": 10},
        "p1/paid": {"aa_intelligence": 5},
    }}))
    rk.load()
    cands, _ = rank_candidates(cat, "high", rk, st)
    # Measured models beat unmeasured ones regardless of their seed prior:
    # free(10) > paid(5) > unmeasured small (seed 70).
    assert [m.id for m in cands][:3] == ["p1/free", "p1/paid", "p2/small"]


def test_weight_renormalization_and_missing_scores(cat, st, rk):
    preset = {"weights": {"aa_intelligence": 0.5, "oc_retention": 0.5}}
    # No measured components: seed is an ordering prior, not a 30.0 benchmark.
    assert score(cat.models["p1/free"], preset, rk) is None
    (rk.path).write_text(json.dumps({"models": {
        "p1/free": {"aa_intelligence": 80}}}))
    rk.load()
    s = score(cat.models["p1/free"], preset, rk)  # only aa_ available
    assert s == pytest.approx(80)


def test_coverage_first_ranks_complete_benchmarks_above_partial(cat, st, rk):
    (rk.path).write_text(json.dumps({"models": {
        "p1/free": {"aa_intelligence": 99},
        "p1/paid": {"aa_intelligence": 60, "aa_coding": 60},
    }}))
    rk.load()
    cat.presets["high"].update(prefer_coverage=True,
                               weights={"aa_intelligence": 0.5, "aa_coding": 0.5})
    cands, _ = rank_candidates(cat, "high", rk, st)
    assert [m.id for m in cands][:2] == ["p1/paid", "p1/free"]


def test_rank_override_counts_as_full_coverage_under_prefer_coverage(cat, st, rk):
    """A manual rank_override must not be demoted for having one number: it
    counts as fully weighted, so it beats a high score built on half the
    weights and only loses to a genuinely higher full-coverage score."""
    (rk.path).write_text(json.dumps({"models": {
        "p1/paid": {"aa_coding": 90},  # only one of the two weighted components
    }}))
    rk.load()
    cat.presets["high"].update(prefer_coverage=True,
                               weights={"aa_intelligence": 0.5, "aa_coding": 0.5})
    cat.models["p1/free"].rank_override = 10
    cands, _ = rank_candidates(cat, "high", rk, st)
    assert [m.id for m in cands][:2] == ["p1/free", "p1/paid"]
    # ... but a genuinely higher full-coverage 89 still outranks the manual 10.
    (rk.path).write_text(json.dumps({"models": {
        "p1/paid": {"aa_intelligence": 90, "aa_coding": 90},
    }}))
    rk.load()
    cands, _ = rank_candidates(cat, "high", rk, st)
    assert cands[0].id == "p1/paid"


def test_preset_estimate_advertises_pool_minimum_when_no_context_floor(cat, st, rk):
    """With no configured floor the smallest candidate window is advertised,
    so a client can compact to a size every free model accepts."""
    est = preset_estimate(cat, "low", rk, st)
    assert est["context"] == 8000  # p2/small (8k) is the smallest candidate


def test_preset_estimate_advertises_nothing_without_candidates(cat, st, rk):
    """A preset whose pool is empty does not fabricate a window."""
    for model_id in ("p1/free", "p1/paid", "p2/small"):
        st.data["cooldowns"][model_id] = 9e12  # every candidate cooling down
    est = preset_estimate(cat, "low", rk, st)
    assert est["candidates"] == 0 and est["context"] is None
    assert est["available"] is True


def test_preset_estimate_keeps_positive_configured_floor_above_pool(cat, st, rk):
    """A positive configured floor is a guarantee; it stays the advertised
    window even when every candidate is larger."""
    cat.presets["high"]["min_context"] = 65536
    est = preset_estimate(cat, "high", rk, st)
    assert est["context"] == 65536


def test_failed_model_excluded(cat, st, rk):
    cat.policy["failures"] = {"enabled": True, "model_threshold": 1,
                              "provider_threshold": 99,
                              "model_window_seconds": 0, "provider_window_seconds": 0}
    st.data["failures"]["models"]["p1/free"] = {
        "count": 1, "first_failure": 9e12, "last_failure": 9e12, "status": 403}
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert "p1/free" not in [m.id for m in cands]
    assert any(r["id"] == "p1/free" and "consecutive failures" in r["reason"]
               for r in rej)


def test_failed_provider_excluded(cat, st, rk):
    cat.policy["failures"] = {"enabled": True, "model_threshold": 99,
                              "provider_threshold": 1,
                              "model_window_seconds": 0, "provider_window_seconds": 0}
    st.data["failures"]["providers"]["p1"] = {
        "count": 1, "first_failure": 9e12, "last_failure": 9e12, "status": 403}
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert "p1/free" not in [m.id for m in cands]
    assert any(r["id"] == "p1/free" and "provider p1 excluded" in r["reason"]
               for r in rej)


def test_free_variant_always_costs_zero(cat, st, rk, tmp_path):
    """A stale/paid models.dev price must not push a ':free' model over a $0 cap."""
    m = cat.models["p1/free"]
    m.upstream = "vendor/model:free"
    (tmp_path / "ranks.json").write_text(json.dumps({"models": {
        m.id: {"data": {"cost_in": 7.0, "cost_out": 7.0, "context": 100000}},
    }}))
    rk.load()
    assert effective(m, rk)[:2] == (0.0, 0.0)
    assert cache_input_cost(m, rk) == 0.0
    cands, _ = rank_candidates(cat, "low", rk, st)
    assert m.id in [c.id for c in cands]


def test_nearest_effort_prefers_closest_and_cheaper_on_ties():
    assert nearest_effort("xhigh", ["low", "high"]) == "high"
    assert nearest_effort("minimal", ["medium", "low"]) == "low"
    # medium sits between low and high; the cheaper level wins the tie.
    assert nearest_effort("medium", ["low", "high"]) == "low"
    assert nearest_effort("max", ["high", "xhigh"]) == "xhigh"
    assert nearest_effort("", ["low"]) is None
    assert nearest_effort("high", []) is None


def test_efforts_for_prefers_catalog_then_ranks(tmp_path):
    model = Model({"id": "p1/x", "provider": "p1", "upstream": "x",
                   "efforts": ["low", "max"]})
    assert efforts_for(model, Ranks(tmp_path)) == ["low", "xhigh"]

    (tmp_path / "ranks.json").write_text(json.dumps({"models": {
        "p1/x": {"data": {"efforts": ["minimal", "high"]}},
        "p2/y": {"data": {"efforts": ["medium"]}},
    }}))
    ranks = Ranks(tmp_path)
    # Provider/catalog data wins over the models.dev snapshot.
    assert efforts_for(model, ranks) == ["low", "xhigh"]
    plain = Model({"id": "p2/y", "provider": "p1", "upstream": "y"})
    assert efforts_for(plain, ranks) == ["medium"]


def test_cache_input_cost_uses_refreshed_price(cat, rk, tmp_path):
    m = cat.models["p1/paid"]
    (tmp_path / "ranks.json").write_text(json.dumps({"models": {
        m.id: {"data": {"cost_in": 3.0, "cost_out": 3.0, "cost_cache_in": 0.25}},
    }}))
    rk.load()
    assert cache_input_cost(m, rk) == 0.25
    # Without a cache price the normal input price is the safe fallback.
    assert cache_input_cost(m, Ranks(tmp_path.parent / "missing")) == 3.0


def test_ordered_preset_walks_the_declared_candidate_order(cat, st, rk):
    """A user-defined router tries its pinned models in exactly that order."""
    # p1/paid outranks p1/free on benchmarks, but the operator pinned it second.
    cat.presets["high"]["candidates"] = ["p2/small", "p1/paid"]
    cat.presets["high"]["max_cost"] = 5.0
    cands, _ = rank_candidates(cat, "high", rk, st)
    assert [m.id for m in cands] == ["p2/small", "p1/paid"]
    assert "p1/free" not in [m.id for m in cands]


def test_ordered_preset_skips_ineligible_members(cat, st, rk):
    """Ineligible pinned models drop out; the rest keep their relative order."""
    cat.presets["low"]["candidates"] = ["p1/paid", "p1/free", "missing/model"]
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert [m.id for m in cands] == ["p1/free"]
    assert any(r["id"] == "p1/paid" and "cost ceiling" in r["reason"] for r in rej)


def test_ordered_preset_falls_back_to_scoring_when_nothing_is_eligible(cat, st, rk):
    cat.presets["low"]["candidates"] = ["p1/paid"]
    # With no pinned candidate eligible, default policy falls back to scoring.
    cands, rej = rank_candidates(cat, "low", rk, st)
    assert [m.id for m in cands] == ["p2/small", "p1/free"]
    assert any(r["id"] == "p1/paid" and "cost ceiling" in r["reason"] for r in rej)


def test_ordered_preset_falls_back_when_pins_are_runtime_unavailable(cat, st, rk):
    """Over-budget pins are unavailable at routing time, not merely ineligible, yet
    the non-fail-closed router still falls back to benchmark order."""
    cat.presets["low"]["candidates"] = ["p1/free"]
    cat.providers["p1"].balance = {"type": "budget", "daily_tokens": 1}
    st.data["usage"][st._today()] = {"p1": {"in": 1, "out": 1, "reqs": 1, "cost": 0.0}}
    cands, _ = rank_candidates(cat, "low", rk, st)
    assert [m.id for m in cands] == ["p2/small"]


def test_ordered_preset_error_policy_returns_nothing(cat, st, rk):
    cat.presets["low"]["candidates"] = ["p1/paid"]
    cat.presets["low"]["on_no_match"] = "error"
    cands, _ = rank_candidates(cat, "low", rk, st)
    assert cands == []


def test_ignore_order_ignores_pinned_candidates(cat, st, rk):
    cat.presets["high"]["candidates"] = ["p2/small", "p1/paid"]
    cands, _ = rank_candidates(cat, "high", rk, st, ignore_order=True)
    assert [m.id for m in cands] == ["p1/paid", "p2/small", "p1/free"]


def test_no_escalation_keeps_free_router_free(cat, st, rk):
    cat.models["p1/free"].context = 8000
    cat.models["p2/small"].context = 8000
    cat.models["p1/paid"].context = 200000
    cat.presets["low"].update(escalate=False)
    body = {"messages": [{"role": "user", "content": "x" * 40000}]}
    result = rank_for_request(cat, "low", rk, st, cat.models, body)
    assert result["candidates"] == []
    assert result["escalated"] is False
    assert result["preset"] == "low"
