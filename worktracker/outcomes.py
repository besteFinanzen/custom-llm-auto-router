"""Pure task-outcome and reward logic for the router learning loop.

A task is one session window of work: the turns between two task boundaries.
This module owns the boundary rules, the reward function and the commit
survival/churn maths.  It never touches SQL: the caller passes counts,
timestamps and ids (see :mod:`worktracker.store`), so the reward model can be
unit-tested without a database and no prompt or response text is involved.
"""
from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# Reward v1.  Bump this value only when the formula changes: the formula is
# frozen per version, while the derived row is recomputed in place as the
# survival/churn horizon matures (same version = last write wins).
REWARD_VERSION = 1
CLEAN_THRESHOLD = 0.75

# Kinds that describe real engineering work.  Everything else (title,
# compaction, generate, ...) is auxiliary and never produces a task or reward.
COMMIT_EXPECTED_KINDS = frozenset({"primary", "orchestrator", "coder"})
AUX_KINDS = frozenset({"title", "compaction", "generate"})

# Usage outcomes that mean the request itself failed (a terminal error).
TERMINAL_OUTCOMES = frozenset({"error", "failure", "failed", "timeout"})

# Tool names/metadata that indicate the task changed files.
WRITE_TOOL_HINTS = ("write", "edit", "patch", "create", "apply")

SURVIVAL_HORIZON = dt.timedelta(days=7)
CHURN_HORIZON = dt.timedelta(hours=24)
FOLLOWUP_2H = dt.timedelta(hours=2)
FOLLOWUP_24H = dt.timedelta(hours=24)


