"""Off-policy evaluation of the shadow LinUCB against the served policy.

The gateway logs, for every routed request, the arm the policy chose
(``router_decisions.arm``) and its probability under the behaviour policy
(``router_decisions.propensity``).  Task rewards arrive later in
``router_task_outcomes`` (one reward per task, ``reward_components->>'clean'``).
This module joins the two on ``decision_ids`` and answers one question: *would
promoting the shadow policy have been better than what we served?*

Two estimators are computed over the same tasks:

* **SNIPS** - self-normalised importance sampling,
  ``Σ w·r / Σ w`` with ``w = clip(pi_new / pi_logged, 0, max_weight)``.  The
  target policy ``pi_new`` is uniform over the evaluated arms (every logged arm,
  or the arm set named by a policy file); the logged propensity is the behaviour
  policy's probability of the arm that was actually chosen.
* **DM** - the direct method, ``mean(p_hat)``: what the policy's own success
  estimate says the reward should be.

The gap between the two is the first warning sign that the model is over- or
under-confident.  ``promote`` is deliberately conservative: it stays ``False``
until there are at least 200 tasks, SNIPS and DM agree within 20% relative, the
effective sample size is at least ``min_ess`` (50), and the task-level bootstrap
interval is no wider than ±15 percentage points.  The payload reports the
configured ``min_ess`` next to the observed ``ess`` so the gate is auditable.

The bootstrap resamples *tasks* (not decisions) with a fixed seed, so rerunning
the report over the same rows gives byte-identical numbers.  Empty input returns
zeros and ``promote: False`` instead of dividing by zero.
"""
from __future__ import annotations

import datetime as dt
import math
import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import bandit

from .outcomes import REWARD_VERSION

DEFAULT_SEED = 7
DEFAULT_RESAMPLES = 1000
DEFAULT_MIN_TASKS = 200
DEFAULT_MIN_ESS = 50.0
DEFAULT_MAX_RELATIVE_GAP = 0.20
DEFAULT_MAX_CI_HALF_WIDTH = 0.15
DEFAULT_WEIGHT_CLIP = 10.0


@dataclass(frozen=True)
class ReportConfig:
    """Thresholds and bootstrap settings for :func:`evaluate`."""

    seed: int = DEFAULT_SEED
    resamples: int = DEFAULT_RESAMPLES
    min_tasks: int = DEFAULT_MIN_TASKS
    min_ess: float = DEFAULT_MIN_ESS
    max_relative_gap: float = DEFAULT_MAX_RELATIVE_GAP
    max_ci_half_width: float = DEFAULT_MAX_CI_HALF_WIDTH
    weight_clip: float = DEFAULT_WEIGHT_CLIP


@dataclass(frozen=True)
class TaskSample:
    """One task: its reward, the behaviour arm and the policy's own estimate."""

    task_id: str
    reward: float
    propensity: float | None
    p_hat: float | None
    arm: str | None = None
    shadow_chosen: str | None = None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(default)
    return float(value)


def _cell(row: Any, key: str, index: int) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index]


def _arm_key(value: Any) -> str:
    """Canonical arm id, tolerating ids that are already ``provider|upstream``."""
    text = str(value or "").strip()
    if not text:
        return ""
    return text if "|" in text else bandit.canonical_arm(text)


def _quantile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile (numpy-free, deterministic)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = max(0.0, min(1.0, q)) * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def empty_report() -> dict[str, Any]:
    """The zero-valued report (also the answer for an empty task set)."""
    return {"snips": 0.0, "dm": 0.0, "n_tasks": 0, "ess": 0.0,
            "min_ess": DEFAULT_MIN_ESS, "ci_low": 0.0, "ci_high": 0.0,
            "disagreement_pct": 0.0, "promote": False}


def arms_from_policy(policy: Mapping | None) -> list[str]:
    """Read the evaluated arm set from a policy mapping (``evaluate_arms``).

    Accepts display ids or ``{id: ...}`` / ``{model: ...}`` entries under
    ``policy.routing.bandit.evaluate_arms`` (or the top-level
    ``evaluate_arms``).  The result is canonical ``provider|upstream`` ids.
    """
    routing = (policy or {}).get("routing") if isinstance(policy, Mapping) else None
    bandit_conf = routing.get("bandit") if isinstance(routing, Mapping) else None
    raw = None
    for source in (bandit_conf, policy):
        if isinstance(source, Mapping) and source.get("evaluate_arms") is not None:
            raw = source.get("evaluate_arms")
            break
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, Mapping):
            item = item.get("id") or item.get("model") or item.get("arm")
        if item in (None, ""):
            continue
        value = str(item)
        if "|" in value:
            out.append(_arm_key(value))
        else:
            out.append(bandit.arm_id(value))
    return sorted(set(out))


