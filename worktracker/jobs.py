"""Job profiles: YAML defaults + database overrides.

A job describes the requirements of a class of work (``commit``, ``review``,
``orchestrator``, ...).  Orchestrators select it with ``x_oc.job`` in the body
or the ``x-oc-job`` header; the router then filters and scores the catalog
against the job's score floors, cost/context limits and observed latency.
"""
from __future__ import annotations

import logging
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

import yaml

from .attribution import extract

_LOG = logging.getLogger(__name__)

FIELDS = ("name", "base_preset", "description", "min_scores", "weights",
          "min_context", "max_cost", "require_tools", "max_latency_p95_ms",
          "min_success_rate", "on_no_match", "enabled")
ON_NO_MATCH = {"error", "fallback", "cheapest"}


def load_defaults(config_dir: str | pathlib.Path) -> dict[str, dict]:
    path = pathlib.Path(config_dir) / "jobs.yaml"
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return {str(k): dict(v or {}) for k, v in (jobs or {}).items()}


def validate(payload: Mapping, presets: Mapping[str, Any] | set[str]) -> dict:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("job name is required")
    base = str(payload.get("base_preset") or "medium").strip()
    known = set(presets.keys()) if isinstance(presets, Mapping) else set(presets)
    if known and base not in known:
        raise ValueError(f"base_preset '{base}' is not a configured preset ({', '.join(sorted(known))})")
    min_scores = payload.get("min_scores") or {}
    weights = payload.get("weights") or {}
    if not isinstance(min_scores, Mapping):
        raise ValueError("min_scores must be an object of component -> minimum score")
    if not isinstance(weights, Mapping):
        raise ValueError("weights must be an object of component -> non-negative weight")
    clean_scores: dict[str, float] = {}
    for key, value in min_scores.items():
        try:
            score = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"min_scores.{key} must be a number") from exc
        if not 0 <= score <= 100:
            raise ValueError(f"min_scores.{key} must be between 0 and 100")
        clean_scores[str(key)] = score
    clean_weights: dict[str, float] = {}
    for key, value in weights.items():
        try:
            weight = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"weights.{key} must be a number") from exc
        if weight < 0:
            raise ValueError(f"weights.{key} must be >= 0")
        clean_weights[str(key)] = weight
    on_no_match = str(payload.get("on_no_match") or "error")
    if on_no_match not in ON_NO_MATCH:
        raise ValueError("on_no_match must be error, fallback or cheapest")
    max_cost = payload.get("max_cost")
    if max_cost is not None and float(max_cost) < 0:
        raise ValueError("max_cost must be >= 0")
    max_latency = payload.get("max_latency_p95_ms")
    if max_latency is not None and float(max_latency) <= 0:
        raise ValueError("max_latency_p95_ms must be > 0")
    success = payload.get("min_success_rate")
    if success is not None and not 0 <= float(success) <= 1:
        raise ValueError("min_success_rate must be between 0 and 1 (a ratio)")
    min_context = payload.get("min_context")
    if min_context is not None and int(min_context) < 0:
        raise ValueError("min_context must be >= 0")
    return {
        "name": name, "base_preset": base,
        "description": str(payload.get("description") or "")[:1000],
        "min_scores": clean_scores, "weights": clean_weights,
        "min_context": int(min_context) if min_context is not None else None,
        "max_cost": float(max_cost) if max_cost is not None else None,
        "require_tools": (bool(payload["require_tools"])
                          if payload.get("require_tools") is not None else None),
        "max_latency_p95_ms": (int(max_latency) if max_latency is not None else None),
        "min_success_rate": float(success) if success is not None else None,
        "on_no_match": on_no_match,
        "enabled": bool(payload.get("enabled", True)),
    }


