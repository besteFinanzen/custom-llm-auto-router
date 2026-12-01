"""LinUCB bandit: arm identity, maths, exploration and serialisation."""
from __future__ import annotations

import json
import math
import random

import pytest

import bandit
from catalog import Model


def _model(mid: str, provider: str, upstream: str) -> Model:
    return Model({"id": mid, "provider": provider, "upstream": upstream,
                  "cost_in": 0, "cost_out": 0, "seed_rank": 50,
                  "context": 100000, "tools": True})


def _inverse(matrix: list[list[float]]) -> list[list[float]]:
    """Naive Gauss-Jordan inverse for the test oracle."""
    size = len(matrix)
    aug = [list(row) + [1.0 if i == j else 0.0 for j in range(size)]
           for i, row in enumerate(matrix)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda row: abs(aug[row][col]))
        aug[col], aug[pivot] = aug[pivot], aug[col]
        divisor = aug[col][col]
        aug[col] = [value / divisor for value in aug[col]]
        for row in range(size):
            if row != col:
                factor = aug[row][col]
                aug[row] = [a - factor * b for a, b in zip(aug[row], aug[col],
                                                          strict=False)]
    return [row[size:] for row in aug]


class _NoExplore(random.Random):
    def random(self) -> float:  # always exploit
        return 0.99

    def randrange(self, n: int) -> int:
        return 0


class _AlwaysExplore(random.Random):
    def random(self) -> float:  # always explore
        return 0.0

    def randrange(self, n: int) -> int:
        return n - 1


class _ExploreFirst(random.Random):
    def random(self) -> float:  # always explore
        return 0.0

    def randrange(self, n: int) -> int:
        return 0  # the first free arm (often the greedy one)


def test_arm_id_collapses_provider_spellings():
    assert bandit.arm_id(_model("e-infra/kimi", "e-infra", "kimi")) == "e_infra|kimi"
    assert bandit.arm_id(_model("e_infra/kimi", "e_infra", "kimi")) == "e_infra|kimi"
    assert bandit.canonical_arm("e-infra/kimi") == "e_infra|kimi"
    # Idempotent: an already-canonical id (and the same arm twice) passes through.
    assert bandit.canonical_arm("e_infra|kimi") == "e_infra|kimi"
    assert bandit.canonical_arm("e_infra|kimi") == bandit.canonical_arm(
        bandit.canonical_arm("e_infra|kimi"))
    assert bandit.display_of("e_infra|kimi") == "e_infra/kimi"


def test_unobserved_arm_scores_its_prior_mean():
    ref = bandit.reference_vector()
    arm = bandit.prior_state("p|x", prior_mean=0.7, prior_n=8)
    assert arm.n == 0
    assert sum(theta * x for theta, x in zip(arm.theta, ref, strict=False)) == pytest.approx(0.7)
    assert arm.score(ref, alpha=0.0) == pytest.approx(0.7)
    assert arm.score(ref) > 0.7  # optimism bonus on top of the mean


def test_uncertainty_bonus_shrinks_with_observations():
    state = bandit.new_state()
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.5, prior_n=8)
    vector = bandit.reference_vector()
    before = arm.bonus(vector)
    for _ in range(40):
        bandit.observe(state, "p|x", vector, 1.0, gamma=1.0)
    assert arm.n == 40
    assert arm.bonus(vector) < before


def test_ucb_prefers_the_less_observed_arm_at_equal_means():
    state = bandit.new_state()
    known = bandit.ensure_arm(state, "p|known", prior_mean=0.5, prior_n=8)
    fresh = bandit.ensure_arm(state, "p|fresh", prior_mean=0.5, prior_n=8)
    vector = bandit.reference_vector()
    for _ in range(60):
        bandit.observe(state, "p|known", vector, 0.5, gamma=1.0)
    # Same posterior mean; the under-observed arm keeps a wider bound.
    assert known.bonus(vector) < fresh.bonus(vector)
    choice = bandit.choose(state, vector, free_ids=["p|known", "p|fresh"],
                           epsilon=0.0, rng=_NoExplore(0))
    assert choice[0] == "p|fresh"
    assert choice[3] is False