def weights(samples: Sequence[TaskSample], *, arms: Iterable[str] | None = None,
            clip: float = DEFAULT_WEIGHT_CLIP) -> list[float]:
    """Importance weight per task: ``clip(pi_new/pi_logged, 0, clip)``.

    ``pi_new`` is uniform over the evaluated arm set: the explicit ``arms`` when
    given, otherwise every distinct logged arm.  ``pi_logged`` is the
    probability that the *logging* policy served ``arm`` and must be in
    ``(0, 1]``: the static order logs ``1.0`` and policy-served rows log the
    policy's probability.  A task whose logged arm is outside the evaluated set,
    or whose propensity is missing, non-positive or greater than ``1``, gets
    weight ``0`` and therefore does not influence SNIPS; DM still sees it.
    ``clip`` only bounds valid low-propensity rows, never rescues invalid ones.
    """
    target = [_arm_key(arm) for arm in
              (arms if arms is not None else _observed_arms(samples))]
    target = sorted({value for value in target if value})
    if not target:
        return [0.0] * len(samples)
    pi_new = 1.0 / len(target)
    bound = max(0.0, float(clip))
    out: list[float] = []
    for sample in samples:
        logged = _probability(sample.propensity)
        arm = _arm_key(sample.arm)
        if not logged or not arm or arm not in target:
            out.append(0.0)
            continue
        out.append(max(0.0, min(bound, pi_new / logged)))
    return out


def _probability(value: Any) -> float | None:
    """A logging propensity in ``(0, 1]``, or ``None`` when invalid.

    Values outside that range are corrupt: ``0`` would divide by zero and a
    value above ``1`` is not a probability.  Both are skipped rather than
    clipped into a falsely confident importance weight.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 < number <= 1.0:
        return None
    return number


def _observed_arms(samples: Sequence[TaskSample]) -> list[str]:
    """Distinct arms with a valid logging propensity.

    Rows with a missing/zero/out-of-range propensity cannot carry an importance
    weight, so their arms must not dilute ``pi_new`` for the valid rows.
    """
    arms: set[str] = set()
    for item in samples:
        arm = _arm_key(item.arm)
        if arm and _probability(item.propensity):
            arms.add(arm)
    return sorted(arms)


def _snips(rewards: Sequence[float], sample_weights: Sequence[float]) -> float:
    total = sum(sample_weights)
    if total <= 0:
        return 0.0
    return sum(w * r for w, r in zip(sample_weights, rewards, strict=False)) / total


def _direct(samples: Sequence[TaskSample]) -> float:
    values = [float(item.p_hat) for item in samples
              if isinstance(item.p_hat, (int, float)) and not isinstance(item.p_hat, bool)]
    return sum(values) / len(values) if values else 0.0


def _bootstrap(rewards: Sequence[float], sample_weights: Sequence[float],
               config: ReportConfig) -> tuple[float, float]:
    """Task-level percentile interval for SNIPS (fixed seed, deterministic)."""
    size = len(rewards)
    if size == 0 or config.resamples <= 0:
        return 0.0, 0.0
    rng = random.Random(config.seed)
    values: list[float] = []
    for _ in range(int(config.resamples)):
        picked_r: list[float] = []
        picked_w: list[float] = []
        for _ in range(size):
            index = rng.randrange(size)
            picked_r.append(float(rewards[index]))
            picked_w.append(float(sample_weights[index]))
        if sum(picked_w) > 0:
            values.append(_snips(picked_r, picked_w))
    if not values:
        return 0.0, 0.0
    return _quantile(values, 0.025), _quantile(values, 0.975)


def evaluate(samples: Sequence[TaskSample], *, config: ReportConfig | None = None,
             arms: Iterable[str] | None = None) -> dict[str, Any]:
    """Compute SNIPS, DM and the promotion decision over task-level samples.

    Returns exactly ``snips, dm, n_tasks, ess, min_ess, ci_low, ci_high,
    disagreement_pct, promote``.  ``disagreement_pct`` is the relative gap
    ``|SNIPS − DM| / max(DM, 1e-9)`` in percent; ``ci_low``/``ci_high`` bound
    SNIPS, not DM.  ``promote`` also requires ``ess >= min_ess``: importance
    weights concentrated on a handful of tasks make both estimates unreliable
    even when the point estimates look close.
    """
    conf = config or ReportConfig()
    rows = [item for item in samples if isinstance(item, TaskSample)]
    if not rows:
        return empty_report()
    rewards = [max(0.0, min(1.0, _number(item.reward, 0.0))) for item in rows]
    sample_weights = weights(rows, arms=arms, clip=conf.weight_clip)
    snips = _snips(rewards, sample_weights)
    dm = _direct(rows)
    total = sum(sample_weights)
    squared = sum(value * value for value in sample_weights)
    ess = (total * total / squared) if squared > 0 else 0.0
    ci_low, ci_high = _bootstrap(rewards, sample_weights, conf)
    if ci_low == 0.0 and ci_high == 0.0 and conf.resamples > 0:
        ci_low = ci_high = snips
    disagreement = abs(snips - dm) / max(abs(dm), 1e-9) * 100.0
    half_width = max(snips - ci_low, ci_high - snips)
    min_ess = max(0.0, float(conf.min_ess))
    promote = bool(
        len(rows) >= max(1, int(conf.min_tasks))
        and ess >= min_ess
        and disagreement / 100.0 <= max(0.0, float(conf.max_relative_gap))
        and half_width <= max(0.0, float(conf.max_ci_half_width))
        and snips > 0.0)
    return {"snips": round(snips, 6), "dm": round(dm, 6), "n_tasks": len(rows),
            "ess": round(ess, 3), "min_ess": min_ess, "ci_low": round(ci_low, 6),
            "ci_high": round(ci_high, 6), "disagreement_pct": round(disagreement, 3),
            "promote": promote}


# --------------------------------------------------------------------------- #
# database
# --------------------------------------------------------------------------- #
# Contract: ``router_decisions.arm`` is the canonical arm that was served and
# ``router_decisions.propensity`` is the probability that the *logging* policy
# served that arm, in (0, 1].  Static-order rows log 1.0; policy-served rows log
# the policy's own probability.  A row served by failover after an upstream error
# logs 0.0 because it is not a draw from the policy distribution: ``weights``
# skips rows outside (0, 1] instead of clipping them (a 0 would divide by zero),
# so failover rows never bias SNIPS while the direct method still sees them.
_SAMPLE_SQL = """
    SELECT o.task_id,
           (o.reward_components->>'clean')::double precision AS clean,
           d.arm, d.chosen_model, d.propensity, d.p_hat, d.shadow_chosen
      FROM router_task_outcomes o
      JOIN LATERAL (
            SELECT d.arm, d.chosen_model, d.propensity, d.p_hat, d.shadow_chosen
              FROM router_decisions d
             WHERE d.id::text IN (SELECT jsonb_array_elements_text(o.decision_ids))
             ORDER BY (d.served_model = o.primary_model) DESC, d.ts
             LIMIT 1
      ) d ON true
     WHERE o.started_at >= %s
       AND o.reward_version = %s
       AND o.reward_components ? 'clean'
     ORDER BY o.task_id
