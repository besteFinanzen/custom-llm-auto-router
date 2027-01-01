"""HTTP contracts for every tracker management, WakaTime and auth endpoint."""
from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json

import httpx
import pytest
import yaml
from fastapi import FastAPI

from worktracker.api import (
    _bad,
    _format_duration,
    _ingest_heartbeats,
    _int,
    router,
    waka,
)
from worktracker.api import (
    page as ui_page,
)
from worktracker.app import create_tracker_app

pytest_plugins = ["tests.test_worktracker_postgres"]
pytestmark = pytest.mark.postgres


@pytest.fixture
def usage():
    from tests.test_worktracker_postgres import _usage
    return _usage("dddddddd-dddd-dddd-dddd-dddddddddddd")


@pytest.fixture
def app(store, tmp_path):
    application = create_tracker_app(store.settings, store, config_dir=tmp_path,
                                    state_dir=tmp_path)
    return application


@pytest.fixture
def api(app):
    from tests.test_worktracker_postgres import Client
    return Client(app)


def no_token_api(store, tmp_path):
    settings = dataclasses.replace(
        store.settings, admin_token="", editor_key="", hook_token="", read_token="")
    return create_tracker_app(settings, store, config_dir=tmp_path, state_dir=tmp_path)


def test_tokens_authentication_and_health(app, api, store, tmp_path):
    from tests.test_worktracker_postgres import Client
    editor = {"authorization": "Bearer editor"}
    read = {"authorization": "Bearer read"}
    hook = {"authorization": "Bearer hook"}
    basic = {"authorization": "Basic " + base64.b64encode(b"admin:ignored").decode()}
    assert api.get("/worktracker/api/whoami", headers=read).json()["scope"] == "read"
    assert api.get("/worktracker/api/whoami", headers=basic).json()["scope"] == "admin"
    assert api.get("/worktracker/api/whoami", headers={"authorization": "Basic garbage"}).status_code == 401
    # Query credentials are only accepted by the WakaTime-compatible prefix.
    assert api.get("/worktracker/api/whoami", params={"api_key": "read"}).status_code == 401
    assert api.get("/worktracker/api/whoami", params={"token": "read"}).status_code == 401
    assert api.get("/worktracker/api/whoami", headers={"x-api-key": "read"}).status_code == 200
    assert api.get("/worktracker/api/whoami", headers={"x-api-key": "wrong"}).status_code == 401
    assert api.get("/worktracker/api/whoami").status_code == 401
    for scope in ("read", "editor", "hook", "admin"):
        assert api.get("/worktracker/api/whoami",
                       headers={"authorization": f"Bearer {scope}"}).status_code == 200
    assert api.post("/worktracker/api/heartbeats", headers=read, json={}).status_code == 403
    # A hook token may write hook endpoints but never read tracker data.
    assert api.get("/worktracker/api/projects", headers=hook).status_code == 403
    assert api.get("/worktracker/api/jobs", headers=editor).status_code == 200
    assert api.put("/worktracker/api/jobs/review", headers=editor, json={}).status_code == 403
    assert api.post("/worktracker/api/usage", headers=read, json={}).status_code == 403
    assert api.get("/worktracker/api/config", headers=editor).json()["auth_enabled"] is True
    response = api.get("/healthz")
    assert response.status_code == 200 and response.json()["database"] is True
    shell = api.get("/")
    assert shell.status_code == 200 and "NikTrack" in shell.text
    assert api.get("/worktracker", follow_redirects=False).headers["location"] == "/"
    admin = Client(no_token_api(store, tmp_path))
    assert admin.get("/worktracker/api/whoami").json()["scope"] == "open"
    assert admin.get("/worktracker/api/config").json()["auth_enabled"] is False
    assert str(_bad(ValueError("bad value")).detail) == "bad value"
    assert _bad(KeyError("missing")).status_code == 404


def test_missing_store_and_missing_ui_manifest_errors(monkeypatch):
    application = FastAPI()
    application.include_router(router, prefix="/worktracker/api")
    application.include_router(waka, prefix="/api/v1")
    application.include_router(ui_page)
    from tests.test_worktracker_postgres import Client
    client = Client(application)
    assert client.get("/worktracker/api/projects").status_code == 503
    original = __import__("worktracker.api", fromlist=["UI_PATH"]).UI_PATH
    try:
        __import__("worktracker.api", fromlist=["UI_PATH"]).UI_PATH = original.with_name("missing.html")
        assert client.get("/").status_code == 404
    finally:
        __import__("worktracker.api", fromlist=["UI_PATH"]).UI_PATH = original


