"""LinUCB contextual bandit over free models (shadow mode only).

The bandit scores candidate arms for one request from the 12-dim feature vector
in :mod:`features` and, once it is allowed to serve, would pick the highest
upper-confidence-bound arm.  It is deliberately kept shadow-only by the gateway
(``policy.routing.traffic_pct: 0.0`` plus ``bandit.enabled: false``): the static
selector keeps serving, and the bandit choice is logged for off-policy
evaluation (:mod:`worktracker.bandit_report`).

Arm identity is the canonical ``provider|upstream`` pair, *not* the display id:
curated models are named ``e-infra/kimi`` while discovery names the same model
``e_infra/kimi``.  Display ids stay in logs; :func:`arm_id` /
:func:`canonical_arm` collapse both spellings onto one arm.

Model
-----
For each arm the state keeps ``A⁻¹`` and ``b`` from the standard LinUCB
regression ``A = Σ x xᵀ + prior_n I``, ``b = Σ r x + prior_n * prior_mean * x_ref``.
The score is ``θ·x + alpha·sqrt(xᵀ A⁻¹ x)`` with ``θ = A⁻¹ b``.  ``A⁻¹`` is
maintained by Sherman–Morrison (``O(d²)`` per observation), ``alpha`` decays
with the number of observations, and old evidence is forgotten by ``A ← γA``,
``b ← γb`` on every update so a stale arm cannot keep a high bonus forever.

Priors
------
Three priors are injected at arm creation: the admission pass rate
(``prior_n = 8``), the static rank score / 100 (``prior_n = 8``), and a cold
``0.5`` with ``prior_n = 25`` when nothing is known.  The prior is applied once,
when the arm is first seen; it is never re-injected, so the stored evidence is
only ever appended to.  A finished task contributes exactly one observation,
credited to the served arm only, and stored rewards are never rewritten.

This module is pure stdlib: no numpy, no database, no network.  Storage lives in
:mod:`worktracker.bandit_store`.
"""
from __future__ import annotations

import json
import math
import random
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_DIM = 12

DEFAULT_EPSILON = 0.05
DEFAULT_ALPHA_MIN = 0.15
DEFAULT_ALPHA_MAX = 0.60
DEFAULT_ALPHA_DECAY = 20000.0
# ``gamma = 0.5 ** (1 / gamma_half_life_updates)``; the catalog default (5600)
# halves the weight of old observations every 5600 updates.
DEFAULT_GAMMA_HALF_LIFE = 5600.0
DEFAULT_EXPLORE_FLOOR = 0.01
DEFAULT_REFRESH_SECONDS = 60.0

PRIOR_N_ADMISSION = 8.0
PRIOR_N_STATIC = 8.0
PRIOR_N_COLD = 25.0
COLD_PRIOR = 0.5

RIDGE = 1e-6
WEEK_SECONDS = 7 * 24 * 3600.0

# Documented "typical" request, in the `features.as_vector` order:
# [1, log1p(prompt)/12, output_reserve/8192, has_tools, tool_calls/10,
#  has_image, json_mode, messages/20, user_turns/10, is_correction,
#  standard?, hard?].  It is normalised to unit length so that an unobserved
#  arm scores exactly its prior mean at the reference vector.
TYPICAL = [1.0, math.log1p(2000) / 12.0, 4096.0 / 8192.0, 0.0, 0.0, 0.0, 0.0,
           3.0 / 20.0, 1.0 / 10.0, 0.0, 0.8, 0.2]


# --------------------------------------------------------------------------- #
# small numeric helpers (pure Python, dim is 12 so O(d³) is irrelevant)
# --------------------------------------------------------------------------- #
def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _number(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(default)
    return float(value)


def _finite_number(value: Any, default: float) -> float:
    """A numeric value that is guaranteed finite (loaded state may be poisoned)."""
    number = _number(value, default)
    return number if math.isfinite(number) else float(default)


def _dot(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=False))


def _matvec(matrix: Sequence[Sequence[float]], vector: Sequence[float]) -> list[float]:
    return [_dot(row, vector) for row in matrix]


def _matmul(left: Sequence[Sequence[float]],
            right: Sequence[Sequence[float]]) -> list[list[float]]:
    size = len(left)
    return [[sum(left[i][k] * right[k][j] for k in range(size))
             for j in range(size)] for i in range(size)]


def _identity(dim: int, scale: float = 1.0) -> list[list[float]]:
    return [[scale if i == j else 0.0 for j in range(dim)] for i in range(dim)]


