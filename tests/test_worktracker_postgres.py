"""Real PostgreSQL integration tests for the Worktracker store and HTTP API.

Set ``TEST_ROUTER_DATABASE_URL`` to a disposable database to run these tests;
without it they skip, keeping the default suite hermetic. Every test truncates
the tracker tables first, so point it at a scratch database only.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid

import httpx
import psycopg
import pytest

from tests.conftest import run
from worktracker import ingest
from worktracker.app import create_tracker_app
from worktracker.config import Settings
from worktracker.store import TrackerStore, prune_router_tables

PROJECT = "path:/repo/demo"
PARENT = "p" * 40
COMMIT = "c" * 40


@pytest.fixture
def postgres_url():
    import os

    url = os.environ.get("TEST_ROUTER_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_ROUTER_DATABASE_URL to a disposable PostgreSQL database")
    yield url


def _settings(url: str) -> Settings:
    return Settings(
        database_url=url, timezone="Europe/Berlin", admin_token="admin",
        editor_key="editor", hook_token="hook", read_token="read",
        redact_paths=False, presence_ttl_s=300)


@pytest.fixture
def store(postgres_url):
    db = TrackerStore(postgres_url, _settings(postgres_url))
    db.clear()
    yield db
    db.clear()
    db.close()


def _usage(event_id: str, **fields) -> dict:
    base = {
        "id": event_id, "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "session": "sess-1", "project_id": PROJECT, "project_root": "/repo/demo",
        "branch": "main", "device": "laptop", "tool": "opencode", "kind": "primary",
        "provider": "fake", "model": "fake/model", "tokens_in": 100, "tokens_out": 50,
        "cost": 1.0, "latency_ms": 1000, "ttft_ms": 200, "outcome": "success",
    }
    base.update(fields)
    return base


def test_usage_is_immutable_and_statistics_keep_historical_cost(store):
    # Anchor events to the tracker's local "today": a UTC timestamp one hour ago
    # can already belong to yesterday in Europe/Berlin, which would make the
    # days=1 calendar-day scope (and today_summary) legitimately exclude it.
    today = dt.datetime.now(store.settings.tz).date()
    ts = dt.datetime.combine(today, dt.time.min, tzinfo=store.settings.tz)
    store.record_usage_event(_usage("11111111-1111-1111-1111-111111111111",
                                    ts=ts.isoformat(), cost=5.0, latency_ms=1000,
                                    ttft_ms=200))
    # Replaying the same event id must not rewrite the price or the outcome.
    store.record_usage_event(_usage("11111111-1111-1111-1111-111111111111",
                                    ts=ts.isoformat(), cost=99.0, latency_ms=99999,
                                    outcome="failure"))
    store.record_usage_event(_usage("22222222-2222-2222-2222-222222222222",
                                    ts=ts.isoformat(), cost=1.0, latency_ms=3000,
                                    ttft_ms=600,
                                    outcome="failure", tokens_in=20, tokens_out=10))

    detail = store.model_detail("fake/model", days=30)
    assert detail["totals"]["requests"] == 2
    assert detail["totals"]["tokens"] == 180
    assert detail["totals"]["cost"] == pytest.approx(6.0)
    assert detail["totals"]["latency_p50_ms"] == pytest.approx(2000.0)
    assert detail["totals"]["latency_p95_ms"] == pytest.approx(2900.0)
    assert detail["totals"]["ttft_p50_ms"] == pytest.approx(400.0)
    assert detail["totals"]["success_rate"] == pytest.approx(50.0)

    per_provider = store.provider_models(days=30)
    assert per_provider["total_cost"] == pytest.approx(6.0)
    assert per_provider["providers"][0]["provider"] == "fake"
    assert per_provider["providers"][0]["models"][0]["share"] == pytest.approx(100.0)

    for latency, success in ((800, True), (1200, False), (1000, True)):
        store.record_model_stat("fake", "fake/model", success, latency_ms=latency,
                                ttft_ms=latency // 2)
    observed = store.observed_metrics()["fake/model"]
    assert observed["rt_requests"] == 3
    assert observed["rt_success_rate"] == pytest.approx(66.67, abs=0.01)
    assert observed["rt_failure_rate"] == pytest.approx(33.33, abs=0.01)
    assert observed["rt_latency_p50_ms"] == pytest.approx(1000.0)
    assert store.provider_models(days=30)["providers"][0]["models"][0]["observed"]

    sessions = store.sessions(days=1, project_key=PROJECT)
    assert sessions[0]["session_id"] == "sess-1"
    assert sessions[0]["cost"] == pytest.approx(6.0)
    assert {row["name"] for row in store.breakdown("device", days=1)} == {"laptop"}
    assert store.today_summary()["requests"] == 2


def test_commit_attribution_evidence_and_recompute(store):
    now = dt.datetime.now(dt.timezone.utc)
    store.record_git_snapshot({
        "ts": (now - dt.timedelta(minutes=50)).isoformat(), "project": PROJECT,
        "repo_root": "/repo/demo", "branch": "main", "head": PARENT, "dirty": True,
        "session": "sess-1", "device": "laptop", "tool": "opencode",
        "files": [{"path": "a.py"}], "metadata": {"prompt": "never stored"},
    })
    store.record_tool_event({
        "ts": (now - dt.timedelta(minutes=40)).isoformat(), "project": PROJECT,
        "branch": "main", "session": "sess-1", "device": "laptop",
        "tool_name": "edit", "files": [{"path": "a.py"}],
    })
    store.record_usage_event(_usage(
        "33333333-3333-3333-3333-333333333333",
        ts=(now - dt.timedelta(minutes=30)).isoformat(), cost=0.5, latency_ms=1200))

    commit = store.record_commit({
        "project": PROJECT, "sha": COMMIT, "branch": "main", "parents": [PARENT],
        "committed_at": now.isoformat(), "subject": "add feature", "source": "hook",
        "files": [{"path": "a.py", "additions": 10, "deletions": 2}],
    })
    assert commit["attributed_events"] == 1

    listed = store.commits(PROJECT, days=0)
    assert len(listed) == 1
    assert listed[0]["ai"] == {"requests": 1, "tokens": 150, "cost": pytest.approx(0.5)}

    detail = store.commit_detail(PROJECT, COMMIT)
    assert detail["usage_count"] == 1
    row = detail["usage"][0]
    assert set(row["attribution"].split("+")) >= {
        "time_window", "snapshot_parent", "snapshot_files", "tool_files", "branch_match"}
    assert row["confidence"] == pytest.approx(1.0)
    assert row["evidence"]["snapshot_head"] == PARENT
    assert row["evidence"]["tool"] == "edit"
    assert row["evidence"]["tool_file_overlap"] == ["a.py"]
    assert detail["files"][0]["path"] == "a.py"

    assert store.recompute_commit(PROJECT, COMMIT) == {"ok": True, "attributed_events": 1}
    assert store.commit_detail(PROJECT, COMMIT)["usage_count"] == 1
    with pytest.raises(KeyError):
        store.recompute_commit(PROJECT, "0" * 40)

    assert store.uncommitted(PROJECT)["branches"][0]["requests"] == 0
    store.record_usage_event(_usage(
        "44444444-4444-4444-4444-444444444444",
        ts=(now + dt.timedelta(minutes=5)).isoformat(), cost=2.0))
    uncommitted = store.uncommitted(PROJECT)["branches"][0]
    assert uncommitted["requests"] == 1 and uncommitted["cost"] == pytest.approx(2.0)
    assert store.project_files(PROJECT) [0]["path"] == "a.py"


def test_budget_periods_warn_block_and_branch_scope(store):
    store.resolve_project(PROJECT)
    store.record_usage_event(_usage("55555555-5555-5555-5555-555555555555",
                                    branch="main", cost=60.0))
    store.record_usage_event(_usage("66666666-6666-6666-6666-666666666666",
                                    branch="dev", cost=50.0))

    main_budget = store.upsert_budget({
        "project_key": PROJECT, "branch": "main", "metric": "cost",
        "period": "monthly", "limit": 70, "warn_pct": 80, "hard_block": True})
    store.upsert_budget({"project_key": PROJECT, "branch": "dev", "metric": "cost",
                         "period": "monthly", "limit": 40, "warn_pct": 60,
                         "hard_block": True})

    main = store.budget_check(PROJECT, "main")
    assert main["blocked"] is False
    assert [item["id"] for item in main["warnings"]] == [main_budget["id"]]
    dev = store.budget_check(PROJECT, "dev")
    assert dev["blocked"] is True
    assert dev["blocked_by"][0]["metric"] == "cost"
    assert dev["blocked_by"][0]["used"] == pytest.approx(50.0)
    assert store.budget_check(PROJECT, None)["budgets"] == []

    with pytest.raises(ValueError, match="period"):
        store.upsert_budget({"project_key": PROJECT, "period": "hourly", "limit": 1})
    assert store.delete_budget(main_budget["id"]) is True
    assert store.delete_budget(main_budget["id"]) is False


def test_heartbeats_presence_jobs_and_time_breakdown(store):
    now = dt.datetime.now(dt.timezone.utc)
    store.record_heartbeat({
        "ts": now.isoformat(), "project": PROJECT, "session": "sess-1",
        "machine_name": "laptop", "tool": "vscode", "duration_s": 3600,
        "entity": "a.py", "is_write": True,
        "metadata": {"prompt": "never stored", "safe": "kept"},
    })
    store.record_usage_event(_usage("77777777-7777-7777-7777-777777777777",
                                    ts=(now + dt.timedelta(minutes=10)).isoformat(),
                                    latency_ms=600000, cost=3.0))

    heat = store.heatmap(days=1, project_key=PROJECT)
    assert len(heat["cells"]) == 168
    assert sum(cell["human_s"] for cell in heat["cells"]) == pytest.approx(3600.0)
    assert sum(cell["ai_s"] for cell in heat["cells"]) == pytest.approx(600.0)
    assert heat["max_active_s"] > 0
    assert store.calendar(days=1, project_key=PROJECT)["cells"][-1]["active_s"] == 3600
    assert len(store.day_cells(now.date().isoformat())["cells"]) == 144

    presence = store.presence()
    assert presence[0]["session_id"] == "sess-1"
    assert presence[0]["today"]["cost"] == pytest.approx(3.0)
    assert presence[0]["project_key"] == PROJECT
    assert "prompt" not in store.heartbeats(days=1)[0]["metadata"]

    time = store.time_breakdown(days=1)
    assert time["human_total_s"] == pytest.approx(3600.0)
    assert time["ai_total_s"] == pytest.approx(600.0)

    saved = store.upsert_job({"name": "review", "base_preset": "high",
                              "max_cost": 2.5, "min_success_rate": 0.9,
                              "weights": {"aa_intelligence": 2}})
    assert saved["max_cost"] == pytest.approx(2.5)
    assert store.get_job("review")["min_success_rate"] == pytest.approx(0.9)
    assert [job["name"] for job in store.list_jobs()] == ["review"]
    assert store.delete_job("review") is True
    assert store.delete_job("review") is False

    run_id = store.start_refresh("benchmarks")
    store.finish_refresh(run_id, "ok", {"models": 3})
    assert store.refresh_status()["last_success"]["counts"] == {"models": 3}
    store.record_rejected({"session": "sess-1", "project_key": PROJECT,
                           "missing": ["device"], "path": "/v1/chat/completions"})
    assert store.rejected()[0]["missing"] == ["device"]


def test_project_registry_exposes_canonical_metadata_and_aliases(store):
    store.resolve_project("path:/repo/demo", root="/repo/demo",
                          remote="git@github.com:acme/demo.git")
    store.resolve_project("path:/repo/other", root="/repo/other")
    store.rename_project("path:/repo/demo", "Demo", "#336699")
    store.rename_project("path:/repo/other", "Other")
    # Reporting the same checkout under a legacy key adopts the project and
    # records the key as an alias.
    store.resolve_project("legacy/demo", root="/repo/demo")

    registry = store.project_registry()

    assert [project["display_name"] for project in registry] == ["Demo", "Other"]
    demo = registry[0]
    assert demo["key"] == "path:/repo/demo"
    assert demo["root_path"] == "/repo/demo"
    assert demo["color"] == "#336699"
    assert demo["archived"] is False
    assert set(demo["aliases"]) >= {
        "path:/repo/demo", "/repo/demo", "legacy/demo"}
    assert any("acme/demo" in alias for alias in demo["aliases"])
    assert set(registry[1]["aliases"]) >= {"path:/repo/other", "/repo/other"}


def test_project_registry_is_empty_without_projects(store):
    assert store.project_registry() == []


@pytest.fixture
def api(postgres_url, tmp_path):
    settings = _settings(postgres_url)
    db = TrackerStore(postgres_url, settings)
    db.clear()
    app = create_tracker_app(settings, db, config_dir=tmp_path, state_dir=tmp_path)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://tracker")
    yield db, client
    run(client.aclose())
    db.clear()
    db.close()


def test_worktracker_ui_links_back_to_dashboard(api):
    _store, client = api
    page = run(client.get("/worktracker"))
    assert page.status_code == 200
    assert 'href="/dashboard/history"' in page.text
    assert "/dashboard/history?project=" in page.text


def test_slash_safe_project_and_commit_routes_over_http(api):
    store, client = api
    headers = {"authorization": "Bearer admin"}
    now = dt.datetime.now(dt.timezone.utc)
    store.record_usage_event(_usage("88888888-8888-8888-8888-888888888888",
                                    project_id=PROJECT, cost=4.0))
    store.record_commit({"project": PROJECT, "sha": COMMIT, "branch": "main",
                         "committed_at": now.isoformat(), "subject": "work",
                         "files": [{"path": "a.py"}]})

    assert run(client.get("/worktracker/api/projects",
                          headers=headers)).status_code == 200
    detail = run(client.get("/worktracker/api/project",
                            params={"key": PROJECT}, headers=headers))
    assert detail.status_code == 200
    assert detail.json()["project"]["key"] == PROJECT
    assert detail.json()["uncommitted"]["branches"][0]["requests"] == 1

    commits = run(client.get("/worktracker/api/project/commits",
                             params={"key": PROJECT}, headers=headers))
    assert commits.status_code == 200 and len(commits.json()["commits"]) == 1
    commit = run(client.get("/worktracker/api/commit",
                            params={"key": PROJECT, "sha": COMMIT}, headers=headers))
    assert commit.status_code == 200 and commit.json()["sha"] == COMMIT
    missing = run(client.get("/worktracker/api/commit",
                             params={"key": PROJECT, "sha": "0" * 40}, headers=headers))
    assert missing.status_code == 404
    recompute = run(client.post("/worktracker/api/commit/recompute",
                                params={"key": PROJECT, "sha": COMMIT}, headers=headers))
    assert recompute.status_code == 200 and recompute.json()["ok"] is True

    aliases = run(client.get("/worktracker/api/project/aliases",
                             params={"key": PROJECT}, headers=headers))
    assert aliases.status_code == 200
    renamed = run(client.patch("/worktracker/api/project", params={"key": PROJECT},
                               json={"display_name": "Demo"}, headers=headers))
    assert renamed.status_code == 200
    assert renamed.json()["project"]["display_name"] == "Demo"

    assert run(client.get("/worktracker/api/overview?days=7",
                          headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/stats?days=7",
                          headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/providers?days=7",
                          headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/heatmap?days=7",
                          headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/refresh",
                          headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/config",
                          headers=headers)).status_code == 200

    assert run(client.get("/worktracker/api/project")).status_code == 401
    assert run(client.get("/worktracker/api/project",
                          params={"key": PROJECT})).status_code == 401


def test_wakatime_and_ingestion_endpoints_over_http(api):
    store, client = api
    headers = {"authorization": "Bearer editor"}
    heartbeat = {
        "time": dt.datetime.now(dt.timezone.utc).timestamp(), "project": PROJECT,
        "entity": "a.py", "is_write": True, "machine_name": "laptop",
        "user_agent": "wakatime/1.0", "duration_s": 300,
    }
    single = run(client.post("/api/v1/heartbeats", json=heartbeat, headers=headers))
    assert single.status_code == 200 and single.json()["data"]["id"]
    bulk = run(client.post("/api/v1/heartbeats.bulk", json=[heartbeat], headers=headers))
    assert bulk.status_code == 200 and len(bulk.json()["responses"]) == 1
    assert run(client.get("/api/v1/users/current", headers=headers)).status_code == 200
    bar = run(client.get("/api/v1/users/current/status_bar/today", headers=headers))
    assert bar.status_code == 200 and bar.json()["data"]["grand_total"]["total_seconds"] == 300
    summary = run(client.get("/api/v1/users/current/summaries",
                             params={"start": dt.date.today().isoformat()},
                             headers=headers))
    assert summary.status_code == 200

    hook = {"authorization": "Bearer hook"}
    snapshot = run(client.post("/worktracker/api/snapshots", json={
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(), "project": PROJECT,
        "branch": "main", "head": PARENT, "files": [{"path": "a.py"}]}, headers=hook))
    assert snapshot.status_code == 200 and snapshot.json()["id"]
    tool = run(client.post("/worktracker/api/tool-events", json={
        "project": PROJECT, "branch": "main", "tool_name": "edit",
        "files": [{"path": "a.py"}]}, headers=hook))
    assert tool.status_code == 200
    commit = run(client.post("/worktracker/api/commits", json={
        "project": PROJECT, "sha": COMMIT, "branch": "main",
        "committed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "files": [{"path": "a.py"}]}, headers=hook))
    assert commit.status_code == 200
    usage = run(client.post("/worktracker/api/usage", json=_usage(
        "99999999-9999-9999-9999-999999999999", cost=0.25), headers=hook))
    assert usage.status_code == 200 and usage.json()["accepted"] == 1
    assert run(client.post("/worktracker/api/usage", json=[{"id": {"nested": True}},
                                                           _usage("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")],
                           headers=hook)).json()["rejected"]
    assert store.status()["usage_events"] >= 2
    assert run(client.get("/healthz")).json()["database"] is True


class Client:
    """Small synchronous request adapter backed by the app's ASGI transport."""

    def __init__(self, app):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://tracker")

    @property
    def _transport(self):
        return self.client._transport

    def get(self, path, **kwargs):
        return run(self.client.get(path, **kwargs))

    def post(self, path, **kwargs):
        return run(self.client.post(path, **kwargs))

    def patch(self, path, **kwargs):
        return run(self.client.patch(path, **kwargs))

    def put(self, path, **kwargs):
        return run(self.client.put(path, **kwargs))

    def delete(self, path, **kwargs):
        return run(self.client.delete(path, **kwargs))