def test_api_utilities_and_wakatime_ingest(app, api, store):
    assert _int("not-a-number", 5, 1, 10) == 5
    assert _int(100, 5, 1, 10) == 10
    assert _int(0, 5, 1, 10) == 1
    assert (_format_duration(0), _format_duration(61), _format_duration(3601)) == (
        "0 secs", "1 min 1 sec", "1 hr 0 mins")
    with pytest.raises(ValueError, match="heartbeat must be an object"):
        _ingest_heartbeats(store, ["bad"])
    headers = {"authorization": "Bearer editor"}
    assert api.post("/worktracker/api/heartbeats", headers=headers, content="not-json").status_code == 400
    hb = {"entity": "src/a.py", "project": "path:/repo/demo", "time": dt.datetime.now(dt.timezone.utc).timestamp(),
          "user_agent": "vscode/1.0", "machine_name": "workstation"}
    assert api.post("/worktracker/api/heartbeats", headers=headers, json=hb).status_code == 200
    assert api.post("/api/v1/heartbeats", headers=headers, json=hb).json()["data"]["id"]
    assert api.post("/api/v1/heartbeats.bulk", headers=headers, json=hb).status_code == 400
    assert api.post("/api/v1/heartbeats.bulk", headers=headers, json=[hb, hb]).status_code == 200
    # wakatime-cli (official VS Code extension) uses the /users/current spelling.
    official = "/api/v1/users/current/heartbeats"
    assert api.post(official, headers=headers, json=hb).json()["data"]["id"]
    assert api.post(official + ".bulk", headers=headers, json=[hb, hb]).status_code == 200
    assert api.post(official + ".bulk", headers=headers, json=hb).status_code == 400
    assert api.get("/api/v1/users/current", headers=headers).json()["data"]["plan"] == "self-hosted"
    assert api.get("/api/v1/users/current/status_bar/today", headers=headers).status_code == 200
    assert api.get("/api/v1/users/current/durations", headers=headers).json()["data"]
    assert api.get("/api/v1/projects", headers=headers).json()["data"]
    malformed = api.get("/api/v1/users/current/summaries?start=garbage", headers=headers)
    assert malformed.status_code == 400
    with pytest.raises(ValueError):
        api.get("/api/v1/users/current/durations?date=garbage", headers=headers)
    date = dt.datetime.now(store.settings.tz).date()
    summaries = api.get("/api/v1/users/current/summaries", headers=headers,
                            params={"start": str(date), "end": str(date)})
    assert summaries.status_code == 200 and len(summaries.json()["data"]) == 1


def test_wakatime_ingestion_accepts_hook_scope(app, api, store):
    """WakaTime-compatible ingestion is a hook-style write: the heartbeat and
    status-bar routes accept hook tokens (the documented 'editor or hook token'
    setup), while read-heavy routes still require read or better."""
    hook = {"authorization": "Bearer hook"}
    assert api.get("/api/v1/users/current", headers=hook).status_code == 200
    assert api.get("/api/v1/users/current/status_bar/today", headers=hook).status_code == 200
    hb = {"entity": "src/a.py", "project": "path:/repo/demo",
          "time": dt.datetime.now(dt.timezone.utc).timestamp(),
          "user_agent": "wakatime/1.0", "machine_name": "workstation"}
    assert api.post("/api/v1/heartbeats", headers=hook, json=hb).status_code == 200
    official = "/api/v1/users/current/heartbeats"
    assert api.post(official, headers=hook, json=hb).json()["data"]["id"]
    assert api.post(official + ".bulk", headers=hook, json=[hb, hb]).status_code == 200
    # Read-heavy WakaTime routes stay out of hook scope.
    assert api.get("/api/v1/users/current/summaries", headers=hook).status_code == 403
    assert api.get("/api/v1/users/current/durations", headers=hook).status_code == 403
    assert api.get("/api/v1/projects", headers=hook).status_code == 403

    # A hook token must still not reach the internal editor-only ingress.
    assert api.post("/worktracker/api/heartbeats", headers=hook, json=hb).status_code == 403


