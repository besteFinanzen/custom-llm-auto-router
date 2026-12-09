"""Router catalog edits persisted in PostgreSQL instead of catalog.yaml.

Container images mount ``/app`` read-only, so the admin UI stores presets,
policy, blocklist and model overrides in the tracker store. These tests check
that the gateway reapplies them on reload and that a new shipped catalog
supersedes them instead of inheriting stale values.
"""
from __future__ import annotations

import os
import pathlib

import pytest
import yaml

from gateway import Runtime
from tests.conftest import run
from worktracker.catalog_admin import catalog_digest
from worktracker.config import Settings
from worktracker.router_admin import RouterAdmin, RouterOverrides
from worktracker.store import TrackerStore


@pytest.fixture
def postgres_url():
    url = os.environ.get("TEST_ROUTER_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_ROUTER_DATABASE_URL to a disposable PostgreSQL database")
    yield url


@pytest.fixture
def store(postgres_url):
    db = TrackerStore(postgres_url, Settings(
        database_url=postgres_url, timezone="Europe/Berlin", admin_token="admin",
        editor_key="editor", hook_token="hook", read_token="read",
        redact_paths=False, presence_ttl_s=300))
    db.clear()
    db.save_router_overrides({}, "")
    yield db
    db.clear()
    db.close()


def _catalog(root: pathlib.Path, *, max_cost: float = 0.0) -> pathlib.Path:
    path = root / "catalog.yaml"
    path.write_text(yaml.safe_dump({
        "providers": {"fake": {"base_url": "https://api.example.com/v1"}},
        "presets": {"low": {"max_cost": max_cost, "min_context": 0}},
        "policy": {"max_failovers": 3},
        "models": [{"id": "fake/one", "provider": "fake", "upstream": "one",
                    "cost_in": 0.1, "cost_out": 0.2}],
    }), encoding="utf-8")
    return path


def test_saved_overrides_survive_a_process_restart(tmp_path, store, postgres_url, monkeypatch):
    path = _catalog(tmp_path)
    before = path.read_bytes()

    RouterOverrides(RouterAdmin(path), store).update({
        "presets": {"low": {"max_cost": 0, "min_context": 0},
                    "fast": {"max_cost": 1, "min_context": 0,
                             "candidates": ["fake/one"]}},
    })
    # The read-only catalog on disk is never rewritten.
    assert path.read_bytes() == before
    assert store.router_overrides()["base_digest"] == catalog_digest(path)

    # Startup connects the store after the initial base-catalog load. A fresh
    # Runtime must still expose the stored routers immediately, with no manual
    # reload or assignment of runtime.worktracker required.
    monkeypatch.setenv("ROUTER_DATABASE_URL", postgres_url)
    runtime = Runtime(tmp_path, tmp_path / "state", mode="all")
    try:
        assert "fast" in runtime.catalog.presets
        assert "fast" in runtime.model_index.presets
        assert runtime.models["fake/one"].provider == "fake"
    finally:
        run(runtime.client.aclose())
        runtime.worktracker.close()
        runtime.tracker.close()


def test_stored_edits_skipped_when_the_tracker_is_unreachable(tmp_path):
    _catalog(tmp_path)

    class Down:
        def router_overrides(self):
            raise RuntimeError("database is down")

    runtime = Runtime(tmp_path, tmp_path / "state", mode="all")
    try:
        runtime.worktracker = Down()
        runtime.reload()
        # Router keeps serving with the shipped catalog; the error is recorded.
        assert list(runtime.catalog.presets) == ["low"]
        assert runtime.worktracker_error and "database is down" in runtime.worktracker_error
    finally:
        run(runtime.client.aclose())


def test_new_shipped_catalog_keeps_custom_routers_and_resets_defaults(tmp_path, store):
    path = _catalog(tmp_path)
    RouterOverrides(RouterAdmin(path), store).update({
        "presets": {"low": {"max_cost": 0, "min_context": 0},
                    "fast": {"max_cost": 1, "min_context": 0}},
    })

    # A later release ships different defaults. The shipped preset takes the
    # new value, but a router the operator created must survive the deploy.
    _catalog(tmp_path, max_cost=2.5)
    assert store.router_overrides()["base_digest"] != catalog_digest(path)
    runtime = Runtime(tmp_path, tmp_path / "state", mode="all")
    try:
        runtime.worktracker = store
        runtime.reload()
        assert "fast" in runtime.catalog.presets
        assert runtime.catalog.presets["fast"]["max_cost"] == 1
        assert runtime.catalog.presets["low"]["max_cost"] == 2.5

        # The carried-forward edits were re-stamped with the new digest so the
        # dashboard and the runtime agree and the next load needs no migration.
        stored = store.router_overrides()
        assert stored["base_digest"] == catalog_digest(path)
        assert set(stored["sections"]["presets"]) == {"fast"}
    finally:
        run(runtime.client.aclose())


def test_stale_candidate_ids_follow_the_discovered_pool(tmp_path, store):
    path = _catalog(tmp_path)
    RouterOverrides(RouterAdmin(path), store).update({
        "presets": {"fast": {"max_cost": 0, "min_context": 0,
                             "candidates": ["fake/one"]}},
    })
    # A deploy renames the upstream to a provider-namespaced discovery id.
    path.write_text(yaml.safe_dump({
        "providers": {"fake": {"base_url": "https://api.example.com/v1"}},
        "presets": {"low": {"max_cost": 0, "min_context": 0}},
        "policy": {"max_failovers": 3},
        "models": [{"id": "fake/ns/one", "provider": "fake", "upstream": "ns/one"}],
    }), encoding="utf-8")
    runtime = Runtime(tmp_path, tmp_path / "state", mode="all")
    try:
        runtime.worktracker = store
        runtime.reload()
        # The pinned candidate is rewritten in memory to the model that now
        # serves that upstream, so the router stays usable.
        assert runtime.catalog.presets["fast"]["candidates"] == ["fake/ns/one"]
        assert runtime.model_index.resolve("fast")["kind"] == "preset"
    finally:
        run(runtime.client.aclose())


def test_provider_balance_cap_is_applied_to_the_runtime(tmp_path, store):
    """Raising the daily cap through the UI must reach the router's Provider."""
    path = _catalog(tmp_path)
    before = path.read_bytes()

    RouterOverrides(RouterAdmin(path), store).set_provider_balance(
        "fake", {"type": "budget", "daily_tokens": 200000000})
    assert path.read_bytes() == before

    runtime = Runtime(tmp_path, tmp_path / "state", mode="all")
    try:
        runtime.worktracker = store
        runtime.reload()
        provider = runtime.catalog.providers["fake"]
        assert provider.balance == {"type": "budget", "daily_tokens": 200000000}
        # The base_url came from the shipped file, not the stored patch.
        assert provider.base_url == "https://api.example.com/v1"
    finally:
        run(runtime.client.aclose())