def test_api_keys_store_create_list_resolve_revoke(store):
    key, key_id = store.create_api_key("test key", "router", created_by="test")
    assert key.startswith("wt_")
    # prefix is the 8 hex chars after "wt_"; secret may contain underscores
    prefix = key.split("_", 2)[1]
    assert len(prefix) == 8
    # list does not expose hash or secret
    listed = store.list_api_keys()
    assert len(listed) == 1
    assert str(listed[0]["id"]) == key_id
    assert listed[0]["name"] == "test key"
    assert listed[0]["scope"] == "router"
    assert listed[0]["prefix"] == prefix
    assert "key_hash" not in listed[0]
    # resolve by full key
    resolved = store.resolve_api_key(key)
    assert resolved is not None
    assert str(resolved["id"]) == key_id
    assert resolved["scope"] == "router"
    # resolve by wrong key -> None
    assert store.resolve_api_key("wt_" + "0" * 16 + "_wrong") is None
    # non-wt_ tokens -> None
    assert store.resolve_api_key("admin") is None
    # revoke
    assert store.revoke_api_key(key_id) is True
    assert store.resolve_api_key(key) is None  # revoked key no longer resolves
    assert store.revoke_api_key(key_id) is False  # already revoked


def test_api_keys_store_expiry_and_touch(store):
    import datetime as dt
    key, key_id = store.create_api_key("expiring", "read", created_by="test",
                                       expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1))
    # resolves before expiry
    assert store.resolve_api_key(key) is not None
    # touch updates last_used_at (throttled: second call within 60s is a no-op)
    store.touch_api_key(key_id)
    second = store.list_api_keys()[0]["last_used_at"]
    assert second is not None
    # expired key (manually set far past)
    store._conn.execute(
        "UPDATE tracker_api_keys SET expires_at = now() - interval '1 day' WHERE id = %s",
        (key_id,))
    assert store.resolve_api_key(key) is None