def test_public_masked_and_legacy_project_routes(api, store):
    h = {"authorization": "Bearer admin"}
    result = api.post("/worktracker/api/projects", headers=h,
                          json={"key": "simple", "root": "/root/simple", "name": "Simple"})
    assert result.status_code == 200
    assert api.post("/worktracker/api/projects", headers=h, content="[]").status_code == 400
    assert api.post("/worktracker/api/projects", headers=h,
                    json={"key": "[redacted]"}).status_code == 400
    assert api.post("/worktracker/api/projects", headers=h,
                    json={"key": "/repo/demo"}).status_code == 400
    assert api.post("/worktracker/api/projects", headers=h,
                        json={"key": "colored", "display_name": "Color", "color": "#ff0000"}).status_code == 200
    assert api.post("/worktracker/api/projects/merge", headers=h, json={}).status_code == 400
    assert api.get("/worktracker/api/projects?days=5", headers=h).status_code == 200
    assert api.get("/worktracker/api/projects/simple?days=5", headers=h).status_code == 200
    assert api.get("/worktracker/api/projects/simple/aliases", headers=h).status_code == 200
    assert api.post("/worktracker/api/projectaliases", headers=h).status_code == 404
    assert api.post("/worktracker/api/project/aliases", headers=h, json={"key": "simple"}).status_code == 400
    assert api.post("/worktracker/api/project/aliases?key=simple", headers=h,
                        json={"kind": "root", "value": "/tmp/simple-two"}).json()["kind"] == "root"
    assert api.post("/worktracker/api/projects/legacy/aliases", headers=h,
                        json={"kind": "key", "value": "legacy"}).json()["project_key"] == "legacy"
    assert api.patch("/worktracker/api/projects/simple", headers=h,
                         json={"display_name": "S2", "color": "#123456"}).status_code == 200
    assert api.patch("/worktracker/api/project?key=simple", headers=h,
                         json={"display_name": "S3", "color": None}).status_code == 200
    assert api.patch("/worktracker/api/project?key=missing", headers=h,
                         json={"display_name": "Missing"}).status_code in (400, 404, 500)
    assert api.get("/worktracker/api/project", headers=h).status_code == 400
    assert api.get("/worktracker/api/project?key=does-not-exist", headers=h).status_code == 404
    assert api.get("/worktracker/api/project/commits?key=simple&days=0", headers=h).status_code == 200
    assert api.get("/worktracker/api/commit?key=simple&sha=unknown", headers=h).status_code == 404
    assert api.get("/worktracker/api/commits?days=0&project_key=simple", headers=h).status_code == 200


def test_budget_jobs_refresh_and_management_endpoints(api, store, monkeypatch):
    h = {"authorization": "Bearer admin"}
    budget = {"project_key": "path:/repo/demo", "branch": "main", "metric": "cost_usd",
              "limit_usd": 10, "period": "monthly", "warn_pct": 50, "hard_block": True}
    response = api.post("/worktracker/api/budgets", headers=h, json=budget)
    assert response.status_code == 200
    identifier = response.json()["budget"]["id"]
    assert api.get("/worktracker/api/budgets?project_key=path:/repo/demo", headers=h).status_code == 200
    assert api.get("/worktracker/api/budget/check?project_key=path:/repo/demo", headers=h).status_code == 200
    all_branches = api.get(
        "/worktracker/api/budget/check?project_key=path:/repo/demo&include_branches=true",
        headers=h)
    assert all_branches.status_code == 200
    assert any(item["branch"] == "main" for item in all_branches.json()["budgets"])
    assert api.delete("/worktracker/api/budgets/not-a-uuid", headers=h).status_code in (400, 404, 500)
    assert api.delete(f"/worktracker/api/budgets/{identifier}", headers=h).status_code == 200
    assert api.delete(f"/worktracker/api/budgets/{identifier}", headers=h).status_code == 404
    profile = {"base_preset": "medium", "description": "review",
               "min_scores": {"aa_intelligence": 20}, "min_context": 8192}
    assert api.put("/worktracker/api/jobs/review", headers=h, json=profile).status_code == 200
    assert api.get("/worktracker/api/jobs", headers=h).status_code == 200
    assert api.get("/worktracker/api/jobs/export", headers=h).status_code == 200
    assert api.post("/worktracker/api/jobs/import", headers=h,
                        json={"version": 1, "jobs": {}}).json()["imported"] == 0
    assert api.post("/worktracker/api/jobs/preview", headers=h,
                        json={"name": "review", "min_scores": {"aa": 500}}).status_code == 400
    assert api.post("/worktracker/api/jobs/preview", headers=h,
                        json={"name": "review", "job": profile}).status_code == 503
    exported = api.get("/worktracker/api/jobs/export", headers=h).json()
    assert api.post("/worktracker/api/jobs/import", headers=h,
                        json=exported).status_code == 200
    assert api.delete("/worktracker/api/jobs/missing", headers=h).status_code == 404
    assert api.delete("/worktracker/api/jobs/review", headers=h).json()["deleted"] is True
    assert api.post("/worktracker/api/refresh", headers=h).status_code == 200
    status = api.get("/worktracker/api/refresh", headers=h).json()
    assert isinstance(status["runs"], list) and "benchmarks" in status
    assert api.get("/worktracker/api/rejected?limit=99999", headers=h).status_code == 200
    store.record_rejected({"session": "sess-clear", "project_key": "path:/repo/demo",
                           "missing": ["device"]})
    assert api.get("/worktracker/api/rejected", headers=h).json()["rejected"]
    cleared = api.delete("/worktracker/api/rejected", headers=h)
    assert cleared.status_code == 200 and cleared.json()["deleted"] >= 1
    assert api.get("/worktracker/api/rejected", headers=h).json()["rejected"] == []
    bad = dict(budget, metric="bogus")
    assert api.post("/worktracker/api/budgets", headers=h, json=bad).status_code == 400
    assert api.put("/worktracker/api/jobs/invalid", headers=h,
                       json={"min_scores": {"aa": "not-a-number"}}).status_code == 400
    class Gate:
        def __init__(self):
            self.invalidated = False

        def invalidate(self):
            self.invalidated = True

        def check(self, project_key, branch=None, **kwargs):
            return {"blocked_by": []}

    new_app = create_tracker_app(store.settings, store)
    new_app.state.wt_budget_gate = Gate()
    from tests.test_worktracker_postgres import Client
    client = Client(new_app)
    assert client.post("/worktracker/api/budgets", headers=h, json=budget).status_code == 200
    assert new_app.state.wt_budget_gate.invalidated is True
    check = client.get("/worktracker/api/budget/check?project_key=path:/repo/demo", headers=h)
    assert check.status_code == 200 and check.json()["blocked_by"] == []