"""


def _cutoff(since: dt.datetime | str | None, *, days: int = 30) -> dt.datetime:
    if isinstance(since, dt.datetime):
        parsed = since
    elif isinstance(since, str) and since:
        parsed = dt.datetime.fromisoformat(since.replace("Z", "+00:00"))
    else:
        parsed = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def load_samples(conn: Any, since: dt.datetime | str | None = None, *,
                 days: int = 30) -> list[TaskSample]:
    """Read joined task/decision rows into :class:`TaskSample` objects.

    Only tasks at the current :data:`worktracker.outcomes.REWARD_VERSION` are
    read, so a formula bump never mixes two reward scales in one estimate.
    """
    rows = list(conn.execute(
        _SAMPLE_SQL, (_cutoff(since, days=days), REWARD_VERSION)).fetchall())
    samples: list[TaskSample] = []
    for row in rows:
        task_id = str(_cell(row, "task_id", 0) or "")
        if not task_id:
            continue
        samples.append(TaskSample(
            task_id=task_id,
            reward=_number(_cell(row, "clean", 1), 0.0),
            propensity=(None if _cell(row, "propensity", 4) is None
                        else _number(_cell(row, "propensity", 4), 0.0)),
            p_hat=(None if _cell(row, "p_hat", 5) is None
                   else _number(_cell(row, "p_hat", 5), 0.0)),
            arm=(_cell(row, "arm", 2) or _cell(row, "chosen_model", 3)),
            shadow_chosen=_cell(row, "shadow_chosen", 6),
        ))
    return samples


def report_from_db(conn: Any, since: dt.datetime | str | None = None, *,
                    config: ReportConfig | None = None,
                    arms: Iterable[str] | None = None,
                    days: int = 30) -> dict[str, Any]:
    """Convenience wrapper: :func:`load_samples` + :func:`evaluate`."""
    return evaluate(load_samples(conn, since, days=days), config=config, arms=arms)
