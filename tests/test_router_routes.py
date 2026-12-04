import asyncio

import httpx
import yaml
from fastapi import FastAPI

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