def test_stats_heatmap_activity_and_sources_routes(api, store, usage):
    h = {"authorization": "Bearer read"}
    for endpoint, params in (
        ("/overview", {"days": 30}), ("/models", {"days": 30}), ("/providers", {"days": 30}),
        ("/stats", {"days": 30}), ("/sessions", {"days": 30}), ("/presence", {}),
        ("/calendar", {"days": 20}), ("/heatmap", {"days": 20}),
        ("/day", {"date": dt.datetime.now(store.settings.tz).date().isoformat()}),
        ("/model", {"model": "fake/model"}),
    ):
        assert api.get("/worktracker/api" + endpoint, headers=h, params=params).status_code == 200, endpoint
    assert api.get("/worktracker/api/model?model=%20", headers=h).status_code == 400
    assert api.get("/worktracker/api/day?date=bad", headers=h).status_code == 400
    assert api.get("/worktracker/api/stats?project_key=path:/repo/demo", headers=h).status_code == 200


def test_presence_snapshot_tools_usage_and_rejected_routes(api, store, usage):
    h = {"authorization": "Bearer hook"}
    p = {"project": "path:/repo/demo", "session": "http-one", "device": "laptop",
         "tool": "opencode", "status": "active"}
    assert api.post("/worktracker/api/presence", headers=h, json=p).status_code == 200
    snapshot = {"project": p["project"], "session": "s", "root": "/repo/demo",
                "git_head": "a" * 40, "branch": "main"}
    result = api.post("/worktracker/api/snapshots", headers=h, json=snapshot)
    assert result.status_code == 200
    assert api.post("/worktracker/api/tool-events", headers=h,
                        json={"project": p["project"], "session": "s", "tool": "read",
                              "files": ["a.py"]}).status_code == 200
    assert api.post("/worktracker/api/commits", headers=h, json=[]).status_code == 400
    assert api.post("/worktracker/api/commits", headers=h,
                        json={"sha": "a" * 40, "project": p["project"],
                              "files": [{"path": "a.py", "additions": 2}]}).status_code == 200
    assert api.post("/worktracker/api/usage", headers=h, json=usage).json()["accepted"] == 1
    assert api.post("/worktracker/api/usage", headers=h,
                        json=[usage, "not-mapping", {"id": usage["id"]}]).json()["rejected"]
    gate = type("Gate", (), {"invalidated": False,
                             "invalidate": lambda s: setattr(s, "invalidated", True)})()
    store_app = api._transport.app
    store_app.state.wt_budget_gate = gate
    assert api.post("/worktracker/api/commits", headers=h,
                        json={"sha": "b" * 40, "project": p["project"]}).status_code == 200
    assert gate.invalidated is True
    assert api.post("/worktracker/api/snapshots", headers=h, json=[]).status_code == 400
    assert api.post("/worktracker/api/presence", headers=h, json=[]).status_code == 400
    assert api.post("/worktracker/api/tool-events", headers=h, json=[]).status_code == 400


