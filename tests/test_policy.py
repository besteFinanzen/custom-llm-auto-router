"""Cost-per-successful-turn objective, weights and reordering."""
from __future__ import annotations

import random

import pytest

from catalog import Model
from features import RequestFeatures
from policy import (
    DEFAULT_PROVIDER_SHARE_CAP,
    Lambdas,
    Scored,
    floor_for,
    lambda_budget,
    lambdas_for,
    objective,
    propensities,
    request_cost,
    select,
    shrink_p_hat,
)
from selector import Ranks


def _model(mid: str, provider: str, cost: float, rank: int = 50) -> Model:
    return Model({"id": mid, "provider": provider, "upstream": mid.split("/")[1],
                  "cost_in": cost, "cost_out": cost, "seed_rank": rank,
                  "context": 100000, "tools": True})


def _features(task_class: str = "standard", *, prompt_tokens: int = 1000,
              output_reserve: int = 1000) -> RequestFeatures:
    return RequestFeatures(
        prompt_tokens=prompt_tokens, output_reserve=output_reserve, message_count=1,
        user_turns=1, assistant_turns=0, tool_calls=0, tool_results=0, has_tools=False,
        has_image=False, json_mode=False, is_correction=False, kind="primary", job=None,
        preset="auto", session=None, project_id=None, task_class=task_class,
        hard_reasons=())


PRESET = {"name": "auto", "max_cost": 5.0, "min_context": 0,
          "weights": {"aa_intelligence": 1}}
POLICY = {"routing": {"enabled": True, "shadow": True,
                      "lambdas": {"budget": 0.0, "time": 0.0, "steer": 0.0},
                      "floors": {"mechanical": 0.0, "standard": 0.0, "hard": 0.0}}}


@pytest.fixture
def ranks(tmp_path):
    return Ranks(tmp_path)


def _scored(cost: float = 0.5, p_hat: float = 0.5, floor: float = 0.4,
            latency_s: float = 2.0) -> Scored:
    return Scored(model=_model("p1/x", "p1", cost), cost_usd=cost, blended=cost,
                  p_hat=p_hat, latency_s=latency_s, ucb=p_hat, source="prior",
                  floor=floor)


def test_objective_is_cost_per_successful_turn():
    value = objective(_scored(), lambdas=Lambdas(budget=1.0, time=0.5, steer=0.2))

    # (0.5 * 2 + 0.5 * 2 + 0.2 * 0.5) / 0.5
    assert value == pytest.approx(4.2)


def test_objective_rejects_below_floor_and_zero_probability():
    assert objective(_scored(p_hat=0.3, floor=0.4), lambdas=Lambdas()) is None
    assert objective(_scored(p_hat=0.0, floor=0.0), lambdas=Lambdas()) is None
    assert objective(_scored(p_hat=0.4, floor=0.4), lambdas=Lambdas()) is not None


def test_lambdas_precedence_and_clamping():
    policy = {"routing": {"lambdas": {"budget": 1.0, "time": 0.5, "steer": 0.25},
                          "lambda_overrides": {"auto": {"budget": 2.0}}}}
    preset = {"name": "auto", "lambdas": {"steer": 0.9}}

    values = lambdas_for(preset, policy)
    assert values == Lambdas(budget=2.0, time=0.5, steer=0.9)

    clamped = lambdas_for({"name": "high", "lambdas": {"budget": -4}},
                          {"routing": {"lambdas": {"budget": 1.0}}})
    assert clamped.budget == 0.0
    assert lambdas_for(None, {}) == Lambdas()


def test_floor_defaults_and_overrides():
    assert floor_for("mechanical", None, {}) == pytest.approx(0.55)
    assert floor_for("hard", None, {}) == pytest.approx(0.80)
    assert floor_for("unknown", None, {}) == pytest.approx(0.70)

    policy = {"routing": {"floors": {"standard": 0.4}}}
    assert floor_for("standard", {"name": "high"}, policy) == pytest.approx(0.4)
    assert floor_for("standard", {"name": "auto", "floors": {"standard": 0.5}},
                     policy) == pytest.approx(0.5)

    override = {"routing": {"floors": {"standard": 0.4},
                            "floor_overrides": {"auto": {"standard": 0.6}}}}
    assert floor_for("standard", {"name": "auto", "floors": {"standard": 0.5}},
                     override) == pytest.approx(0.6)
    assert floor_for("hard", None, {"routing": {"floors": {"hard": 3}}}) == 1.0


