"""Unit tests for job-profile validation, merging and import/export."""
from __future__ import annotations

import asyncio
import logging

import pytest

from worktracker import jobs

PRESETS = {"small", "medium", "large"}


def test_validate_requires_a_name():
    with pytest.raises(ValueError, match="job name is required"):
        jobs.validate({"name": "  "}, PRESETS)


def test_validate_rejects_unknown_preset():
    with pytest.raises(ValueError, match="not a configured preset"):
        jobs.validate({"name": "x", "base_preset": "huge"}, PRESETS)


def test_validate_rejects_non_mapping_scores_and_weights():
    with pytest.raises(ValueError, match="min_scores must be an object"):
        jobs.validate({"name": "x", "min_scores": [1, 2]}, PRESETS)
    with pytest.raises(ValueError, match="weights must be an object"):
        jobs.validate({"name": "x", "weights": "heavy"}, PRESETS)


def test_validate_rejects_bad_score_and_weight_values():
    with pytest.raises(ValueError, match=r"min_scores\.a must be a number"):
        jobs.validate({"name": "x", "min_scores": {"a": "high"}}, PRESETS)
    with pytest.raises(ValueError, match=r"min_scores\.a must be between 0 and 100"):
        jobs.validate({"name": "x", "min_scores": {"a": 200}}, PRESETS)
    with pytest.raises(ValueError, match=r"weights\.w must be a number"):
        jobs.validate({"name": "x", "weights": {"w": "lots"}}, PRESETS)
    with pytest.raises(ValueError, match=r"weights\.w must be >= 0"):
        jobs.validate({"name": "x", "weights": {"w": -1}}, PRESETS)


def test_validate_rejects_bad_limits_and_policies():
    with pytest.raises(ValueError, match="on_no_match must be"):
        jobs.validate({"name": "x", "on_no_match": "maybe"}, PRESETS)
    with pytest.raises(ValueError, match="max_cost must be >= 0"):
        jobs.validate({"name": "x", "max_cost": -1}, PRESETS)
    with pytest.raises(ValueError, match="max_latency_p95_ms must be > 0"):
        jobs.validate({"name": "x", "max_latency_p95_ms": 0}, PRESETS)
    with pytest.raises(ValueError, match="min_success_rate must be between 0 and 1"):
        jobs.validate({"name": "x", "min_success_rate": 2}, PRESETS)
    with pytest.raises(ValueError, match="min_context must be >= 0"):
        jobs.validate({"name": "x", "min_context": -5}, PRESETS)


def test_validate_returns_a_clean_profile():
    clean = jobs.validate({
        "name": " review ", "base_preset": "large", "description": "d" * 2000,
        "min_scores": {"aa": 42}, "weights": {"aa": 2},
        "min_context": 8192, "max_cost": 1.5, "require_tools": True,
        "max_latency_p95_ms": 900, "min_success_rate": 0.9, "enabled": False,
    }, PRESETS)
    assert clean["name"] == "review"
    assert clean["base_preset"] == "large"
    assert clean["min_scores"] == {"aa": 42.0}
    assert clean["weights"] == {"aa": 2.0}
    assert len(clean["description"]) == 1000
    assert clean["min_context"] == 8192
    assert clean["max_cost"] == 1.5
    assert clean["require_tools"] is True
    assert clean["max_latency_p95_ms"] == 900
    assert clean["min_success_rate"] == 0.9
    assert clean["enabled"] is False


def test_validate_defaults_when_fields_are_absent():
    clean = jobs.validate({"name": "default"}, PRESETS)
    assert clean["base_preset"] == "medium"
    assert clean["on_no_match"] == "error"
    assert clean["enabled"] is True
    assert clean["min_context"] is None and clean["max_cost"] is None
    assert clean["require_tools"] is None


def test_load_defaults_reads_yaml_and_skips_missing(tmp_path):
    assert jobs.load_defaults(tmp_path) == {}
    (tmp_path / "jobs.yaml").write_text("jobs:\n  review:\n    base_preset: large\n")
    assert jobs.load_defaults(tmp_path) == {"review": {"base_preset": "large"}}
    (tmp_path / "jobs.yaml").write_text("jobs: []\n")
    assert jobs.load_defaults(tmp_path) == {}


def test_merge_overlays_db_rows_over_yaml():
    defaults = {"review": {"base_preset": "small", "min_context": 4096}}
    merged = jobs.merge(defaults, [
        {"name": "review", "min_context": 8192},
        {"name": "  "},  # nameless rows are ignored
        {"name": "commit", "base_preset": "medium"},
    ])
    assert merged["review"]["base_preset"] == "small"  # yaml value survives
    assert merged["review"]["min_context"] == 8192
    assert merged["review"]["source"] == "db"
    assert merged["commit"]["source"] == "db"
    assert merged["review"]["name"] == "review"


def test_export_filters_to_known_fields():
    exported = jobs.export({"review": {
        "name": "review", "base_preset": "medium", "source": "db",
        "updated_at": "now", "bogus": 1}})
    assert exported == {"version": 1, "jobs": {"review": {
        "name": "review", "base_preset": "medium"}}}


def test_import_profiles_validates_each_job():
    result = jobs.import_profiles({"jobs": {"review": {"base_preset": "large"}}}, PRESETS)
    assert result[0]["name"] == "review" and result[0]["base_preset"] == "large"
    with pytest.raises(ValueError, match="import payload must contain a jobs object"):
        jobs.import_profiles({"nope": 1}, PRESETS)
    with pytest.raises(ValueError, match="not a configured preset"):
        jobs.import_profiles({"jobs": {"review": {"base_preset": "huge"}}}, PRESETS)


