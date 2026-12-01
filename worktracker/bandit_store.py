"""Persistence for the LinUCB bandit state (:mod:`bandit`).

Two backends, one API:

* **PostgreSQL** (``APP_MODE=all``/``tracker``): arms live in
  ``router_bandit_arms`` (upserted, idempotent) and every observation is
  appended to ``router_bandit_updates``.  The update log is append-only, so the
  arms can always be rebuilt from it; it is also the idempotency hook for task
  rewards (``router_bandit_updates.task_id``).  Both tables already exist in
  the tracker schema - this module adds no columns and no indexes.
* **``state/bandit.json``** (``APP_MODE=router`` without a database): the whole
  state in one atomically replaced file.  Bandit state is deliberately *not*
  stored in ``state/state.json`` because the gateway rewrites that file wholesale
  under its own lock.  The pending queue is only a staging area: once the file
  is written the observations are already folded into the arms, so the queue is
  cleared before serialising.  A second tick therefore never replays them.

``observe_outcomes`` turns finished tasks (``router_task_outcomes``) into one
bandit observation per task, credited to the served model's arm only.  The task
id recorded in the update log makes a replay a no-op: the partial unique index
``router_bandit_updates_task_uidx`` is the database guarantee, and a
read-before-write pre-check keeps the duplicate count meaningful.  A task with
no stored 12-dim feature vector is skipped (and counted in
``missing_features``) rather than observed at a made-up vector.
"""
from __future__ import annotations

import datetime as dt
import math
import pathlib
import tempfile
import time
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

import bandit

from .outcomes import REWARD_VERSION

DEFAULT_SINCE_DAYS = 30
_WEEK = "7 days"


# --------------------------------------------------------------------------- #
# small helpers (the store uses dict rows and plain tuples, so both are read)
# --------------------------------------------------------------------------- #
def state_path(state_dir: pathlib.Path | str) -> pathlib.Path:
    """``<state_dir>/bandit.json`` - the router-only fallback location."""
    return pathlib.Path(state_dir) / "bandit.json"


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(default)
    return float(value)


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _epoch(value: Any) -> float:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.timestamp()
    return _number(value, 0.0)


def _iso(value: Any) -> dt.datetime:
    return dt.datetime.fromtimestamp(_number(value, time.time()), dt.timezone.utc)


def _as_datetime(value: dt.datetime | str | None, *, days: int = DEFAULT_SINCE_DAYS
                 ) -> dt.datetime:
    if isinstance(value, dt.datetime):
        parsed = value
    elif isinstance(value, str) and value:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        parsed = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _rows(conn: Any, sql: str, params: Iterable[Any] = ()) -> list[Any]:
    return list(conn.execute(sql, tuple(params)).fetchall())


def _cell(row: Any, key: str, index: int) -> Any:
    """Read a column from a dict row or a plain tuple row."""
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index]


def _vector(value: Any, dim: int) -> list[float] | None:
    """Coerce a stored JSON feature vector, rejecting wrong sizes and NaN."""
    if not isinstance(value, (list, tuple)):
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if len(numbers) != dim or not all(math.isfinite(item) for item in numbers):
        return None
    return numbers


# --------------------------------------------------------------------------- #
# load / save
# --------------------------------------------------------------------------- #
def load_bandit_state(conn: Any | None, state_dir: pathlib.Path | str) -> bandit.BanditState:
    """Load the bandit state, preferring PostgreSQL when a connection is given.

    With a connection the arms and the per-arm decision counts of the last seven
    days are read from the learning tables.  Without one the ``state/bandit.json``
    file is used; a missing or corrupt file is an empty state, never an error.
    """
    if conn is None:
        return _load_file(state_dir)
    state = bandit.new_state()
    dims: list[int] = []
    for row in _rows(conn, "SELECT model_id, dim, a_inv, b, n, alpha, prior_mean, "
                           "prior_n, free, updated_at FROM router_bandit_arms "
                           "ORDER BY model_id"):
        key = str(_cell(row, "model_id", 0) or "")
        if not key:
            continue
        dim = max(1, int(_number(_cell(row, "dim", 1), bandit.DEFAULT_DIM)))
        dims.append(dim)
        state.arms[key] = bandit.arm_from_parts(
            key,
            dim=dim,
            a_inv=_cell(row, "a_inv", 2) or [],
            b=_cell(row, "b", 3) or [],
            n=int(_number(_cell(row, "n", 4), 0.0)),
            alpha=_number(_cell(row, "alpha", 5), bandit.DEFAULT_ALPHA_MAX),
            prior_mean=_number(_cell(row, "prior_mean", 6), bandit.COLD_PRIOR),
            prior_n=_number(_cell(row, "prior_n", 7), bandit.PRIOR_N_COLD),
            updated_at=_epoch(_cell(row, "updated_at", 9)),
            free=bool(True if _cell(row, "free", 8) is None else _cell(row, "free", 8)),
        )
    state.dim = dims[0] if dims else bandit.DEFAULT_DIM
    state.week_counts = _week_counts(conn)
    state.week_start = time.time() - bandit.WEEK_SECONDS
    return state