def utc_iso(value: dt.datetime) -> str:
    """Stable ISO timestamp used by the deterministic task id."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat()


def is_aux(kind: str | None) -> bool:
    """True for mechanical request kinds that never produce a task."""
    return str(kind or "").strip().lower() in AUX_KINDS


def task_id_for(project_id: str | None, branch: str | None, session_id: str | None,
                started_at: dt.datetime) -> str:
    """Deterministic, replay-safe task id.

    ``sha1(project|branch|session|started_at)`` truncated to 32 hex chars keeps
    recomputation idempotent even when the task boundaries are recomputed.
    """
    raw = f"{project_id}|{branch}|{session_id}|{utc_iso(started_at)}"
    return hashlib.sha1(raw.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class UsageTurn:
    """One non-auxiliary usage event, reduced to operational metadata."""

    event_id: str
    ts: dt.datetime
    kind: str = "primary"
    session_id: str | None = None
    outcome: str = "success"
    user_turns: int | None = None
    tool_calls: int | None = None
    is_correction: bool | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    estimated: bool = False
    model: str | None = None

    @property
    def terminal_error(self) -> bool:
        return str(self.outcome or "").strip().lower() in TERMINAL_OUTCOMES


@dataclass(frozen=True)
class Commit:
    """A commit plus the usage events attributed to it."""

    sha: str
    committed_at: dt.datetime
    files: tuple[str, ...] = ()
    project_id: str | None = None
    branch: str | None = None
    event_ids: tuple[str, ...] = ()
    reverted: bool = False
    subject: str | None = None


@dataclass
class Task:
    """A contiguous session window of usage turns."""

    task_id: str
    session_id: str | None
    project_id: str | None
    branch: str | None
    started_at: dt.datetime
    ended_at: dt.datetime
    kind: str
    turns: tuple[UsageTurn, ...] = ()
    closed_by_commit: bool = False


def _commit_field(commit: Any, name: str, default: Any = None) -> Any:
    """Read one commit field from a mapping or an attribute-style object."""
    if isinstance(commit, Mapping):
        return commit.get(name, default)
    return getattr(commit, name, default)


def split_tasks(turns: Sequence[UsageTurn], commits: Sequence[Commit] = (), *,
                idle_timeout_s: float = 900, project_id: str | None = None,
                branch: str | None = None) -> list[Task]:
    """Split ordered turns into tasks at idle, commit or session boundaries.

    A new task starts when the gap to the previous turn is ``>= idle_timeout_s``,
    when a commit on the same branch happened between the two turns, or when the
    session id changes.  Auxiliary turns are ignored.  When ``branch`` is given,
    commits from other branches are ignored so a commit on ``dev`` cannot cut a
    task running on ``main``; ``branch=None`` keeps every commit.  The last task
    is only marked ``closed_by_commit`` when a commit divided it from a later
    turn; the caller can decide whether the trailing window has closed yet.
    """
    ordered = sorted((turn for turn in turns if not is_aux(turn.kind)),
                     key=lambda turn: (turn.ts, turn.event_id))
    relevant = [commit for commit in commits
                if branch is None or _commit_field(commit, "branch") == branch]
    commit_times = sorted(when for commit in relevant
                          if (when := _commit_field(commit, "committed_at")) is not None)
    tasks: list[Task] = []
    bucket: list[UsageTurn] = []

    def divided_by_commit(previous: UsageTurn, current: UsageTurn) -> bool:
        return any(previous.ts < when <= current.ts for when in commit_times)

    def flush(closed_by_commit: bool = False) -> None:
        if bucket:
            tasks.append(_task_from_turns(bucket, closed_by_commit=closed_by_commit,
                                          project_id=project_id, branch=branch))
            bucket.clear()

    for turn in ordered:
        if bucket:
            previous = bucket[-1]
            idle = (turn.ts - previous.ts).total_seconds() >= idle_timeout_s
            if turn.session_id != previous.session_id or idle:
                flush()
            elif divided_by_commit(previous, turn):
                flush(closed_by_commit=True)
        bucket.append(turn)
    flush()
    return tasks


def _task_from_turns(turns: Sequence[UsageTurn], *, closed_by_commit: bool,
                     project_id: str | None, branch: str | None) -> Task:
    first, last = turns[0], turns[-1]
    return Task(
        task_id=task_id_for(project_id, branch, first.session_id, first.ts),
        session_id=first.session_id,
        project_id=project_id,
        branch=branch,
        started_at=first.ts,
        ended_at=last.ts,
        kind=str(first.kind or "primary"),
        turns=tuple(turns),
        closed_by_commit=closed_by_commit,
    )


def fill_task_context(task: Task, *, project_id: str | None, branch: str | None) -> Task:
    """Return the task with its project/branch (and therefore its id) filled in.

    Turns do not carry the project/branch because SQL groups them before this
    module sees them; keeping the id computation here makes it testable.
    """
    task.task_id = task_id_for(project_id, branch, task.session_id, task.started_at)
    task.project_id = project_id
    task.branch = branch
    return task


def commit_overlap(files: Iterable[str], other: Iterable[str]) -> float:
    """Fraction of ``files`` that also appear in ``other`` (0.0 when empty)."""
    left = {str(item) for item in files if item}
    if not left:
        return 0.0
    right = {str(item) for item in other if item}
    return len(left & right) / len(left)


def commit_survival(commit: Commit, later_commits: Sequence[Commit]) -> float:
    """Survival score for one commit looking seven days forward.

    ``reverted -> 0.0``; a follow-up touching >= 50% of the same files maps to
    0.1 (<= 2h), 0.4 (<= 24h) or 0.7 (<= 7d); an untouched commit scores 1.0.
    """
    if not commit.files:
        return 1.0
    horizon = commit.committed_at + SURVIVAL_HORIZON
    candidates = [
        other for other in later_commits
        if commit.committed_at < other.committed_at <= horizon
    ]
    touching = [
        other for other in candidates
        if commit_overlap(commit.files, other.files) >= 0.5
    ]
    if any(other.reverted for other in touching):
        return 0.0
    if not touching:
        return 1.0
    delta = min(other.committed_at - commit.committed_at for other in touching)
    if delta <= FOLLOWUP_2H:
        return 0.1
    if delta <= FOLLOWUP_24H:
        return 0.4
    return 0.7


def churn_penalty(commits: Sequence[Commit], later_commits: Sequence[Commit]) -> float:
    """Fraction of the task's committed files modified again within 24 hours."""
    files = {path for commit in commits for path in commit.files if path}
    if not files:
        return 0.0
    churned: set[str] = set()
    for commit in commits:
        horizon = commit.committed_at + CHURN_HORIZON
        for other in later_commits:
            if commit.committed_at < other.committed_at <= horizon:
                churned |= files & set(other.files)
    return len(churned) / len(files)


@dataclass(frozen=True)
class TaskSignals:
    """Everything the reward function needs; all counts, ids and timestamps."""

    kind: str
    project_id: str | None = None
    project_is_git_repo: bool = False
    produced_write: bool = False
    commit_linked: bool = False
    terminal_error: bool = False
    user_turns: int | None = None
    corrective_turns: int | None = None
    tool_errors: int = 0
    tool_errors_source: str = "unavailable"
    commit_survival: float | None = None
    churn_penalty: float = 0.0
    estimated_events: int = 0
    test_outcome: str | None = None