def test_usage_requests_listing_and_assignment_routes(api, store, usage):
    editor = {"authorization": "Bearer editor"}
    read = {"authorization": "Bearer read"}
    now = dt.datetime.now(dt.timezone.utc)
    assigned_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    unassigned_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    store.record_usage_event({**usage, "id": assigned_id,
                              "ts": (now - dt.timedelta(minutes=2)).isoformat()})
    store.record_usage_event({**usage, "id": unassigned_id, "project_id": None,
                              "project_root": None, "ts": now.isoformat()})

    listed = api.get("/worktracker/api/usage", headers=read,
                     params={"project_key": "path:/repo/demo", "days": 30})
    assert listed.status_code == 200
    rows = listed.json()["usage"]
    assert [row["id"] for row in rows] == [assigned_id]
    assert rows[0]["project_id"] == "path:/repo/demo"
    assert rows[0]["tokens"] == 150
    page = api.get("/worktracker/api/usage", headers=read,
                   params={"project_key": "path:/repo/demo", "limit": 1, "offset": 1})
    assert page.status_code == 200 and page.json()["usage"] == []
    assert api.get("/worktracker/api/usage", headers=read).status_code == 400

    unassigned = api.get("/worktracker/api/usage/unassigned", headers=read)
    assert unassigned.status_code == 200
    unassigned_ids = [row["id"] for row in unassigned.json()["usage"]]
    assert unassigned_id in unassigned_ids and assigned_id not in unassigned_ids

    denied = api.patch(f"/worktracker/api/usage/{unassigned_id}", headers=read,
                       json={"project_key": "path:/repo/demo"})
    assert denied.status_code == 403
    assert api.patch(f"/worktracker/api/usage/{unassigned_id}", headers=editor,
                     json={}).status_code == 400

    gate = type("Gate", (), {"invalidated": False,
                             "invalidate": lambda s: setattr(s, "invalidated", True)})()
    api._transport.app.state.wt_budget_gate = gate
    assigned = api.patch(f"/worktracker/api/usage/{unassigned_id}", headers=editor,
                         json={"project_key": "path:/repo/demo"})
    assert assigned.status_code == 200
    body = assigned.json()
    assert body["ok"] is True and body["event"]["id"] == unassigned_id
    assert body["project"]["key"] == "path:/repo/demo"
    assert gate.invalidated is True

    remaining = [row["id"] for row in
                 api.get("/worktracker/api/usage/unassigned", headers=read).json()["usage"]]
    assert unassigned_id not in remaining
    project_ids = {row["id"] for row in api.get(
        "/worktracker/api/usage", headers=read,
        params={"project_key": "path:/repo/demo"}).json()["usage"]}
    assert {assigned_id, unassigned_id} <= project_ids

    unknown = api.patch("/worktracker/api/usage/00000000-0000-0000-0000-000000000000",
                        headers=editor, json={"project_key": "path:/repo/demo"})
    assert unknown.status_code == 404


