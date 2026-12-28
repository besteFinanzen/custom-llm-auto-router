import asyncio
import copy
import json
import time
from types import SimpleNamespace

import httpx
import yaml
from fastapi import FastAPI

from catalog import Catalog
from selector import Ranks
from state import State
from worktracker.catalog_admin import catalog_digest
from worktracker.config import Settings
from worktracker.modelsdev import write_snapshot
from worktracker.router_routes import router as router_admin
from worktracker.secrets import generate_master_key, write_master_key


def _app(tmp_path, *, admin="admin", read="read"):
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(yaml.safe_dump({
        "providers": {
            "fake": {"base_url": "https://api.example.com/v1", "api_key_env": "FAKE_KEY"},
            "unused": {"base_url": "https://unused.example.com/v1"},
        },
        "presets": {"low": {"max_cost": 0, "min_context": 0}},
        "policy": {"max_failovers": 3},
        "models": [{"id": "fake/one", "provider": "fake", "upstream": "one",
                    "cost_in": 0.1, "cost_out": 0.2}],
    }), encoding="utf-8")
    app = FastAPI()
    app.include_router(router_admin)
    app.state.wt_config_dir = tmp_path
    app.state.wt_app_mode = "all"
    app.state.wt_settings = Settings(database_url="", admin_token=admin,
                                     read_token=read)
    return app


def test_encryption_reports_broken_master_key(monkeypatch):
    from worktracker.router_routes import _encryption
    from worktracker.secrets import SecretError

    def boom():
        raise SecretError("master key is unreadable")

    monkeypatch.setattr("worktracker.router_routes.load_master_key", boom)
    assert _encryption() == {"configured": False, "error": "master key is unreadable"}


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://tracker")


def _run(app, method, path, **kwargs):
    async def go():
        async with _client(app) as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(go())


def test_overview_and_redaction(tmp_path):
    app = _app(tmp_path)
    response = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"})
    assert response.status_code == 200
    body = response.json()
    assert body["writable"] is True
    assert body["presets"]["low"]["max_cost"] == 0
    ids = [item["id"] for item in body["providers"]]
    assert ids == ["fake", "unused"]
    assert "api_key" not in body["providers"][0]


def test_provider_crud_key_is_write_only_and_origin_bound(tmp_path, monkeypatch):
    key_path = tmp_path / "master.key"
    write_master_key(key_path, generate_master_key())
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(key_path))
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}

    created = _run(app, "POST", "/settings/router/providers", headers=auth, json={
        "id": "new", "base_url": "https://new.example.com/v1",
        "api_key_env": "NEW_KEY", "priority": 2,
    })
    assert created.status_code == 200
    saved = yaml.safe_load((tmp_path / "catalog.yaml").read_text())
    assert saved["providers"]["new"]["priority"] == 2

    key = _run(app, "PUT", "/settings/router/providers/new/key", headers=auth,
               json={"key": "super-secret"})
    assert key.status_code == 200
    assert "super-secret" not in key.text
    assert "super-secret" not in (tmp_path / "catalog.yaml").read_text()
    envelope = (tmp_path / "provider-secrets.json").read_text()
    assert "super-secret" not in envelope

    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    new = next(item for item in overview["providers"] if item["id"] == "new")
    assert new["has_key"] is True
    assert new["key_source"] == "secret"

    changed = _run(app, "PUT", "/settings/router/providers/new", headers=auth,
                   json={"id": "new", "base_url": "https://other.example.com/v1"})
    assert changed.status_code == 200
    import json
    assert json.loads((tmp_path / "provider-secrets.json").read_text())["secrets"] == {}