def merge(defaults: Mapping[str, Mapping], overrides: Sequence[Mapping]) -> dict[str, dict]:
    out: dict[str, dict] = {str(k): {**dict(v), "name": str(k), "source": "yaml"}
                            for k, v in defaults.items()}
    for row in overrides:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        base = out.get(name, {})
        out[name] = {**base, **{k: v for k, v in dict(row).items() if v is not None},
                     "name": name, "source": "db"}
    return out


def requested_job(headers: Mapping[str, str], body: Any) -> str | None:
    meta = extract(headers, body)
    value = meta.get("job")
    return str(value).strip() or None if value else None


def export(profiles: Mapping[str, Mapping]) -> dict:
    return {"version": 1, "jobs": {
        name: {key: value for key, value in profile.items()
               if key not in {"source", "updated_at"} and key in FIELDS}
        for name, profile in profiles.items()}}


def import_profiles(payload: Mapping, presets: Mapping[str, Any] | set[str]
                    ) -> list[dict]:
    jobs = payload.get("jobs") if isinstance(payload, Mapping) else None
    if not isinstance(jobs, Mapping):
        raise ValueError("import payload must contain a jobs object")
    out = []
    for name, raw in jobs.items():
        out.append(validate({**dict(raw or {}), "name": name}, presets))
    return out


# ---------------------------------------------------------------- learning jobs
DECISIONS_INTERVAL_S = 60.0
OUTCOMES_INTERVAL_S = 300.0
BANDIT_INTERVAL_S = 300.0
PRUNE_INTERVAL_S = 86400.0


def run_ingest(store: Any, state_dir: str | pathlib.Path) -> dict:
    """Project the decision log and probe file into PostgreSQL."""
    from . import ingest

    return ingest.ingest_all(store, state_dir)


def run_outcomes(store: Any, days: int = 30) -> dict:
    """Recompute task rewards and upsert them without downgrading a version."""
    rows = store.compute_task_outcomes(days=days)
    result = store.upsert_task_outcomes(rows)
    return {"days": days, "computed": len(rows), **result}


def run_prune(store: Any, *, decisions_days: int = 90,
              updates_days: int = 30) -> dict:
    """Age-limit only ``router_decisions`` and ``router_bandit_updates``."""
    return {"deleted": store.prune_router(decisions_days=decisions_days,
                                          updates_days=updates_days)}


def _connection(store: Any) -> Any:
    """The store's psycopg connection, or ``None`` for the file-mode fallback."""
    return getattr(store, "_conn", None) if store is not None else None


def _empty_bandit_result() -> dict:
    return {"tasks": 0, "updated": 0, "duplicates": 0, "skipped": 0,
            "missing_features": 0, "unknown_arm": 0, "arms": 0,
            "persisted": 0, "saved": False}


def run_bandit(store: Any, state_dir: str | pathlib.Path, *,
               now: float | None = None) -> dict:
    """Fold new task outcomes into the shadow LinUCB and persist the result.

    Runs right after :func:`run_outcomes` in a scheduler tick, so it sees the
    rewards that tick just wrote.  ``observe_outcomes`` skips task ids already in
    ``router_bandit_updates``, so two ticks with no new tasks append nothing.
    Without a database the state is the ``state/bandit.json`` file; it is only
    written when there is something to save, so a read-only tick never creates
    directories.  Every failure is logged and returned as ``{"error": ...}``: a
    learner bug must never take the scheduler (or a request) down.
    """
    from . import bandit_store

    result = _empty_bandit_result()
    try:
        conn = _connection(store)
        state = bandit_store.load_bandit_state(conn, state_dir)
        result.update(bandit_store.observe_outcomes(conn, state, now=now))
        if (conn is not None or state.arms or state.pending
                or bandit_store.state_path(state_dir).exists()):
            saved = bandit_store.save_bandit_state(conn, state_dir, state)
            result["arms"] = int(saved.get("arms") or 0)
            result["persisted"] = int(saved.get("updates") or 0)
            result["saved"] = True
    except Exception as exc:  # a learner bug must never take the scheduler down
        _LOG.warning("bandit observation skipped: %s: %s", type(exc).__name__, exc)
        result["error"] = type(exc).__name__
    return result