def _week_counts(conn: Any) -> dict[str, int]:
    """Decisions per arm over the last seven days (input to the explore floor)."""
    counts: dict[str, int] = {}
    for row in _rows(conn, "SELECT arm, chosen_model, count(*) AS decisions "
                           "FROM router_decisions "
                           f"WHERE ts >= now() - interval '{_WEEK}' "
                           "GROUP BY arm, chosen_model"):
        display = _cell(row, "arm", 0) or _cell(row, "chosen_model", 1)
        if not display:
            continue
        key = bandit.canonical_arm(display)
        counts[key] = counts.get(key, 0) + int(_number(_cell(row, "decisions", 2), 0.0))
    return counts


def _load_file(state_dir: pathlib.Path | str) -> bandit.BanditState:
    path = state_path(state_dir)
    if not path.exists():
        return bandit.new_state()
    try:
        return bandit.from_json(path.read_text())
    except OSError:
        return bandit.new_state()


def _write_file(state_dir: pathlib.Path | str, state: bandit.BanditState) -> pathlib.Path:
    """Atomically replace ``bandit.json`` (write temp file, then rename)."""
    path = state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bandit-", suffix=".tmp")
    with open(fd, "w") as handle:
        handle.write(bandit.to_json(state))
    pathlib.Path(tmp).replace(path)
    return path


def save_bandit_state(conn: Any | None, state_dir: pathlib.Path | str,
                      state: bandit.BanditState) -> dict[str, Any]:
    """Upsert every arm and append the pending observations to the log.

    Idempotent: re-saving the same arms rewrites the same values, and a pending
    observation whose ``task_id`` is already in the log is skipped instead of
    appended twice.  The insert also carries ``ON CONFLICT (task_id) ... DO
    NOTHING`` so two writers racing on the same task cannot duplicate it.  In
    PostgreSQL mode the queue is emptied once the rows are committed; in file
    mode the queue is emptied *before* the atomic write because the arms in the
    file already include those observations, so a second tick never replays them.
    """
    if conn is None:
        # The arms already include these observations, so the written file does
        # not need the staging queue.  Drop it only for the snapshot and restore
        # it if the atomic write fails: a failed write must not silently discard
        # observations the caller may retry.
        pending = state.pending
        state.pending = []
        try:
            path = _write_file(state_dir, state)
        except BaseException:
            state.pending = pending
            raise
        return {"arms": len(state.arms), "updates": 0, "duplicates": 0,
                "path": str(path)}
    inserted = duplicates = 0
    with conn.transaction():
        for key in sorted(state.arms):
            arm = state.arms[key]
            conn.execute(
                """INSERT INTO router_bandit_arms
                       (model_id, dim, a_inv, b, n, alpha, prior_mean, prior_n,
                        free, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (model_id) DO UPDATE SET
                       dim = EXCLUDED.dim, a_inv = EXCLUDED.a_inv, b = EXCLUDED.b,
                       n = EXCLUDED.n, alpha = EXCLUDED.alpha,
                       prior_mean = EXCLUDED.prior_mean, prior_n = EXCLUDED.prior_n,
                       free = EXCLUDED.free, updated_at = EXCLUDED.updated_at""",
                (key, arm.dim, Jsonb(arm.a_inv), Jsonb(arm.b), int(arm.n),
                 float(arm.alpha), float(arm.prior_mean), float(arm.prior_n),
                 bool(arm.free), _iso(arm.updated_at)))
        pending = [item for item in state.pending if isinstance(item, Mapping)]
        pending_ids = [str(item["task_id"]) for item in pending if item.get("task_id")]
        known: set[str] = set()
        if pending_ids:
            for row in _rows(conn, "SELECT DISTINCT task_id FROM router_bandit_updates "
                                   "WHERE task_id = ANY(%s)", (pending_ids,)):
                value = _cell(row, "task_id", 0)
                if value:
                    known.add(str(value))
        for item in pending:
            task_id = str(item["task_id"]) if item.get("task_id") else None
            if task_id and task_id in known:
                duplicates += 1
                continue
            cursor = conn.execute(
                """INSERT INTO router_bandit_updates
                       (ts, model_id, x, reward, weight, propensity, source,
                        task_id, decision_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (task_id) WHERE task_id IS NOT NULL DO NOTHING""",
                (_iso(item.get("ts")), str(item.get("model_id") or ""),
                 Jsonb(list(item.get("x") or [])),
                 float(_number(item.get("reward"), 0.0)),
                 float(_number(item.get("weight"), 1.0)),
                 (None if item.get("propensity") is None
                  else float(_number(item.get("propensity"), 0.0))),
                 str(item.get("source") or "request"), task_id,
                 _uuid_or_none(item.get("decision_id"))))
            if cursor.rowcount:
                if task_id:
                    known.add(task_id)
                inserted += 1
            else:
                duplicates += 1
    state.pending.clear()
    return {"arms": len(state.arms), "updates": inserted, "duplicates": duplicates,
            "path": None}


