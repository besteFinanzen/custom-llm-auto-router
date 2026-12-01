"""Unit tests for the pure task-boundary and reward logic."""
from __future__ import annotations

import datetime as dt

from worktracker import outcomes

UTC = dt.timezone.utc
BASE = dt.datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _turn(event_id: str, seconds: float, **fields) -> outcomes.UsageTurn:
    return outcomes.UsageTurn(event_id=event_id, ts=BASE + dt.timedelta(seconds=seconds),
                              **fields)


def _commit(sha: str, hours: float, files: tuple[str, ...] = ("a.py",),
            **fields) -> outcomes.Commit:
    return outcomes.Commit(sha=sha, committed_at=BASE + dt.timedelta(hours=hours),
                           files=files, project_id="p", branch="main", **fields)


def test_task_id_is_deterministic_across_timezones() -> None:
    aware = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    naive = aware.replace(tzinfo=None)
    assert outcomes.task_id_for("p", "main", "s", aware) == outcomes.task_id_for(
        "p", "main", "s", naive)
    assert len(outcomes.task_id_for("p", "main", "s", aware)) == 32
    assert outcomes.task_id_for("p", "main", "s", aware) != outcomes.task_id_for(
        "p", "main", "other", aware)


def test_utc_iso_and_aux_kinds() -> None:
    assert outcomes.utc_iso(dt.datetime(2026, 1, 1, tzinfo=UTC)).startswith("2026-01-01T00:00")
    assert outcomes.is_aux("title") is True
    assert outcomes.is_aux(" Compaction ") is True
    assert outcomes.is_aux("primary") is False
    assert outcomes.is_aux(None) is False


def test_split_tasks_splits_on_idle_session_and_ignores_aux() -> None:
    turns = [
        _turn("a", 0, session_id="s1"),
        _turn("b", 60, session_id="s1"),
        _turn("title", 90, session_id="s1", kind="title"),
        _turn("c", 60 + 901, session_id="s1"),
        _turn("d", 60 + 902, session_id="s2"),
    ]
    tasks = outcomes.split_tasks(turns, idle_timeout_s=900, project_id="p",
                                 branch="main")
    assert [[turn.event_id for turn in task.turns] for task in tasks] == [
        ["a", "b"], ["c"], ["d"]]
    assert [task.closed_by_commit for task in tasks] == [False, False, False]
    assert all(task.project_id == "p" and task.branch == "main" for task in tasks)
    assert tasks[0].kind == "primary"


def test_split_tasks_marks_a_commit_boundary() -> None:
    turns = [_turn("a", 0), _turn("b", 120)]
    commits = [outcomes.Commit(sha="c0", committed_at=BASE + dt.timedelta(seconds=60),
                               branch="main")]
    tasks = outcomes.split_tasks(turns, commits, project_id="p", branch="main")
    assert [len(task.turns) for task in tasks] == [1, 1]
    assert [task.closed_by_commit for task in tasks] == [True, False]


def test_split_tasks_only_splits_on_the_requested_branch() -> None:
    turns = [_turn("a", 0, session_id="s"), _turn("b", 300, session_id="s")]
    commit = outcomes.Commit(sha="c0", committed_at=BASE + dt.timedelta(seconds=60),
                             branch="main")

    same_branch = outcomes.split_tasks(turns, [commit], project_id="p",
                                       branch="main")
    assert [[turn.event_id for turn in task.turns] for task in same_branch] == [
        ["a"], ["b"]]
    assert [task.closed_by_commit for task in same_branch] == [True, False]

    # A commit on another branch must not cut a task running on this one.
    other_branch = outcomes.split_tasks(turns, [commit], project_id="p",
                                        branch="dev")
    assert [[turn.event_id for turn in task.turns] for task in other_branch] == [
        ["a", "b"]]
    assert other_branch[0].closed_by_commit is False

    # branch=None keeps every commit (the historical behaviour).
    all_branches = outcomes.split_tasks(turns, [commit], project_id="p",
                                        branch=None)
    assert [len(task.turns) for task in all_branches] == [1, 1]


def test_split_tasks_accepts_mapping_style_commits() -> None:
    turns = [_turn("a", 0), _turn("b", 120)]
    commits = [{"committed_at": BASE + dt.timedelta(seconds=60), "branch": "main"}]
    tasks = outcomes.split_tasks(turns, commits, project_id="p", branch="main")
    assert [len(task.turns) for task in tasks] == [1, 1]
    assert tasks[0].closed_by_commit is True


def test_fill_task_context_replaces_the_placeholder_id() -> None:
    task = outcomes.split_tasks([_turn("a", 0, session_id="s")])[0]
    before = task.task_id
    filled = outcomes.fill_task_context(task, project_id="p", branch="main")
    assert filled is task
    assert filled.task_id != before
    assert filled.task_id == outcomes.task_id_for("p", "main", "s", BASE)


def test_commit_overlap_handles_empty_and_partial_sets() -> None:
    assert outcomes.commit_overlap([], ["a.py"]) == 0.0
    assert outcomes.commit_overlap(["a.py", "b.py"], ["b.py"]) == 0.5
    assert outcomes.commit_overlap(["a.py"], ["a.py", "b.py"]) == 1.0