def _symmetrise(matrix: Sequence[Sequence[float]]) -> list[list[float]]:
    size = len(matrix)
    return [[(matrix[i][j] + matrix[j][i]) / 2.0 for j in range(size)]
            for i in range(size)]


def _finite(matrix: Sequence[Sequence[float]]) -> bool:
    return all(math.isfinite(value) for row in matrix for value in row)


def _finite_vector(vector: Sequence[float]) -> bool:
    return all(math.isfinite(value) for value in vector)


def _positive_definite(matrix: Sequence[Sequence[float]]) -> bool:
    """Cholesky test for a symmetric positive-definite matrix (std-lib only).

    ``A⁻¹`` must be PD; a matrix with a negative curvature direction (a stale or
    hand-edited row) cannot be used for Sherman–Morrison, so the loader resets
    the arm instead of trusting it.
    """
    size = len(matrix)
    if size <= 0:
        return False
    lower = [[0.0] * size for _ in range(size)]
    for i in range(size):
        for j in range(i + 1):
            total = matrix[i][j] - sum(lower[i][k] * lower[j][k] for k in range(j))
            if i == j:
                if not math.isfinite(total) or total <= 0.0:
                    return False
                lower[i][j] = math.sqrt(total)
            else:
                pivot = lower[j][j]
                if pivot <= 0.0 or not math.isfinite(pivot):
                    return False
                lower[i][j] = total / pivot
    return True


def _normalise(vector: Sequence[float], dim: int = DEFAULT_DIM) -> list[float]:
    values = [float(value) for value in vector][:dim]
    values += [0.0] * (dim - len(values))
    norm = math.sqrt(_dot(values, values))
    if norm <= 0 or not math.isfinite(norm):
        values = [0.0] * dim
        values[0] = 1.0
        return values
    return [value / norm for value in values]


def _ridge(a_inv: Sequence[Sequence[float]], eps: float = RIDGE) -> list[list[float]]:
    """First-order inverse of ``A + eps·I`` from ``A⁻¹``.

    ``(A + εI)⁻¹ = A⁻¹ − ε·A⁻¹A⁻¹ + O(ε²)``, so the ridge *shrinks* the inverse
    (raising A's smallest eigenvalue to ≈ ε) without an eigendecomposition.
    Only used on the repair path, so healthy updates stay exact.
    """
    squared = _matmul(a_inv, a_inv)
    size = len(a_inv)
    return _symmetrise([[a_inv[i][j] - eps * squared[i][j] for j in range(size)]
                        for i in range(size)])


# --------------------------------------------------------------------------- #
# arm identity
# --------------------------------------------------------------------------- #
def provider_key(provider: Any) -> str:
    """Canonical provider spelling: ``e-infra`` and ``e_infra`` are the same."""
    return str(provider or "").strip().lower().replace("-", "_").replace(" ", "_")


def canonical_arm(display_id: Any) -> str:
    """Collapse a display id (``provider/upstream``) onto ``provider|upstream``.

    Idempotent: an id that is already canonical passes through unchanged, so a
    stored ``arm`` column and a display id in the same query collapse together.
    """
    text = str(display_id or "").strip()
    if "|" in text:
        provider, _, upstream = text.partition("|")
        return f"{provider_key(provider)}|{upstream.strip()}"
    provider, sep, upstream = text.partition("/")
    if not sep:
        return f"{provider_key(text)}|{text}"
    return f"{provider_key(provider)}|{upstream.strip()}"


def arm_id(model: Any) -> str:
    """Canonical arm id for a :class:`catalog.Model`, mapping, or display id."""
    if isinstance(model, str):
        return canonical_arm(model)
    provider = (model.get("provider") if isinstance(model, Mapping)
                else getattr(model, "provider", None))
    upstream = (model.get("upstream") if isinstance(model, Mapping)
                else getattr(model, "upstream", None))
    if provider and upstream:
        return f"{provider_key(provider)}|{str(upstream).strip()}"
    display = (model.get("id") if isinstance(model, Mapping)
               else getattr(model, "id", model))
    return canonical_arm(display)