def test_sherman_morrison_matches_naive_inverse():
    state = bandit.new_state()
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.5, prior_n=8)
    matrix = [[8.0 if i == j else 0.0 for j in range(12)] for i in range(12)]
    rng = random.Random(11)
    for _ in range(9):
        vector = [rng.uniform(-1.0, 1.0) for _ in range(12)]
        bandit.observe(state, "p|x", vector, 1.0, gamma=1.0)
        for i in range(12):
            for j in range(12):
                matrix[i][j] += vector[i] * vector[j]
    expected = _inverse(matrix)
    for i in range(12):
        for j in range(12):
            assert arm.a_inv[i][j] == pytest.approx(expected[i][j], rel=1e-9, abs=1e-9)


def test_gamma_shrinks_b():
    arm = bandit.prior_state("p|x", prior_mean=0.9, prior_n=10)
    before = math.sqrt(sum(value * value for value in arm.b))
    bandit.forget(arm, 0.5)
    after = math.sqrt(sum(value * value for value in arm.b))
    assert after == pytest.approx(before / 2.0)
    assert after < before


def test_forget_scales_a_inv_by_the_inverse_of_gamma():
    state = bandit.new_state(dim=3, now=0.0)
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.5, prior_n=8)
    for vector in ([1.0, 0.5, 0.25], [0.0, 1.0, 0.0], [0.3, 0.3, 0.9]):
        bandit.observe(state, "p|x", vector, 0.7, gamma=1.0)
    before = [row[:] for row in arm.a_inv]
    matrix = _inverse(before)  # A, not A⁻¹
    bandit.forget(arm, 0.25)
    scaled = [[0.25 * value for value in row] for row in matrix]  # γA
    expected = _inverse(scaled)
    for i in range(3):
        for j in range(3):
            assert arm.a_inv[i][j] == pytest.approx(expected[i][j], abs=1e-9)
            assert arm.a_inv[i][j] == pytest.approx(before[i][j] / 0.25, abs=1e-9)


def test_alpha_decays_between_configured_endpoints():
    assert bandit.alpha_at(0) == pytest.approx(bandit.DEFAULT_ALPHA_MAX)
    assert bandit.alpha_at(20000) == pytest.approx(
        bandit.DEFAULT_ALPHA_MIN + (bandit.DEFAULT_ALPHA_MAX - bandit.DEFAULT_ALPHA_MIN)
        / math.e)
    assert bandit.alpha_at(10**9) == pytest.approx(bandit.DEFAULT_ALPHA_MIN)
    conf = bandit.BanditConfig(alpha_min=0.2, alpha_max=0.4, alpha_decay=1000)
    assert conf.alpha(0) == pytest.approx(0.4)
    assert conf.alpha(10**9) == pytest.approx(0.2)


def test_propensities_sum_to_one_over_free_arms():
    arms = {key: bandit.prior_state(key, prior_mean=0.5, prior_n=8)
            for key in ("p|a", "p|b", "p|c")}
    out = bandit.propensities(arms, free_ids=list(arms), epsilon=0.3, greedy="p|a")
    assert sum(out.values()) == pytest.approx(1.0)
    assert out["p|a"] == pytest.approx(0.7 + 0.1)
    assert out["p|b"] == pytest.approx(0.1)


def test_paid_greedy_arm_has_propensity_one_and_is_never_explored():
    state = bandit.new_state()
    bandit.ensure_arm(state, "paid|x", prior_mean=0.9, prior_n=8, free=False)
    bandit.ensure_arm(state, "free|y", prior_mean=0.1, prior_n=8, free=True)
    choice = bandit.choose(state, bandit.reference_vector(), free_ids=["free|y"],
                           epsilon=0.5, rng=_AlwaysExplore(0))
    assert choice[0] == "paid|x"
    assert choice[1] == 1.0
    assert choice[3] is False
    out = bandit.propensities(state, free_ids=["free|y"], epsilon=0.5, greedy="paid|x")
    assert out == {"free|y": 0.0, "paid|x": 1.0}


def test_choose_propensity_for_the_picked_free_arm():
    state = bandit.new_state()
    for key, mean in (("p|a", 0.9), ("p|b", 0.1)):
        bandit.ensure_arm(state, key, prior_mean=mean, prior_n=8)
    vector = bandit.reference_vector()
    greedy = bandit.choose(state, vector, free_ids=["p|a", "p|b"], epsilon=0.1,
                           rng=_NoExplore(0))
    assert greedy[0] == "p|a"
    assert greedy[1] == pytest.approx(0.9 + 0.05)
    assert greedy[3] is False
    explored = bandit.choose(state, vector, free_ids=["p|a", "p|b"], epsilon=0.1,
                             rng=_AlwaysExplore(0))
    assert explored[0] == "p|b"
    assert explored[1] == pytest.approx(0.05)
    assert explored[3] is True
    assert sum(bandit.propensities(
        state, free_ids=["p|a", "p|b"], epsilon=0.1, greedy="p|a").values()) == 1.0