@dataclass(frozen=True)
class Reward:
    completed: bool
    reward: float | None
    version: int
    components: dict[str, Any] = field(default_factory=dict)


def commit_expected(signals: TaskSignals) -> bool:
    """True when the task must land a commit to count as completed."""
    return (str(signals.kind or "").lower() in COMMIT_EXPECTED_KINDS
            and signals.project_is_git_repo
            and signals.produced_write)


def score_task(signals: TaskSignals) -> Reward:
    """Apply reward v1 and return the graded quality plus its components.

    Quality starts at 1.0 for a completed task and 0.0 otherwise, loses points
    for corrective turns, tool errors, extra user turns and churn, gains up to
    0.1 for commit survival, and is clamped to [0, 1].  Tasks with missing turn
    columns are stored with ``reward_version = 0`` and ``reward = None`` so the
    learner excludes them instead of training on imputed counts.
    """
    expects_commit = commit_expected(signals)
    completed = ((expects_commit and signals.commit_linked)
                 or (not expects_commit and not signals.terminal_error))
    missing = signals.user_turns is None or signals.corrective_turns is None
    components: dict[str, Any] = {
        "commit_expected": expects_commit,
        "commit_linked": signals.commit_linked,
        "terminal_error": signals.terminal_error,
        "tool_errors": signals.tool_errors,
        "tool_errors_source": signals.tool_errors_source,
        "commit_survival": signals.commit_survival,
        "churn_penalty": round(signals.churn_penalty, 6),
        "estimated_events": signals.estimated_events,
        "test_outcome": signals.test_outcome,
    }
    if missing:
        components.update({
            "quality": None,
            "clean": 0.0,
            "trainable": False,
            "excluded": "missing_turn_columns",
            "reward_version": 0,
        })
        return Reward(completed=completed, reward=None, version=0, components=components)

    user_turns = max(int(signals.user_turns or 0), 0)
    corrective = max(int(signals.corrective_turns or 0), 0)
    corrective_penalty = 0.15 * min(corrective, 3)
    tool_penalty = 0.10 * min(max(int(signals.tool_errors), 0), 3)
    user_penalty = 0.05 * min(max(user_turns - 1, 0), 4)
    churn = min(max(float(signals.churn_penalty), 0.0), 1.0) * 0.20
    survival_bonus = 0.10 * (signals.commit_survival or 0.0)

    quality = 1.0 if completed else 0.0
    quality += -corrective_penalty - tool_penalty - user_penalty - churn + survival_bonus
    quality = round(min(1.0, max(0.0, quality)), 6)
    components.update({
        "completed": completed,
        "user_turns": user_turns,
        "corrective_turns": corrective,
        "corrective_penalty": round(corrective_penalty, 6),
        "tool_error_penalty": round(tool_penalty, 6),
        "user_turn_penalty": round(user_penalty, 6),
        "survival_bonus": round(survival_bonus, 6),
        "quality": quality,
        "clean": 1.0 if quality >= CLEAN_THRESHOLD else 0.0,
        "trainable": True,
        "reward_version": REWARD_VERSION,
    })
    return Reward(completed=completed, reward=quality, version=REWARD_VERSION,
                  components=components)


def linked_commits_for(task: Task, commits: Sequence[Commit]) -> list[Commit]:
    """Commits attributed to at least one turn of ``task``."""
    event_ids = {turn.event_id for turn in task.turns}
    return [commit for commit in commits if event_ids.intersection(commit.event_ids)]


def _primary_model(turns: Sequence[UsageTurn]) -> tuple[str | None, list[str]]:
    models: list[str] = []
    for turn in turns:
        model = (turn.model or "").strip()
        if model and model not in models:
            models.append(model)
    if not models:
        return None, []
    counts = dict.fromkeys(models, 0)
    for turn in turns:
        model = (turn.model or "").strip()
        if model:
            counts[model] += 1
    best = max(counts.values())
    primary = next(model for model in models if counts[model] == best)
    return primary, models