def display_of(arm: str) -> str:
    """Best-effort display id for an arm (``provider|upstream`` -> ``p/u``)."""
    provider, _, upstream = str(arm).partition("|")
    return f"{provider}/{upstream}" if upstream else provider


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BanditConfig:
    """Normalised ``policy.routing.bandit`` settings."""

    enabled: bool = False
    epsilon: float = DEFAULT_EPSILON
    alpha_min: float = DEFAULT_ALPHA_MIN
    alpha_max: float = DEFAULT_ALPHA_MAX
    alpha_decay: float = DEFAULT_ALPHA_DECAY
    gamma_half_life_updates: float = DEFAULT_GAMMA_HALF_LIFE
    explore_share_floor: float = DEFAULT_EXPLORE_FLOOR
    refresh_seconds: float = DEFAULT_REFRESH_SECONDS
    dim: int = DEFAULT_DIM
    prior_n: float = PRIOR_N_ADMISSION
    prior_n_cold: float = PRIOR_N_COLD

    def alpha(self, updates: float) -> float:
        """``alpha(t) = min + (max - min)·exp(-t/decay)``."""
        return alpha_at(updates, alpha_min=self.alpha_min, alpha_max=self.alpha_max,
                        alpha_decay=self.alpha_decay)

    def gamma(self) -> float:
        """Forgetting factor ``0.5 ** (1 / half_life_updates)``."""
        return gamma_for(self.gamma_half_life_updates)

    def floor_decisions(self) -> int:
        """Decisions needed before the 1% exploration floor is meaningful."""
        floor = max(self.explore_share_floor, 1e-9)
        return max(1, math.ceil(1.0 / floor))


def config(value: Mapping | None) -> BanditConfig:
    """Parse a ``policy.routing.bandit`` mapping with safe defaults."""
    data = value if isinstance(value, Mapping) else {}
    alpha_min = _clamp(_number(data.get("alpha_min"), DEFAULT_ALPHA_MIN))
    alpha_max = max(alpha_min, _clamp(_number(data.get("alpha_max"), DEFAULT_ALPHA_MAX)))
    return BanditConfig(
        enabled=bool(data.get("enabled", False)),
        epsilon=_clamp(_number(data.get("epsilon"), DEFAULT_EPSILON)),
        alpha_min=alpha_min,
        alpha_max=alpha_max,
        alpha_decay=max(1.0, _number(data.get("alpha_decay"), DEFAULT_ALPHA_DECAY)),
        gamma_half_life_updates=max(
            1.0, _number(data.get("gamma_half_life_updates"), DEFAULT_GAMMA_HALF_LIFE)),
        explore_share_floor=_clamp(
            _number(data.get("explore_share_floor"), DEFAULT_EXPLORE_FLOOR), 0.0, 1.0),
        refresh_seconds=max(
            1.0, _number(data.get("refresh_seconds"), DEFAULT_REFRESH_SECONDS)),
        dim=max(1, int(_number(data.get("dim"), DEFAULT_DIM))),
        prior_n=max(1e-6, _number(data.get("prior_n"), PRIOR_N_ADMISSION)),
        prior_n_cold=max(1e-6, _number(data.get("prior_n_cold"), PRIOR_N_COLD)),
    )


def config_from_policy(policy: Mapping | None) -> BanditConfig:
    """Read ``policy.routing.bandit`` from a catalog ``policy`` mapping."""
    routing = (policy or {}).get("routing") if isinstance(policy, Mapping) else {}
    return config((routing or {}).get("bandit") if isinstance(routing, Mapping) else None)


def alpha_at(t: float, *, alpha_min: float = DEFAULT_ALPHA_MIN,
             alpha_max: float = DEFAULT_ALPHA_MAX,
             alpha_decay: float = DEFAULT_ALPHA_DECAY) -> float:
    """Exploration width after ``t`` observations (decays toward ``alpha_min``)."""
    decay = max(1e-9, float(alpha_decay))
    return float(alpha_min) + (float(alpha_max) - float(alpha_min)) * math.exp(
        -max(0.0, float(t)) / decay)


def gamma_for(half_life_updates: float = DEFAULT_GAMMA_HALF_LIFE) -> float:
    """Forgetting factor that halves old evidence every ``half_life_updates``."""
    return 0.5 ** (1.0 / max(1.0, float(half_life_updates)))


