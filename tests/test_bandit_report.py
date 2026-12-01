"""Off-policy evaluation: SNIPS, weights, bootstrap and the promotion gate."""
from __future__ import annotations

import pytest

from worktracker import bandit_report
from worktracker.bandit_report import ReportConfig, TaskSample


def _sample(task: str, arm: str, propensity: float | None, reward: float,
            p_hat: float | None = 0.5, shadow_chosen: str | None = None) -> TaskSample:
    return TaskSample(task_id=task, reward=reward, propensity=propensity,
                      p_hat=p_hat, arm=arm, shadow_chosen=shadow_chosen)


def test_snips_over_three_tasks_matches_hand_computation():
    samples = [
        _sample("t1", "fake/a", 0.6, 1.0, p_hat=0.8),
        _sample("t2", "fake/b", 0.5, 0.0, p_hat=0.6),
        _sample("t3", "fake/c", 0.1, 1.0, p_hat=0.9),
    ]
    report = bandit_report.evaluate(samples, config=ReportConfig(resamples=200))
    assert report["n_tasks"] == 3
    assert report["snips"] == pytest.approx(35 / 41, abs=1e-6)
    assert report["dm"] == pytest.approx(2.3 / 3, abs=1e-6)
    assert report["ess"] == pytest.approx(1681 / 961, abs=1e-3)
    assert report["disagreement_pct"] == pytest.approx(
        abs(35 / 41 - 2.3 / 3) / (2.3 / 3) * 100, abs=1e-3)
    assert report["promote"] is False  # only three tasks


def test_weights_clip_at_the_bound():
    sample = _sample("t1", "fake/a", 0.001, 1.0)
    assert bandit_report.weights([sample]) == [10.0]
    assert bandit_report.weights([sample], clip=3.0) == [3.0]


def test_weights_are_zero_for_unknown_arms_and_invalid_propensity():
    samples = [_sample("t1", "fake/a", 0.5, 1.0), _sample("t2", "fake/b", None, 1.0)]
    out = bandit_report.weights(samples, arms=["fake/a"])
    assert out[0] == pytest.approx(2.0)
    assert out[1] == 0.0
    assert bandit_report.weights([_sample("t3", "fake/a", 0.0, 1.0)]) == [0.0]
    # Above 1 is not a probability: skip it instead of clipping to 10x.
    assert bandit_report.weights([_sample("t4", "fake/a", 1.5, 1.0)]) == [0.0]


def test_policy_arm_set_widens_the_target_policy():
    samples = [_sample("t1", "fake/a", 0.5, 1.0)]
    narrow = bandit_report.weights(samples, arms=["fake/a"])[0]
    wide = bandit_report.weights(samples, arms=["fake/a", "fake/b", "fake/c", "fake/d"])[0]
    assert narrow == pytest.approx(2.0)
    assert wide == pytest.approx(0.5)


def test_task_level_bootstrap_is_reproducible():
    samples = [_sample(f"t{index}", f"fake/{index % 3}",
                       0.2 + (index % 3) * 0.1, float(index % 2))
               for index in range(20)]
    first = bandit_report.evaluate(samples, config=ReportConfig(seed=99, resamples=50))
    second = bandit_report.evaluate(samples, config=ReportConfig(seed=99, resamples=50))
    assert first == second
    assert first["ci_low"] <= first["ci_high"]
    other = bandit_report.evaluate(samples, config=ReportConfig(seed=100, resamples=50))
    assert other["ci_low"] == pytest.approx(first["ci_low"], abs=0.2)


def test_empty_input_returns_zeros_and_never_divides_by_zero():
    assert bandit_report.evaluate([]) == bandit_report.empty_report()
    zero = [_sample("t1", "fake/a", 0.0, 1.0, p_hat=0.0)]
    report = bandit_report.evaluate(zero)
    assert report["snips"] == 0.0
    assert report["ess"] == 0.0
    assert report["promote"] is False


def test_large_disagreement_blocks_promotion():
    samples = [_sample(f"t{index}", "fake/a", 0.5, 1.0, p_hat=0.5)
               for index in range(250)]
    report = bandit_report.evaluate(samples, config=ReportConfig(resamples=50))
    assert report["n_tasks"] == 250
    assert report["snips"] == pytest.approx(1.0)
    assert report["dm"] == pytest.approx(0.5)
    assert report["disagreement_pct"] == pytest.approx(100.0, abs=0.01)
    assert report["promote"] is False


def test_consistent_estimators_promote_only_after_enough_tasks():
    samples = [_sample(f"t{index}", "fake/a", 1.0, 0.8, p_hat=0.8)
               for index in range(250)]
    report = bandit_report.evaluate(samples, config=ReportConfig(resamples=50))
    assert report["snips"] == pytest.approx(0.8)
    assert report["disagreement_pct"] == 0.0
    assert report["promote"] is True
    few = bandit_report.evaluate(samples[:50], config=ReportConfig(resamples=50))
    assert few["promote"] is False