def outcome_row(
        task: Task, *,
        project_is_git_repo: bool,
        produced_write: bool,
        linked_commits: Sequence[Commit] = (),
        later_commits: Sequence[Commit] = (),
        tool_errors: int = 0,
        tool_errors_source: str = "unavailable",
        decision_ids: Sequence[str] = (),
        test_outcome: str | None = None,
        ci_outcome: str | None = None,
) -> dict[str, Any]:
    """Assemble the ``router_task_outcomes`` row for one task.

    Pure aggregation of turn/commit metadata; ``store.compute_task_outcomes``
    supplies the SQL-derived inputs.  Commit survival is ``None`` whenever the
    task cannot be attributed to a project (no commits can be linked safely).
    """
    turns = list(task.turns)
    user_values = [turn.user_turns for turn in turns]
    correction_values = [turn.is_correction for turn in turns]
    missing_user = any(value is None for value in user_values)
    missing_correction = any(value is None for value in correction_values)
    user_turns = None if missing_user else max(int(value or 0) for value in user_values)
    corrective_turns = (None if missing_correction
                        else sum(1 for value in correction_values if value))
    tool_calls = sum(int(turn.tool_calls or 0) for turn in turns)
    terminal_error = any(turn.terminal_error for turn in turns)
    estimated_events = sum(1 for turn in turns if turn.estimated)

    linked = list(linked_commits) if task.project_id else []
    ordered_commits = sorted(linked, key=lambda commit: commit.committed_at)
    first_commit = ordered_commits[0] if ordered_commits else None
    linked_ids = {commit.sha for commit in linked}
    turns_to_first = None
    first_sha = None
    if first_commit is not None:
        for index, turn in enumerate(turns, start=1):
            produced = next((commit for commit in ordered_commits
                             if turn.event_id in commit.event_ids), None)
            if produced is not None:
                turns_to_first = index
                first_sha = produced.sha
                break
        if first_sha is None:
            first_sha = first_commit.sha

    survival = None
    if task.project_id and first_commit is not None:
        branch_later = [commit for commit in later_commits
                        if commit.branch == first_commit.branch
                        and commit.sha not in linked_ids]
        survival = commit_survival(first_commit, branch_later)
    churn = 0.0
    if linked:
        branch_later = [commit for commit in later_commits
                        if commit.branch == linked[0].branch
                        and commit.sha not in linked_ids]
        churn = churn_penalty(linked, branch_later)

    primary_model, models = _primary_model(turns)
    signals = TaskSignals(
        kind=task.kind,
        project_id=task.project_id,
        project_is_git_repo=project_is_git_repo,
        produced_write=produced_write,
        commit_linked=bool(linked_ids),
        terminal_error=terminal_error,
        user_turns=user_turns,
        corrective_turns=corrective_turns,
        tool_errors=tool_errors,
        tool_errors_source=tool_errors_source,
        commit_survival=survival,
        churn_penalty=churn,
        estimated_events=estimated_events,
        test_outcome=test_outcome,
    )
    reward = score_task(signals)
    cost = round(sum(float(turn.cost_usd) for turn in turns if not turn.estimated), 10)
    components = dict(reward.components)
    components["models"] = models
    return {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "project_id": task.project_id,
        "branch": task.branch,
        "started_at": task.started_at,
        "ended_at": task.ended_at,
        "kind": task.kind,
        "user_turns": int(user_turns or 0),
        "corrective_turns": int(corrective_turns or 0),
        "tool_calls": int(tool_calls),
        "tool_errors": int(tool_errors),
        "turns_to_first_commit": turns_to_first,
        "first_commit_sha": first_sha,
        "commit_survival": survival,
        "test_outcome": test_outcome,
        "ci_outcome": ci_outcome,
        "models": models,
        "primary_model": primary_model,
        "decision_ids": [str(item) for item in decision_ids],
        "cost_usd": cost,
        "tokens_in": sum(int(turn.tokens_in) for turn in turns),
        "tokens_out": sum(int(turn.tokens_out) for turn in turns),
        "completed": reward.completed,
        "reward": reward.reward,
        "reward_components": components,
        "reward_version": reward.version,
    }


def tool_activity_matches(item: Mapping[str, Any], *, project_id: str | None,
                          branch: str | None, session_id: str | None,
                          started_at: dt.datetime, ended_at: dt.datetime) -> bool:
    """Whether a tool event/snapshot belongs to the task's window."""
    if project_id is None or item.get("project_key") != project_id:
        return False
    when = item.get("ts")
    if not isinstance(when, dt.datetime) or not started_at <= when <= ended_at:
        return False
    item_branch = item.get("branch")
    if branch and item_branch and item_branch != branch:
        return False
    item_session = item.get("session_id")
    return not (session_id and item_session and item_session != session_id)
