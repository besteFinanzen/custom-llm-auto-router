"""Tests for decision-log/probe ingest and the learning scheduler."""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib

import pytest

from worktracker import ingest, jobs


class FakeStore:
    """Minimal store double: persists settings and records projected rows."""

    def __init__(self) -> None:
        self.settings: dict[str, object] = {}
        self.decisions: list[dict] = []
        self.admission: list[dict] = []
        self.calls: list[str] = []

    def get_setting(self, key: str, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key: str, value) -> None:
        self.settings[key] = value

    def upsert_router_decisions(self, records):
        self.calls.append("decisions")
        self.decisions.extend(records)
        return {"inserted": len(records), "skipped": 0}

    def upsert_router_admission(self, rows):
        self.calls.append("admission")
        self.admission = list(rows)
        return {"written": len(self.admission), "skipped": 0}

    def compute_task_outcomes(self, *, days: int = 30):
        self.calls.append(f"compute:{days}")
        return [{"task_id": "t1", "started_at": "x", "ended_at": "y"}]

    def upsert_task_outcomes(self, rows):
        self.calls.append("outcomes")
        self.outcomes = list(rows)
        return {"written": len(self.outcomes), "skipped": 0}

    def prune_router(self, *, decisions_days=90, updates_days=30):
        self.calls.append(f"prune:{decisions_days}:{updates_days}")
        return {"router_decisions": 1}


class PoisonStore(FakeStore):
    """Rejects records with a non-ISO timestamp, like the real SQL projection."""

    def upsert_router_decisions(self, records):
        good = [record for record in records if record.get("ts") != "not-a-date"]
        self.calls.append("decisions")
        self.decisions.extend(good)
        return {"inserted": len(good), "skipped": 0,
                "malformed": len(records) - len(good)}


def _write(path: pathlib.Path, lines: list[dict | str]) -> None:
    path.write_text("".join(
        line if isinstance(line, str) else json.dumps(line) + "\n"
        for line in lines))