def test_usage_bulk_assignment_route(api, store, usage):
    editor = {"authorization": "Bearer editor"}
    read = {"authorization": "Bearer read"}
    now = dt.datetime.now(dt.timezone.utc)
    ids = [f"{n:08x}-0000-0000-0000-00000000000{n}" for n in range(1, 4)]
    for offset, event_id in enumerate(ids):
        store.record_usage_event({**usage, "id": event_id, "project_id": None,
                                  "project_root": None,
                                  "ts": (now - dt.timedelta(minutes=offset)).isoformat()})
    attributed = ids[0]
    store.assign_usage_project(attributed, "path:/repo/demo")

    gate = type("Gate", (), {"invalidated": False,
                             "invalidate": lambda s: setattr(s, "invalidated", True)})()
    api._transport.app.state.wt_budget_gate = gate

    assert api.post("/worktracker/api/usage/assign", headers=read,
                    json={"event_ids": ids, "project_key": "path:/repo/bulk"}).status_code == 403
    assert api.post("/worktracker/api/usage/assign", headers=editor,
                    json={"event_ids": "nope"}).status_code == 400
    assert api.post("/worktracker/api/usage/assign", headers=editor,
                    json={"event_ids": ids}).status_code == 400
    assert api.post("/worktracker/api/usage/assign", headers=editor,
                    json={"event_ids": [], "project_key": "path:/repo/bulk"}).status_code == 400
    assert api.post("/worktracker/api/usage/assign", headers=editor,
                    json={"event_ids": ["nope"], "project_key": "path:/repo/bulk"}).status_code == 400

    # Duplicate ids collapse; the already attributed row is skipped, not moved.
    response = api.post("/worktracker/api/usage/assign", headers=editor,
                        json={"event_ids": ids + [ids[1], "00000000-0000-0000-0000-000000000000"],
                              "project_key": "path:/repo/bulk"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["assigned"] == 2 and body["skipped"] == 2
    assert sorted(body["event_ids"]) == sorted(ids[1:])
    assert body["project"]["key"] == "path:/repo/bulk"
    assert gate.invalidated is True

    rows = {row["id"]: row for row in api.get(
        "/worktracker/api/usage", headers=read,
        params={"project_key": "path:/repo/bulk"}).json()["usage"]}
    assert set(rows) == set(ids[1:])
    assert all(row["project_id"] == "path:/repo/bulk" for row in rows.values())
    # Immutability: only attribution moved.
    assert rows[ids[1]]["tokens"] == rows[ids[2]]["tokens"] == 150
    assert api.get("/worktracker/api/usage/unassigned", headers=read).json()["usage"] == []
    demo = {row["id"] for row in api.get(
        "/worktracker/api/usage", headers=read,
        params={"project_key": "path:/repo/demo"}).json()["usage"]}
    assert attributed in demo


def test_feature_delete_route(api, store):
    read = {"authorization": "Bearer read"}
    editor = {"authorization": "Bearer editor"}
    created = store.create_feature("path:/repo/demo", "Sharper search")
    url = f"/worktracker/api/features/{created['id']}"
    assert api.delete(url, headers=read).status_code == 403
    assert api.delete("/worktracker/api/features/00000000-0000-0000-0000-000000000000",
                      headers=editor).status_code == 404
    response = api.delete(url, headers=editor)
    assert response.status_code == 200 and response.json() == {"deleted": True}
    assert store.list_features("path:/repo/demo") == []
    assert api.get(url, headers=read).status_code == 404


def test_live_event_stream_disconnects_cleanly(api, store, monkeypatch):
    import httpx

    from tests.conftest import run
    from worktracker import api as api_module
    monkeypatch.setattr(api_module, "EVENT_POLL_SECONDS", 0)
    monkeypatch.setattr(api_module, "EVENT_MAX_CHUNKS", 3)

    async def once():
        events = []
        client = httpx.AsyncClient(transport=api._transport, base_url="http://wb.test",
                                   headers={"authorization": "Bearer read"})
        async with client, client.stream("GET", "/worktracker/api/events") as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line.startswith("event: presence"):
                    events.append(line)
        return events

    events = run(once())
    assert events and events[0] == "event: presence"


def test_api_keys_create_list_revoke(api, store):
    h = {"authorization": "Bearer admin"}
    # create a router key
    result = api.post("/worktracker/api/keys", headers=h,
                      json={"name": "OpenCode laptop", "scope": "router"})
    assert result.status_code == 200, result.text
    body = result.json()
    assert "key" in body and "prefix" in body and "id" in body
    assert body["key"].startswith("wt_")
    assert body["scope"] == "router"
    # list keys
    listed = api.get("/worktracker/api/keys", headers=h)
    assert listed.status_code == 200
    keys = listed.json()["keys"]
    assert len(keys) == 1
    assert keys[0]["name"] == "OpenCode laptop"
    assert keys[0]["scope"] == "router"
    assert keys[0]["prefix"] == body["prefix"]
    assert "key_hash" not in keys[0]  # hash never exposed
    # create a read key with expiry
    result2 = api.post("/worktracker/api/keys", headers=h,
                       json={"name": "Read-only", "scope": "read", "expires_in_days": 90})
    assert result2.status_code == 200
    listed2 = api.get("/worktracker/api/keys", headers=h)
    assert len(listed2.json()["keys"]) == 2
    # revoke the first key
    revoked = api.delete(f"/worktracker/api/keys/{body['id']}", headers=h)
    assert revoked.status_code == 200
    listed3 = api.get("/worktracker/api/keys", headers=h)
    remaining = listed3.json()["keys"]
    assert len(remaining) == 2  # revoked key still listed, marked revoked
    revoked_key = next(k for k in remaining if k["id"] == body["id"])
    assert revoked_key["revoked_at"] is not None
    active_key = next(k for k in remaining if k["id"] != body["id"])
    assert active_key["name"] == "Read-only"
    assert active_key["revoked_at"] is None
    # revoke again -> 404
    assert api.delete(f"/worktracker/api/keys/{body['id']}", headers=h).status_code == 404


def test_api_keys_scope_enforcement(api, store):
    admin = {"authorization": "Bearer admin"}
    editor = {"authorization": "Bearer editor"}
    read = {"authorization": "Bearer read"}
    hook = {"authorization": "Bearer hook"}
    # non-admin scopes cannot manage keys
    for headers in (editor, read, hook):
        assert api.get("/worktracker/api/keys", headers=headers).status_code == 403
        assert api.post("/worktracker/api/keys", headers=headers,
                        json={"name": "x", "scope": "read"}).status_code == 403
        assert api.delete("/worktracker/api/keys/00000000-0000-0000-0000-000000000000",
                          headers=headers).status_code == 403
    # admin can create keys of any scope
    for scope in ("router", "read", "editor", "hook", "admin"):
        result = api.post("/worktracker/api/keys", headers=admin,
                          json={"name": scope + " key", "scope": scope})
        assert result.status_code == 200, f"scope {scope}: {result.text}"


def test_api_keys_invalid_scope(api, store):
    h = {"authorization": "Bearer admin"}
    assert api.post("/worktracker/api/keys", headers=h,
                    json={"name": "bad", "scope": "superuser"}).status_code == 400
    assert api.post("/worktracker/api/keys", headers=h,
                    json={"name": "no-scope"}).status_code == 400


def test_api_keys_open_mode_rejected(store, tmp_path):
    from tests.test_worktracker_postgres import Client
    settings = dataclasses.replace(
        store.settings,
        admin_token="", editor_key="", hook_token="", read_token="")
    app = create_tracker_app(settings, store, config_dir=tmp_path, state_dir=tmp_path)
    client = Client(app)
    # no token configured -> key management refused with 409
    assert client.get("/worktracker/api/keys").status_code == 409
    assert client.post("/worktracker/api/keys",
                       json={"name": "x", "scope": "read"}).status_code == 409
    assert client.delete("/worktracker/api/keys/00000000-0000-0000-0000-000000000000").status_code == 409


def test_query_tokens_only_accepted_on_wakatime_prefix(api):
    assert api.get("/worktracker/api/overview",
                   params={"api_key": "read"}).status_code == 401
    assert api.get("/worktracker/api/overview",
                   params={"token": "read"}).status_code == 401
    # The WakaTime-compatible prefix keeps query auth for existing editors.
    waka = api.get("/api/v1/users/current", params={"api_key": "read"})
    assert waka.status_code == 200
    assert api.get("/api/v1/users/current",
                   params={"api_key": "wrong"}).status_code == 401


def test_cookie_mutations_require_same_origin(api):
    assert api.post("/worktracker/api/auth/setup",
                    json={"password": "correct horse battery"}).status_code == 200
    body = {"project_key": "path:/repo/demo", "name": "CSRF"}
    # No Origin and no Fetch Metadata: a cross-site form post is refused.
    assert api.post("/worktracker/api/features", json=body).status_code == 403
    assert api.post("/worktracker/api/features", json=body,
                    headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert api.post("/worktracker/api/features", json=body,
                    headers={"sec-fetch-site": "same-origin"}).status_code == 200
    assert api.post("/worktracker/api/features", json=body,
                    headers={"origin": "http://tracker"}).status_code == 200
    assert api.post("/worktracker/api/features", json=body,
                    headers={"origin": "https://evil.example"}).status_code == 403
    # Header-token clients do not need CSRF metadata.
    assert api.post("/worktracker/api/features", json=body,
                    headers={"authorization": "Bearer admin"}).status_code == 200


def test_remote_setup_requires_one_time_token(store, tmp_path):
    from tests.conftest import run
    from tests.test_worktracker_postgres import Client

    settings = dataclasses.replace(store.settings)
    app = create_tracker_app(settings, store, config_dir=tmp_path, state_dir=tmp_path)
    remote = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 5000)),
        base_url="http://tracker")
    loopback = Client(app)
    token_path = tmp_path / "setup_token"
    body = {"password": "correct horse battery"}
    try:
        # A remote peer cannot claim an unconfigured deployment.
        assert run(remote.post("/worktracker/api/auth/setup",
                               json=body)).status_code == 403
        # Forwarding headers downgrade an otherwise-loopback peer to remote.
        assert loopback.post("/worktracker/api/auth/setup", json=body,
                             headers={"x-forwarded-for": "203.0.113.9"}).status_code == 403
        status = loopback.get("/worktracker/api/auth/status",
                              headers={"x-forwarded-for": "203.0.113.9"}).json()
        assert status["setup_token_required"] is True

        token_path.write_text("one-time-token", encoding="utf-8")
        token_path.chmod(0o600)
        assert run(remote.post("/worktracker/api/auth/setup", json=body,
                               headers={"x-setup-token": "wrong"})).status_code == 403
        created = run(remote.post("/worktracker/api/auth/setup", json=body,
                                  headers={"x-setup-token": "one-time-token"}))
        assert created.status_code == 200
        assert created.json()["authenticated"] is True
        assert not token_path.exists()
        assert run(remote.post("/worktracker/api/auth/setup",
                               json=body)).status_code == 409

        # A token file readable by group/other is treated as compromised.
        store.clear()
        token_path.write_text("one-time-token", encoding="utf-8")
        token_path.chmod(0o644)
        assert run(remote.post("/worktracker/api/auth/setup", json=body,
                               headers={"x-setup-token": "one-time-token"})).status_code == 403
    finally:
        run(remote.aclose())