def reference_vector(dim: int = DEFAULT_DIM) -> list[float]:
    """Unit-length "typical request" vector (``x_ref`` for the priors)."""
    return _normalise(TYPICAL, dim)


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #
@dataclass
class ArmState:
    """LinUCB state for one arm (canonical ``provider|upstream`` id)."""

    model_id: str
    a_inv: list[list[float]]
    b: list[float]
    n: int = 0
    alpha: float = DEFAULT_ALPHA_MAX
    prior_mean: float = COLD_PRIOR
    prior_n: float = PRIOR_N_COLD
    updated_at: float = 0.0
    free: bool = True

    @property
    def dim(self) -> int:
        return len(self.b)

    @property
    def theta(self) -> list[float]:
        return _matvec(self.a_inv, self.b)

    def score(self, x: Sequence[float], *, alpha: float | None = None) -> float:
        """``θ·x + alpha·sqrt(xᵀ A⁻¹ x)``."""
        mean = _dot(self.theta, x)
        width = self.alpha if alpha is None else float(alpha)
        bonus = math.sqrt(max(0.0, _dot(list(x), _matvec(self.a_inv, list(x)))))
        return mean + width * bonus

    def bonus(self, x: Sequence[float]) -> float:
        """``sqrt(xᵀ A⁻¹ x)``: the uncertainty of this direction."""
        return math.sqrt(max(0.0, _dot(list(x), _matvec(self.a_inv, list(x)))))


@dataclass
class BanditState:
    """All arm states plus the bookkeeping the learner keeps beside them."""

    arms: dict[str, ArmState] = field(default_factory=dict)
    dim: int = DEFAULT_DIM
    version: int = SCHEMA_VERSION
    updated_at: float = 0.0
    # Kept in the serialised shape for compatibility with older state files; the
    # scheduler no longer re-injects priors, so nothing reads it.
    priors_at: float = 0.0
    week_start: float = 0.0
    week_counts: dict[str, int] = field(default_factory=dict)
    # How many times a corrupted/non-positive-definite arm was reset to its prior.
    repairs: int = 0
    # Observations not yet appended to ``router_bandit_updates`` (or, in
    # router-only file mode, to ``state/bandit.json``).
    pending: list[dict[str, Any]] = field(default_factory=list)


def new_state(dim: int = DEFAULT_DIM, *, now: float | None = None) -> BanditState:
    """Empty state with the schema version set (deterministic container)."""
    return BanditState(dim=max(1, int(dim)), version=SCHEMA_VERSION,
                       updated_at=float(now if now is not None else time.time()))


def total_updates(state: BanditState) -> int:
    """Observations across all arms: ``t`` for the alpha schedule."""
    return sum(max(0, int(arm.n)) for arm in state.arms.values())


@dataclass
class BanditView:
    """Read-only view passed to :func:`policy.select` (see ``policy.BanditView``).

    ``ucb`` scores the learned arm at the request vector and falls back to the
    static ``p_hat`` when the arm is unknown, so policy selection never depends
    on a stored matrix being present.  The gateway uses ``epsilon`` for the
    policy's own exploration mass; the shadow learner keeps its own copy.

    Only ``free_models`` and ``ucb`` are ever called on this view; the shared
    snapshot it points at is never mutated.  ``policy.BanditView`` declares
    ``epsilon`` as a settable variable, so this cannot be a frozen dataclass.
    """

    state: BanditState
    x: Sequence[float]
    epsilon: float = 0.0

    def free_models(self) -> set[str]:
        """Arms the store marked as free (paid arms are never explored)."""
        return {key for key, arm in self.state.arms.items() if arm.free}

    def ucb(self, model_id: str, p_hat: float) -> float:
        """Learned upper bound at this request vector, or ``p_hat`` when unknown."""
        arm = self.state.arms.get(arm_id(model_id))
        if arm is None:
            return float(p_hat)
        try:
            return _clamp(arm.score(self.x))
        except (TypeError, ValueError, IndexError, OverflowError):
            return float(p_hat)


# --------------------------------------------------------------------------- #
# priors
# --------------------------------------------------------------------------- #
def prior_for(model_id: str, *, admission: float | None = None,
              static: float | None = None, prior_n: float = PRIOR_N_ADMISSION,
              prior_n_cold: float = PRIOR_N_COLD) -> tuple[float, float]:
    """``(mean, prior_n)`` for an arm: admission > static rank > cold.

    The admission probe is independent evidence (it exercised the model), the
    static rank is a prior over the catalog, and a cold arm starts at 0.5 with a
    wide pseudo-count so it is explored before it is trusted.
    """
    if admission is not None:
        return _clamp(_number(admission, COLD_PRIOR)), float(prior_n)
    if static is not None:
        return _clamp(_number(static, COLD_PRIOR)), float(PRIOR_N_STATIC)
    return COLD_PRIOR, float(prior_n_cold)