# ------------------------------------------------------------ learning schedule
def test_start_scheduler_registers_the_bandit_interval(monkeypatch, tmp_path):
    seen: dict = {}

    async def fake_loop(store, state_dir, **kwargs):
        seen.update(kwargs)
        await asyncio.Event().wait()

    monkeypatch.setattr(jobs, "scheduler_loop", fake_loop)
    monkeypatch.setenv("TRACKER_LEARNING_ENABLED", "1")
    monkeypatch.delenv("TRACKER_BANDIT_INTERVAL_SECONDS", raising=False)

    async def go() -> None:
        task = jobs.start_scheduler_for(object(), tmp_path)
        assert task is not None
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert jobs.BANDIT_INTERVAL_S == 300.0
    assert seen["bandit_interval_s"] == 300.0

    seen.clear()
    monkeypatch.setenv("TRACKER_BANDIT_INTERVAL_SECONDS", "42")
    asyncio.run(go())
    assert seen["bandit_interval_s"] == 42.0


def test_scheduler_tick_runs_outcomes_then_bandit(monkeypatch, tmp_path):
    calls: list[str] = []

    class Store:
        def compute_task_outcomes(self, *, days: int = 30):
            calls.append("outcomes")
            return []

        def upsert_task_outcomes(self, rows):
            return {"written": 0, "skipped": 0}

        def prune_router(self, **kwargs):
            calls.append("prune")
            return {}

    def fake_bandit(store, state_dir, *, now=None):
        calls.append("bandit")
        assert state_dir == tmp_path
        return {"tasks": 0, "updated": 0, "saved": True}

    monkeypatch.setattr(jobs, "run_bandit", fake_bandit)

    async def go() -> None:
        task = asyncio.create_task(jobs.scheduler_loop(
            Store(), tmp_path, decision_interval_s=1e9, outcome_interval_s=0.0,
            bandit_interval_s=0.0, prune_interval_s=1e9, initial_delay=0))
        await asyncio.sleep(0.15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert calls[:2] == ["outcomes", "bandit"]


def test_scheduler_survives_a_failing_bandit(monkeypatch, tmp_path):
    calls: list[str] = []

    class Store:
        def compute_task_outcomes(self, *, days: int = 30):
            calls.append("outcomes")
            return []

        def upsert_task_outcomes(self, rows):
            return {"written": 0, "skipped": 0}

        def prune_router(self, **kwargs):
            calls.append("prune")
            return {}

    def boom(store, state_dir, *, now=None):
        calls.append("bandit")
        raise RuntimeError("bandit down")

    monkeypatch.setattr(jobs, "run_bandit", boom)

    async def go() -> None:
        task = asyncio.create_task(jobs.scheduler_loop(
            Store(), tmp_path, decision_interval_s=1e9, outcome_interval_s=0.0,
            bandit_interval_s=0.0, prune_interval_s=0.0, initial_delay=0))
        await asyncio.sleep(0.15)
        assert not task.done()  # the failure is logged, not raised
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert "outcomes" in calls and "prune" in calls and "bandit" in calls


def test_run_bandit_swallows_and_reports_its_own_failure(monkeypatch, tmp_path):
    from worktracker import bandit_store

    def boom(*args, **kwargs):
        raise RuntimeError("state unreadable")

    monkeypatch.setattr(bandit_store, "load_bandit_state", boom)
    result = jobs.run_bandit(object(), tmp_path)
    assert result["error"] == "RuntimeError"
    assert result["updated"] == 0
    assert result["saved"] is False


def test_run_bandit_without_a_database_is_a_clean_noop(tmp_path):
    result = jobs.run_bandit(None, tmp_path)
    assert result["tasks"] == 0
    assert result["updated"] == 0
    assert result["saved"] is False
    assert not (tmp_path / "bandit.json").exists()  # nothing to persist, no dirs


def test_run_bandit_rewrites_file_state_in_router_mode(tmp_path):
    import bandit

    state = bandit.new_state()
    bandit.ensure_arm(state, "p|x", prior_mean=0.5, prior_n=8)
    (tmp_path / "bandit.json").write_text(bandit.to_json(state))
    result = jobs.run_bandit(None, tmp_path)
    assert result["saved"] is True
    assert result["arms"] == 1
    assert result["tasks"] == 0


def test_scheduler_logs_a_failing_job_and_still_runs_the_rest(monkeypatch, tmp_path,
                                                              caplog) -> None:
    calls: list[str] = []

    class Store:
        def compute_task_outcomes(self, *, days: int = 30):
            calls.append("outcomes")
            raise RuntimeError("poison line in decisions.jsonl")

        def upsert_task_outcomes(self, rows):
            return {"written": 0, "skipped": 0}

        def prune_router(self, **kwargs):
            calls.append("prune")
            return {}

    async def go() -> None:
        task = asyncio.create_task(jobs.scheduler_loop(
            Store(), tmp_path, decision_interval_s=1e18, outcome_interval_s=0.0,
            bandit_interval_s=1e18, prune_interval_s=0.0, initial_delay=0))
        await asyncio.sleep(0.15)
        assert not task.done()  # logged, not raised
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING, logger="worktracker.jobs"):
        asyncio.run(go())
    assert calls[:2] == ["outcomes", "prune"]  # ingest failure never skipped prune
    assert ("learning job outcomes failed: RuntimeError: "
            "poison line in decisions.jsonl") in caplog.text