# ------------------------------------------------------------ router learning

ROUTER_TABLES = (
    "router_decisions", "router_task_outcomes", "router_bandit_arms",
    "router_bandit_updates", "router_admission")

ROUTER_COLUMNS: dict[str, dict[str, tuple[str, bool]]] = {
    "router_decisions": {
        "id": ("uuid", False),
        "ts": ("timestamp with time zone", False),
        "request_id": ("text", True),
        "session_id": ("text", True),
        "project_id": ("text", True),
        "branch": ("text", True),
        "kind": ("text", False),
        "requested_preset": ("text", True),
        "preset": ("text", True),
        "task_class": ("text", True),
        "hard": ("boolean", False),
        "chosen_model": ("text", True),
        "chosen_provider": ("text", True),
        "served_model": ("text", True),
        "shadow": ("boolean", False),
        "shadow_chosen": ("text", True),
        "p_hat": ("double precision", True),
        "floor": ("double precision", True),
        "cost_estimate_usd": ("numeric", True),
        "lambda_budget": ("double precision", True),
        "lambda_time": ("double precision", True),
        "lambda_steer": ("double precision", True),
        "explored": ("boolean", False),
        "arm": ("text", True),
        "propensity": ("double precision", True),
        "escalated": ("boolean", False),
        "candidates": ("jsonb", False),
        "rejected_count": ("integer", False),
        "metadata": ("jsonb", False),
    },
    "router_task_outcomes": {
        "task_id": ("text", False),
        "session_id": ("text", True),
        "project_id": ("text", True),
        "branch": ("text", True),
        "started_at": ("timestamp with time zone", False),
        "ended_at": ("timestamp with time zone", False),
        "kind": ("text", False),
        "user_turns": ("integer", False),
        "corrective_turns": ("integer", False),
        "tool_calls": ("integer", False),
        "tool_errors": ("integer", False),
        "turns_to_first_commit": ("integer", True),
        "first_commit_sha": ("text", True),
        "commit_survival": ("double precision", True),
        "test_outcome": ("text", True),
        "ci_outcome": ("text", True),
        "models": ("jsonb", False),
        "primary_model": ("text", True),
        "decision_ids": ("jsonb", False),
        "cost_usd": ("numeric", False),
        "tokens_in": ("bigint", False),
        "tokens_out": ("bigint", False),
        "completed": ("boolean", False),
        "reward": ("double precision", True),
        "reward_components": ("jsonb", False),
        "reward_version": ("integer", False),
        "computed_at": ("timestamp with time zone", False),
    },
    "router_bandit_arms": {
        "model_id": ("text", False),
        "dim": ("integer", False),
        "a_inv": ("jsonb", False),
        "b": ("jsonb", False),
        "n": ("bigint", False),
        "alpha": ("double precision", False),
        "prior_mean": ("double precision", False),
        "prior_n": ("integer", False),
        "free": ("boolean", False),
        "updated_at": ("timestamp with time zone", False),
    },
    "router_bandit_updates": {
        "id": ("bigint", False),
        "ts": ("timestamp with time zone", False),
        "model_id": ("text", False),
        "x": ("jsonb", False),
        "reward": ("double precision", False),
        "weight": ("double precision", False),
        "propensity": ("double precision", True),
        "source": ("text", False),
        "task_id": ("text", True),
        "decision_id": ("uuid", True),
    },
    "router_admission": {
        "model_id": ("text", False),
        "admitted": ("boolean", False),
        "passed": ("integer", False),
        "total": ("integer", False),
        "probes": ("jsonb", False),
        "failures": ("integer", False),
        "last_probe_at": ("timestamp with time zone", True),
        "quarantine_until": ("timestamp with time zone", True),
        "reason": ("text", True),
    },
}

