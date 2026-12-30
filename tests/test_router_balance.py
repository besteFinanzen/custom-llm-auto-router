"""Provider balance caps: validation, durable overrides and the admin route."""
from __future__ import annotations

import asyncio

import httpx
import pytest
import yaml
from fastapi import FastAPI

from worktracker.catalog_admin import CatalogAdminError, catalog_digest
from worktracker.config import Settings
from worktracker.router_admin import (
    RouterAdmin,
    RouterOverrides,
    validate_provider_balance,
)
from worktracker.router_routes import router as router_admin

CATALOG = {
    "providers": {
        "e_infra": {
            "base_url": "https://llm.example/v1",
            "api_key_env": "E_KEY",
            "discovery": {"default_context": 131072},
            "balance": {"type": "budget", "daily_tokens": 50000000},
        },
    },
    "presets": {"low": {"max_cost": 0, "min_context": 0}},
    "policy": {},
    "models": [{"id": "e_infra/one", "provider": "e_infra", "upstream": "one"}],
}


def _catalog(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text(yaml.safe_dump(CATALOG, sort_keys=False), encoding="utf-8")
    return path


class _Store:
    def __init__(self):
        self.row = None

    def router_overrides(self):
        return None if self.row is None else {"sections": dict(self.row[0]),
                                              "base_digest": self.row[1]}

    def save_router_overrides(self, sections, base_digest):
        self.row = (dict(sections), base_digest)


# ---- validation ------------------------------------------------------------

def test_balance_none_clears_cap():
    assert validate_provider_balance(None) == {"type": "none"}


def test_budget_keeps_only_its_own_fields():
    result = validate_provider_balance({
        "type": "Budget", "daily_tokens": "120000000", "daily_cost_usd": "2.5",
        "daily_requests": 9, "hourly_requests": 7, "junk": 1,
    })
    assert result == {"type": "budget", "daily_tokens": 120000000, "daily_cost_usd": 2.5}


def test_rate_only_uses_integer_requests():
    assert validate_provider_balance(
        {"type": "rate_only", "daily_requests": "50.7"}) == {
        "type": "rate_only", "daily_requests": 50}


def test_rate_only_keeps_hourly_request_cap():
    result = validate_provider_balance({
        "type": "rate_only", "daily_requests": "800", "hourly_requests": "400",
        "daily_tokens": 1,
    })
    assert result == {"type": "rate_only", "daily_requests": 800, "hourly_requests": 400}


def test_rate_only_rejects_negative_hourly_cap():
    with pytest.raises(CatalogAdminError):
        validate_provider_balance(
            {"type": "rate_only", "hourly_requests": -1})


@pytest.mark.parametrize("value", [
    "budget",
    {"type": "unknown"},
    {"type": "budget", "daily_tokens": -1},
    {"type": "budget", "daily_tokens": "lots"},
])
def test_invalid_balance_rejected(value):
    with pytest.raises(CatalogAdminError):
        validate_provider_balance(value)


# ---- durable override layer ------------------------------------------------

def test_set_and_clear_balance_merges_without_touching_catalog(tmp_path):
    path = _catalog(tmp_path)
    before = path.read_bytes()
    store = _Store()
    admin = RouterOverrides(RouterAdmin(path), store)

    saved = admin.set_provider_balance("e_infra", {"type": "budget", "daily_tokens": 200000000})
    assert saved == {"type": "budget", "daily_tokens": 200000000}
    assert path.read_bytes() == before  # image ships the catalog read-only
    stored = store.router_overrides()
    assert stored["sections"]["providers"]["e_infra"]["balance"]["daily_tokens"] == 200000000
    assert stored["base_digest"] == catalog_digest(path)

    applied = admin.applied()
    provider = applied["providers"]["e_infra"]
    assert provider["balance"]["daily_tokens"] == 200000000
    # Non-overridden provider fields survive the merge.
    assert provider["base_url"] == "https://llm.example/v1"
    assert provider["api_key_env"] == "E_KEY"
    assert provider["discovery"] == {"default_context": 131072}

    admin.clear_provider_balance("e_infra")
    assert "providers" not in (store.router_overrides()["sections"] or {})
    assert admin.applied()["providers"]["e_infra"]["balance"]["daily_tokens"] == 50000000


def test_balance_override_survives_a_catalog_change(tmp_path):
    path = _catalog(tmp_path)
    store = _Store()
    admin = RouterOverrides(RouterAdmin(path), store)
    store.save_router_overrides(
        {"providers": {"e_infra": {"balance": {"type": "none"}}}}, "stale-digest")
    # A deploy shipped a new catalog, but a balance cap is operator config, not
    # a catalog default: it must keep applying and be re-stamped.
    assert admin.applied()["providers"]["e_infra"]["balance"]["type"] == "none"
    assert store.router_overrides()["base_digest"] == catalog_digest(path)
    assert store.router_overrides()["sections"] == {
        "providers": {"e_infra": {"balance": {"type": "none"}}}}


def test_update_merges_provider_balance_section(tmp_path):
    path = _catalog(tmp_path)
    admin = RouterOverrides(RouterAdmin(path), _Store())
    result = admin.update({"providers": {"e_infra": {"balance": {"type": "none"}}}})
    assert result["presets"]["low"]["max_cost"] == 0
    assert admin.applied()["providers"]["e_infra"]["balance"] == {"type": "none"}


# ---- admin route -----------------------------------------------------------

def _app(tmp_path):
    app = FastAPI()
    app.include_router(router_admin)
    app.state.wt_config_dir = tmp_path
    app.state.wt_app_mode = "all"
    app.state.wt_settings = Settings(database_url="", admin_token="admin", read_token="read")
    return app


def _run(app, method, path, **kwargs):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tracker") as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(go())


def test_route_saves_balance_as_durable_override(tmp_path):
    _catalog(tmp_path)
    app = _app(tmp_path)
    app.state.wt_store = store = _Store()
    auth = {"authorization": "Bearer admin"}
    before = (tmp_path / "catalog.yaml").read_bytes()

    saved = _run(app, "PUT", "/settings/router/providers/e_infra/balance", headers=auth,
                 json={"balance": {"type": "budget", "daily_tokens": 200000000}})
    assert saved.status_code == 200
    assert saved.json()["balance"] == {"type": "budget", "daily_tokens": 200000000}
    assert (tmp_path / "catalog.yaml").read_bytes() == before
    assert store.row[0]["providers"]["e_infra"]["balance"]["daily_tokens"] == 200000000

    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    shown = {item["id"]: item for item in overview["providers"]}["e_infra"]
    assert shown["balance"]["daily_tokens"] == 200000000

    cleared = _run(app, "DELETE", "/settings/router/providers/e_infra/balance", headers=auth)
    assert cleared.status_code == 200
    overview = _run(app, "GET", "/settings/router",
                    headers={"authorization": "Bearer read"}).json()
    shown = {item["id"]: item for item in overview["providers"]}["e_infra"]
    assert shown["balance"]["daily_tokens"] == 50000000


def test_route_rejects_unknown_provider_and_bad_balance(tmp_path):
    _catalog(tmp_path)
    app = _app(tmp_path)
    app.state.wt_store = _Store()
    auth = {"authorization": "Bearer admin"}
    missing = _run(app, "PUT", "/settings/router/providers/nope/balance", headers=auth,
                   json={"balance": {"type": "none"}})
    assert missing.status_code == 404
    bad = _run(app, "PUT", "/settings/router/providers/e_infra/balance", headers=auth,
               json={"balance": {"type": "bogus"}})
    assert bad.status_code == 400
