"""Cost-per-successful-turn ordering layer (shadow mode first).

`selector.rank_candidates()` stays the eligibility gate: cost ceilings, context
windows, tools, cooldowns, failures and balances.  This module only *reorders*
the survivors.  For every candidate it estimates

    cost per successful turn = (cost * (1+lambda_budget) + lambda_time * seconds
                               + lambda_steer * (1 - p_hat)) / p_hat

`p_hat` starts from the static rank score (`selector.score / 100`) and is
shrunk toward the admission prior (`admission.admission_prior`) and the router's
observed success rate, so the many discovered arms with identical seed ranks
stop looking alike.  Candidates below the task-class floor are dropped, and a
provider whose share of recent requests is over the cap is only skipped when an
under-cap candidate is competitive.

The layer runs in shadow by default (`policy.routing.shadow: true`): the gateway
serves the static order and records what the policy would have chosen.  Pure
module - no database, no network, no file reads.  The gateway passes admission
priors in through `stats` so `APP_MODE=router` needs no tracker.
"""
from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from catalog import Model
from latency import estimate as latency_estimate
from latency import expected_seconds
from selector import Ranks, blended_cost, effective, score

DEFAULT_LAMBDAS = (0.0, 0.0002, 0.25)  # budget, time, steer
DEFAULT_FLOORS = {"mechanical": 0.55, "standard": 0.70, "hard": 0.80}
DEFAULT_PROVIDER_SHARE_CAP = 0.60
DEFAULT_PROVIDER_SHARE_SOFTNESS = 1.5
DEFAULT_PRIOR_N = 8.0
DEFAULT_PRIOR_N_COLD = 25.0
MIN_P_HAT = 0.01


class BanditView(Protocol):
    """Minimal read-only bandit surface used by `select` (optional)."""

    epsilon: float

    def free_models(self) -> set[str]: ...

    def ucb(self, model_id: str, p_hat: float) -> float: ...


@dataclass(frozen=True)
class Lambdas:
    budget: float = DEFAULT_LAMBDAS[0]
    time: float = DEFAULT_LAMBDAS[1]
    steer: float = DEFAULT_LAMBDAS[2]


@dataclass(frozen=True)
class Scored:
    """One candidate with the numbers the objective needs."""

    model: Model
    cost_usd: float
    blended: float
    p_hat: float
    latency_s: float
    ucb: float
    source: str
    floor: float = 0.0


@dataclass(frozen=True)
class Selection:
    """Result of the reordering pass, including what shadow mode would serve."""

    ordered: list[Model]
    chosen: Model | None
    scored: list[Scored]
    p_hat: float
    floor: float
    task_class: str
    hard: bool
    explored: bool
    arm: str | None
    propensity: float
    shadow: bool
    shadow_chosen: str | None
    # Candidates that cleared every hard constraint but not the probability
    # floor (or were set aside by the provider-share cap).  They stay usable for
    # failover, so `ordered` appends them after the priority candidates.
    benched: list[Scored] = field(default_factory=list)
    # True when at least one candidate missed the floor (or nothing cleared it),
    # as opposed to every benched candidate merely exceeding the share cap.
    floor_unmet: bool = False


