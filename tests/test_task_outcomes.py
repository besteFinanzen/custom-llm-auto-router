"""Unit tests for the SQL-facing router-learning methods on ``TrackerStore``.

A tiny fake connection stands in for PostgreSQL so the projection and
aggregation logic is exercised without a database; the real SQL is covered by
``tests/test_worktracker_postgres.py``.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import threading
from types import SimpleNamespace
from typing import Any

from worktracker import outcomes
from worktracker.store import TrackerStore, _decision_row, _decision_uuid, _tool_error

UTC = dt.timezone.utc
BASE = dt.datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
PROJECT = "path:/repo/demo"


class FakeCursor:
    def __init__(self, row: Any = None, rows: Any = ()):
        self._row = row
        self._rows = list(rows)

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class FakeConn:
    """Records statements and replays queued results (``None`` = no row)."""

    def __init__(self, results: list[Any] | None = None):
        self.results = list(results or [])
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()) -> FakeCursor:
        self.calls.append((sql, params))
        row = self.results.pop(0) if self.results else None
        return FakeCursor(row=row)

    @contextlib.contextmanager
    def transaction(self):
        yield self


def _store(*, results: list[Any] | None = None,
           rows: dict[str, list[dict]] | None = None) -> TrackerStore:
    store = TrackerStore.__new__(TrackerStore)
    store.settings = SimpleNamespace(idle_timeout_s=900)
    store._lock = threading.RLock()
    store._conn = FakeConn(results)
    table_rows = rows or {}

    def fetchall(sql: str, params: Any = ()) -> list[dict]:
        if "UNION" in sql:
            return list(table_rows.get("projects", []))
        for marker in ("usage_events", "tracker_commits c", "tracker_tool_events",
                       "tracker_heartbeats", "tracker_git_snapshots",
                       "router_decisions"):
            if marker in sql:
                return list(table_rows.get(marker, []))
        raise AssertionError(f"unexpected query: {sql}")

    store._fetchall = fetchall  # type: ignore[method-assign]
    return store


def _usage_row(event_id: str, seconds: float, **fields: Any) -> dict:
    row = {
        "id": event_id,
        "ts": BASE + dt.timedelta(seconds=seconds),
        "session_id": "s",
        "project_id": PROJECT,
        "branch": "main",
        "kind": "primary",
        "outcome": "success",
        "user_turns": 1,
        "tool_calls": 1,
        "is_correction": False,
        "tokens_in": 10,
        "tokens_out": 5,
        "cost_usd": 0.1,
        "estimated": False,
        "model": "fake/model",
    }
    row.update(fields)
    return row


def _commit_row(sha: str, seconds: float, *, files: list[str],
                event_ids: list[str] | None = None, **fields: Any) -> dict:
    row = {
        "id": 1,
        "project_key": PROJECT,
        "sha": sha,
        "branch": "main",
        "committed_at": BASE + dt.timedelta(seconds=seconds),
        "files": files,
        "subject": "fix: thing",
        "body": "",
        "event_ids": event_ids or [],
    }
    row.update(fields)
    return row


def test_compute_task_outcomes_aggregates_sql_inputs() -> None:
    store = _store(rows={
        "usage_events": [
            _usage_row("e1", 0, user_turns=2, tool_calls=2),
            _usage_row("e2", 60, is_correction=True, tool_calls=1),
        ],
        "tracker_commits c": [
            _commit_row("abc", 120, files=["a.py"], event_ids=["e2"]),
        ],
        "tracker_tool_events": [
            {"id": 1, "ts": BASE + dt.timedelta(seconds=10), "session_id": "s",
             "project_key": PROJECT, "branch": "main", "tool_name": "write",
             "files": ["a.py"], "metadata": {}},
            {"id": 2, "ts": BASE + dt.timedelta(seconds=20), "session_id": "s",
             "project_key": PROJECT, "branch": "main", "tool_name": "shell",
             "files": [], "metadata": {"exit_code": 1}},
            {"id": 3, "ts": BASE + dt.timedelta(seconds=30), "session_id": "s",
             "project_key": PROJECT, "branch": "main", "tool_name": "shell",
             "files": [], "metadata": {"test_outcome": "pass", "ci_outcome": "success"}},
        ],
        "router_decisions": [
            {"id": "d1", "ts": BASE + dt.timedelta(seconds=30), "session_id": "s",
             "project_id": PROJECT, "branch": "main"},
            {"id": "d2", "ts": BASE + dt.timedelta(seconds=45), "session_id": "other",
             "project_id": PROJECT, "branch": "main"},
        ],
        "projects": [{"project_key": PROJECT}],
    })
    rows = store.compute_task_outcomes(days=30)
    assert len(rows) == 1
    row = rows[0]
    assert row["user_turns"] == 2
    assert row["corrective_turns"] == 1
    assert row["tool_calls"] == 3
    assert row["tool_errors"] == 1
    assert row["turns_to_first_commit"] == 2
    assert row["first_commit_sha"] == "abc"
    assert row["decision_ids"] == ["d1"]
    assert row["test_outcome"] == "pass"
    assert row["ci_outcome"] == "success"
    assert row["reward_version"] == outcomes.REWARD_VERSION
    assert row["completed"] is True


def test_compute_task_outcomes_skips_a_task_that_is_still_open() -> None:
    now = dt.datetime.now(dt.timezone.utc)
    store = _store(rows={
        "usage_events": [_usage_row("e1", 0, ts=now - dt.timedelta(seconds=30))],
    })
    assert store.compute_task_outcomes(days=0) == []


def test_compute_task_outcomes_without_project_reports_unavailable_tool_errors() -> None:
    store = _store(rows={
        "usage_events": [_usage_row("e1", 0, project_id=None, branch=None,
                                    session_id=None)],
    })
    rows = store.compute_task_outcomes(days=0)
    assert len(rows) == 1
    assert rows[0]["project_id"] is None
    assert rows[0]["tool_errors"] == 0
    assert rows[0]["reward_components"]["tool_errors_source"] == "unavailable"
    assert rows[0]["commit_survival"] is None


def test_compute_task_outcomes_marks_a_linked_commit_reverted_later() -> None:
    store = _store(rows={
        "usage_events": [_usage_row("e1", 0)],
        "tracker_commits c": [
            _commit_row("abc", 60, files=["a.py"], event_ids=["e1"]),
            _commit_row("rev", 120, files=["a.py"], subject="Revert \"fix: thing\""),
        ],
        "projects": [{"project_key": PROJECT}],
    })
    rows = store.compute_task_outcomes(days=0)
    assert rows[0]["commit_survival"] == 0.0
    assert rows[0]["completed"] is True
    # Survival is gone and the same file was churned within a day.
    assert rows[0]["reward"] == 0.8


def test_compute_task_outcomes_detects_writes_from_heartbeats_and_snapshots() -> None:
    base = {
        "usage_events": [_usage_row("e1", 0)],
        "projects": [{"project_key": PROJECT}],
    }
    heartbeats = dict(base, tracker_heartbeats=[
        {"ts": BASE, "session_id": "s", "project_key": PROJECT, "branch": "main",
         "is_write": True},
    ])
    snapshots = dict(base, tracker_git_snapshots=[
        {"ts": BASE, "session_id": "s", "project_key": PROJECT, "branch": "main",
         "dirty": True},
    ])
    no_write = dict(base, tracker_heartbeats=[
        {"ts": BASE, "session_id": "s", "project_key": PROJECT, "branch": "main",
         "is_write": False},
    ])
    # This project is a git repo, so a write without a linked commit is not complete.
    assert _store(rows=no_write).compute_task_outcomes(days=0)[0]["completed"] is True
    for rows in (heartbeats, snapshots):
        row = _store(rows=rows).compute_task_outcomes(days=0)[0]
        assert row["completed"] is False
        assert row["reward_components"]["commit_expected"] is True


def test_compute_task_outcomes_buckets_activity_per_task_scope() -> None:
    other = "path:/repo/other"
    rows = {
        "usage_events": [
            _usage_row("e1", 0, session_id="s1"),
            _usage_row("e2", 60, session_id="s1"),
            _usage_row("e3", 0, session_id="s2", branch="dev"),
            _usage_row("e4", 0, session_id="s3", project_id=other),
        ],
        "tracker_tool_events": [
            {"ts": BASE + dt.timedelta(seconds=10), "session_id": "s1",
             "project_key": PROJECT, "branch": "main", "tool_name": "write",
             "metadata": {}},
            {"ts": BASE + dt.timedelta(seconds=20), "session_id": "s2",
             "project_key": PROJECT, "branch": "dev", "tool_name": "write",
             "metadata": {}},
            {"ts": BASE + dt.timedelta(seconds=30), "session_id": "s3",
             "project_key": other, "branch": "main", "tool_name": "write",
             "metadata": {}},
        ],
        "router_decisions": [
            {"id": "d1", "ts": BASE + dt.timedelta(seconds=15), "session_id": "s1",
             "project_id": PROJECT, "branch": "main"},
            {"id": "d2", "ts": BASE, "session_id": "s2",
             "project_id": PROJECT, "branch": "dev"},
            {"id": "d3", "ts": BASE, "session_id": "s3",
             "project_id": other, "branch": "main"},
        ],
        "projects": [{"project_key": PROJECT}],
    }
    tasks = _store(rows=rows).compute_task_outcomes(days=0)
    by_session = {task["session_id"]: task for task in tasks}
    assert set(by_session) == {"s1", "s2", "s3"}
    # Each task sees only its own project/branch/session bucket.
    assert by_session["s1"]["decision_ids"] == ["d1"]
    assert by_session["s2"]["decision_ids"] == ["d2"]
    assert by_session["s3"]["decision_ids"] == ["d3"]
    assert by_session["s1"]["tool_calls"] == 2
    assert by_session["s1"]["completed"] is False  # write without a commit
    assert by_session["s3"]["completed"] is True  # not a known git repo
    # Bucketing is deterministic: a fresh store yields identical rows.
    assert _store(rows=rows).compute_task_outcomes(days=0) == tasks


def test_compute_task_outcomes_truncates_at_max_tasks() -> None:
    store = _store(rows={"usage_events": [
        _usage_row("e1", 0, session_id="s1"),
        _usage_row("e2", 1000, session_id="s2"),
        _usage_row("e3", 2000, session_id="s3"),
    ]})
    rows = store.compute_task_outcomes(days=0, max_tasks=2)
    assert [row["session_id"] for row in rows] == ["s1", "s2"]
    assert store.last_outcomes_truncated is True
    # A truncated pass must not delete rows it never recomputed.
    assert store._conn.calls == []

    full = store.compute_task_outcomes(days=0, max_tasks=0)
    assert [row["session_id"] for row in full] == ["s1", "s2", "s3"]
    assert store.last_outcomes_truncated is False
    sql, params = store._conn.calls[-1]
    assert "DELETE FROM router_task_outcomes" in sql
    assert "IS NOT DISTINCT FROM" in sql
    assert "make_interval" not in sql  # days=0 has no window clause
    assert len(params) == 1 + 3 * 3  # task ids + three scopes


def test_upsert_task_outcomes_skips_rows_without_key_or_timestamps() -> None:
    store = _store()
    result = store.upsert_task_outcomes([
        {"task_id": "", "started_at": BASE, "ended_at": BASE},
        {"task_id": "t1", "started_at": None, "ended_at": BASE},
        {"task_id": "t2", "started_at": BASE, "ended_at": None},
    ])
    assert result == {"written": 0, "skipped": 3}
    assert store._conn.calls == []


def test_upsert_task_outcomes_serialises_values_and_counts_conflicts() -> None:
    store = _store(results=["t1", None])
    rows = [
        outcomes.outcome_row(
            outcomes.split_tasks([outcomes.UsageTurn(
                event_id="e1", ts=BASE, session_id="s", user_turns=1,
                is_correction=False)])[0],
            project_is_git_repo=False, produced_write=False, decision_ids=["d1"]),
        outcomes.outcome_row(
            outcomes.split_tasks([outcomes.UsageTurn(
                event_id="e2", ts=BASE, session_id="s", user_turns=1,
                is_correction=False)])[0],
            project_is_git_repo=False, produced_write=False),
    ]
    result = store.upsert_task_outcomes(rows)
    assert result == {"written": 1, "skipped": 1}
    sql, params = store._conn.calls[0]
    assert "ON CONFLICT (task_id) DO UPDATE" in sql
    assert "router_task_outcomes.reward_version <= EXCLUDED.reward_version" in sql
    assert params[0] == rows[0]["task_id"]
    assert params[17] == rows[0]["primary_model"]
    assert params[18].obj == ["d1"]
    assert params[25] == outcomes.REWARD_VERSION


def test_decision_row_projects_flat_and_nested_policy_fields() -> None:
    rec = {
        "ts": "2026-01-05T09:00:00Z",
        "request_id": "11111111-1111-1111-1111-111111111111",
        "session": "s",
        "project_id": PROJECT,
        "branch": "main",
        "kind": "primary",
        "preset_requested": "high",
        "chosen": "fake/model",
        "tried": ["a", "b"],
        "rejected": ["r1", "r2"],
        "routing": {"task_class": "coding", "hard": True, "candidate_top5": ["m1"],
                    "p_hat": 0.75, "propensity": 0.5, "explored": True},
        "lambdas": {"budget": 1.0, "time": 2.0, "steer": 3.0},
        "metadata": {"prompt": "never stored", "device": "cli"},
        "error": None,
    }
    row = _decision_row(rec)
    assert str(row["id"]) == "11111111-1111-1111-1111-111111111111"
    assert row["requested_preset"] == "high"
    assert row["task_class"] == "coding"
    assert row["hard"] is True
    assert row["served_model"] == "fake/model"
    assert row["candidates"] == ["m1"]
    assert row["rejected_count"] == 2
    assert row["p_hat"] == 0.75 and row["propensity"] == 0.5
    assert (row["lambda_budget"], row["lambda_time"], row["lambda_steer"]) == (
        1.0, 2.0, 3.0)
    assert row["explored"] is True
    assert row["metadata"]["tried"] == ["a", "b"]
    assert row["metadata"]["device"] == "cli"


def test_decision_uuid_is_stable_for_ids_and_payloads() -> None:
    fixed = _decision_uuid({"request_id": "not-a-uuid", "ts": "2026-01-01T00:00:00Z"})
    assert fixed == _decision_uuid({"request_id": "not-a-uuid"})
    assert _decision_uuid({"chosen": "a"}) == _decision_uuid({"chosen": "a"})
    assert _decision_uuid({"chosen": "a"}) != _decision_uuid({"chosen": "b"})
    assert str(_decision_uuid({"id": "22222222-2222-2222-2222-222222222222"})) == (
        "22222222-2222-2222-2222-222222222222")


def test_upsert_router_decisions_counts_inserts_and_duplicates() -> None:
    store = _store(results=["row", None])
    result = store.upsert_router_decisions([
        {"request_id": "a", "chosen": "m1", "metadata": {"prompt": "secret",
                                                         "device": "cli"}},
        {"request_id": "a", "chosen": "m1"},
    ])
    assert result == {"inserted": 1, "skipped": 1, "malformed": 0}
    sql, params = store._conn.calls[0]
    assert "ON CONFLICT (id) DO NOTHING" in sql
    assert "prompt" not in params[-1].obj
    assert params[-1].obj["device"] == "cli"


def test_upsert_router_decisions_skips_poison_records_and_reports_them() -> None:
    store = _store(results=["row", "row"])
    result = store.upsert_router_decisions([
        {"request_id": "good-1", "chosen": "m1",
         "candidates": [{"id": "m1", "prompt": "never stored"}]},
        {"request_id": "poison", "ts": "not-a-date"},
        {"request_id": "good-2", "chosen": "m2"},
    ])
    assert result == {"inserted": 2, "skipped": 0, "malformed": 1}
    assert len(store._conn.calls) == 2
    # Candidates are cleaned too, as defence in depth.
    _sql, params = store._conn.calls[0]
    assert params[26].obj == [{"id": "m1"}]
    # A single bad record never raises; it is consumed and counted.
    assert store.upsert_router_decisions([{"ts": "not-a-date"}]) == {
        "inserted": 0, "skipped": 0, "malformed": 1}


def test_decision_row_tolerates_non_numeric_rejected_total() -> None:
    assert _decision_row({"ts": "2026-01-05T09:00:00Z",
                          "rejected_total": {}})["rejected_count"] == 0
    assert _decision_row({"ts": "2026-01-05T09:00:00Z",
                          "rejected_total": "many"})["rejected_count"] == 0
    assert _decision_row({"ts": "2026-01-05T09:00:00Z",
                          "rejected_total": -2})["rejected_count"] == 0


def test_upsert_router_admission_skips_blank_models() -> None:
    store = _store()
    result = store.upsert_router_admission([
        {"model_id": " ", "admitted": True},
        {"model_id": "fake/model", "admitted": True, "passed": 2, "total": 3,
         "probes": [{"name": "ping", "ok": True}], "failures": 1,
         "last_probe_at": "2026-01-05T09:00:00Z",
         "quarantine_until": None, "reason": "flaky"},
    ])
    assert result == {"written": 1, "skipped": 1}
    sql, params = store._conn.calls[0]
    assert "ON CONFLICT (model_id) DO UPDATE" in sql
    assert params[0] == "fake/model"
    assert params[4].obj == [{"name": "ping", "ok": True}]


def test_setting_roundtrip_uses_tracker_settings() -> None:
    store = _store(results=[{"value": {"offset": 42}}])
    assert store.get_setting("k", {"offset": 0}) == {"offset": 42}
    store.set_setting("k", {"offset": 43})
    sql, params = store._conn.calls[1]
    assert "ON CONFLICT (key) DO UPDATE" in sql
    assert params[0] == "k"
    assert params[1].obj == {"offset": 43}


def test_get_setting_falls_back_to_default() -> None:
    store = _store(results=[None])
    assert store.get_setting("missing", "default") == "default"


def test_prune_router_delegates_to_age_limits(monkeypatch) -> None:
    store = _store()
    seen = {}

    def fake_prune(conn, *, decisions_days, updates_days):
        seen.update(conn=conn, decisions=decisions_days, updates=updates_days)
        return {"router_decisions": 2}

    monkeypatch.setattr("worktracker.store.prune_router_tables", fake_prune)
    assert store.prune_router(decisions_days=10, updates_days=5) == {
        "router_decisions": 2}
    assert seen == {"conn": store._conn, "decisions": 10, "updates": 5}


def test_tool_error_detection_reads_status_codes_and_flags() -> None:
    assert _tool_error({"error": "boom"}) is True
    assert _tool_error({"status": "failed"}) is True
    assert _tool_error({"exit_code": 2}) is True
    assert _tool_error({"returncode": 0}) is False
    assert _tool_error({"exit_code": True}) is False
    assert _tool_error("not-a-mapping") is False