def test_catalog_projection_hides_secrets_and_requires_configured_admin(store, tmp_path):
    from tests.test_worktracker_postgres import Client

    (tmp_path / "catalog.yaml").write_text(yaml.safe_dump({
        "providers": {
            "alpha": {
                "base_url": "https://api.alpha.example/v1",
                "api_key": "sk-literal-secret",
                "api_key_env": "ALPHA_KEY",
                "headers": {"Authorization": "Bearer secret"},
                "balance": {"type": "none"},
                "priority": 2,
            },
        },
        "models": [],
        "presets": {},
    }), encoding="utf-8")
    app = create_tracker_app(store.settings, store, config_dir=tmp_path, state_dir=tmp_path)
    app.state.wt_app_mode = "all"
    client = Client(app)
    read = {"authorization": "Bearer read"}
    admin = {"authorization": "Bearer admin"}

    response = client.get("/worktracker/api/settings/catalog", headers=read)
    assert response.status_code == 200
    assert "sk-literal-secret" not in response.text
    assert "Bearer secret" not in response.text
    provider = response.json()["providers"][0]
    assert set(provider) == {
        "id", "name", "base_url", "api_key_env", "has_key", "key_source",
        "enabled", "balance", "discovery", "models_url", "priority",
    }
    assert provider["id"] == "alpha" and provider["key_source"] == "inline"
    assert provider["has_key"] is True

    body = {"models": [{"id": "x", "provider": "p", "cost_in": 1, "cost_out": 2}],
            "presets": {"low": {"max_cost": 0}}}
    assert client.put("/worktracker/api/settings/catalog", headers=read,
                      json=body).status_code == 403
    assert client.put("/worktracker/api/settings/catalog", headers=admin,
                      json=body).status_code == 200

    # Open mode still refuses administrative mutations until configured.
    open_app = no_token_api(store, tmp_path)
    open_app.state.wt_app_mode = "all"
    open_client = Client(open_app)
    assert open_client.put("/worktracker/api/settings/catalog", json=body).status_code == 409