@pytest.mark.parametrize(("used", "blocked", "expected"), [
    (0.0, False, 0.0), (0.59, False, 0.0), (0.60, False, 0.5),
    (0.80, False, 2.0), (0.95, False, 10.0), (0.0, True, 10.0),
])
def test_lambda_budget_levels(used, blocked, expected):
    assert lambda_budget(used, blocked) == expected


def test_request_cost_uses_effective_prices(ranks):
    model = Model({"id": "p1/x", "provider": "p1", "upstream": "x",
                   "cost_in": 2, "cost_out": 10, "seed_rank": 50, "context": 1000})

    assert request_cost(model, ranks, tokens_in=1_000_000,
                        tokens_out=500_000) == pytest.approx(7.0)
    assert request_cost(model, ranks, tokens_in=-1, tokens_out=-1) == 0.0


def test_shrink_p_hat_blends_evidence():
    prior, source = shrink_p_hat(0.5, None, None, samples=0)
    assert (prior, source) == (0.5, "prior")

    admitted, source = shrink_p_hat(0.5, 0.9, None, samples=0)
    assert source == "admission"
    assert admitted == pytest.approx((25 * 0.5 + 8 * 0.9) / 33)

    observed, source = shrink_p_hat(0.5, 0.9, 0.8, samples=20)
    assert source == "observed"
    assert observed == pytest.approx((8 * 0.5 + 8 * 0.9 + 20 * 0.8) / 36)

    clamped, _ = shrink_p_hat(0.5, 4.0, 2.0, samples=10)
    assert 0.0 <= clamped <= 1.0


def test_select_prefers_the_cheapest_successful_arm(ranks):
    expensive = _model("p1/strong", "p1", 4.0, rank=90)
    free = _model("p2/free", "p2", 0.0, rank=50)

    selection = select([expensive, free], features=_features(), preset=PRESET,
                       policy=POLICY, ranks=ranks)

    assert [m.id for m in selection.ordered] == ["p2/free", "p1/strong"]
    assert selection.chosen is not None and selection.chosen.id == "p2/free"
    assert selection.shadow is True
    assert selection.shadow_chosen == "p2/free"
    assert selection.propensity == pytest.approx(1.0)
    assert selection.task_class == "standard"


def test_select_drops_candidates_below_the_floor(ranks):
    cheap = _model("p1/cheap", "p1", 0.0, rank=50)
    strong = _model("p1/strong", "p1", 4.0, rank=90)
    policy = {"routing": {"floors": {"standard": 0.6}}}

    selection = select([cheap, strong], features=_features(), preset=PRESET,
                       policy=policy, ranks=ranks)

    assert selection.chosen is not None and selection.chosen.id == "p1/strong"
    assert [item.model.id for item in selection.scored] == ["p1/strong"]


def test_select_returns_empty_when_nothing_clears_the_floor(ranks):
    cheap = _model("p1/cheap", "p1", 0.0, rank=10)
    policy = {"routing": {"floors": {"standard": 0.9}}}

    selection = select([cheap], features=_features(), preset=PRESET, policy=policy,
                       ranks=ranks)

    assert selection.ordered == []
    assert selection.chosen is None
    assert selection.shadow_chosen is None
    assert selection.propensity == 0.0


def test_provider_share_cap_only_drops_when_an_alternative_is_competitive(ranks):
    dominant = _model("p1/a", "p1", 1.0, rank=90)
    other = _model("p2/b", "p2", 1.2, rank=90)
    shares = {"p1": 0.9, "p2": 0.1}

    capped = select([dominant, other], features=_features(), preset=PRESET,
                    policy=POLICY, ranks=ranks, stats={"provider_share": shares})
    # Over-cap model is benched, not dropped: it stays in the failover tail.
    assert [item.model.id for item in capped.scored] == ["p2/b"]
    assert [m.id for m in capped.ordered] == ["p2/b", "p1/a"]
    assert [item.model.id for item in capped.benched] == ["p1/a"]
    assert capped.floor_unmet is False  # set aside by the cap, not the floor

    far_worse = _model("p2/b", "p2", 50.0, rank=90)
    soft = select([dominant, far_worse], features=_features(), preset=PRESET,
                  policy=POLICY, ranks=ranks, stats={"provider_share": shares})
    assert soft.chosen is not None and soft.chosen.id == "p1/a"
    assert pytest.approx(0.6) == DEFAULT_PROVIDER_SHARE_CAP