def prior_state(arm: str, *, prior_mean: float, prior_n: float,
                dim: int = DEFAULT_DIM, x_ref: Sequence[float] | None = None,
                now: float | None = None, free: bool = True) -> ArmState:
    """Unobserved arm with ``A = prior_n·I`` and ``b = prior_n·mean·x_ref``."""
    size = max(1, int(dim))
    ref = _normalise(x_ref if x_ref is not None else reference_vector(size), size)
    weight = max(1e-6, float(prior_n))
    mean = _clamp(_number(prior_mean, COLD_PRIOR))
    return ArmState(
        model_id=str(arm),
        a_inv=_identity(size, 1.0 / weight),
        b=[weight * mean * value for value in ref],
        n=0,
        alpha=DEFAULT_ALPHA_MAX,
        prior_mean=mean,
        prior_n=weight,
        updated_at=float(now if now is not None else time.time()),
        free=bool(free),
    )


def arm_from_parts(arm: str, *, dim: int = DEFAULT_DIM,
                   a_inv: Sequence[Sequence[float]] | None = None,
                   b: Sequence[float] | None = None, n: int = 0,
                   alpha: float = DEFAULT_ALPHA_MAX,
                   prior_mean: float = COLD_PRIOR,
                   prior_n: float = PRIOR_N_COLD,
                   updated_at: float = 0.0, free: bool = True) -> ArmState:
    """Validate stored pieces and rebuild an arm (shared by file and SQL loaders).

    A matrix whose size does not match ``dim`` - a stale schema or a truncated
    row - restarts the arm from its stored prior instead of trusting values that
    cannot be multiplied.  The same happens when the stored ``a_inv`` is not
    symmetric positive definite (a negative curvature direction would corrupt
    every later update).  ``n`` (which drives ``alpha``) is preserved either way.
    """
    size = max(1, int(dim))
    mean = _clamp(_finite_number(prior_mean, COLD_PRIOR))
    weight = max(1e-6, _finite_number(prior_n, PRIOR_N_COLD))
    count = max(0, int(_finite_number(n, 0.0)))
    scale = _finite_number(alpha, DEFAULT_ALPHA_MAX)
    timestamp = _finite_number(updated_at, 0.0)
    vector = [float(value) for value in (b or [])]
    matrix = [[float(value) for value in row] for row in (a_inv or [])]
    sized = (len(vector) == size and len(matrix) == size
             and all(len(row) == size for row in matrix))
    symmetric = _symmetrise(matrix) if sized else []
    valid = bool(sized and _finite_vector(vector) and _finite(symmetric)
                 and _positive_definite(symmetric))
    if not valid:
        rebuilt = prior_state(arm, prior_mean=mean, prior_n=weight, dim=size,
                              now=timestamp, free=free)
        rebuilt.n = count
        rebuilt.alpha = scale
        return rebuilt
    return ArmState(
        model_id=str(arm),
        a_inv=symmetric,
        b=vector,
        n=count,
        alpha=scale,
        prior_mean=mean,
        prior_n=weight,
        updated_at=timestamp,
        free=bool(free),
    )


def ensure_arm(state: BanditState, arm: str, *, prior_mean: float, prior_n: float,
               x_ref: Sequence[float] | None = None, now: float | None = None,
               free: bool = True) -> ArmState:
    """Return the arm, creating it from the priors when it is unknown."""
    key = canonical_arm(arm)
    existing = state.arms.get(key)
    if existing is not None:
        existing.prior_mean = _clamp(_finite_number(prior_mean, existing.prior_mean))
        existing.prior_n = max(1e-6, _finite_number(prior_n, existing.prior_n))
        existing.free = bool(free)
        return existing
    created = prior_state(key, prior_mean=prior_mean, prior_n=prior_n, dim=state.dim,
                          x_ref=x_ref, now=now, free=free)
    state.arms[key] = created
    return created


# --------------------------------------------------------------------------- #
# updates
# --------------------------------------------------------------------------- #
def _repair(arm: ArmState) -> bool:
    """Symmetrise, then ridge if ill-conditioned.  False when unrecoverable."""
    if not _finite(arm.a_inv) or not _finite_vector(arm.b):
        return False
    arm.a_inv = _symmetrise(arm.a_inv)
    smallest = min(arm.a_inv[i][i] for i in range(len(arm.a_inv)))
    if smallest <= 0:
        return False
    if smallest < RIDGE:
        arm.a_inv = _ridge(arm.a_inv)
    return _finite(arm.a_inv)


