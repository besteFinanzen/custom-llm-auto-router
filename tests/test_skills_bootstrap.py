"""Gateway helpers for the forced setup skill (no upstream calls)."""
from __future__ import annotations

import time
from types import SimpleNamespace

from starlette.requests import Request

from gateway import (
    _append_bootstrap,
    _bootstrap_key,
    _bootstrap_sources,
    _claim_bootstrap,
)
from worktracker import skills


def _request(host: str = "203.0.113.7") -> Request:
    return Request({"type": "http", "method": "POST", "path": "/v1/chat/completions",
                    "headers": [], "client": (host, 1234)})


def _runtime(text: str = "registry setup"):
    row = {"id": "router-setup", "version": "a" * 64, "content": text}
    store = SimpleNamespace(skill_bootstrap_active=lambda: row)
    return SimpleNamespace(worktracker=store, bootstrap_cache=None,
                           bootstrap_sent={},
                           wt_settings=SimpleNamespace(skills_bootstrap_throttle_s=60))


def test_bootstrap_sources_prefers_registry_and_caches():
    rt = _runtime("from the registry")
    assert _bootstrap_sources(rt) == ("router-setup", "a" * 64, "from the registry")
    rt.worktracker = SimpleNamespace(
        skill_bootstrap_active=lambda: {"id": "other", "version": "b", "content": "new"})
    assert _bootstrap_sources(rt)[0] == "router-setup"


def test_bootstrap_sources_falls_back_to_builtin():
    def broken():
        raise RuntimeError("database is down")

    rt = SimpleNamespace(worktracker=SimpleNamespace(skill_bootstrap_active=broken),
                         bootstrap_cache=None)
    skill_id, version, text = _bootstrap_sources(rt)
    assert skill_id == "router-setup"
    assert version == "builtin"
    assert text == skills.DEFAULT_BOOTSTRAP


def test_bootstrap_key_prefers_session_then_device_then_ip():
    request = _request()
    assert _bootstrap_key(request, {"session": "s1", "device": "d1"}) == "session:s1"
    assert _bootstrap_key(request, {"device": "d1"}) == "device:d1"
    assert _bootstrap_key(request, {}) == "ip:203.0.113.7"


def test_claim_bootstrap_is_throttled_per_key():
    rt = _runtime()
    request = _request()
    assert _claim_bootstrap(rt, request, {"session": "s1"}) is True
    assert _claim_bootstrap(rt, request, {"session": "s1"}) is False
    assert _claim_bootstrap(rt, request, {"session": "s2"}) is True
    rt.bootstrap_sent["session:s1"] = time.time() - 61
    assert _claim_bootstrap(rt, request, {"session": "s1"}) is True


def test_append_bootstrap_is_once_per_request():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    assert _append_bootstrap(body, "Router setup required: do this") is True
    assert body["messages"][-1]["role"] == "system"
    assert _append_bootstrap(body, "Router setup required: again") is False
    assert _append_bootstrap({"input": "not chat"}, "x") is False


def test_default_bootstrap_points_at_the_setup_skill():
    text = skills.render_bootstrap("", router_url="https://tracker.example.com")
    assert "worktracker-setup" in text
    assert "WakaTime" in text
    assert "post-commit" in text