ROUTER_DEFAULTS: dict[tuple[str, str], str] = {
    ("router_decisions", "kind"): "'primary'::text",
    ("router_decisions", "hard"): "false",
    ("router_decisions", "shadow"): "false",
    ("router_decisions", "explored"): "false",
    ("router_decisions", "escalated"): "false",
    ("router_decisions", "candidates"): "'[]'::jsonb",
    ("router_decisions", "rejected_count"): "0",
    ("router_decisions", "metadata"): "'{}'::jsonb",
    ("router_task_outcomes", "kind"): "'primary'::text",
    ("router_task_outcomes", "user_turns"): "0",
    ("router_task_outcomes", "corrective_turns"): "0",
    ("router_task_outcomes", "tool_calls"): "0",
    ("router_task_outcomes", "tool_errors"): "0",
    ("router_task_outcomes", "models"): "'[]'::jsonb",
    ("router_task_outcomes", "decision_ids"): "'[]'::jsonb",
    ("router_task_outcomes", "cost_usd"): "0",
    ("router_task_outcomes", "tokens_in"): "0",
    ("router_task_outcomes", "tokens_out"): "0",
    ("router_task_outcomes", "completed"): "false",
    ("router_task_outcomes", "reward_components"): "'{}'::jsonb",
    ("router_task_outcomes", "reward_version"): "1",
    ("router_task_outcomes", "computed_at"): "now()",
    ("router_bandit_arms", "a_inv"): "'[]'::jsonb",
    ("router_bandit_arms", "b"): "'[]'::jsonb",
    ("router_bandit_arms", "n"): "0",
    ("router_bandit_arms", "alpha"): "0.6",
    ("router_bandit_arms", "prior_mean"): "0.5",
    ("router_bandit_arms", "prior_n"): "8",
    ("router_bandit_arms", "free"): "true",
    ("router_bandit_arms", "updated_at"): "now()",
    ("router_bandit_updates", "ts"): "now()",
    ("router_bandit_updates", "weight"): "1",
    ("router_bandit_updates", "source"): "'request'::text",
    ("router_admission", "admitted"): "false",
    ("router_admission", "passed"): "0",
    ("router_admission", "total"): "0",
    ("router_admission", "probes"): "'[]'::jsonb",
    ("router_admission", "failures"): "0",
}