def _inject(arm: ArmState, x: Sequence[float], reward: float,
            weight: float = 1.0) -> bool:
    """Weighted rank-1 update: ``A += w·xxᵀ``, ``b += w·r·x`` (Sherman–Morrison).

    Returns ``False`` without touching the arm when the current ``A⁻¹`` is not a
    usable metric: ``xᵀA⁻¹x`` must be finite and strictly positive, otherwise the
    Sherman–Morrison denominator can silently produce a non-PD inverse.  The
    caller then resets the arm to its prior and retries.
    """
    vector = [float(value) for value in x][:arm.dim]
    vector += [0.0] * (arm.dim - len(vector))
    projected = _matvec(arm.a_inv, vector)
    curvature = _dot(vector, projected)
    if (not _finite_vector(projected) or not math.isfinite(curvature)
            or curvature <= 0.0):
        return False
    denominator = 1.0 + weight * curvature
    if not math.isfinite(denominator) or denominator <= 0:
        return False
    size = arm.dim
    arm.a_inv = _symmetrise([
        [arm.a_inv[i][j] - weight * projected[i] * projected[j] / denominator
         for j in range(size)] for i in range(size)])
    arm.b = [arm.b[i] + weight * float(reward) * vector[i] for i in range(size)]
    return True


def _restart(arm: ArmState, dim: int, now: float) -> ArmState:
    """A fresh arm at the stored prior (``A⁻¹ = I/prior_n``, ``b = prior_n·mean·x_ref``)."""
    return prior_state(arm.model_id, prior_mean=arm.prior_mean, prior_n=arm.prior_n,
                       dim=dim, now=now, free=arm.free)


def forget(arm: ArmState, gamma: float) -> None:
    """Apply ``A ← γA``, ``b ← γb`` (``a_inv ← a_inv / γ``)."""
    factor = _clamp(float(gamma), 1e-9, 1.0)
    if factor >= 1.0:
        return
    arm.a_inv = [[value / factor for value in row] for row in arm.a_inv]
    arm.b = [value * factor for value in arm.b]


def observe(state: BanditState, arm: str, x: Sequence[float], reward_clean: float, *,
            now: float | None = None, gamma: float | None = None,
            config: BanditConfig | None = None, propensity: float | None = None,
            task_id: str | None = None, decision_id: str | None = None,
            source: str = "request", weight: float = 1.0) -> ArmState:
    """Credit one observation to the served arm and log it as pending.

    A task contributes exactly one observation and it is credited to the served
    arm only - never to the shadow alternatives.  Forgetting is applied first so
    the new observation has full weight, then Sherman–Morrison adds it.  An
    unknown arm is created from the cold prior so a replay can never lose an
    observation.
    """
    conf = config or BanditConfig()
    current = float(now if now is not None else time.time())
    key = canonical_arm(arm)
    target = state.arms.get(key)
    if target is None:
        target = prior_state(key, prior_mean=COLD_PRIOR, prior_n=conf.prior_n_cold,
                             dim=state.dim, now=current)
        state.arms[key] = target
    reward = _clamp(_finite_number(reward_clean, 0.0))
    vector = [float(value) for value in x][:target.dim]
    vector += [0.0] * (target.dim - len(vector))
    weight = max(0.0, _finite_number(weight, 1.0))
    forget(target, conf.gamma() if gamma is None else gamma)
    if not _inject(target, vector, reward, weight):
        target = state.arms[key] = _restart(target, state.dim, current)
        state.repairs += 1
        _inject(target, vector, reward, weight)
    target.n = max(0, int(target.n)) + 1
    if not _repair(target):
        target = state.arms[key] = _restart(target, state.dim, current)
        state.repairs += 1
    target.alpha = conf.alpha(total_updates(state))
    target.updated_at = current
    state.updated_at = current
    state.pending.append({
        "ts": current, "model_id": key, "x": vector, "reward": reward,
        "weight": weight, "propensity": propensity,
        "source": source, "task_id": task_id, "decision_id": decision_id,
    })
    return target


# --------------------------------------------------------------------------- #
# selection
# --------------------------------------------------------------------------- #
def _arm_map(arms: Mapping[str, ArmState] | BanditState) -> dict[str, ArmState]:
    return arms.arms if isinstance(arms, BanditState) else dict(arms)