def test_provider_delete_blocks_referenced_models(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    response = _run(app, "DELETE", "/settings/router/providers/fake", headers=auth)
    assert response.status_code == 400
    assert "referenced" in response.json()["detail"]


def test_provider_edits_persist_without_writing_catalog(tmp_path, monkeypatch):
    key_path = tmp_path / "master.key"
    write_master_key(key_path, generate_master_key())
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(key_path))
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    store = _OverridesStore()
    app.state.wt_store = store
    before = (tmp_path / "catalog.yaml").read_bytes()

    created = _run(app, "POST", "/settings/router/providers", headers=auth, json={
        "id": "added", "base_url": "https://added.example.com/v1", "priority": 3,
    })
    assert created.status_code == 200, created.text
    # The image ships catalog.yaml read-only: provider edits live in PostgreSQL.
    assert (tmp_path / "catalog.yaml").read_bytes() == before
    stored = store.router_overrides()["sections"]["providers"]["added"]
    assert stored["base_url"] == "https://added.example.com/v1"
    assert stored["priority"] == 3

    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    assert "added" in [item["id"] for item in overview["providers"]]

    key = _run(app, "PUT", "/settings/router/providers/added/key", headers=auth,
               json={"key": "super-secret"})
    assert key.status_code == 200, key.text
    assert key.json()["provider"]["has_key"] is True
    assert "super-secret" not in key.text

    # Editing a shipped provider stores an override instead of failing on the
    # read-only catalog, and its stored key is dropped when the origin changes.
    edited = _run(app, "PUT", "/settings/router/providers/unused", headers=auth,
                  json={"id": "unused", "base_url": "https://moved.example.com/v1",
                        "priority": 7})
    assert edited.status_code == 200, edited.text
    assert (tmp_path / "catalog.yaml").read_bytes() == before
    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    unused = next(item for item in overview["providers"] if item["id"] == "unused")
    assert unused["priority"] == 7

    moved = _run(app, "PUT", "/settings/router/providers/added", headers=auth,
                 json={"id": "added", "base_url": "https://elsewhere.example.com/v1"})
    assert moved.status_code == 200, moved.text
    assert json.loads((tmp_path / "provider-secrets.json").read_text())["secrets"] == {}

    removed = _run(app, "DELETE", "/settings/router/providers/added", headers=auth)
    assert removed.status_code == 200, removed.text
    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    assert "added" not in [item["id"] for item in overview["providers"]]

    shipped = _run(app, "DELETE", "/settings/router/providers/unused", headers=auth)
    assert shipped.status_code == 400
    assert "disable it instead" in shipped.json()["detail"]


def test_preset_candidates_snapshot_ignores_pinned_order(tmp_path):
    catalog = Catalog(copy.deepcopy({
        "policy": {},
        "providers": {
            "p1": {"base_url": "http://x/v1", "api_key_env": None},
            "p2": {"base_url": "http://y/v1", "api_key_env": None},
        },
        "presets": {"low": {
            "max_cost": 0.0, "min_context": 0, "weights": {"aa_intelligence": 1},
            # Pinned order deliberately differs from the benchmark order.
            "candidates": ["p1/free", "p2/small"],
        }},
        "models": [
            {"id": "p1/free", "provider": "p1", "upstream": "free", "cost_in": 0,
             "cost_out": 0, "seed_rank": 40, "context": 100000, "tools": True},
            {"id": "p2/small", "provider": "p2", "upstream": "small", "cost_in": 0,
             "cost_out": 0, "seed_rank": 70, "context": 8000, "tools": False},
        ],
    }))
    app = _app(tmp_path)
    app.state.wt_runtime = SimpleNamespace(
        catalog=catalog, ranks=Ranks(tmp_path), state=State(tmp_path),
        models=catalog.models)
    read = {"authorization": "Bearer read"}

    missing = _run(app, "GET", "/settings/router/presets/nope/candidates", headers=read)
    assert missing.status_code == 404

    listed = _run(app, "GET", "/settings/router/presets/low/candidates", headers=read)
    assert listed.status_code == 200
    body = listed.json()
    # Unmeasured models keep the seed-prior order, not the pinned order.
    assert [item["id"] for item in body["candidates"]] == ["p2/small", "p1/free"]
    assert body["count"] == 2
    top = body["candidates"][0]
    assert top["provider"] == "p2" and top["upstream"] == "small"
    assert top["context"] == 8000 and top["cost_in"] == 0.0
    assert top["score"] is None and body["candidates"][1]["score"] is None