def _env_float(name: str, default: float) -> float:
    import os

    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


async def _run_job(name: str, fn: Any, *args: Any) -> bool:
    """Await one learning job; log and swallow failures so the tick survives."""
    import asyncio

    try:
        await asyncio.to_thread(fn, *args)
    except Exception as exc:  # replay-safe jobs retry on the next tick
        _LOG.warning("learning job %s failed: %s: %s", name, type(exc).__name__, exc)
        return False
    return True


async def scheduler_loop(store: Any, state_dir: str | pathlib.Path, *,
                         decision_interval_s: float = DECISIONS_INTERVAL_S,
                         outcome_interval_s: float = OUTCOMES_INTERVAL_S,
                         bandit_interval_s: float = BANDIT_INTERVAL_S,
                         prune_interval_s: float = PRUNE_INTERVAL_S,
                         initial_delay: float = 10.0) -> None:
    """Ingest every minute, recompute rewards every five, then learn and prune.

    Each job is awaited before the next one starts, so a slow job never overlaps
    itself.  Every step has its own guard: a poisoned line in ingest is logged
    and does not skip outcomes, prune or the next tick.  The bandit step is
    deliberately after ``run_outcomes`` so it observes the rewards the same tick
    wrote; its failures are logged and retried the same way.  The loop itself
    must never take the gateway down.
    """
    import asyncio
    import time

    await asyncio.sleep(initial_delay)
    last = {"decisions": 0.0, "outcomes": 0.0, "bandit": 0.0, "prune": 0.0}
    while True:
        now = time.monotonic()
        if (store is not None and now - last["decisions"] >= decision_interval_s
                and await _run_job("ingest", run_ingest, store, state_dir)):
            last["decisions"] = now
        if (store is not None and now - last["outcomes"] >= outcome_interval_s
                and await _run_job("outcomes", run_outcomes, store)):
            last["outcomes"] = now
        if (store is not None and now - last["prune"] >= prune_interval_s
                and await _run_job("prune", run_prune, store)):
            last["prune"] = now
        # After outcomes on purpose: the bandit consumes the rewards written above.
        if store is not None and now - last["bandit"] >= bandit_interval_s:
            try:
                result = await asyncio.to_thread(run_bandit, store, state_dir)
                last["bandit"] = now
                _LOG.info("bandit observation: %s", result)
            except Exception as exc:
                _LOG.warning("bandit observation failed: %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(min(max(decision_interval_s, 1.0), 60.0))


def start_scheduler_for(store: Any, state_dir: str | pathlib.Path) -> Any:
    """Start the learning loop for a store, or return ``None`` when disabled."""
    import asyncio
    import os

    if store is None:
        return None
    if (os.environ.get("TRACKER_LEARNING_ENABLED", "1").strip().lower()
            in {"0", "false", "no", "off"}):
        return None
    return asyncio.create_task(scheduler_loop(
        store, state_dir,
        decision_interval_s=_env_float("TRACKER_DECISIONS_INTERVAL_SECONDS",
                                       DECISIONS_INTERVAL_S),
        outcome_interval_s=_env_float("TRACKER_OUTCOMES_INTERVAL_SECONDS",
                                      OUTCOMES_INTERVAL_S),
        bandit_interval_s=_env_float("TRACKER_BANDIT_INTERVAL_SECONDS", BANDIT_INTERVAL_S),
        prune_interval_s=_env_float("TRACKER_PRUNE_INTERVAL_SECONDS", PRUNE_INTERVAL_S),
        initial_delay=_env_float("TRACKER_LEARNING_INITIAL_DELAY", 10.0)))


def start_scheduler(app: Any) -> Any:
    """Start the learning loop from a FastAPI app's state."""
    return start_scheduler_for(getattr(app.state, "wt_store", None),
                               getattr(app.state, "wt_state_dir", "state"))