def propensities(arms: Mapping[str, ArmState] | BanditState | Iterable[str], *,
                 free_ids: Iterable[str], epsilon: float,
                 greedy: str) -> dict[str, float]:
    """Behaviour-policy probabilities over the post-filter candidate set.

    ``epsilon`` mass is spread uniformly over the free arms; the rest goes to the
    greedy arm.  When the greedy arm is paid it is served deterministically, so
    its propensity is exactly 1.0 and every other arm gets 0.  With a free
    greedy arm the map sums to 1.0 over the free set (tested).
    """
    if isinstance(arms, BanditState):
        ids = sorted(arms.arms)
    elif isinstance(arms, Mapping):
        ids = sorted(str(key) for key in arms)
    else:
        ids = sorted(str(key) for key in arms)
    out = dict.fromkeys(ids, 0.0)
    if not ids or not greedy:
        return out
    free = [mid for mid in ids if mid in set(free_ids)]
    eps = _clamp(float(epsilon))
    if greedy not in free:
        out[greedy] = 1.0
        return out
    if not free:
        out[greedy] = 1.0
        return out
    share = eps / len(free)
    out[greedy] = (1.0 - eps) + share
    for mid in free:
        if mid != greedy:
            out[mid] = share
    return out


def forced_exploration(free_ids: Iterable[str], week_counts: Mapping[str, int] | None, *,
                       floor: float, min_decisions: int = 100) -> str | None:
    """Least-covered free arm below ``floor`` of the week, or None.

    Forced round-robin only starts once the week has at least
    ``min_decisions`` decisions (default ``ceil(1/floor)``) so the 1% floor is
    statistically meaningful; the pick is deterministic (fewest decisions, then
    arm id) which keeps replay reproducible.
    """
    if not week_counts or floor <= 0:
        return None
    free = sorted(set(free_ids))
    if not free:
        return None
    total = sum(max(0, int(value)) for value in week_counts.values())
    if total < max(1, int(min_decisions)):
        return None
    counts = {mid: max(0, int(week_counts.get(mid, 0))) for mid in free}
    behind = [mid for mid in free if counts[mid] / total < floor]
    if not behind:
        return None
    return min(behind, key=lambda mid: (counts[mid], mid))


def choose(arms: Mapping[str, ArmState] | BanditState, x: Sequence[float], *,
           free_ids: Iterable[str], epsilon: float, rng: Any,
           week_counts: Mapping[str, int] | None = None,
           explore_floor: float = DEFAULT_EXPLORE_FLOOR,
           min_decisions: int | None = None
           ) -> tuple[str, float, dict[str, float], bool]:
    """Score every arm and pick one, with the propensity of that pick.

    Returns ``(arm_id, propensity, scores_by_arm, explored)``.  Paid arms are
    never explored: when the greedy arm is paid the choice is deterministic and
    its propensity is exactly ``1.0``.  Otherwise epsilon-greedy exploration
    draws uniformly from the free arms, so the greedy free arm has propensity
    ``(1-epsilon) + epsilon/K`` and any other free arm ``epsilon/K`` with ``K``
    the number of free arms in the post-filter set.  A free arm below the weekly
    share floor is forced by round-robin first.
    """
    states = _arm_map(arms)
    scores: dict[str, float] = {key: states[key].score(x) for key in sorted(states)}
    if not scores:
        return "", 0.0, {}, False
    greedy = max(sorted(scores), key=lambda key: scores[key])
    free = [key for key in sorted(scores) if key in set(free_ids)]
    if greedy not in free or not free:
        return greedy, 1.0, scores, False
    eps = _clamp(float(epsilon))
    share = eps / len(free)
    picker = rng if rng is not None else random.Random()
    forced = forced_exploration(
        free, week_counts, floor=explore_floor,
        min_decisions=(max(1, round(1.0 / max(explore_floor, 1e-9)))
                       if min_decisions is None else max(1, int(min_decisions))))
    if forced is not None:
        # Round-robin is deterministic, so the logged propensity is 1.0.
        return forced, 1.0, scores, forced != greedy
    if eps > 0 and picker.random() < eps:
        chosen = free[picker.randrange(len(free))]
        # Exploration can land on the greedy arm; its marginal probability is
        # still ``(1-epsilon) + epsilon/K``, not just the exploration share.
        propensity = ((1.0 - eps) + share) if chosen == greedy else share
        return chosen, propensity, scores, chosen != greedy
    return greedy, (1.0 - eps) + share, scores, False


# --------------------------------------------------------------------------- #
# serialisation
# --------------------------------------------------------------------------- #
def _arm_dict(arm: ArmState) -> dict[str, Any]:
    return {
        "model_id": arm.model_id,
        "a_inv": [[float(value) for value in row] for row in arm.a_inv],
        "b": [float(value) for value in arm.b],
        "n": int(arm.n),
        "alpha": float(arm.alpha),
        "prior_mean": float(arm.prior_mean),
        "prior_n": float(arm.prior_n),
        "updated_at": float(arm.updated_at),
        "free": bool(arm.free),
    }