def test_commit_survival_untouched_reverted_and_followups() -> None:
    commit = _commit("c1", 0, files=("a.py", "b.py"))
    assert outcomes.commit_survival(commit, []) == 1.0
    assert outcomes.commit_survival(commit, [_commit("c2", 30, files=("x.py",))]) == 1.0

    # A revert only matters when it touches the same files.
    revert_unrelated = _commit("r1", 1, files=("z.py",), reverted=True)
    assert outcomes.commit_survival(commit, [revert_unrelated]) == 1.0
    revert_related = _commit("r2", 1, files=("a.py",), reverted=True)
    assert outcomes.commit_survival(commit, [revert_related]) == 0.0

    assert outcomes.commit_survival(commit, [_commit("c3", 1, files=("a.py",))]) == 0.1
    assert outcomes.commit_survival(commit, [_commit("c4", 12, files=("a.py",))]) == 0.4
    assert outcomes.commit_survival(commit, [_commit("c5", 72, files=("a.py",))]) == 0.7
    # Outside the seven-day horizon.
    assert outcomes.commit_survival(commit, [_commit("c6", 24 * 8, files=("a.py",))]) == 1.0
    # An empty diff cannot be attributed to files and survives by default.
    assert outcomes.commit_survival(_commit("empty", 0, files=()), []) == 1.0


def test_churn_penalty_counts_files_modified_within_a_day() -> None:
    commits = [_commit("c1", 0, files=("a.py", "b.py"))]
    assert outcomes.churn_penalty(commits, [_commit("c2", 2, files=("a.py",))]) == 0.5
    assert outcomes.churn_penalty(commits, [_commit("c3", 25, files=("a.py",))]) == 0.0
    assert outcomes.churn_penalty([], []) == 0.0


def test_score_task_completed_without_a_commit_obligation() -> None:
    reward = outcomes.score_task(outcomes.TaskSignals(
        kind="primary", user_turns=1, corrective_turns=0))
    assert reward.completed is True
    assert reward.reward == 1.0
    assert reward.version == outcomes.REWARD_VERSION
    assert reward.components["clean"] == 1.0


def test_score_task_requires_a_commit_when_a_write_is_expected() -> None:
    missing = outcomes.score_task(outcomes.TaskSignals(
        kind="primary", project_is_git_repo=True, produced_write=True,
        commit_linked=False, user_turns=1, corrective_turns=0))
    assert missing.completed is False
    assert missing.reward == 0.0
    assert missing.components["commit_expected"] is True

    linked = outcomes.score_task(outcomes.TaskSignals(
        kind="primary", project_is_git_repo=True, produced_write=True,
        commit_linked=True, user_turns=1, corrective_turns=0))
    assert linked.completed is True
    assert linked.reward == 1.0


def test_score_task_applies_penalties_and_survival_bonus() -> None:
    reward = outcomes.score_task(outcomes.TaskSignals(
        kind="primary", project_is_git_repo=True, produced_write=True,
        commit_linked=True, user_turns=3, corrective_turns=2, tool_errors=1,
        commit_survival=1.0, churn_penalty=0.5))
    # 1.0 - 0.30 corrective - 0.10 tool - 0.10 extra turns - 0.10 churn + 0.10 survival
    assert reward.reward == 0.5
    assert reward.components["clean"] == 0.0
    assert reward.components["corrective_penalty"] == 0.3
    assert reward.components["user_turn_penalty"] == 0.1


def test_score_task_missing_turn_columns_is_untrainable() -> None:
    reward = outcomes.score_task(outcomes.TaskSignals(
        kind="primary", user_turns=None, corrective_turns=0))
    assert reward.version == 0
    assert reward.reward is None
    assert reward.components["trainable"] is False
    assert reward.components["excluded"] == "missing_turn_columns"
    # Completion is still recorded; only quality is withheld.
    assert reward.completed is True


def test_score_task_terminal_error_and_clamping() -> None:
    reward = outcomes.score_task(outcomes.TaskSignals(
        kind="primary", terminal_error=True, user_turns=5, corrective_turns=3,
        tool_errors=3, churn_penalty=1.0))
    assert reward.completed is False
    assert reward.reward == 0.0
    assert reward.components["clean"] == 0.0


def test_linked_commits_match_by_attributed_event() -> None:
    task = outcomes.split_tasks([_turn("e1", 0), _turn("e2", 60)],
                                project_id="p", branch="main")[0]
    included = _commit("c1", 1, event_ids=("e2",))
    excluded = _commit("c2", 2, event_ids=("other",))
    assert outcomes.linked_commits_for(task, [included, excluded]) == [included]