# --------------------------------------------------------------------------- #
# task rewards -> observations
# --------------------------------------------------------------------------- #
_OUTCOME_SQL = """
    SELECT task_id, primary_model, decision_ids,
           reward_components->>'clean' AS clean
      FROM router_task_outcomes
     WHERE started_at >= %s AND reward_version = %s
       AND reward_components ? 'clean'
     ORDER BY started_at, task_id
"""

_FEATURES_SQL = """
    SELECT id::text AS id, served_model, propensity, metadata->'features' AS x
      FROM router_decisions
     WHERE id::text = ANY(%s)
     ORDER BY ts
"""


def _decision_rows(conn: Any, decision_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Map decision id -> ``{served_model, propensity, x}`` for the features join."""
    ids = sorted({str(item) for item in decision_ids if item})
    if not ids:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in _rows(conn, _FEATURES_SQL, (ids,)):
        key = str(_cell(row, "id", 0) or "")
        if not key:
            continue
        out[key] = {"decision_id": key,
                    "served_model": _cell(row, "served_model", 1),
                    "propensity": _cell(row, "propensity", 2),
                    "x": _cell(row, "x", 3)}
    return out


def _pick(row: Mapping[str, Any], primary: str) -> Mapping[str, Any] | None:
    """The decision row whose served model matches ``primary`` (else the first)."""
    target = bandit.canonical_arm(primary)
    for value in row.values():
        if value.get("served_model") and bandit.canonical_arm(
                value["served_model"]) == target:
            return value
    return next(iter(row.values()), None)


def observe_outcomes(conn: Any | None, state: bandit.BanditState,
                     since: dt.datetime | str | None = None, *,
                     now: float | None = None) -> dict[str, int]:
    """Credit one observation per finished task to the served model's arm.

    Reads tasks since ``since`` (default: the last 30 days) that have at least
    one recorded decision and a trainable ``reward_components->>'clean'`` for
    the current :data:`worktracker.outcomes.REWARD_VERSION`, maps
    ``primary_model`` onto its canonical arm, and applies :func:`bandit.observe`
    with the first served decision's feature vector and propensity.  A task
    already present in ``router_bandit_updates.task_id`` (or in this state's
    pending queue) is skipped, so replaying the same window never double-counts.
    A task without a stored feature vector is skipped and counted in
    ``missing_features``: the learner never observes a synthetic vector.
    """
    summary = {"tasks": 0, "updated": 0, "duplicates": 0, "skipped": 0,
               "missing_features": 0, "unknown_arm": 0}
    if conn is None:
        return summary
    current = float(now if now is not None else time.time())
    rows = _rows(conn, _OUTCOME_SQL, (_as_datetime(since), REWARD_VERSION))
    summary["tasks"] = len(rows)
    done: set[str] = {str(item["task_id"]) for item in state.pending
                      if isinstance(item, Mapping) and item.get("task_id")}
    task_ids = [str(_cell(row, "task_id", 0)) for row in rows if _cell(row, "task_id", 0)]
    if task_ids:
        for row in _rows(conn, "SELECT DISTINCT task_id FROM router_bandit_updates "
                               "WHERE task_id = ANY(%s)", (task_ids,)):
            value = _cell(row, "task_id", 0)
            if value:
                done.add(str(value))
    decisions = _decision_rows(
        conn, (value for row in rows for value in (_cell(row, "decision_ids", 2) or [])))
    for row in rows:
        task_id = str(_cell(row, "task_id", 0) or "")
        if not task_id or task_id in done:
            summary["duplicates"] += 1
            continue
        display = _cell(row, "primary_model", 1)
        clean = _cell(row, "clean", 3)
        if not display or clean is None:
            summary["skipped"] += 1
            continue
        ids = [str(item) for item in (_cell(row, "decision_ids", 2) or [])]
        matched = _pick({key: decisions[key] for key in ids if key in decisions}, display)
        if matched is None:
            summary["skipped"] += 1
            continue
        arm = bandit.canonical_arm(display)
        if arm not in state.arms:
            summary["unknown_arm"] += 1
        features = _vector(matched.get("x"), state.dim)
        if features is None:
            summary["missing_features"] += 1
            summary["skipped"] += 1
            continue
        bandit.observe(
            state, arm, features, _number(clean, 0.0), now=current, source="task",
            task_id=task_id, decision_id=matched.get("decision_id"),
            propensity=(None if matched.get("propensity") is None
                        else _number(matched.get("propensity"), 0.0)))
        done.add(task_id)
        summary["updated"] += 1
    return summary
