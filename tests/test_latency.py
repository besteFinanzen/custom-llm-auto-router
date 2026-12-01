"""Shrunk latency estimates for the cost-per-successful-turn policy."""
from __future__ import annotations

import pytest

from latency import (
    DEFAULT_OUTPUT_TOKENS,
    DEFAULT_PRIOR_MS,
    LatencyEstimate,
    estimate,
    expected_seconds,
    shrink,
    tokens_per_second,
)


def test_prior_when_no_observation():
    est = estimate({}, "p/m")

    assert est.source == "prior"
    assert est.samples == 0
    assert est.p50_ms == pytest.approx(DEFAULT_PRIOR_MS)
    assert est.p95_ms == pytest.approx(DEFAULT_PRIOR_MS * 2)
    assert est.ttft_ms == pytest.approx(DEFAULT_PRIOR_MS * 0.25)


def test_observations_are_shrunk_by_sample_count():
    est = estimate({"p/m": {"rt_latency_p50_ms": 1000, "rt_latency_p95_ms": 2000,
                            "rt_ttft_p50_ms": 100, "rt_requests": 100}},
                   "p/m")

    assert est.source == "observed"
    assert est.samples == 100
    # (100 * 1000 + 20 * 8000) / 120
    assert est.p50_ms == pytest.approx(2166.6667, rel=1e-4)
    # (100 * 2000 + 20 * 16000) / 120
    assert est.p95_ms == pytest.approx(4333.3333, rel=1e-4)
    # (100 * 100 + 20 * 2000) / 120
    assert est.ttft_ms == pytest.approx(416.6667, rel=1e-4)


def test_missing_p95_is_twice_the_estimated_p50():
    est = estimate({"p/m": {"rt_latency_p50_ms": 500, "rt_requests": 10}}, "p/m")

    assert est.p95_ms == pytest.approx(est.p50_ms * 2)


def test_ttft_never_exceeds_p50_and_invalid_values_are_ignored():
    est = estimate({"p/m": {"rt_latency_p50_ms": 100, "rt_ttft_p50_ms": 900,
                            "rt_requests": True}}, "p/m")

    assert est.ttft_ms <= est.p50_ms
    assert est.samples == 0  # booleans are not counts
    assert est.source == "prior"


def test_negative_metrics_fall_back_to_prior():
    est = estimate({"p/m": {"rt_latency_p50_ms": -1, "rt_requests": -5}}, "p/m")

    assert est.p50_ms == pytest.approx(DEFAULT_PRIOR_MS)
    assert est.samples == 0


def test_shrink_without_observation_returns_prior():
    assert shrink(None, 4000, samples=10) == pytest.approx(4000)
    assert shrink(1000, 4000, samples=0, prior_n=0) == pytest.approx(1000)


def test_expected_seconds_scales_with_output_size():
    est = LatencyEstimate(p50_ms=2000, p95_ms=4000, ttft_ms=500, samples=50,
                          source="observed")

    assert expected_seconds(est, output_tokens=1000) == pytest.approx(2.0)
    assert expected_seconds(est, output_tokens=2000,
                            observed_output_tokens=1000) == pytest.approx(4.0)
    assert expected_seconds(est, output_tokens=10,
                            observed_output_tokens=1000) == pytest.approx(0.02)
    # Unknown observed length: no throughput correction.
    assert expected_seconds(est, output_tokens=9999) == pytest.approx(2.0)


def test_expected_seconds_and_throughput_handle_zero_latency():
    est = LatencyEstimate(p50_ms=0, p95_ms=0, ttft_ms=0, samples=1, source="observed")

    assert expected_seconds(est, output_tokens=100) == 0.0
    assert tokens_per_second(est) == 0.0


def test_tokens_per_second_uses_observed_completion_length():
    est = LatencyEstimate(p50_ms=2000, p95_ms=4000, ttft_ms=500, samples=50,
                          source="observed")

    assert tokens_per_second(est, observed_output_tokens=500) == pytest.approx(250)
    assert tokens_per_second(est) == pytest.approx(DEFAULT_OUTPUT_TOKENS / 2.0)
    assert tokens_per_second(est, observed_output_tokens=-10) == 0.0