def test_outcome_row_aggregates_turns_commits_and_decisions() -> None:
    turns = [
        _turn("e1", 0, session_id="s", user_turns=1, tool_calls=2,
              is_correction=False, tokens_in=10, tokens_out=5, cost_usd=0.1,
              model="m/a"),
        _turn("e2", 60, session_id="s", user_turns=2, tool_calls=1,
              is_correction=True, tokens_in=20, tokens_out=10, cost_usd=0.2,
              estimated=True, model="m/b"),
    ]
    task = outcomes.split_tasks(turns, project_id="p", branch="main")[0]
    commit = _commit("abc", 0.5, files=("a.py",), event_ids=("e2",))
    later = _commit("def", 2.5, files=("a.py",))
    row = outcomes.outcome_row(
        task, project_is_git_repo=True, produced_write=True,
        linked_commits=[commit], later_commits=[later], tool_errors=2,
        tool_errors_source="tool_events", decision_ids=["d1", "d2"],
        test_outcome="pass", ci_outcome="success")
    assert row["user_turns"] == 2
    assert row["corrective_turns"] == 1
    assert row["tool_calls"] == 3
    assert row["tool_errors"] == 2
    assert row["turns_to_first_commit"] == 2
    assert row["first_commit_sha"] == "abc"
    assert row["commit_survival"] == 0.1
    assert row["reward_components"]["churn_penalty"] == 1.0
    assert row["models"] == ["m/a", "m/b"]
    assert row["primary_model"] == "m/a"
    assert row["decision_ids"] == ["d1", "d2"]
    assert row["tokens_in"] == 30 and row["tokens_out"] == 15
    # Estimated turns never contribute to the recorded cost.
    assert row["cost_usd"] == 0.1
    assert row["test_outcome"] == "pass" and row["ci_outcome"] == "success"
    assert row["reward_version"] == outcomes.REWARD_VERSION


def test_outcome_row_without_project_has_no_survival_or_commits() -> None:
    task = outcomes.split_tasks([_turn("e1", 0, user_turns=1, is_correction=False)])[0]
    row = outcomes.outcome_row(task, project_is_git_repo=False, produced_write=False,
                               linked_commits=[_commit("ignored", 1)])
    assert row["project_id"] is None
    assert row["commit_survival"] is None
    assert row["first_commit_sha"] is None
    assert row["completed"] is True


def test_outcome_row_ignores_the_task_own_commit_as_a_followup() -> None:
    turns = [_turn("e1", 0, user_turns=1, is_correction=False)]
    task = outcomes.split_tasks(turns, project_id="p", branch="main")[0]
    own = _commit("abc", 1, files=("a.py",), event_ids=("e1",))
    # The linked commit lands after the last turn, so the store's look-ahead
    # window contains it; it must not count as churn against the task.
    row = outcomes.outcome_row(task, project_is_git_repo=True, produced_write=True,
                               linked_commits=[own], later_commits=[own])
    assert row["commit_survival"] == 1.0
    assert row["reward_components"]["churn_penalty"] == 0.0
    assert row["reward"] == 1.0


def test_churn_ignores_a_tasks_own_linked_commit_pair() -> None:
    turns = [_turn("e1", 0, user_turns=1, is_correction=False),
             _turn("e2", 60, user_turns=1, is_correction=False)]
    task = outcomes.split_tasks(turns, project_id="p", branch="main")[0]
    first = _commit("c1", 1, files=("a.py",), event_ids=("e1",))
    second = _commit("c2", 2, files=("a.py",), event_ids=("e2",))
    row = outcomes.outcome_row(task, project_is_git_repo=True, produced_write=True,
                               linked_commits=[first, second],
                               later_commits=[first, second])
    # Both commits belong to the task, so their shared file is not churn.
    assert row["reward_components"]["churn_penalty"] == 0.0
    assert row["commit_survival"] == 1.0
    assert row["reward"] == 1.0


def test_outcome_row_with_missing_turn_columns_is_version_zero() -> None:
    task = outcomes.split_tasks(
        [_turn("e1", 0, user_turns=None, is_correction=None)],
        project_id="p", branch="main")[0]
    row = outcomes.outcome_row(task, project_is_git_repo=True, produced_write=False)
    assert row["reward_version"] == 0
    assert row["reward"] is None
    assert row["user_turns"] == 0
    assert row["reward_components"]["trainable"] is False


def test_tool_activity_matches_project_window_branch_and_session() -> None:
    base = {"project_key": "p", "ts": BASE, "branch": "main", "session_id": "s"}
    kwargs = {"project_id": "p", "branch": "main", "session_id": "s",
              "started_at": BASE - dt.timedelta(minutes=1),
              "ended_at": BASE + dt.timedelta(minutes=1)}
    assert outcomes.tool_activity_matches(base, **kwargs) is True
    assert outcomes.tool_activity_matches({**base, "project_key": "q"}, **kwargs) is False
    assert outcomes.tool_activity_matches({**base, "branch": "dev"}, **kwargs) is False
    assert outcomes.tool_activity_matches({**base, "session_id": "other"}, **kwargs) is False
    assert outcomes.tool_activity_matches({**base, "ts": BASE + dt.timedelta(hours=1)},
                                          **kwargs) is False
    assert outcomes.tool_activity_matches({**base, "ts": "not-a-time"}, **kwargs) is False
    assert outcomes.tool_activity_matches(base, **{**kwargs, "project_id": None}) is False