def test_wide_interval_blocks_promotion():
    # Alternating 0/1 rewards give a wide bootstrap interval at this sample size.
    samples = [_sample(f"t{index}", "fake/a", 0.5, float(index % 2))
               for index in range(30)]
    report = bandit_report.evaluate(
        samples, config=ReportConfig(resamples=300, min_tasks=1))
    assert report["ci_high"] - report["ci_low"] > 0.15
    assert report["promote"] is False


def test_tiny_effective_sample_size_blocks_promotion():
    # 250 tasks but only 40 carry the evaluated arm, so ESS = 40 even though the
    # point estimates agree.  Without the ESS gate this would promote.
    samples = [_sample(f"t{index}", "fake/a" if index < 40 else "fake/b",
                       1.0, 0.8, p_hat=0.8) for index in range(250)]
    loose = bandit_report.evaluate(
        samples, arms=["fake/a"], config=ReportConfig(resamples=50, min_ess=0.0))
    gate = bandit_report.evaluate(
        samples, arms=["fake/a"], config=ReportConfig(resamples=50))
    assert gate["ess"] == pytest.approx(40.0)
    assert gate["min_ess"] == bandit_report.DEFAULT_MIN_ESS
    assert gate["disagreement_pct"] == 0.0
    assert loose["promote"] is True
    assert gate["promote"] is False


def test_arms_from_policy_accepts_display_ids_and_mappings():
    policy = {"routing": {"bandit": {"evaluate_arms": [
        "fake/a", {"id": "e-infra/kimi"}, {"model": "fake2/cheap"}]}}}
    assert set(bandit_report.arms_from_policy(policy)) == {
        "fake|a", "e_infra|kimi", "fake2|cheap"}
    assert bandit_report.arms_from_policy(None) == []


def test_served_arm_differs_from_the_policy_pick_without_inflating_snips():
    # Two rows, target arms = both logged arms so pi_new = 0.5.
    # t1 was served by the deterministic static order (propensity 1.0) even
    # though the policy would have picked fake/b; t2 was policy-served at 0.5.
    # Weights are 0.5/1.0 = 0.5 and 0.5/0.5 = 1.0, so SNIPS = 0.5 / 1.5 = 1/3.
    # Logging the policy's epsilon propensity (0.05) for t1 would instead give
    # weight 10 and SNIPS = 10 / 11, the bug this test pins down.
    samples = [
        _sample("t1", "fake/a", 1.0, 1.0, p_hat=0.0, shadow_chosen="fake/b"),
        _sample("t2", "fake/b", 0.5, 0.0, p_hat=0.0, shadow_chosen="fake/b"),
    ]
    report = bandit_report.evaluate(samples, config=ReportConfig(resamples=50))
    assert bandit_report.weights(samples) == [0.5, 1.0]
    assert report["snips"] == pytest.approx(1 / 3, abs=1e-6)
    assert report["snips"] != pytest.approx(10 / 11, abs=1e-3)


def test_report_skips_rows_with_invalid_propensity():
    samples = [
        _sample("t1", "fake/a", 1.0, 1.0, p_hat=1.0),
        _sample("t2", "fake/a", 0.0, 0.0, p_hat=0.0),   # zero -> infinite weight
        _sample("t3", "fake/a", 1.5, 0.0, p_hat=0.0),   # > 1 is not a probability
    ]
    assert bandit_report.weights(samples) == [1.0, 0.0, 0.0]
    report = bandit_report.evaluate(samples, arms=["fake/a"],
                                    config=ReportConfig(resamples=50))
    assert report["snips"] == pytest.approx(1.0)
    assert report["ess"] == pytest.approx(1.0)


def test_failover_rows_are_excluded_from_snips_but_stay_in_dm():
    # t1/t2 were policy draws; t3 was an execution-level failover, logged with
    # propensity 0.0 because the served arm is not a draw from the policy.
    base = [
        _sample("t1", "fake/a", 1.0, 1.0),
        _sample("t2", "fake/a", 0.5, 0.0),
    ]
    failover = _sample("t3", "fake/b", 0.0, 1.0, p_hat=1.0,
                       shadow_chosen="fake/b")
    rows = [*base, failover]
    # Failover arm must not dilute pi_new either: only fake/a remains eligible.
    assert bandit_report.weights(rows) == [1.0, 2.0, 0.0]
    without = bandit_report.evaluate(base, config=ReportConfig(resamples=50))
    with_row = bandit_report.evaluate(rows, config=ReportConfig(resamples=50))
    assert without["snips"] == pytest.approx(1 / 3, abs=1e-6)
    assert with_row["snips"] == pytest.approx(without["snips"], abs=1e-6)
    # The direct method (and the task count) still include the failover row.
    assert with_row["dm"] > without["dm"]
    assert with_row["n_tasks"] == 3