def test_provider_share_cap_drops_a_seventy_percent_provider(ranks):
    dominant = _model("kimi/a", "kimi", 1.0, rank=90)
    close = _model("p2/b", "p2", 1.1, rank=90)
    shares = {"kimi": 0.7, "p2": 0.3}
    selected = select([dominant, close], features=_features(), preset=PRESET,
                      policy=POLICY, ranks=ranks,
                      stats={"provider_share": shares})
    assert selected.chosen is not None and selected.chosen.id == "p2/b"
    assert [item.model.id for item in selected.benched] == ["kimi/a"]

    # Nothing under the cap is close enough: the over-cap provider is kept.
    far = _model("p2/b", "p2", 5.0, rank=90)
    soft = select([dominant, far], features=_features(), preset=PRESET,
                  policy=POLICY, ranks=ranks, stats={"provider_share": shares})
    assert soft.chosen is not None and soft.chosen.id == "kimi/a"
    assert soft.benched == []


def test_propensities_are_a_distribution_over_candidates():
    cheap = _scored(0.0, p_hat=0.9, floor=0.0)
    paid = _scored(1.0, p_hat=0.9, floor=0.0)
    cheap = Scored(**{**cheap.__dict__, "model": _model("p1/free", "p1", 0.0)})
    paid = Scored(**{**paid.__dict__, "model": _model("p1/paid", "p1", 1.0)})

    greedy = propensities([cheap, paid], epsilon=0.0, chosen_id="p1/free", free_ids=[])
    assert greedy == {"p1/free": 1.0, "p1/paid": 0.0}

    exploring = propensities([cheap, paid], epsilon=0.4, chosen_id="p1/free",
                             free_ids=["p1/free"])
    assert sum(exploring.values()) == pytest.approx(1.0)
    assert exploring["p1/free"] == pytest.approx(1.0)

    assert propensities([], epsilon=0.4, chosen_id=None, free_ids=[]) == {}


class _Bandit:
    """Minimal epsilon-greedy bandit view for exploration tests."""

    epsilon = 1.0

    def free_models(self):
        return {"p1/free"}

    def ucb(self, model_id, p_hat):
        return p_hat


def test_exploration_can_pick_a_free_arm_that_is_not_greedy(ranks):
    free = _model("p1/free", "p1", 0.0, rank=50)
    paid = _model("p1/paid", "p1", 0.000001, rank=99)
    policy = {"routing": {"lambdas": {"budget": 0.0, "time": 0.0, "steer": 5.0},
                          "floors": {"standard": 0.0}, "shadow": False}}

    greedy = select([paid, free], features=_features(), preset=PRESET, policy=policy,
                    ranks=ranks)
    assert greedy.chosen is not None and greedy.chosen.id == "p1/paid"

    explored = select([paid, free], features=_features(), preset=PRESET,
                      policy=policy, ranks=ranks, bandit=_Bandit(),
                      rng=random.Random(0))
    assert explored.explored is True
    assert explored.chosen is not None and explored.chosen.id == "p1/free"
    assert explored.ordered[0].id == "p1/free"
    assert explored.shadow is False


def test_select_tolerates_empty_candidates(ranks):
    selection = select([], features=_features(), preset=PRESET, policy=POLICY,
                       ranks=ranks)

    assert selection.ordered == []
    assert selection.chosen is None
    assert selection.shadow is True


def test_observed_output_scales_latency_for_larger_requests(ranks):
    model = _model("p1/x", "p1", 1.0, rank=90)
    metrics = {"p1/x": {"rt_latency_p50_ms": 2000, "rt_requests": 100}}

    baseline = select([model], features=_features(output_reserve=4000), preset=PRESET,
                      policy=POLICY, ranks=ranks, metrics=metrics)
    scaled = select([model], features=_features(output_reserve=4000), preset=PRESET,
                    policy=POLICY, ranks=ranks, metrics=metrics,
                    stats={"output_tokens": {"p1/x": 2000}})

    # Shrunk p50: (100*2000 + 20*8000) / 120 = 3000 ms.
    assert baseline.scored[0].latency_s == pytest.approx(3.0)
    # The request reserves 2x the observed mean output -> twice the p50.
    assert scaled.scored[0].latency_s == pytest.approx(6.0)


