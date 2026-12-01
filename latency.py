"""Latency estimates for the cost-per-successful-turn policy.

The router already records p50/p95 latency and time-to-first-token per model in
`router_model_stats`.  A model with three observations must not look better than
one with three hundred, so every observed percentile is shrunk toward a fixed
prior by sample count:

    value = (n * observed + prior_n * prior) / (n + prior_n)

`n` is `rt_requests` in the observed-metrics mapping, i.e. the number of
attempts behind the percentile.  With no observations the estimate is the prior
(`source == "prior"`).

The objective needs *seconds for this request*, not seconds for an average
completion, so `expected_seconds` applies a linear throughput correction from
the observed p50 and the median completion length: a request that asks for twice
the observed output tokens is expected to take twice as long.  Without an
observed completion length there is nothing to scale against and the p50 is used
as-is (`p50_ms / 1000`).

Pure standard library; no storage, DB or network.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_PRIOR_MS = 8000.0
DEFAULT_PRIOR_N = 20.0
# Time to first token is a fraction of the full-response p50 prior.
TTFT_PRIOR_SHARE = 0.25
# Assumed completion length when no median output length has been observed.
DEFAULT_OUTPUT_TOKENS = 1000.0


@dataclass(frozen=True)
class LatencyEstimate:
    """Shrunk latency numbers for one model, in milliseconds."""

    p50_ms: float
    p95_ms: float
    ttft_ms: float
    samples: int
    source: str


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number >= 0 else None


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def shrink(observed: float | None, prior: float, *, samples: int,
           prior_n: float = DEFAULT_PRIOR_N) -> float:
    """Weighted blend of an observation and its prior by sample count."""
    if observed is None:
        return max(0.0, float(prior))
    n = max(0, int(samples))
    weight = float(prior_n)
    if n + weight <= 0:
        return max(0.0, float(observed))
    return (n * float(observed) + weight * max(0.0, float(prior))) / (n + weight)


def estimate(metrics: Mapping[str, Mapping] | None, model_id: str, *,
             prior_ms: float = DEFAULT_PRIOR_MS,
             prior_n: float = DEFAULT_PRIOR_N) -> LatencyEstimate:
    """Shrunk p50/p95/ttft for `model_id`, read from observed metrics.

    Reads `rt_latency_p50_ms`, `rt_latency_p95_ms`, `rt_ttft_p50_ms` and
    `rt_requests`.  A missing p95 falls back to twice the estimated p50 (a
    response's tail is normally about double its median); a missing p50 or ttft
    falls back to the prior.  `source` is "observed" only when at least one
    sample backs the numbers.
    """
    observed: Mapping = (metrics or {}).get(model_id) or {}
    samples = _count(observed.get("rt_requests"))
    prior = max(1.0, float(prior_ms))
    n = max(0.0, float(prior_n))

    p50 = shrink(_number(observed.get("rt_latency_p50_ms")), prior,
                 samples=samples, prior_n=n)
    observed_p95 = _number(observed.get("rt_latency_p95_ms"))
    p95 = (shrink(observed_p95, prior * 2.0, samples=samples, prior_n=n)
           if observed_p95 is not None else p50 * 2.0)
    ttft = shrink(_number(observed.get("rt_ttft_p50_ms")), prior * TTFT_PRIOR_SHARE,
                  samples=samples, prior_n=n)
    return LatencyEstimate(
        p50_ms=p50,
        p95_ms=max(p95, p50),
        ttft_ms=max(0.0, min(ttft, p50)),
        samples=samples,
        source="observed" if samples > 0 else "prior",
    )


def expected_seconds(est: LatencyEstimate, *, output_tokens: float,
                     observed_output_tokens: float | None = None) -> float:
    """Expected wall-clock seconds for a completion of `output_tokens`.

    The observed p50 is the latency of an average completion of
    `observed_output_tokens`; scaling it linearly by the requested output size
    gives the throughput correction the objective needs.  Without an observed
    completion length the p50 is returned unchanged (`p50_ms / 1000`).
    """
    base = max(0.0, float(est.p50_ms)) / 1000.0
    if base <= 0:
        return 0.0
    tokens = max(0.0, float(output_tokens))
    if observed_output_tokens is None:
        return base
    observed_tokens = float(observed_output_tokens)
    if observed_tokens <= 0:
        return base
    return base * (tokens / observed_tokens)


def tokens_per_second(est: LatencyEstimate, *,
                      observed_output_tokens: float | None = None) -> float:
    """Completion throughput implied by the p50 and the observed output length.

    Falls back to assuming a `DEFAULT_OUTPUT_TOKENS` completion when no median
    output length has been observed.
    """
    seconds = max(0.0, float(est.p50_ms)) / 1000.0
    if seconds <= 0:
        return 0.0
    tokens = observed_output_tokens if observed_output_tokens is not None \
        else DEFAULT_OUTPUT_TOKENS
    tokens = max(0.0, float(tokens))
    return tokens / seconds