def to_dict(state: BanditState) -> dict[str, Any]:
    """Deterministic mapping (arms and week counts sorted by key)."""
    return {
        "version": int(state.version),
        "dim": int(state.dim),
        "updated_at": float(state.updated_at),
        "priors_at": float(state.priors_at),
        "week_start": float(state.week_start),
        "week_counts": {key: int(state.week_counts[key])
                        for key in sorted(state.week_counts)},
        "repairs": int(state.repairs),
        "arms": {key: _arm_dict(state.arms[key]) for key in sorted(state.arms)},
        "pending": [dict(item) for item in state.pending],
    }


def _finite_json(value: Any) -> bool:
    """Whether a JSON-shaped value contains only finite numbers."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Mapping):
        return all(_finite_json(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_finite_json(item) for item in value)
    return True


def _sanitise_payload(payload: dict[str, Any], state: BanditState,
                      now: float) -> None:
    """Replace poisoned arms/samples with their priors before serialising.

    ``allow_nan=False`` makes ``json.dumps`` reject a non-finite value.  A single
    corrupt arm must not stop the state file from being written, so that arm is
    reset to its prior and the rest of the evidence is kept.
    """
    dim = max(1, int(_finite_number(payload.get("dim"), state.dim)))
    for key in sorted(payload.get("arms") or {}):
        if _finite_json(payload["arms"][key]):
            continue
        arm = state.arms.get(key)
        payload["arms"][key] = _arm_dict(prior_state(
            key,
            prior_mean=_finite_number(getattr(arm, "prior_mean", COLD_PRIOR), COLD_PRIOR),
            prior_n=_finite_number(getattr(arm, "prior_n", PRIOR_N_COLD), PRIOR_N_COLD),
            dim=dim, now=now, free=bool(getattr(arm, "free", True))))
    for key in ("updated_at", "priors_at", "week_start"):
        if not _finite_json(payload.get(key)):
            payload[key] = 0.0
    payload["pending"] = [item for item in payload.get("pending") or []
                          if _finite_json(item)]


def to_json(state: BanditState) -> str:
    """Canonical JSON string (sorted keys, compact separators, no NaN/Inf)."""
    payload = to_dict(state)
    _sanitise_payload(payload, state, time.time())
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=str)


def _parse_arm(key: str, data: Mapping, dim: int) -> ArmState:
    return arm_from_parts(
        key,
        dim=dim,
        a_inv=data.get("a_inv") or [],
        b=data.get("b") or [],
        n=max(0, int(_finite_number(data.get("n"), 0.0))),
        alpha=_finite_number(data.get("alpha"), DEFAULT_ALPHA_MAX),
        prior_mean=_finite_number(data.get("prior_mean"), COLD_PRIOR),
        prior_n=_finite_number(data.get("prior_n"), PRIOR_N_COLD),
        updated_at=_finite_number(data.get("updated_at"), 0.0),
        free=bool(data.get("free", True)),
    )


def from_json(data: str | bytes | Mapping | None) -> BanditState:
    """Rebuild state from :func:`to_json` output; tolerant of missing fields."""
    if data is None:
        return new_state()
    payload: Any = data
    if isinstance(data, (str, bytes)):
        try:
            payload = json.loads(data)
        except (TypeError, ValueError):
            return new_state()
    if not isinstance(payload, Mapping):
        return new_state()
    dim = max(1, int(_finite_number(payload.get("dim"), DEFAULT_DIM)))
    state = BanditState(
        dim=dim,
        version=int(_number(payload.get("version"), SCHEMA_VERSION)),
        updated_at=_finite_number(payload.get("updated_at"), 0.0),
        priors_at=_finite_number(payload.get("priors_at"), 0.0),
        week_start=_finite_number(payload.get("week_start"), 0.0),
        repairs=max(0, int(_finite_number(payload.get("repairs"), 0.0))),
    )
    arms = payload.get("arms")
    if isinstance(arms, Mapping):
        for key in sorted(arms):
            entry = arms[key]
            if isinstance(entry, Mapping):
                state.arms[str(key)] = _parse_arm(str(key), entry, dim)
    counts = payload.get("week_counts")
    if isinstance(counts, Mapping):
        state.week_counts = {str(key): max(0, int(_number(value, 0.0)))
                             for key, value in counts.items()}
    pending = payload.get("pending")
    if isinstance(pending, list):
        state.pending = [dict(item) for item in pending if isinstance(item, Mapping)]
    return state