@pytest.mark.parametrize("stats", [
    None,
    {"output_tokens": {"other/model": 500}},
    {"output_tokens": {"p1/x": 0}},
    {"output_tokens": {"p1/x": True}},
    {"output_tokens": {"p1/x": "many"}},
])
def test_missing_output_tokens_falls_back_to_the_base_p50(ranks, stats):
    model = _model("p1/x", "p1", 1.0, rank=90)
    metrics = {"p1/x": {"rt_latency_p50_ms": 2000, "rt_requests": 100}}

    selection = select([model], features=_features(output_reserve=4000), preset=PRESET,
                       policy=POLICY, ranks=ranks, metrics=metrics, stats=stats)

    assert selection.scored[0].latency_s == pytest.approx(3.0)


def test_floor_dropped_candidates_stay_in_the_failover_tail(ranks):
    strong = _model("p1/strong", "p1", 4.0, rank=85)
    weaker = _model("p2/weaker", "p2", 0.0, rank=60)
    policy = {"routing": {"floors": {"hard": 0.80}, "shadow": False}}

    selection = select([weaker, strong], features=_features("hard"), preset=PRESET,
                       policy=policy, ranks=ranks)

    assert selection.chosen is not None and selection.chosen.id == "p1/strong"
    assert [item.model.id for item in selection.scored] == ["p1/strong"]
    assert [item.model.id for item in selection.benched] == ["p2/weaker"]
    assert [model.id for model in selection.ordered] == ["p1/strong", "p2/weaker"]
    assert selection.floor_unmet is True
    assert selection.shadow is False


def test_bench_tail_is_empty_when_everything_clears_the_floor(ranks):
    a = _model("p1/a", "p1", 4.0, rank=90)
    b = _model("p2/b", "p2", 0.0, rank=40)
    policy = {"routing": {"floors": {"standard": 0.0}, "shadow": False}}

    selection = select([a, b], features=_features(), preset=PRESET, policy=policy,
                       ranks=ranks)

    assert selection.benched == []
    assert selection.floor_unmet is False
    assert [model.id for model in selection.ordered] == ["p1/a", "p2/b"]


def test_nothing_clearing_the_floor_benches_everyone_without_ordering(ranks):
    cheap = _model("p1/cheap", "p1", 0.0, rank=10)
    policy = {"routing": {"floors": {"standard": 0.9}, "shadow": False}}

    selection = select([cheap], features=_features(), preset=PRESET, policy=policy,
                       ranks=ranks)

    assert selection.chosen is None
    assert selection.ordered == []
    assert [item.model.id for item in selection.benched] == ["p1/cheap"]
    assert selection.floor_unmet is True
    assert selection.shadow_chosen is None


class _TwoFreeBandit:
    """Epsilon-greedy view with two free arms, for propensity tests."""

    def __init__(self, epsilon: float, free: set[str]) -> None:
        self.epsilon = epsilon
        self._free = free

    def free_models(self) -> set[str]:
        return set(self._free)

    def ucb(self, model_id: str, p_hat: float) -> float:
        return p_hat


def test_explored_non_greedy_propensity_is_epsilon_over_free_arms(ranks):
    greedy = _model("p1/paid", "p1", 0.0001, rank=99)
    free_a = _model("p2/free_a", "p2", 0.0, rank=50)
    free_b = _model("p2/free_b", "p2", 0.0, rank=40)
    policy = {"routing": {"lambdas": {"budget": 0.0, "time": 0.0, "steer": 1.0},
                          "floors": {"standard": 0.0}, "shadow": False}}
    bandit = _TwoFreeBandit(epsilon=1.0, free={"p2/free_a", "p2/free_b"})

    selection = select([greedy, free_a, free_b], features=_features(), preset=PRESET,
                       policy=policy, ranks=ranks, bandit=bandit,
                       rng=random.Random(0))

    assert selection.explored is True
    assert selection.chosen is not None and selection.chosen.id in {"p2/free_a", "p2/free_b"}
    assert selection.propensity == pytest.approx(0.5)