def test_share_payload_is_a_strict_allowlist(api, store):
    from tests.test_worktracker_postgres import _usage

    store.resolve_project(
        "path:/repo/demo", root="/repo/demo",
        remote="https://user:pass@github.com/acme/demo.git?token=leak")
    store.record_usage_event(_usage("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                                    project_id="path:/repo/demo",
                                    project_root="/repo/demo",
                                    session_directory="/tmp/session",
                                    worktree="/repo/wt",
                                    repo_remote="https://user:pass@github.com/acme/demo.git",
                                    cost=3.0))
    admin = {"authorization": "Bearer admin"}
    share = api.post("/worktracker/api/settings/shares", headers=admin,
                     json={"project_key": "path:/repo/demo", "label": "demo"}).json()["share"]
    # No trusted public URL -> a relative link, never a Host-header-derived one.
    assert share["absolute_url"] == share["url"]

    public = api.get(f"/worktracker/api/share/{share['token']}")
    assert public.status_code == 200
    payload = public.json()
    rendered = json.dumps(payload)
    for forbidden in ("/repo/demo", "/tmp/session", "/repo/wt", "user:pass",
                      "token=leak", "repo_remote", "root_path", "aliases",
                      "project_key"):
        assert forbidden not in rendered, forbidden
    assert payload["project"]["project"]["key"] == "shared"
    assert payload["project"]["totals"]["cost"] == pytest.approx(3.0)
    assert payload["link"]["label"] == "demo"


def test_configured_public_url_makes_share_links_absolute(store, tmp_path):
    from tests.test_worktracker_postgres import Client

    settings = dataclasses.replace(store.settings, public_url="https://tracker.example")
    store.resolve_project("path:/repo/demo")
    app = create_tracker_app(settings, store, config_dir=tmp_path, state_dir=tmp_path)
    client = Client(app)
    share = client.post("/worktracker/api/settings/shares",
                        headers={"authorization": "Bearer admin"},
                        json={"project_key": "path:/repo/demo"}).json()["share"]
    assert share["absolute_url"] == "https://tracker.example" + share["url"]