def _float(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(default)
    return float(value)


def _mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _routing(policy: Mapping | None) -> Mapping:
    return _mapping(_mapping(policy).get("routing"))


def _preset_name(preset: Mapping | str | None) -> str:
    if isinstance(preset, str):
        return preset
    return str(_mapping(preset).get("name") or "")


def _preset_map(preset: Mapping | str | None) -> dict[str, Any]:
    return dict(preset) if isinstance(preset, Mapping) else {}


def _clip(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- #
# configuration helpers
# --------------------------------------------------------------------------- #
def _lambdas_from(mapping: Any, base: Lambdas) -> Lambdas:
    data = _mapping(mapping)
    return Lambdas(
        budget=max(0.0, _float(data.get("budget"), base.budget)),
        time=max(0.0, _float(data.get("time"), base.time)),
        steer=max(0.0, _float(data.get("steer"), base.steer)),
    )


def lambdas_for(preset: Mapping | str | None, policy: Mapping | None) -> Lambdas:
    """Budget/time/steer weights for `preset`.

    Precedence: `policy.routing.lambdas` -> `presets.<name>.lambdas` ->
    `policy.routing.lambda_overrides.<name>`.  Negative values are clamped to 0.
    """
    routing = _routing(policy)
    lambdas = _lambdas_from(routing.get("lambdas"), Lambdas())
    name = _preset_name(preset)
    lambdas = _lambdas_from(_preset_map(preset).get("lambdas"), lambdas)
    overrides = _mapping(routing.get("lambda_overrides"))
    if name:
        lambdas = _lambdas_from(overrides.get(name), lambdas)
    return lambdas


def floor_for(task_class: str, preset: Mapping | str | None,
              policy: Mapping | None) -> float:
    """Minimum `p_hat` for a task class, per preset overrides and policy."""
    routing = _routing(policy)
    floors = dict(DEFAULT_FLOORS)
    floors.update({str(key): _float(value, DEFAULT_FLOORS.get(str(key), 0.0))
                   for key, value in _mapping(routing.get("floors")).items()})
    name = _preset_name(preset)
    for key, value in _mapping(_preset_map(preset).get("floors")).items():
        if str(key) in floors:
            floors[str(key)] = _float(value, floors[str(key)])
    overrides = _mapping(_mapping(routing.get("floor_overrides")).get(name)) if name else {}
    for key, value in _mapping(overrides).items():
        if str(key) in floors:
            floors[str(key)] = _float(value, floors[str(key)])
    key = task_class if task_class in floors else "standard"
    return _clip(floors[key], 0.0, 1.0)


def lambda_budget(utilisation: float, blocked: bool = False) -> float:
    """Budget pressure multiplier, quantised to four levels.

    ``0`` under 60% utilisation, ``0.5`` from 60%, ``2`` from 80%, and ``10``
    from 95% or as soon as the budget gate blocks a request.
    """
    if blocked:
        return 10.0
    used = _float(utilisation, 0.0)
    if used >= 0.95:
        return 10.0
    if used >= 0.80:
        return 2.0
    if used >= 0.60:
        return 0.5
    return 0.0


def request_cost(model: Model, ranks: Ranks, *, tokens_in: float,
                 tokens_out: float) -> float:
    """Dollars for this request at the model's effective price."""
    cost_in, cost_out, _, _ = effective(model, ranks)
    return max(0.0, float(tokens_in)) / 1e6 * cost_in + \
        max(0.0, float(tokens_out)) / 1e6 * cost_out


# --------------------------------------------------------------------------- #
# probability of success
# --------------------------------------------------------------------------- #
def shrink_p_hat(base: float, admission: float | None, observed_rate: float | None, *,
                 samples: int, prior_n: float = DEFAULT_PRIOR_N,
                 prior_n_cold: float = DEFAULT_PRIOR_N_COLD) -> tuple[float, str]:
    """Blend rank score, admission prior and observed success rate.

    All three inputs are rates in [0, 1].  The blend is a weighted average with
    pseudo-counts as weights:

    * the rank score carries `prior_n_cold` while the arm has no router
      observations and `prior_n` afterwards (benchmark evidence is wide, but
      measured behaviour should win quickly);
    * the admission prior carries `prior_n` (an independent probe measurement);
    * the observed success rate carries `samples` (actual router attempts).

    Returns `(p_hat, source)` where source names the strongest evidence used.
    """
    n = max(0, int(samples))
    weights = prior_n_cold if n == 0 else prior_n
    total = weights * _clip(base)
    weight_sum = weights
    if admission is not None:
        total += prior_n * _clip(float(admission))
        weight_sum += prior_n
    if observed_rate is not None and n > 0:
        total += n * _clip(float(observed_rate))
        weight_sum += n
    p_hat = total / weight_sum if weight_sum > 0 else _clip(base)
    if n > 0:
        source = "observed"
    elif admission is not None:
        source = "admission"
    else:
        source = "prior"
    return _clip(p_hat), source


def _observed_rate(observed: Mapping) -> float | None:
    value = observed.get("rt_success_rate")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return _clip(float(value) / 100.0)  # store reports percent


# --------------------------------------------------------------------------- #
# objective
# --------------------------------------------------------------------------- #
def objective(scored: Scored, *, lambdas: Lambdas) -> float | None:
    """Expected cost per successful turn; None when the candidate is infeasible.

    The floor lives on `Scored` so every call site is explicit about which
    threshold rejected the candidate.  `p_hat == 0` is also rejected: dividing
    by it would be infinite, not expensive.
    """
    if scored.p_hat < scored.floor or scored.p_hat <= 0:
        return None
    cost = scored.cost_usd * (1.0 + lambdas.budget)
    steer = lambdas.steer * (1.0 - _clip(scored.p_hat))
    return (cost + lambdas.time * max(0.0, scored.latency_s) + steer) / scored.p_hat


# --------------------------------------------------------------------------- #
# propensity
# --------------------------------------------------------------------------- #
def propensities(scored: Sequence[Scored], *, epsilon: float, chosen_id: str | None,
                 free_ids: Sequence[str]) -> dict[str, float]:
    """Epsilon-greedy selection probabilities over the post-filter candidates.

    Exploration draws uniformly from the free arms, exploitation always takes
    the greedy arm, so the map sums to 1 (or to 0 when there is nothing to
    choose).  With `epsilon == 0` it is a deterministic one-hot map.
    """
    ids = [item.model.id for item in scored]
    if not ids:
        return {}
    epsilon = _clip(float(epsilon))
    free = [mid for mid in free_ids if mid in ids]
    out = dict.fromkeys(ids, 0.0)
    greedy = chosen_id if chosen_id in out else ids[0]
    out[greedy] += 1.0 - epsilon
    if epsilon > 0 and free:
        share = epsilon / len(free)
        for mid in free:
            out[mid] += share
    elif epsilon > 0:
        out[greedy] += epsilon  # nobody to explore: stay greedy
    return out


def _free_ids(scored: Sequence[Scored], bandit: BanditView | None) -> list[str]:
    """Arms that cost nothing, optionally narrowed by the bandit view."""
    zero_cost = {item.model.id for item in scored
                 if item.cost_usd <= 0 and item.blended <= 0}
    declared = getattr(bandit, "free_models", None) if bandit is not None else None
    if callable(declared):
        try:
            allowed = {str(mid) for mid in declared()}
        except Exception:
            allowed = set()
        if allowed:
            zero_cost &= allowed
    return sorted(zero_cost)


def _ucb(model_id: str, p_hat: float, bandit: BanditView | None) -> float:
    """Optimism-adjusted probability; without a bandit the mean is the value."""
    if bandit is None:
        return p_hat
    fn = getattr(bandit, "ucb", None)
    if not callable(fn):
        return p_hat
    try:
        return float(fn(model_id, p_hat))
    except Exception:
        return p_hat


def _rate(value: Any) -> float | None:
    """A numeric rate in [0, 1], or None when absent/invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return _clip(float(value))


def _observed_output(value: Any, model_id: str) -> float | None:
    """Mean output length for `model_id`: per-model map first, scalar fallback."""
    if isinstance(value, Mapping):
        value = value.get(model_id)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number > 0 else None


# --------------------------------------------------------------------------- #
# selection
# --------------------------------------------------------------------------- #
def _provider_cap(candidates: list[Scored], *, objectives: Mapping[str, float],
                  shares: Mapping[str, float], cap: float,
                  softness: float) -> list[Scored]:
    """Drop over-cap providers unless no under-cap alternative is competitive."""
    if not shares or cap <= 0 or not candidates:
        return candidates

    def share_of(item: Scored) -> float:
        return _float(shares.get(item.model.provider), 0.0)

    over = [item for item in candidates if share_of(item) >= cap]
    under = [item for item in candidates if share_of(item) < cap]
    if not over or not under:
        return candidates
    best = min(objectives.values())
    if any(objectives[item.model.id] <= softness * best for item in under):
        return under
    return candidates  # cap is soft: nothing acceptable is left under it


def _bench_tail(scored: Sequence[Scored], kept: Sequence[Scored],
                objectives: Mapping[str, float]) -> list[Scored]:
    """Eligible candidates set aside by the probability floor or the share cap.

    They stay in the failover order after the priority candidates, so a 429 on
    the only model that clears the floor does not strand the request.  Hard
    rejections (blocklist, cooldown, balance, context/tools) never reach
    `select`, so only policy-level drops can appear here.  Capped-but-feasible
    items keep their objective; floor-dropped items have none and sort after
    them by probability, blended cost, then id (deterministic).
    """
    priority = {item.model.id for item in kept}

    def key(item: Scored) -> tuple[float, float, float, str]:
        value = objectives.get(item.model.id)
        return (float("inf") if value is None else value,
                -item.p_hat, item.blended, item.model.id)

    return sorted((item for item in scored if item.model.id not in priority), key=key)


def select(candidates: Sequence[Model], *, features: Any, preset: Mapping | str | None,
           policy: Mapping | None, ranks: Ranks, stats: Mapping | None = None,
           bandit: BanditView | None = None,
           metrics: Mapping[str, Mapping] | None = None,
           lambdas: Lambdas | None = None,
           rng: random.Random | None = None) -> Selection:
    """Reorder eligible `candidates` by expected cost per successful turn.

    `stats` carries the data the policy needs but must not fetch itself:
    `admission_prior` (model_id -> prior), `provider_share` (provider -> share
    of recent requests) and `output_tokens` (model_id -> mean completion length,
    or a single global fallback).  `metrics` is the router's observed per-model
    metrics (latency/success).  `lambdas` is the already-resolved weight set
    (preset and override precedence applied) so the gateway can raise
    `budget` to the live pressure floor; when omitted it is resolved here.
    `shadow_chosen` in the result is always the policy's pick, so the gateway
    can log what shadow mode would have served while keeping the static order.
    """
    routing = _routing(policy)
    stats = _mapping(stats)
    metrics = metrics or {}
    task_class = str(getattr(features, "task_class", "standard") or "standard")
    hard = task_class == "hard"
    floor = floor_for(task_class, preset, policy)
    if lambdas is None:
        lambdas = lambdas_for(preset, policy)
    admission = _mapping(stats.get("admission_prior"))
    bandit_conf = _mapping(routing.get("bandit"))
    prior_n = _float(bandit_conf.get("prior_n"), DEFAULT_PRIOR_N)
    prior_n_cold = _float(bandit_conf.get("prior_n_cold"), DEFAULT_PRIOR_N_COLD)
    output_tokens = features.output_reserve
    observed_outputs = stats.get("output_tokens")

    scored: list[Scored] = []
    for model in candidates:
        observed = _mapping(metrics.get(model.id))
        samples = int(_float(observed.get("rt_requests"), 0.0))
        admission_prior = _rate(admission.get(model.id))
        base = _clip(score(model, _preset_map(preset), ranks) / 100.0)
        p_hat, source = shrink_p_hat(
            base, admission_prior, _observed_rate(observed), samples=samples,
            prior_n=prior_n, prior_n_cold=prior_n_cold)
        cost_in, cost_out, _, _ = effective(model, ranks)
        latency = latency_estimate(metrics, model.id)
        scored.append(Scored(
            model=model,
            cost_usd=request_cost(model, ranks, tokens_in=features.prompt_tokens,
                                  tokens_out=output_tokens),
            blended=blended_cost(cost_in, cost_out),
            p_hat=p_hat,
            latency_s=expected_seconds(
                latency, output_tokens=output_tokens,
                observed_output_tokens=_observed_output(observed_outputs, model.id)),
            ucb=_ucb(model.id, p_hat, bandit),
            source=source,
            floor=floor,
        ))

    kept = [item for item in scored if item.p_hat >= floor]
    objectives: dict[str, float] = {}
    for item in kept:
        value = objective(item, lambdas=lambdas)
        if value is not None:
            objectives[item.model.id] = value
    kept = [item for item in kept if item.model.id in objectives]
    kept = _provider_cap(
        kept, objectives=objectives, shares=_mapping(stats.get("provider_share")),
        cap=_float(routing.get("provider_share_cap"), DEFAULT_PROVIDER_SHARE_CAP),
        softness=_float(routing.get("provider_share_softness"),
                        DEFAULT_PROVIDER_SHARE_SOFTNESS))
    kept.sort(key=lambda item: (objectives[item.model.id], -item.p_hat,
                                item.blended, item.model.id))
    benched = _bench_tail(scored, kept, objectives)
    floor_unmet = not kept or any(item.p_hat < item.floor for item in benched)

    shadow = bool(routing.get("shadow", True))
    shadow_chosen = kept[0].model.id if kept else None
    if not kept:
        return Selection(ordered=[], chosen=None, scored=[], p_hat=0.0, floor=floor,
                         task_class=task_class, hard=hard, explored=False, arm=None,
                         propensity=0.0, shadow=shadow, shadow_chosen=shadow_chosen,
                         benched=benched, floor_unmet=floor_unmet)

    gamma = _clip(_float(getattr(bandit, "epsilon", 0.0) if bandit is not None else 0.0,
                         0.0))
    free = _free_ids(kept, bandit)
    chosen = kept[0]
    explored = False
    picker = rng or random.Random()
    if bandit is not None and free and gamma > 0 and picker.random() < gamma:
        arm_id = picker.choice(free)
        chosen = next(item for item in kept if item.model.id == arm_id)
        explored = True

    priority = [chosen] + [item for item in kept if item.model.id != chosen.model.id]
    # Probabilities are over the greedy policy (exploration mass is separate),
    # but the logged propensity must be the one of the arm actually selected.
    probability = propensities(kept, epsilon=gamma if bandit is not None else 0.0,
                               chosen_id=kept[0].model.id, free_ids=free)
    return Selection(
        ordered=[item.model for item in priority] + [item.model for item in benched],
        chosen=chosen.model,
        scored=priority,
        p_hat=chosen.p_hat,
        floor=floor,
        task_class=task_class,
        hard=hard,
        explored=explored,
        arm=chosen.model.id,
        propensity=probability.get(chosen.model.id, 0.0),
        shadow=shadow,
        shadow_chosen=shadow_chosen,
        benched=benched,
        floor_unmet=floor_unmet,
    )