def test_exploration_that_lands_on_the_greedy_arm_keeps_its_full_propensity():
    state = bandit.new_state()
    for key, mean in (("p|a", 0.9), ("p|b", 0.1)):
        bandit.ensure_arm(state, key, prior_mean=mean, prior_n=8)
    vector = bandit.reference_vector()
    # epsilon=0.1, K=2: the greedy arm's marginal probability is
    # (1 - epsilon) + epsilon/K = 0.9 + 0.05 = 0.95 even when the exploration
    # branch picks it.
    picked = bandit.choose(state, vector, free_ids=["p|a", "p|b"], epsilon=0.1,
                           rng=_ExploreFirst(0))
    assert picked[0] == "p|a"
    assert picked[1] == pytest.approx(0.95)
    assert picked[3] is False


def test_forced_exploration_round_robins_the_undercovered_arm():
    state = bandit.new_state()
    for mean, key in ((0.9, "p|a"), (0.1, "p|b")):
        bandit.ensure_arm(state, key, prior_mean=mean, prior_n=8)
    counts = {"p|a": 300, "p|b": 0}
    arm, propensity, _, explored = bandit.choose(
        state, bandit.reference_vector(), free_ids=["p|a", "p|b"], epsilon=0.05,
        rng=_NoExplore(0), week_counts=counts, explore_floor=0.01)
    assert arm == "p|b"
    assert propensity == 1.0  # deterministic round-robin is not probabilistic
    assert explored is True


def test_choice_is_reproducible_with_a_fixed_seed():
    state = bandit.new_state()
    for mean, key in ((0.5, "p|a"), (0.5, "p|b"), (0.5, "p|c")):
        bandit.ensure_arm(state, key, prior_mean=mean, prior_n=8)
    first = bandit.choose(state, bandit.reference_vector(), free_ids=["p|a", "p|b", "p|c"],
                          epsilon=0.5, rng=random.Random(1234))
    second = bandit.choose(state, bandit.reference_vector(), free_ids=["p|a", "p|b", "p|c"],
                           epsilon=0.5, rng=random.Random(1234))
    assert first == second


def test_json_round_trip_is_deterministic():
    state = bandit.new_state(dim=12)
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.6, prior_n=8)
    bandit.observe(state, "p|x", bandit.reference_vector(), 1.0, gamma=0.999,
                   task_id="t1", decision_id="d1")
    state.week_counts = {"p|x": 3}
    encoded = bandit.to_json(state)
    restored = bandit.from_json(encoded)
    assert bandit.to_json(restored) == encoded
    assert restored.arms["p|x"].n == 1
    assert restored.pending[-1]["task_id"] == "t1"
    assert restored.week_counts == {"p|x": 3}
    assert arm.n == 1


def test_to_json_sanitises_a_poisoned_arm_instead_of_failing():
    state = bandit.new_state(dim=3)
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.6, prior_n=5)
    arm.b[0] = float("inf")
    encoded = bandit.to_json(state)  # allow_nan=False would raise without the guard
    payload = json.loads(encoded)
    rebuilt = payload["arms"]["p|x"]
    ref = bandit.reference_vector(3)
    assert rebuilt["b"][0] == pytest.approx(5 * 0.6 * ref[0])
    assert all(math.isfinite(value) for value in rebuilt["b"])
    restored = bandit.from_json(encoded)
    assert all(math.isfinite(value) for value in restored.arms["p|x"].b)


def test_stale_or_foreign_arm_restarts_from_its_prior():
    payload = {"dim": 3, "arms": {"p|x": {"a_inv": [[1.0, 0.0]], "b": [0.1],
                                           "prior_mean": 0.4, "prior_n": 5,
                                           "n": 7, "alpha": 0.3}}}
    restored = bandit.from_json(payload)
    arm = restored.arms["p|x"]
    assert arm.dim == 3
    assert arm.n == 7
    assert arm.a_inv[0][0] == pytest.approx(1.0 / 5.0)
    assert arm.a_inv[1][1] == pytest.approx(1.0 / 5.0)