ROUTER_INDEXES: dict[str, str] = {
    "router_decisions_ts_idx":
        "public.router_decisions USING btree (ts DESC)",
    "router_decisions_session_ts_idx":
        "public.router_decisions USING btree (session_id, ts)",
    "router_decisions_chosen_model_ts_idx":
        "public.router_decisions USING btree (chosen_model, ts DESC)",
    "router_task_outcomes_started_at_idx":
        "public.router_task_outcomes USING btree (started_at DESC)",
    "router_task_outcomes_project_started_idx":
        "public.router_task_outcomes USING btree (project_id, started_at DESC)",
    "router_task_outcomes_primary_model_started_idx":
        "public.router_task_outcomes USING btree (primary_model, started_at DESC)",
    "router_task_outcomes_models_idx":
        "public.router_task_outcomes USING gin (models jsonb_path_ops)",
    "router_bandit_updates_model_ts_idx":
        "public.router_bandit_updates USING btree (model_id, ts DESC)",
    "router_bandit_updates_task_uidx":
        "public.router_bandit_updates USING btree (task_id) WHERE (task_id IS NOT NULL)",
}

USAGE_ROUTER_COLUMNS = {
    "user_turns": "integer",
    "tool_calls": "integer",
    "is_correction": "boolean",
    "task_class": "text",
    "p_hat": "double precision",
    "propensity": "double precision",
}


def _router_schema(store: TrackerStore) -> dict[str, dict[str, dict]]:
    rows = store._fetchall(
        """SELECT table_name, column_name, data_type, is_nullable, column_default
           FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = ANY(%s)
           ORDER BY table_name, ordinal_position""", (list(ROUTER_TABLES),))
    schema: dict[str, dict[str, dict]] = {}
    for row in rows:
        schema.setdefault(row["table_name"], {})[row["column_name"]] = row
    return schema


def test_router_learning_schema_is_idempotent_and_typed(store):
    first = _router_schema(store)
    assert set(first) == set(ROUTER_TABLES)

    # Opening the store runs the schema once; replaying it must be a no-op.
    store._init_schema()
    store._init_schema()
    assert _router_schema(store) == first

    for table, expected in ROUTER_COLUMNS.items():
        actual = first[table]
        assert set(actual) == set(expected), table
        for column, (data_type, nullable) in expected.items():
            assert actual[column]["data_type"] == data_type, (table, column)
            assert (actual[column]["is_nullable"] == "YES") is nullable, (table, column)

    for (table, column), default in ROUTER_DEFAULTS.items():
        assert default in (first[table][column]["column_default"] or ""), (table, column)

    usage = {
        row["column_name"]: row for row in store._fetchall(
            """SELECT column_name, data_type, is_nullable, column_default
               FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'usage_events'
                 AND column_name = ANY(%s)""",
            (list(USAGE_ROUTER_COLUMNS),))}
    assert set(usage) == set(USAGE_ROUTER_COLUMNS)
    for column, data_type in USAGE_ROUTER_COLUMNS.items():
        # New usage columns are nullable and un-backfilled by design.
        assert usage[column]["data_type"] == data_type
        assert usage[column]["is_nullable"] == "YES"
        assert usage[column]["column_default"] is None


def test_router_learning_indexes_exist(store):
    rows = store._fetchall(
        """SELECT indexname, indexdef FROM pg_indexes
           WHERE schemaname = 'public' AND tablename = ANY(%s)""",
        (list(ROUTER_TABLES),))
    defs = {row["indexname"]: row["indexdef"] for row in rows}
    for name, fragment in ROUTER_INDEXES.items():
        assert name in defs, name
        assert fragment in defs[name], name


def test_bandit_updates_allow_one_observation_per_task(store):
    insert = """INSERT INTO router_bandit_updates (model_id, x, reward, task_id)
                VALUES ('model/a', '[]'::jsonb, 1.0, %s)"""
    store._execute(insert, ("task-1",))
    # Replaying the same task (or a second scheduler losing the race) is
    # rejected by the partial unique index instead of double-crediting an arm.
    with pytest.raises(psycopg.errors.UniqueViolation):
        store._execute(insert, ("task-1",))
    # Request-level observations carry no task id and are unrestricted.
    store._execute(insert, (None,))
    store._execute(insert, (None,))
    assert store._fetchone(
        "SELECT count(*) AS n FROM router_bandit_updates WHERE task_id IS NULL")["n"] == 2
    store._init_schema()
    assert store._fetchone(
        "SELECT count(*) AS n FROM router_bandit_updates WHERE task_id = 'task-1'")["n"] == 1