def test_router_health_reports_cooldowns_providers_and_errors(tmp_path):
    catalog = Catalog(copy.deepcopy({
        "policy": {},
        "providers": {
            "p1": {"base_url": "http://x/v1", "api_key_env": None},
            "p2": {"base_url": "http://y/v1", "api_key_env": None},
        },
        "presets": {"low": {"max_cost": 0.0, "min_context": 0}},
        "models": [
            {"id": "p1/free", "provider": "p1", "upstream": "free", "cost_in": 0,
             "cost_out": 0, "context": 100000, "tools": True},
            {"id": "p2/small", "provider": "p2", "upstream": "small", "cost_in": 0,
             "cost_out": 0, "context": 8000, "tools": False},
        ],
    }))
    state = State(tmp_path)
    state.data["cooldowns"]["p1/free"] = time.time() + 60
    decisions = tmp_path / "decisions.jsonl"
    decisions.write_text(json.dumps({
        "ts": "2026-12-09T10:00:00+00:00", "error": "upstream exploded",
        "requested": "low", "preset": "low", "tried": ["p1/free"],
        "rejected": [{"id": "p2/small", "reason": "cooling down"}],
    }) + "\n", encoding="utf-8")
    app = _app(tmp_path)
    app.state.wt_runtime = SimpleNamespace(
        catalog=catalog, ranks=Ranks(tmp_path), state=state,
        models=catalog.models, decisions_file=decisions)

    response = _run(app, "GET", "/settings/router/health",
                    headers={"authorization": "Bearer read"})
    assert response.status_code == 200
    body = response.json()
    one = next(item for item in body["models"] if item["id"] == "p1/free")
    assert one["status"] == "cooling"
    assert one["cooldown_remaining"] > 0
    assert "cooling" in one["reason"]
    assert "efforts" in one
    assert [provider["id"] for provider in body["providers"]] == ["p1", "p2"]
    assert [router["id"] for router in body["routers"]] == ["low"]
    assert body["errors"][0]["error"] == "upstream exploded"
    assert body["errors"][0]["tried"] == ["p1/free"]
    assert body["counts"]["cooling"] == 1