def test_non_finite_state_falls_back_to_the_prior_and_counts_a_repair():
    state = bandit.new_state(dim=3)
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.6, prior_n=4)
    arm.a_inv[1][1] = float("nan")
    bandit.observe(state, "p|x", [1.0, 0.5, 0.2], 1.0, gamma=1.0)
    repaired = state.arms["p|x"]
    # The bad arm restarts from its prior (n reset to 0) and then takes the new
    # observation, so it matches a fresh prior + the same single update.
    reference = bandit.new_state(dim=3)
    bandit.ensure_arm(reference, "p|x", prior_mean=0.6, prior_n=4)
    bandit.observe(reference, "p|x", [1.0, 0.5, 0.2], 1.0, gamma=1.0)
    expected = reference.arms["p|x"]
    assert repaired.n == 1
    assert state.repairs == 1
    for i in range(3):
        for j in range(3):
            assert repaired.a_inv[i][j] == pytest.approx(expected.a_inv[i][j], abs=1e-9)
    assert all(math.isfinite(value) for row in repaired.a_inv for value in row)
    parsed = bandit.arm_from_parts("p|x", dim=3, a_inv=[[float("inf")] * 3] * 3,
                                   b=[1.0, 2.0, 3.0], prior_mean=0.3, prior_n=5)
    assert all(math.isfinite(value) for row in parsed.a_inv for value in row)


def test_negative_curvature_arm_is_repaired_before_the_update():
    state = bandit.new_state(dim=2)
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.5, prior_n=4)
    # Not positive definite: this direction has xᵀA⁻¹x < 0, so Sherman–Morrison
    # would produce a garbage inverse.
    arm.a_inv = [[1.0, 2.0], [2.0, 1.0]]
    bandit.observe(state, "p|x", [1.0, -1.0], 1.0, gamma=1.0)
    repaired = state.arms["p|x"]
    assert state.repairs >= 1
    assert repaired.a_inv[0][0] > 0.0
    assert repaired.a_inv[1][1] > 0.0


def test_priors_are_applied_once_and_never_reinjected():
    state = bandit.new_state()
    arm = bandit.ensure_arm(state, "p|x", prior_mean=0.5, prior_n=8)
    vector = bandit.reference_vector()
    for _ in range(20):
        bandit.observe(state, "p|x", vector, 1.0, gamma=1.0)
    before = sum(theta * x for theta, x in zip(arm.theta, vector, strict=False))
    assert before > 0.5
    # Re-asking for the arm only refreshes the prior metadata; it does not
    # append a pseudo-observation or move the evidence.
    again = bandit.ensure_arm(state, "p|x", prior_mean=0.1, prior_n=8)
    after = sum(theta * x for theta, x in zip(again.theta, vector, strict=False))
    assert after == pytest.approx(before)
    assert again.n == 20
    assert not hasattr(bandit, "refresh_priors")


def test_config_reads_the_catalog_block_with_defaults():
    conf = bandit.config_from_policy(
        {"routing": {"bandit": {"enabled": True, "epsilon": 0.2, "alpha_min": 0.8,
                                "alpha_max": 0.2, "gamma_half_life_updates": 100}}})
    assert conf.enabled is True
    assert conf.epsilon == pytest.approx(0.2)
    assert conf.alpha_max == pytest.approx(0.8)  # never below alpha_min
    assert conf.gamma() == pytest.approx(0.5 ** 0.01)
    default = bandit.config(None)
    assert default.enabled is False
    assert default.epsilon == pytest.approx(0.05)
    assert default.gamma() < 1.0
    assert default.floor_decisions() == 100


def test_one_observation_is_credited_to_one_arm_only():
    state = bandit.new_state()
    bandit.ensure_arm(state, "p|served", prior_mean=0.5, prior_n=8)
    bandit.ensure_arm(state, "p|shadow", prior_mean=0.5, prior_n=8)
    bandit.observe(state, "p|served", bandit.reference_vector(), 1.0, task_id="t1")
    assert state.arms["p|served"].n == 1
    assert state.arms["p|shadow"].n == 0
    assert [item["task_id"] for item in state.pending] == ["t1"]


def test_observe_creates_an_unknown_arm_from_the_cold_prior():
    state = bandit.new_state()
    arm = bandit.observe(state, "new|model", [0.0] * 12, 0.5)
    assert arm.n == 1
    assert arm.prior_mean == pytest.approx(bandit.COLD_PRIOR)
    assert arm.prior_n == pytest.approx(bandit.PRIOR_N_COLD)