def test_bandit_updates_duplicate_task_ids_are_collapsed_on_migration(store):
    # Simulate a database created before the constraint: drop the index, seed
    # duplicate task ids, then let the idempotent schema heal it.
    store._execute("DROP INDEX IF EXISTS router_bandit_updates_task_uidx")
    for model in ("model/a", "model/b", "model/c"):
        store._execute(
            """INSERT INTO router_bandit_updates (model_id, x, reward, task_id)
               VALUES (%s, '[]'::jsonb, 1.0, 'task-dup')""", (model,))
    for _ in range(2):
        store._execute(
            """INSERT INTO router_bandit_updates (model_id, x, reward, task_id)
               VALUES ('model/a', '[]'::jsonb, 1.0, NULL)""")
    lowest = store._fetchone(
        "SELECT min(id) AS id FROM router_bandit_updates WHERE task_id = 'task-dup'")["id"]

    store._init_schema()
    store._init_schema()

    # Only the lowest id survives; NULL task ids never participate.
    rows = store._fetchall(
        "SELECT id, model_id FROM router_bandit_updates WHERE task_id = 'task-dup'")
    assert [(row["id"], row["model_id"]) for row in rows] == [(lowest, "model/a")]
    assert store._fetchone(
        "SELECT count(*) AS n FROM router_bandit_updates WHERE task_id IS NULL")["n"] == 2
    index = store._fetchone(
        """SELECT indexdef FROM pg_indexes
           WHERE schemaname = 'public' AND indexname = 'router_bandit_updates_task_uidx'""")
    assert index is not None
    assert "UNIQUE" in index["indexdef"]
    assert "WHERE (task_id IS NOT NULL)" in index["indexdef"]

    # Pruning age-limits rows behind the index without violating it.
    store._execute(
        """INSERT INTO router_bandit_updates (ts, model_id, x, reward, task_id)
           VALUES (now() - interval '100 days', 'model/a', '[]'::jsonb, 1.0, 'task-old')""")
    assert prune_router_tables(store._conn)["router_bandit_updates"] == 1
    remaining = {row["task_id"] for row in store._fetchall(
        "SELECT task_id FROM router_bandit_updates")}
    assert remaining == {"task-dup", None}