def test_read_jsonl_resumes_and_ignores_a_partial_tail(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    path.write_text('{"a": 1}\n{"b"')
    records, offset, malformed = ingest.read_jsonl(path, 0)
    assert records == [{"a": 1}]
    assert malformed == 0
    path.write_text('{"a": 1}\n{"b": 2}\n')
    records, new_offset, malformed = ingest.read_jsonl(path, offset)
    assert records == [{"b": 2}]
    assert malformed == 0
    assert new_offset == path.stat().st_size
    assert ingest.read_jsonl(path, new_offset)[0] == []


def test_read_jsonl_counts_malformed_and_non_object_lines(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    path.write_text('not json\n[1, 2]\n{"ok": true}\n\n')
    records, _offset, malformed = ingest.read_jsonl(path, 0)
    assert records == [{"ok": True}]
    assert malformed == 2


def test_read_jsonl_handles_a_missing_file(tmp_path) -> None:
    records, offset, malformed = ingest.read_jsonl(tmp_path / "nope.jsonl", 7)
    assert (records, offset, malformed) == ([], 7, 0)


def test_read_jsonl_streams_across_chunk_boundaries(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ingest, "READ_CHUNK", 7)
    path = tmp_path / "decisions.jsonl"
    path.write_text('{"request_id": "a"}\n{"request_id": "b"}\npartial')
    records, offset, malformed = ingest.read_jsonl(path, 0)
    assert [record["request_id"] for record in records] == ["a", "b"]
    assert offset == path.stat().st_size - len("partial")
    assert malformed == 0

    with path.open("a") as handle:
        handle.write("\n")
    more, offset2, malformed2 = ingest.read_jsonl(path, offset)
    assert more == []
    assert malformed2 == 1  # the formerly partial line is now complete but invalid
    assert offset2 == path.stat().st_size


def test_read_jsonl_restarts_when_the_open_file_is_shorter(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    path.write_text('{"request_id": "a"}\n')
    records, offset, malformed = ingest.read_jsonl(path, 9999)
    assert [record["request_id"] for record in records] == ["a"]
    assert offset == path.stat().st_size
    assert malformed == 0


def test_ingest_decisions_reports_absent_log(tmp_path) -> None:
    store = FakeStore()
    assert ingest.ingest_decisions(store, tmp_path) == {
        "present": False, "read": 0, "inserted": 0, "skipped": 0,
        "malformed": 0, "offset": 0}
    assert store.calls == []


def test_ingest_decisions_persists_offset_and_only_reads_new_lines(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    _write(path, [{"request_id": "a"}, {"request_id": "b"}])
    store = FakeStore()
    first = ingest.ingest_decisions(store, tmp_path)
    assert first["read"] == 2
    assert first["offset"] == path.stat().st_size
    assert store.settings[ingest.DECISIONS_KEY]["inode"] == path.stat().st_ino

    with path.open("a") as handle:
        handle.write('{"request_id": "c"}\n')
    second = ingest.ingest_decisions(store, tmp_path)
    assert second["read"] == 1
    assert [record["request_id"] for record in store.decisions] == ["a", "b", "c"]


def test_ingest_decisions_consumes_a_rotated_archive_once(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    _write(path, [{"request_id": "a"}])
    store = FakeStore()
    ingest.ingest_decisions(store, tmp_path)

    path.replace(tmp_path / "decisions.jsonl.1")
    _write(path, [{"request_id": "b"}])
    rotated = ingest.ingest_decisions(store, tmp_path)
    assert rotated["read"] == 1
    assert [record["request_id"] for record in store.decisions] == ["a", "a", "b"]
    assert store.settings[ingest.DECISIONS_KEY]["archive_inode"] == (
        (tmp_path / "decisions.jsonl.1").stat().st_ino)

    # The archive is not re-read on the next tick.
    again = ingest.ingest_decisions(store, tmp_path)
    assert again["read"] == 0
    assert len(store.decisions) == 3


def test_ingest_decisions_resets_offset_when_the_log_truncates(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    _write(path, [{"request_id": "a"}, {"request_id": "b"}])
    store = FakeStore()
    ingest.ingest_decisions(store, tmp_path)
    path.write_text('{"request_id": "c"}\n')
    result = ingest.ingest_decisions(store, tmp_path)
    assert result["read"] == 1
    assert store.decisions[-1]["request_id"] == "c"


def test_ingest_decisions_tolerates_bad_settings(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    _write(path, [{"request_id": "a"}])
    store = FakeStore()
    store.settings[ingest.DECISIONS_KEY] = {"offset": "x", "inode": "y"}
    result = ingest.ingest_decisions(store, tmp_path)
    assert result["read"] == 1


def test_ingest_decisions_reports_malformed_lines_and_keeps_resuming(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    _write(path, ["not json\n", {"request_id": "a"}])
    store = FakeStore()
    first = ingest.ingest_decisions(store, tmp_path)
    assert first["read"] == 1
    assert first["malformed"] == 1
    assert store.settings[ingest.DECISIONS_KEY]["offset"] == path.stat().st_size
    second = ingest.ingest_decisions(store, tmp_path)
    assert second["read"] == 0
    assert second["malformed"] == 0


def test_ingest_decisions_consumes_a_poison_line_once(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    _write(path, [{"request_id": "a"},
                  {"request_id": "poison", "ts": "not-a-date"},
                  {"request_id": "c"}])
    store = PoisonStore()
    first = ingest.ingest_decisions(store, tmp_path)
    assert first["read"] == 3
    assert first["inserted"] == 2
    assert first["malformed"] == 1
    assert [record["request_id"] for record in store.decisions] == ["a", "c"]
    assert store.settings[ingest.DECISIONS_KEY]["offset"] == path.stat().st_size

    # The poison line is consumed: the next tick reads nothing and never retries.
    second = ingest.ingest_decisions(store, tmp_path)
    assert second["read"] == 0
    assert second["malformed"] == 0
    assert [record["request_id"] for record in store.decisions] == ["a", "c"]


def test_admission_row_flattens_dict_and_list_checks() -> None:
    mapped = ingest.admission_row("m1", {
        "ok": True, "checks": {"ping": True, "chat": False, "unknown": "maybe"},
        "checked_at": "2026-01-05T09:00:00Z", "failures": "2",
    })
    assert mapped is not None
    assert mapped["admitted"] is True
    assert (mapped["passed"], mapped["total"]) == (1, 3)
    assert mapped["failures"] == 2
    assert mapped["last_probe_at"] == "2026-01-05T09:00:00Z"

    listed = ingest.admission_row("m2", {
        "checks": [{"name": "ping", "ok": True}, "skip", {"name": "chat", "ok": False}],
    }, "2026-01-05T10:00:00Z")
    assert listed is not None
    assert (listed["passed"], listed["total"]) == (1, 2)
    assert listed["admitted"] is False
    assert listed["last_probe_at"] == "2026-01-05T10:00:00Z"

    assert ingest.admission_row("m3", "not-a-mapping") is None


def test_admission_row_reason_defaults_and_error_fallback() -> None:
    assert ingest.admission_row("m", {"reason": "slow"})["reason"] == "slow"
    assert ingest.admission_row("m", {"error": "boom"})["reason"] == "boom"
    assert ingest.admission_row("m", {"ok": "yes"})["admitted"] is False
    assert ingest.admission_row("m", {"failures": "many"})["failures"] == 0


def test_ingest_admission_mirrors_probes_and_skips_bad_entries(tmp_path) -> None:
    (tmp_path / "probes.json").write_text(json.dumps({
        "updated_at": "2026-01-05T09:00:00Z",
        "models": {
            "m1": {"ok": True, "checks": {"ping": True}},
            "m2": "bad",
        },
    }))
    store = FakeStore()
    result = ingest.ingest_admission(store, tmp_path)
    assert result == {"present": True, "models": 1, "written": 1, "skipped": 0}
    assert store.admission[0]["model_id"] == "m1"


def test_ingest_admission_without_a_probe_file(tmp_path) -> None:
    store = FakeStore()
    assert ingest.ingest_admission(store, tmp_path) == {
        "present": False, "models": 0, "written": 0, "skipped": 0}


def test_ingest_all_runs_both_projections(tmp_path) -> None:
    _write(tmp_path / "decisions.jsonl", [{"request_id": "a"}])
    store = FakeStore()
    result = ingest.ingest_all(store, tmp_path)
    assert result["decisions"]["read"] == 1
    assert result["admission"]["models"] == 0
    assert store.calls == ["decisions", "admission"]


def test_run_helpers_delegate_to_the_store(tmp_path) -> None:
    store = FakeStore()
    assert jobs.run_ingest(store, tmp_path)["decisions"]["present"] is False
    assert jobs.run_outcomes(store, days=7) == {
        "days": 7, "computed": 1, "written": 1, "skipped": 0}
    assert jobs.run_prune(store, decisions_days=3, updates_days=2) == {
        "deleted": {"router_decisions": 1}}
    assert store.calls == ["admission", "compute:7", "outcomes", "prune:3:2"]


def test_env_float_parses_and_falls_back(monkeypatch) -> None:
    monkeypatch.setenv("SOME_INTERVAL", "2.5")
    assert jobs._env_float("SOME_INTERVAL", 1.0) == 2.5
    monkeypatch.setenv("SOME_INTERVAL", "nope")
    assert jobs._env_float("SOME_INTERVAL", 1.0) == 1.0
    monkeypatch.delenv("SOME_INTERVAL")
    assert jobs._env_float("SOME_INTERVAL", 1.0) == 1.0


def test_scheduler_loop_runs_each_tick(tmp_path) -> None:
    store = FakeStore()

    async def go() -> None:
        task = asyncio.create_task(jobs.scheduler_loop(
            store, tmp_path, decision_interval_s=0.01, outcome_interval_s=0.01,
            prune_interval_s=0.01, initial_delay=0))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert {"admission", "compute:30", "outcomes", "prune:90:30"} <= set(store.calls)


def test_scheduler_loop_survives_a_failing_tick(tmp_path) -> None:
    class Broken(FakeStore):
        def compute_task_outcomes(self, *, days: int = 30):
            raise RuntimeError("db down")

    store = Broken()

    async def go() -> None:
        task = asyncio.create_task(jobs.scheduler_loop(
            store, tmp_path, decision_interval_s=0.01, outcome_interval_s=0.01,
            prune_interval_s=0.01, initial_delay=0))
        await asyncio.sleep(0.05)
        assert not task.done()  # the failure is swallowed, the loop stays alive
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert "admission" in store.calls


def test_start_scheduler_for_respects_the_kill_switch(monkeypatch, tmp_path) -> None:
    store = FakeStore()
    assert jobs.start_scheduler_for(None, tmp_path) is None
    monkeypatch.setenv("TRACKER_LEARNING_ENABLED", "off")
    assert jobs.start_scheduler_for(store, tmp_path) is None
    monkeypatch.setenv("TRACKER_LEARNING_ENABLED", "1")

    async def go() -> None:
        task = jobs.start_scheduler_for(store, tmp_path)
        assert task is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())


def test_start_scheduler_reads_app_state(monkeypatch, tmp_path) -> None:
    class State:
        wt_store = FakeStore()
        wt_state_dir = tmp_path

    class App:
        state = State()

    monkeypatch.setenv("TRACKER_LEARNING_ENABLED", "0")
    assert jobs.start_scheduler(App()) is None
    monkeypatch.setenv("TRACKER_LEARNING_ENABLED", "1")

    async def go() -> None:
        task = jobs.start_scheduler(App())
        assert task is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())


def test_missing_decision_log_warns_once_per_process(caplog, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "_MISSING_DECISIONS_WARNED", False)
    store = FakeStore()
    with caplog.at_level(logging.WARNING, logger="worktracker.ingest"):
        first = ingest.ingest_decisions(store, tmp_path)
        second = ingest.ingest_decisions(store, tmp_path)
    assert first == second
    assert first["present"] is False
    warnings = [record for record in caplog.records
                if "decision log not found" in record.getMessage()]
    assert len(warnings) == 1
    assert str(tmp_path / "decisions.jsonl") in warnings[0].getMessage()


def test_run_ingest_does_not_warn_when_the_log_exists(caplog, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "_MISSING_DECISIONS_WARNED", False)
    (tmp_path / "decisions.jsonl").write_text("")
    with caplog.at_level(logging.WARNING, logger="worktracker.ingest"):
        jobs.run_ingest(FakeStore(), tmp_path)
    assert not [record for record in caplog.records
                if "decision log not found" in record.getMessage()]