def test_settings_and_model_overrides_round_trip(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    response = _run(app, "PUT", "/settings/router/settings", headers=auth, json={
        "blocklist": ["fake/one"],
        "model_overrides": {"fake/one": {"cost_in": 0.5, "canonical": "one"}},
        "presets": {"low": {"max_cost": 0.25, "min_context": 1000}},
    })
    assert response.status_code == 200
    saved = yaml.safe_load((tmp_path / "catalog.yaml").read_text())
    assert saved["blocklist"] == ["fake/one"]
    assert saved["model_overrides"]["fake/one"]["cost_in"] == 0.5
    assert saved["presets"]["low"]["max_cost"] == 0.25


def test_settings_reload_success_calls_runtime(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    calls: list[bool] = []
    app.state.wt_runtime = SimpleNamespace(reload=lambda: calls.append(True))
    response = _run(app, "PUT", "/settings/router/settings", headers=auth, json={
        "blocklist": ["fake/one"],
    })
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert calls == [True]


def test_settings_reload_failure_surfaces_and_rolls_back(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    before = (tmp_path / "catalog.yaml").read_text(encoding="utf-8")

    class Boom:
        def reload(self):
            raise RuntimeError("unknown provider: nope")

    app.state.wt_runtime = Boom()
    response = _run(app, "PUT", "/settings/router/settings", headers=auth, json={
        "blocklist": ["fake/one"],
    })
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "reload failed" in detail
    assert "unknown provider" in detail
    # A catalog that will not load must not be left on disk.
    assert (tmp_path / "catalog.yaml").read_text(encoding="utf-8") == before


class _OverridesStore:
    """Minimal stand-in for the tracker's router-override persistence."""

    def __init__(self):
        self.row = None
        self.renamed: list[tuple[str, str]] = []

    def router_overrides(self):
        return None if self.row is None else {"sections": dict(self.row[0]),
                                              "base_digest": self.row[1]}

    def save_router_overrides(self, sections, base_digest):
        self.row = (dict(sections), base_digest)

    def rename_job_preset(self, old, new):
        self.renamed.append((old, new))
        return 0


def test_settings_saved_as_overrides_without_writing_catalog(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    app.state.wt_store = _OverridesStore()
    before = (tmp_path / "catalog.yaml").read_bytes()

    response = _run(app, "PUT", "/settings/router/settings", headers=auth, json={
        "presets": {"low": {"max_cost": 0, "min_context": 0},
                    "fast": {"max_cost": 1, "min_context": 0, "candidates": ["fake/one"]}},
    })
    assert response.status_code == 200
    # The shipped catalog is untouched: container images mount it read-only.
    assert (tmp_path / "catalog.yaml").read_bytes() == before
    stored = app.state.wt_store.router_overrides()
    assert "fast" in stored["sections"]["presets"]

    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    assert "fast" in overview["presets"]


def test_discard_overrides_falls_back_to_shipped_catalog(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    store = _OverridesStore()
    app.state.wt_store = store
    store.save_router_overrides(
        {"presets": {"low": {"max_cost": 9}}},
        catalog_digest(tmp_path / "catalog.yaml"))

    dropped = _run(app, "DELETE", "/settings/router/overrides", headers=auth)
    assert dropped.status_code == 200
    assert store.router_overrides()["sections"] == {}
    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    assert overview["presets"]["low"]["max_cost"] == 0


def test_preset_rename_keeps_settings_and_repoints_references(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    store = _OverridesStore()
    app.state.wt_store = store
    store.save_router_overrides({
        "presets": {
            "low": {"max_cost": 0, "min_context": 0},
            "fast": {"max_cost": 0.2, "min_context": 200000, "require_tools": True,
                     "weights": {"aa_coding": 0.5}, "candidates": ["fake/one"],
                     "on_no_match": "error"},
        },
        "policy": {"max_failovers": 5, "canonical_fallback_preset": "fast"},
    }, catalog_digest(tmp_path / "catalog.yaml"))
    before = (tmp_path / "catalog.yaml").read_bytes()

    renamed = _run(app, "POST", "/settings/router/presets/fast/rename", headers=auth,
                   json={"name": "cheap"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json() == {"ok": True, "preset": "cheap"}
    # The shipped catalog stays byte-for-byte identical.
    assert (tmp_path / "catalog.yaml").read_bytes() == before

    sections = store.router_overrides()["sections"]
    assert "fast" not in sections["presets"]
    # Every setting moved with the name.
    assert sections["presets"]["cheap"] == {
        "max_cost": 0.2, "min_context": 200000, "require_tools": True,
        "weights": {"aa_coding": 0.5}, "candidates": ["fake/one"],
        "on_no_match": "error"}
    # Policy references and job profiles follow the new name.
    assert sections["policy"]["canonical_fallback_preset"] == "cheap"
    assert sections["policy"]["max_failovers"] == 5
    assert store.renamed == [("fast", "cheap")]

    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    assert "cheap" in overview["presets"] and "fast" not in overview["presets"]


def test_preset_rename_validates_and_rolls_back(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    store = _OverridesStore()
    app.state.wt_store = store
    stored = {"presets": {"low": {"max_cost": 0, "min_context": 0},
                          "fast": {"max_cost": 1, "min_context": 0,
                                   "candidates": ["fake/one"]}}}
    store.save_router_overrides(stored, catalog_digest(tmp_path / "catalog.yaml"))

    assert _run(app, "POST", "/settings/router/presets/fast/rename",
                headers={"authorization": "Bearer read"},
                json={"name": "cheap"}).status_code == 403
    assert _run(app, "POST", "/settings/router/presets/fast/rename", headers=auth,
                json={}).status_code == 400
    # Unknown source, taken target and an illegal name are all rejected.
    for name, source in (("cheap", "missing"), ("low", "fast"), ("Bad Name", "fast")):
        response = _run(app, "POST", f"/settings/router/presets/{source}/rename",
                        headers=auth, json={"name": name})
        assert response.status_code == 400, response.text
    assert store.router_overrides()["sections"] == stored
    assert store.renamed == []

    # A rename the runtime will not load is undone rather than left half-applied.
    app.state.wt_runtime = SimpleNamespace(reload=lambda: (_ for _ in ()).throw(
        RuntimeError("unknown provider: nope")))
    broken = _run(app, "POST", "/settings/router/presets/fast/rename", headers=auth,
                  json={"name": "cheap"})
    assert broken.status_code == 500
    assert "reload failed" in broken.json()["detail"]
    assert store.router_overrides()["sections"] == stored


def test_preset_rename_without_store_points_at_the_catalog_file(tmp_path):
    app = _app(tmp_path)
    response = _run(app, "POST", "/settings/router/presets/low/rename",
                    headers={"authorization": "Bearer admin"}, json={"name": "cheap"})
    assert response.status_code == 409
    assert "catalog.yaml" in response.json()["detail"]


def test_preset_rename_needs_live_overrides(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}

    # Only the shipped preset is visible and nothing is stored yet.
    store = _OverridesStore()
    app.state.wt_store = store
    response = _run(app, "POST", "/settings/router/presets/low/rename", headers=auth,
                    json={"name": "cheap"})
    assert response.status_code == 400
    assert "catalog.yaml" in response.json()["detail"]
    assert store.row is None

    # A stale row that only overrides a shipped preset cannot be promoted by a
    # rename: the shipped name is not an operator-created router.
    stale = _OverridesStore()
    stale.save_router_overrides(
        {"presets": {"low": {"max_cost": 1, "min_context": 0}}}, "0" * 64)
    app.state.wt_store = stale
    response = _run(app, "POST", "/settings/router/presets/low/rename",
                    headers=auth, json={"name": "cheap"})
    assert response.status_code == 400
    assert "catalog.yaml" in response.json()["detail"]
    # The migration compacted the stale edit and re-stamped the digest.
    assert stale.row[1] != "0" * 64
    assert stale.row[0] == {}


def test_preset_rename_migrates_a_custom_router_from_a_previous_catalog(tmp_path):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    stale = _OverridesStore()
    stale.save_router_overrides(
        {"presets": {"fast": {"max_cost": 1, "min_context": 0}}}, "0" * 64)
    app.state.wt_store = stale

    response = _run(app, "POST", "/settings/router/presets/fast/rename",
                    headers=auth, json={"name": "cheap"})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "preset": "cheap"}
    assert stale.row[1] != "0" * 64
    assert set(stale.row[0]["presets"]) == {"cheap"}
    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    assert {"low", "cheap"} <= set(overview["presets"])


def test_settings_save_failure_surfaces_reason(tmp_path, monkeypatch):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}

    class Failing:
        def __init__(self, path):
            self.path = path

        def update(self, payload):
            raise OSError("read-only file system")

    monkeypatch.setattr("worktracker.router_routes.RouterAdmin", Failing)
    response = _run(app, "PUT", "/settings/router/settings", headers=auth, json={
        "blocklist": ["fake/one"],
    })
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "could not save catalog" in detail
    assert "read-only" in detail


def test_unreadable_catalog_reports_reason(tmp_path, monkeypatch):
    app = _app(tmp_path)
    auth = {"authorization": "Bearer admin"}
    store = _OverridesStore()
    app.state.wt_store = store

    def unreadable(_path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("worktracker.router_admin.catalog_digest", unreadable)
    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"})
    # The overview still answers, showing the shipped defaults.
    assert overview.status_code == 200
    assert "low" in overview.json()["presets"]

    response = _run(app, "PUT", "/settings/router/settings", headers=auth, json={
        "blocklist": ["fake/one"],
    })
    assert response.status_code == 400
    assert "could not read catalog.yaml" in response.json()["detail"]
    assert store.router_overrides() is None


def test_modelsdev_catalog_and_prefill(tmp_path, monkeypatch):
    write_snapshot(tmp_path / "models_dev.json", {
        "acme": {
            "id": "acme", "name": "Acme", "npm": "@ai-sdk/openai-compatible",
            "api": "https://acme.example/v1", "env": ["ACME_API_KEY"],
            "models": {"acme/one": {"id": "acme/one", "name": "One"}},
        },
        "native": {
            "id": "native", "name": "Native", "npm": "@ai-sdk/anthropic",
            "api": "", "env": [], "models": {},
        },
    })
    app = _app(tmp_path)
    read = {"authorization": "Bearer read"}
    listed = _run(app, "GET", "/settings/router/catalog", headers=read)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["providers"]] == ["acme"]

    prefill = _run(app, "GET", "/settings/router/catalog/acme", headers=read)
    assert prefill.status_code == 200
    assert prefill.json()["api_key_env"] == "ACME_API_KEY"
    assert prefill.json()["models"][0]["id"] == "acme/one"

    native = _run(app, "GET", "/settings/router/catalog/native", headers=read)
    assert native.status_code == 400
    assert "OpenAI-compatible" in native.json()["detail"]


def test_modelsdev_catalog_fetches_when_snapshot_missing(tmp_path, monkeypatch):
    async def fake_fetch():
        return {
            "acme": {
                "id": "acme", "name": "Acme", "npm": "@ai-sdk/openai-compatible",
                "api": "https://acme.example/v1", "env": ["ACME_API_KEY"],
                "models": {"acme/one": {"id": "acme/one", "name": "One"}},
            },
        }

    monkeypatch.setattr("worktracker.router_routes._fetch_modelsdev", fake_fetch)
    app = _app(tmp_path)
    listed = _run(app, "GET", "/settings/router/catalog",
                  headers={"authorization": "Bearer read"})
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["providers"]] == ["acme"]
    assert (tmp_path / "models_dev.json").exists()


def test_router_admin_requires_configured_admin_for_writes(tmp_path):
    app = _app(tmp_path, admin="")
    app.state.wt_settings = Settings(database_url="")
    response = _run(app, "POST", "/settings/router/providers",
                    headers={"authorization": "Bearer anything"}, json={
                        "id": "new", "base_url": "https://new.example.com/v1"})
    assert response.status_code == 409