def test_router_decision_duplicate_id_is_rejected(store):
    decision_id = uuid.uuid4()
    insert = "INSERT INTO router_decisions (id, ts, chosen_model) VALUES (%s, now(), %s)"
    store._execute(insert, (decision_id, "model/a"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        store._execute(insert, (decision_id, "model/b"))
    rows = store._fetchall(
        "SELECT chosen_model FROM router_decisions WHERE id = %s", (decision_id,))
    assert [row["chosen_model"] for row in rows] == ["model/a"]


def test_prune_router_tables_only_deletes_aged_router_rows(store):
    now = dt.datetime.now(dt.timezone.utc)
    old = now - dt.timedelta(days=200)
    recent = now - dt.timedelta(days=1)

    def counts() -> dict[str, int]:
        row = store._fetchone(
            """SELECT (SELECT count(*) FROM usage_events) AS usage_events,
                      (SELECT count(*) FROM router_decisions) AS router_decisions,
                      (SELECT count(*) FROM router_bandit_updates) AS router_bandit_updates,
                      (SELECT count(*) FROM router_task_outcomes) AS router_task_outcomes,
                      (SELECT count(*) FROM router_admission) AS router_admission""")
        return {key: int(value) for key, value in row.items()}

    for ts in (old, recent):
        store._execute("INSERT INTO router_decisions (id, ts) VALUES (%s, %s)",
                       (uuid.uuid4(), ts))
    for ts in (now - dt.timedelta(days=60), recent):
        store._execute(
            """INSERT INTO router_bandit_updates (ts, model_id, x, reward)
               VALUES (%s, 'model/a', '[]'::jsonb, 1.0)""", (ts,))
    store._execute(
        """INSERT INTO router_task_outcomes (task_id, started_at, ended_at)
           VALUES ('task-old', %s, %s)""", (old, old))
    store._execute("INSERT INTO router_admission (model_id) VALUES ('model/a')")
    # Immutable history stays untouched even when it is far older than the
    # configured router windows.
    store.record_usage_event(_usage("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                                    ts=old.isoformat()))

    assert counts() == {
        "usage_events": 1, "router_decisions": 2, "router_bandit_updates": 2,
        "router_task_outcomes": 1, "router_admission": 1}
    assert prune_router_tables(store._conn, decisions_days=90, updates_days=30) == {
        "router_decisions": 1, "router_bandit_updates": 1}
    assert counts() == {
        "usage_events": 1, "router_decisions": 1, "router_bandit_updates": 1,
        "router_task_outcomes": 1, "router_admission": 1}
    assert store._fetchone("SELECT task_id FROM router_task_outcomes")["task_id"] == "task-old"

    # Defaults are 90/30 days and only age out the two owned tables.
    store._execute("INSERT INTO router_decisions (id, ts) VALUES (%s, %s)",
                   (uuid.uuid4(), now - dt.timedelta(days=100)))
    store._execute(
        """INSERT INTO router_bandit_updates (ts, model_id, x, reward)
           VALUES (%s, 'model/a', '[]'::jsonb, 0.5)""",
        (now - dt.timedelta(days=40),))
    assert prune_router_tables(store._conn) == {
        "router_decisions": 1, "router_bandit_updates": 1}
    assert counts()["usage_events"] == 1
    assert counts()["router_task_outcomes"] == 1
    assert counts()["router_admission"] == 1

    with pytest.raises(ValueError, match="retention"):
        prune_router_tables(store._conn, decisions_days=-1)
    with pytest.raises(ValueError, match="retention"):
        prune_router_tables(store._conn, updates_days=-1)



def test_compute_and_upsert_task_outcomes_roundtrip(store):
    now = dt.datetime.now(dt.timezone.utc)
    store.record_git_snapshot({
        "ts": (now - dt.timedelta(minutes=28)).isoformat(), "project": PROJECT,
        "repo_root": "/repo/demo", "branch": "main", "head": PARENT, "dirty": True,
        "session": "sess-1", "device": "laptop", "tool": "opencode",
        "files": [{"path": "a.py"}],
    })
    store.record_tool_event({
        "ts": (now - dt.timedelta(minutes=27)).isoformat(), "project": PROJECT,
        "branch": "main", "session": "sess-1", "device": "laptop",
        "tool_name": "edit", "files": [{"path": "a.py"}],
    })
    store.record_usage_event(_usage(
        "cccccccc-cccc-cccc-cccc-cccccccccccc",
        ts=(now - dt.timedelta(minutes=30)).isoformat(), cost=0.5,
        user_turns=1, tool_calls=1, is_correction=False))
    store.record_usage_event(_usage(
        "dddddddd-dddd-dddd-dddd-dddddddddddd",
        ts=(now - dt.timedelta(minutes=25)).isoformat(), cost=0.25,
        user_turns=1, tool_calls=1, is_correction=False))
    store.record_commit({
        "project": PROJECT, "sha": COMMIT, "branch": "main", "parents": [PARENT],
        "committed_at": (now - dt.timedelta(minutes=20)).isoformat(),
        "subject": "add feature", "source": "hook",
        "files": [{"path": "a.py", "additions": 10, "deletions": 2}],
    })

    rows = store.compute_task_outcomes(days=30)
    assert len(rows) == 1
    row = rows[0]
    assert row["completed"] is True
    assert row["reward"] == 1.0
    assert row["commit_survival"] == 1.0
    assert row["first_commit_sha"] == COMMIT
    # Both turns are inside the attribution window of the commit.
    assert row["turns_to_first_commit"] == 1
    assert row["tool_calls"] == 2
    assert row["tool_errors"] == 0
    assert row["reward_components"]["tool_errors_source"] == "tool_events"
    assert row["reward_components"]["churn_penalty"] == 0.0
    assert float(row["cost_usd"]) == pytest.approx(0.75)

    assert store.upsert_task_outcomes(rows) == {"written": 1, "skipped": 0}
    stored = store._fetchone(
        """SELECT task_id, session_id, project_id, branch, user_turns,
                  corrective_turns, tool_calls, first_commit_sha, commit_survival,
                  completed, reward, reward_version, reward_components
           FROM router_task_outcomes""")
    assert stored["task_id"] == row["task_id"]
    assert stored["session_id"] == "sess-1"
    assert stored["project_id"] == PROJECT
    assert stored["branch"] == "main"
    assert stored["user_turns"] == 1 and stored["corrective_turns"] == 0
    assert stored["first_commit_sha"] == COMMIT
    assert float(stored["commit_survival"]) == 1.0
    assert stored["completed"] is True
    assert float(stored["reward"]) == 1.0
    assert stored["reward_version"] == 1
    assert stored["reward_components"]["models"] == ["fake/model"]

    # Recomputing the same window updates the derived row in place.
    assert store.upsert_task_outcomes(store.compute_task_outcomes(days=30)) == {
        "written": 1, "skipped": 0}
    assert store._fetchone(
        "SELECT count(*) AS n FROM router_task_outcomes")["n"] == 1


def test_upsert_task_outcomes_never_downgrades_a_stored_version(store):
    now = dt.datetime.now(dt.timezone.utc)
    base = {
        "task_id": "task-versioned", "session_id": "sess-1", "project_id": PROJECT,
        "branch": "main", "started_at": now - dt.timedelta(hours=2),
        "ended_at": now - dt.timedelta(hours=1), "kind": "primary",
        "user_turns": 1, "corrective_turns": 0, "tool_calls": 1,
        "completed": True, "reward": 0.9, "reward_version": 1,
        "models": [], "reward_components": {"trainable": True},
    }
    assert store.upsert_task_outcomes([base]) == {"written": 1, "skipped": 0}
    # A rebuild over pruned history yields version 0 and must not erase v1.
    pruned = dict(base, reward=None, reward_version=0,
                  reward_components={"trainable": False})
    assert store.upsert_task_outcomes([pruned]) == {"written": 0, "skipped": 1}
    stored = store._fetchone(
        """SELECT reward, reward_version, reward_components
           FROM router_task_outcomes WHERE task_id = 'task-versioned'""")
    assert float(stored["reward"]) == pytest.approx(0.9)
    assert stored["reward_version"] == 1
    assert stored["reward_components"]["trainable"] is True
    # A newer reward version may still replace an older one.
    upgraded = dict(base, reward=0.5, reward_version=2)
    assert store.upsert_task_outcomes([upgraded]) == {"written": 1, "skipped": 0}
    stored = store._fetchone(
        "SELECT reward, reward_version FROM router_task_outcomes WHERE task_id = 'task-versioned'")
    assert float(stored["reward"]) == pytest.approx(0.5)
    assert stored["reward_version"] == 2


def test_router_decision_ingest_is_idempotent_and_resumes(store, tmp_path):
    record = {
        "ts": "2026-01-05T09:00:00Z", "request_id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
        "session": "sess-1", "project_id": PROJECT, "branch": "main",
        "kind": "primary", "chosen": "fake/model", "tried": ["a", "b"],
        "routing": {"p_hat": 0.5, "hard": True}, "cost_usd": 0.01,
        "metadata": {"prompt": "never stored", "device": "cli"},
    }
    path = tmp_path / "decisions.jsonl"
    path.write_text(json.dumps(record) + "\n")

    first = ingest.ingest_decisions(store, tmp_path)
    assert first["read"] == 1 and first["inserted"] == 1
    second = ingest.ingest_decisions(store, tmp_path)
    assert second["read"] == 0 and second["inserted"] == 0
    assert store.get_setting(ingest.DECISIONS_KEY)["offset"] == path.stat().st_size

    row = store._fetchone("SELECT * FROM router_decisions")
    assert row["chosen_model"] == "fake/model"
    assert row["project_id"] == PROJECT
    assert row["p_hat"] == pytest.approx(0.5)
    assert row["hard"] is True
    assert row["candidates"] == []
    assert "prompt" not in (row["metadata"] or {})
    assert row["metadata"]["device"] == "cli"

    # Replaying the same record after a truncation hits the primary key.
    path.write_text(json.dumps({"request_id": record["request_id"],
                                "chosen": "fake/model"}) + "\n")
    third = ingest.ingest_decisions(store, tmp_path)
    assert third["read"] == 1 and third["inserted"] == 0 and third["skipped"] == 1
    assert store._fetchone("SELECT count(*) AS n FROM router_decisions")["n"] == 1


def test_compute_task_outcomes_only_splits_on_the_usage_branch(store):
    now = dt.datetime.now(dt.timezone.utc)
    store.record_usage_event(_usage(
        "aaaa0000-0000-0000-0000-000000000001",
        ts=(now - dt.timedelta(minutes=60)).isoformat(), user_turns=1,
        tool_calls=0, is_correction=False))
    store.record_usage_event(_usage(
        "aaaa0000-0000-0000-0000-000000000002",
        ts=(now - dt.timedelta(minutes=55)).isoformat(), user_turns=1,
        tool_calls=0, is_correction=False))

    # A commit on another branch lands between the turns but must not cut them.
    store.record_commit({
        "project": PROJECT, "sha": "b" * 40, "branch": "dev", "parents": [PARENT],
        "committed_at": (now - dt.timedelta(minutes=58)).isoformat(),
        "subject": "unrelated branch", "source": "hook",
        "files": [{"path": "other.py", "additions": 1, "deletions": 0}],
    })
    rows = store.compute_task_outcomes(days=30)
    assert len(rows) == 1
    assert store.upsert_task_outcomes(rows)["written"] == 1

    # The same commit on the usage branch splits the pair into two tasks.
    store.record_commit({
        "project": PROJECT, "sha": "d" * 40, "branch": "main", "parents": [PARENT],
        "committed_at": (now - dt.timedelta(minutes=58)).isoformat(),
        "subject": "same branch", "source": "hook",
        "files": [{"path": "a.py", "additions": 1, "deletions": 0}],
    })
    rows = store.compute_task_outcomes(days=30)
    assert len(rows) == 2
    assert store.upsert_task_outcomes(rows)["written"] == 2


def test_compute_task_outcomes_sweeps_stale_rows_inside_the_window(store):
    now = dt.datetime.now(dt.timezone.utc)
    store.record_usage_event(_usage(
        "bbbb0000-0000-0000-0000-000000000001",
        ts=(now - dt.timedelta(minutes=50)).isoformat(), user_turns=1,
        tool_calls=0, is_correction=False))
    store.record_usage_event(_usage(
        "bbbb0000-0000-0000-0000-000000000002",
        ts=(now - dt.timedelta(minutes=45)).isoformat(), user_turns=1,
        tool_calls=0, is_correction=False))
    current = store.compute_task_outcomes(days=30)
    assert len(current) == 1
    store.upsert_task_outcomes(current)

    def old_row(task_id: str, started: dt.datetime) -> None:
        store._execute(
            """INSERT INTO router_task_outcomes
                 (task_id, session_id, project_id, branch, started_at, ended_at)
               VALUES (%s, 'sess-1', %s, 'main', %s, %s)""",
            [task_id, PROJECT, started, started + dt.timedelta(minutes=5)])

    old_row("stale-boundary", now - dt.timedelta(minutes=50))
    old_row("ancient-boundary", now - dt.timedelta(days=90))

    rebuilt = store.compute_task_outcomes(days=30)
    assert [row["task_id"] for row in rebuilt] == [current[0]["task_id"]]
    stored = {row["task_id"] for row in store._fetchall(
        "SELECT task_id FROM router_task_outcomes")}
    # The recalculated task survives; the moved-boundary row is swept; the row
    # outside the recompute window is untouched.
    assert stored == {current[0]["task_id"], "ancient-boundary"}

    # A truncated pass must never sweep rows it did not examine.
    store.record_usage_event(_usage(
        "bbbb0000-0000-0000-0000-000000000003",
        ts=(now - dt.timedelta(minutes=40)).isoformat(), user_turns=1,
        tool_calls=0, is_correction=False, session="sess-2"))
    old_row("stale-again", now - dt.timedelta(minutes=50))
    store.compute_task_outcomes(days=30, max_tasks=1)
    assert store.last_outcomes_truncated is True
    stored = {row["task_id"] for row in store._fetchall(
        "SELECT task_id FROM router_task_outcomes")}
    assert "stale-again" in stored


def test_router_decision_ingest_consumes_poison_lines_once(store, tmp_path):
    valid = {
        "ts": "2026-01-05T09:00:00Z", "request_id": "12121212-1212-1212-1212-121212121212",
        "session": "sess-1", "project_id": PROJECT, "branch": "main",
        "chosen": "fake/model",
    }
    path = tmp_path / "decisions.jsonl"
    path.write_text(
        json.dumps(valid) + "\n"
        + "this is not json\n"
        + json.dumps({"request_id": "poison", "ts": "not-a-date"}) + "\n")

    first = ingest.ingest_decisions(store, tmp_path)
    assert first["read"] == 2  # the unparsable line is not a record
    assert first["inserted"] == 1
    assert first["malformed"] == 2  # one bad line + one unprojectable record
    assert store.get_setting(ingest.DECISIONS_KEY)["offset"] == path.stat().st_size
    assert store._fetchone("SELECT count(*) AS n FROM router_decisions")["n"] == 1

    # The poison record is consumed exactly once and never retried.
    second = ingest.ingest_decisions(store, tmp_path)
    assert second["read"] == 0
    assert second["malformed"] == 0


def test_router_admission_upsert_and_probe_ingest(store, tmp_path):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    store.upsert_router_admission([{
        "model_id": "model/a", "admitted": True, "passed": 2, "total": 2,
        "probes": [{"name": "ping", "ok": True}], "failures": 0,
        "last_probe_at": now, "reason": "ok",
    }])
    store.upsert_router_admission([{
        "model_id": "model/a", "admitted": False, "passed": 0, "total": 2,
        "failures": 2, "reason": "down",
    }])
    rows = store._fetchall("SELECT * FROM router_admission")
    assert len(rows) == 1
    assert rows[0]["admitted"] is False
    assert rows[0]["failures"] == 2
    assert rows[0]["reason"] == "down"

    (tmp_path / "probes.json").write_text(json.dumps({
        "updated_at": now,
        "models": {"model/b": {"ok": True, "checks": {"ping": True},
                               "checked_at": now}},
    }))
    result = ingest.ingest_admission(store, tmp_path)
    assert result["models"] == 1
    row = store._fetchone("SELECT * FROM router_admission WHERE model_id = 'model/b'")
    assert row["admitted"] is True
    assert row["passed"] == 1 and row["total"] == 1
    assert row["probes"] == [{"name": "ping", "ok": True}]


def test_outcomes_rebuild_endpoint_requires_admin(api):
    store, client = api
    now = dt.datetime.now(dt.timezone.utc)
    store.record_usage_event(_usage(
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
        ts=(now - dt.timedelta(hours=2)).isoformat(), user_turns=1,
        tool_calls=0, is_correction=False))

    assert run(client.post("/worktracker/api/outcomes/rebuild")).status_code == 401
    forbidden = run(client.post("/worktracker/api/outcomes/rebuild",
                                headers={"authorization": "Bearer editor"}))
    assert forbidden.status_code == 403
    response = run(client.post("/worktracker/api/outcomes/rebuild",
                               params={"days": 7},
                               headers={"authorization": "Bearer admin"}))
    assert response.status_code == 200
    body = response.json()
    assert body["days"] == 7
    assert body["computed"] >= 1
    assert body["written"] >= 1
    assert "skipped" in body
    stored = store._fetchone("SELECT count(*) AS n FROM router_task_outcomes")
    assert stored["n"] >= 1
