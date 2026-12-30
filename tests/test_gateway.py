"""End-to-end gateway behaviour against a scriptable stub upstream."""
from __future__ import annotations

import asyncio
import datetime
import json
import time
from types import SimpleNamespace

from state import State
from tests.conftest import build_client, run, write_catalog

BODY = {"model": "high", "messages": [{"role": "user", "content": "hi"}]}


def stream(client, body):
    async def go():
        async with client.stream("POST", "/v1/chat/completions", json=body) as r:
            raw = b"".join([chunk async for chunk in r.aiter_bytes()])
            return r.status_code, raw
    return run(go())


def test_routes_ranked_model(client, stub):
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from strong"
    assert stub.httpd.state["received"][0]["model"] == "strong"


def test_429_fails_over_and_cools_down(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "429"
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"
    log = (tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()
    rec = json.loads(log[-1])
    assert rec["chosen"] == "fake/mid"
    assert rec["tried"] and rec["tried"][0]["status"] == 429

    # strong is cooling down: next request goes straight to mid
    r2 = run(client.post("/v1/chat/completions", json=BODY))
    assert r2.json()["choices"][0]["message"]["content"] == "hello from mid"
    assert [b["model"] for b in stub.httpd.state["received"]] == ["strong", "mid", "mid"]


def test_parallel_throttle_retries_without_poisoning_failure_state(client, stub, tmp_path):
    """A slot-based 429 must queue/retry, not start a 15-minute cooldown."""
    stub.httpd.state["behavior"]["strong"] = "parallel_429"
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"
    # The same model is retried twice (while its slot frees) before failover.
    assert [b["model"] for b in stub.httpd.state["received"]] == [
        "strong", "strong", "strong", "mid"]

    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state.get("failures", {}).get("models", {}) == {}
    assert state.get("failures", {}).get("providers", {}) == {}
    # Retry-After says 18000s; a parallel slot is transient, so the cooldown
    # must stay short instead of excluding the model for 15 minutes.
    assert 0 < state["cooldowns"]["fake/strong"] - time.time() <= 2.5

    gate = client._transport.app.state.wt_runtime.provider_gate("fake")
    assert gate.limit == 4
    assert gate.inflight == 0


def test_preset_all_throttled_returns_concurrency_429(client, stub):
    """If every preset candidate is slot-throttled, say so instead of 503."""
    for upstream in ("strong", "mid", "cheap"):
        stub.httpd.state["behavior"][upstream] = "parallel_429"
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 429
    assert r.headers["retry-after"] == "2"
    error = r.json()["error"]
    assert error["type"] == "concurrency_error"
    assert error["code"] == "concurrency_limited"
    assert error["limit"] == 4
    assert "too many concurrent connections" in error["message"]
    assert "another model once the short cooldown expires" not in error["message"]
    assert "skips it on the next attempt" in error["message"]


def test_provider_gate_queues_past_learned_limit():
    from gateway import ProviderGate

    async def go():
        gate = ProviderGate()
        await gate.set_limit(2)
        active = 0
        peak = 0

        async def worker():
            nonlocal active, peak
            token = await gate.acquire()
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            await gate.release(token)

        await asyncio.gather(*(worker() for _ in range(5)))
        return peak, gate.inflight

    peak, inflight = run(go())
    assert peak == 2
    assert inflight == 0


def test_provider_gate_try_acquire_never_queues():
    from gateway import ProviderGate

    async def go():
        gate = ProviderGate()
        await gate.set_limit(1)
        first = await gate.try_acquire()
        second = await gate.try_acquire()
        await gate.release(first)
        third = await gate.try_acquire()
        await gate.release(third)
        return first, second, third, gate.inflight

    first, second, third, inflight = run(go())
    assert first is not None
    assert second is None  # saturated: explicit routes must skip, not wait
    assert third is not None
    assert inflight == 0


def test_explicit_model_skips_saturated_provider(tmp_path, stub, monkeypatch):
    """A canonical request must fail over instead of retrying a busy slot."""
    c = _canonical_client(tmp_path, stub, monkeypatch)
    stub.httpd.state["behavior"]["a/flash"] = "parallel_429"
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "flash",
                             "messages": [{"role": "user", "content": "hi"}]}))
    finally:
        run(c.aclose())

    assert r.status_code == 200
    assert r.headers["x-router-model"] == "pb/flash"
    # One attempt on the saturated member, then straight to the next provider.
    assert [b["model"] for b in stub.httpd.state["received"]] == ["a/flash", "b/flash"]
    rec = json.loads((tmp_path / "state" / "decisions.jsonl")
                     .read_text().strip().splitlines()[-1])
    assert rec["tried"][0]["parallel"] is True
    assert rec["tried"][0]["limit"] == 4


def test_explicit_model_concurrency_limit_returns_clear_429(tmp_path, stub, monkeypatch):
    """A pinned alias with no alternative reports the slot limit, not a 503."""
    c = _canonical_client(tmp_path, stub, monkeypatch)
    stub.httpd.state["behavior"]["a/flash"] = "parallel_429"
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "pa/flash",
                             "messages": [{"role": "user", "content": "hi"}]}))
    finally:
        run(c.aclose())

    assert r.status_code == 429
    assert r.headers["retry-after"] == "2"
    error = r.json()["error"]
    assert error["code"] == "concurrency_limited"
    assert error["model"] == "pa/flash"
    assert error["limit"] == 4
    assert "too many concurrent connections" in error["message"]
    assert "omit the explicit model" not in error["message"]
    assert "route through a preset" in error["message"]
    # No retries: an explicitly requested model is skipped immediately.
    assert [b["model"] for b in stub.httpd.state["received"]] == ["a/flash"]

    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["cooldown_reasons"]["pa/flash"] == "too many concurrent connections"


def test_concurrency_cooldown_is_visible_in_routing_rejections(tmp_path, stub, monkeypatch):
    c = _canonical_client(tmp_path, stub, monkeypatch)
    stub.httpd.state["behavior"]["a/flash"] = "parallel_429"
    try:
        run(c.post("/v1/chat/completions",
                   json={"model": "pa/flash",
                         "messages": [{"role": "user", "content": "hi"}]}))
        r = run(c.post("/v1/chat/completions",
                       json={"model": "pa/flash",
                             "messages": [{"role": "user", "content": "hi"}]}))
    finally:
        run(c.aclose())

    assert r.status_code == 503
    assert "too many concurrent connections" in r.json()["error"]["message"]


def test_aux_kind_forces_low_preset(client, stub):
    r = run(client.post("/v1/chat/completions", json=BODY, headers={"x-oc-kind": "title"}))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from cheap"
    assert stub.httpd.state["received"][0]["model"] == "cheap"


def test_explicit_preset_and_router_prefix(client, stub):
    run(client.post("/v1/chat/completions", json={**BODY, "model": "low"}))
    run(client.post("/v1/chat/completions", json={**BODY, "model": "router/low"}))
    assert [b["model"] for b in stub.httpd.state["received"]] == ["cheap", "cheap"]


def test_unknown_model_404(client):
    r = run(client.post("/v1/chat/completions", json={**BODY, "model": "nope"}))
    assert r.status_code == 404


def test_direct_passthrough(client, stub):
    r = run(client.post("/v1/chat/completions", json={**BODY, "model": "direct/fake/mid"}))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"


def test_streaming_passthrough(client, stub):
    stub.httpd.state["behavior"]["strong"] = "sse"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200
    assert b"data: [DONE]" in raw


def _data_events(raw: bytes) -> list[dict]:
    out = []
    for line in raw.decode().splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            out.append(json.loads(line[6:]))
    return out


def test_streaming_finish_reason_moved_to_end(client, stub):
    stub.httpd.state["behavior"]["strong"] = "sse_after_finish"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200
    assert raw.rstrip().endswith(b"data: [DONE]")

    evs = _data_events(raw)
    finished = [e for e in evs
                if any(c.get("finish_reason") is not None for c in e.get("choices") or [])]
    assert len(finished) == 1
    assert finished[0] is evs[-1]
    assert finished[0]["choices"] == [
        {"index": 0, "delta": {}, "finish_reason": "tool_calls"}]

    # Every chunk before the synthetic finale has a null finish_reason.
    assert all(c.get("finish_reason") is None
               for e in evs[:-1] for c in e.get("choices") or [])

    # Deltas that arrived after the original finish_reason still reach the client.
    deltas = [c.get("delta") or {} for e in evs for c in e.get("choices") or []]
    assert {"content": "late"} in deltas
    assert {"reasoning_content": "thinking"} in deltas
    assert any("tool_calls" in d for d in deltas)
    assert any(e.get("usage") for e in evs)


def test_budget_exhausted_no_candidates(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    today = datetime.date.today().isoformat()
    write_catalog(tmp_path, stub.base_url, extra_state={
        "cooldowns": {},
        "usage": {today: {"fake2": {"in": 5000, "out": 0, "reqs": 5}}},
        "balances": {},
    })
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json={**BODY, "model": "low"}))
    finally:
        run(c.aclose())
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "no_candidates"
    # The message must name the real reason instead of a generic "over budget".
    assert "daily token budget reached" in r.json()["error"]["message"]
    assert "fake2/cheap" in r.json()["error"]["message"]


def test_403_fails_over_and_cools_down(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "403"
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"
    log = (tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()
    rec = json.loads(log[-1])
    assert rec["chosen"] == "fake/mid"
    assert rec["tried"] and rec["tried"][0]["status"] == 403

    # strong is cooling down: next request goes straight to mid
    r2 = run(client.post("/v1/chat/completions", json=BODY))
    assert r2.json()["choices"][0]["message"]["content"] == "hello from mid"
    assert [b["model"] for b in stub.httpd.state["received"]] == ["strong", "mid", "mid"]


def test_consecutive_failures_exclude_model(tmp_path):
    """After model_threshold consecutive failures the model is excluded."""
    from state import State

    st = State(tmp_path / "state2")
    thresholds = {"enabled": True, "model_threshold": 2, "provider_threshold": 99,
                  "model_window_seconds": 0, "provider_window_seconds": 0,
                  "backoff_base_seconds": 60, "backoff_multiplier": 2.0,
                  "backoff_max_seconds": 900}
    assert not st.is_model_failed("fake/strong", thresholds)
    assert not st.is_provider_failed("fake", thresholds)

    run(st.record_model_failure("fake/strong", "fake", "forbidden", 403))
    run(st.record_model_failure("fake/strong", "fake", "forbidden", 403))
    assert st.is_model_failed("fake/strong", thresholds)

    # success resets the counters -> not failed anymore
    run(st.record_success("fake/strong", "fake"))
    assert not st.is_model_failed("fake/strong", thresholds)


def test_success_resets_failure_counter(tmp_path):
    """A successful response resets the consecutive-failure counter (used by the gateway)."""
    from state import State

    st = State(tmp_path / "state2")
    thresholds = {"enabled": True, "model_threshold": 1, "provider_threshold": 1,
                  "model_window_seconds": 0, "provider_window_seconds": 0,
                  "backoff_base_seconds": 60, "backoff_multiplier": 2.0,
                  "backoff_max_seconds": 900}

    run(st.record_model_failure("fake/strong", "fake", "forbidden", 403))
    run(st.record_provider_failure("fake", "forbidden", 403))
    assert st.is_model_failed("fake/strong", thresholds)
    assert st.is_provider_failed("fake", thresholds)

    run(st.record_success("fake/strong", "fake"))
    assert not st.is_model_failed("fake/strong", thresholds)
    assert not st.is_provider_failed("fake", thresholds)


def test_all_upstreams_fail(client, stub):
    stub.httpd.state["behavior"].update({"strong": "err", "mid": "err", "cheap": "err"})
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 503
    assert len(stub.httpd.state["received"]) == 3  # one try each, then give up


def test_provider_failures_counted_once(client, stub, tmp_path):
    """A failed attempt bumps the provider counter exactly once, not twice."""
    stub.httpd.state["behavior"].update({"strong": "err", "mid": "err", "cheap": "err"})
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 503
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["failures"]["models"]["fake/strong"]["count"] == 1
    assert state["failures"]["models"]["fake/mid"]["count"] == 1
    assert state["failures"]["providers"]["fake"]["count"] == 2
    assert state["failures"]["providers"]["fake2"]["count"] == 1


def test_failed_provider_skipped_without_trying(tmp_path, stub, monkeypatch):
    """An excluded provider is rejected up front and does not eat max_failovers."""
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url, extra_state={
        "failures": {"models": {}, "providers": {
            "fake": {"count": 5, "first_failure": 9e12,
                     "last_failure": 9e12, "status": 403}}},
    })
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json={**BODY, "model": "high"}))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from cheap"
    assert [b["model"] for b in stub.httpd.state["received"]] == ["cheap"]
    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    assert {x["id"] for x in rec["rejected"]} >= {"fake/strong", "fake/mid"}
    assert rec["tried"] == []


def test_failure_window_forgives_stale_failures(tmp_path):
    st = State(tmp_path / "state3")
    thresholds = {"enabled": True, "model_threshold": 1, "provider_threshold": 99,
                  "model_window_seconds": 10, "provider_window_seconds": 0}
    run(st.record_model_failure("fake/strong", "fake", "forbidden", 403))
    assert st.is_model_failed("fake/strong", thresholds)
    entry = st.data["failures"]["models"]["fake/strong"]
    entry["first_failure"] = time.time() - 30
    entry["last_failure"] = time.time() - 11
    assert not st.is_model_failed("fake/strong", thresholds)
    # stale entry is dropped so the next failure starts a fresh count
    assert "fake/strong" not in st.data["failures"]["models"]


def test_reset_failures_endpoint(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url, extra_state={
        "cooldowns": {"fake/strong": 9e12},
        "failures": {
            "models": {"fake/strong": {"count": 3, "first_failure": 1,
                                       "last_failure": 1, "status": 403}},
            "providers": {"fake": {"count": 5, "first_failure": 1,
                                   "last_failure": 1, "status": 403}},
        },
        "backoff": {"fake/strong": {"until": 9e12, "base": 60,
                                    "mult": 2.0, "ts": 1}},
    })
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/reset-failures"))
        assert r.status_code == 200
        assert r.json()["cleared"] == {"models": 1, "providers": 1,
                                       "backoff": 1, "cooldowns": 1}
        status = run(c.get("/v1/status")).json()
        assert status["failures"] == {"models": {}, "providers": {}}
        assert status["cooldowns"] == {}
    finally:
        run(c.aclose())
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["backoff"] == {}


CANONICAL_CATALOG = """
policy:
  aux_kinds: [title, compaction, generate]
  aux_preset: low
  cooldown_seconds: 5
  cooldown_max_seconds: 5
  balance_cache_seconds: 60
  request_timeout_seconds: 5
  max_failovers: 2
  canonical_fallback_preset: medium
providers:
  pa:
    base_url: PLACEHOLDER
    api_key_env: PA_KEY
  pb:
    base_url: PLACEHOLDER
    api_key_env: PB_KEY
presets:
  low:
    max_cost: 0.0
    min_context: 0
    require_tools: false
    weights: {aa_intelligence: 1}
  medium:
    max_cost: 10.0
    min_context: 0
    require_tools: false
    weights: {aa_intelligence: 1}
models:
  - {id: pa/flash, provider: pa, upstream: a/flash, cost_in: 1, cost_out: 1, seed_rank: 50, context: 200000, tools: true}
  - {id: pb/flash, provider: pb, upstream: b/flash, cost_in: 2, cost_out: 2, seed_rank: 40, context: 200000, tools: true}
  - {id: pa/safe,  provider: pa, upstream: safe,    cost_in: 3, cost_out: 3, seed_rank: 30, context: 200000, tools: true}
"""


def _canonical_client(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("PA_KEY", "k1")
    monkeypatch.setenv("PB_KEY", "k2")
    (tmp_path / "catalog.yaml").write_text(
        CANONICAL_CATALOG.replace("PLACEHOLDER", stub.base_url))
    (tmp_path / ".env").write_text("")
    return build_client(tmp_path)


def test_canonical_routes_across_providers_cheapest_first(tmp_path, stub, monkeypatch):
    c = _canonical_client(tmp_path, stub, monkeypatch)
    stub.httpd.state["behavior"]["a/flash"] = "429"
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "flash", "messages": [{"role": "user", "content": "hi"}]}))
    finally:
        run(c.aclose())

    assert r.status_code == 200
    assert r.headers["x-router-model"] == "pb/flash"
    assert [b["model"] for b in stub.httpd.state["received"]] == ["a/flash", "b/flash"]
    rec = json.loads((tmp_path / "state" / "decisions.jsonl")
                     .read_text().strip().splitlines()[-1])
    assert rec["route_kind"] == "canonical"
    assert rec["requested_model"] == "flash"
    assert rec["canonical_model"] == "flash"
    assert rec["chosen"] == "pb/flash"
    assert rec["tried"][0]["id"] == "pa/flash"


def test_canonical_group_exhausted_falls_back_to_preset(tmp_path, stub, monkeypatch):
    c = _canonical_client(tmp_path, stub, monkeypatch)
    stub.httpd.state["behavior"].update({"a/flash": "err", "b/flash": "err"})
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "flash", "messages": [{"role": "user", "content": "hi"}]}))
    finally:
        run(c.aclose())

    assert r.status_code == 200
    assert r.headers["x-router-model"] == "pa/safe"
    assert [b["model"] for b in stub.httpd.state["received"]] == ["a/flash", "b/flash", "safe"]
    rec = json.loads((tmp_path / "state" / "decisions.jsonl")
                     .read_text().strip().splitlines()[-1])
    assert rec["route_kind"] == "canonical"
    assert [item["id"] for item in rec["tried"]] == ["pa/flash", "pb/flash"]
    assert rec["chosen"] == "pa/safe"


def test_provider_alias_never_falls_back_across_providers(tmp_path, stub, monkeypatch):
    c = _canonical_client(tmp_path, stub, monkeypatch)
    stub.httpd.state["behavior"]["a/flash"] = "429"
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "pa/flash",
                             "messages": [{"role": "user", "content": "hi"}]}))
    finally:
        run(c.aclose())

    assert r.status_code == 503
    assert [b["model"] for b in stub.httpd.state["received"]] == ["a/flash"]
    rec = json.loads((tmp_path / "state" / "decisions.jsonl")
                     .read_text().strip().splitlines()[-1])
    assert rec["route_kind"] == "alias"
    assert rec["requested_model"] == "pa/flash"
    assert rec["canonical_model"] == "flash"


def test_models_expose_canonical_and_provider_alias(tmp_path, stub, monkeypatch):
    c = _canonical_client(tmp_path, stub, monkeypatch)
    try:
        r = run(c.get("/v1/models"))
    finally:
        run(c.aclose())

    assert r.status_code == 200
    data = r.json()["data"]
    ids = [entry["id"] for entry in data]
    assert len(ids) == len(set(ids))
    assert ids.index("medium") < ids.index("flash") <= ids.index("pa/flash")
    by_id = {entry["id"]: entry for entry in data}
    canonical = by_id["flash"]["router"]
    assert canonical["kind"] == "canonical"
    assert canonical["canonical"] == "flash"
    assert canonical["provider"] == "pa"
    assert canonical["upstream"] == "a/flash"
    assert canonical["blended_cost"] == 1.0
    alias = by_id["pa/flash"]["router"]
    assert alias["kind"] == "alias"
    assert alias["canonical"] == "flash"
    assert alias["provider"] == "pa"


def test_unknown_model_404_lists_route_examples(client):
    r = run(client.post("/v1/chat/completions", json={**BODY, "model": "nope"}))
    assert r.status_code == 404
    message = r.json()["error"]["message"]
    assert "canonical id" in message
    assert "alias" in message
    assert "direct/<provider>/<upstream>" in message


def test_v1_fails_closed_without_configured_auth(tmp_path, stub, monkeypatch):
    for key in ("ROUTER_API_KEY", "ROUTER_API_KEYS", "TRACKER_ADMIN_TOKEN",
                "TRACKER_EDITOR_KEY", "TRACKER_HOOK_TOKEN", "TRACKER_READ_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ROUTER_ALLOW_OPEN", "0")
    write_catalog(tmp_path, stub.base_url)
    c = build_client(tmp_path)
    try:
        r = run(c.get("/v1/models"))
    finally:
        run(c.aclose())
    assert r.status_code == 401
    assert "not configured" in r.json()["detail"]


class _BootstrapRuntime:
    """Just enough of Runtime for bootstrap_models(), with no store or network."""

    def __init__(self, state_dir, models=None, discovery=None):
        self.models = dict(models or {})
        self.catalog = SimpleNamespace(policy={"discovery": discovery or {"enabled": True}})
        self.state = SimpleNamespace(path=state_dir)
        self.reloads = 0
        self.bootstrap_error = None

    def reload(self):
        self.reloads += 1


def test_bootstrap_models_fills_an_empty_pool(monkeypatch, tmp_path):
    import gateway

    seen = []
    monkeypatch.setattr(gateway, "sync_discovered",
                        lambda catalog, state, client: seen.append(state))
    rt = _BootstrapRuntime(tmp_path)
    assert gateway.Runtime.bootstrap_models(rt)["status"] == "ok"
    assert seen == [tmp_path]
    assert rt.reloads == 1


def test_bootstrap_models_skips_a_loaded_pool_or_disabled_discovery(monkeypatch, tmp_path):
    import gateway

    monkeypatch.setattr(gateway, "sync_discovered",
                        lambda *args: (_ for _ in ()).throw(AssertionError("must not run")))
    loaded = _BootstrapRuntime(tmp_path, models={"fake/one": {"upstream": "one"}})
    assert gateway.Runtime.bootstrap_models(loaded)["status"] == "skipped"
    off = _BootstrapRuntime(tmp_path, discovery={"enabled": False})
    assert gateway.Runtime.bootstrap_models(off)["status"] == "skipped"
    assert loaded.reloads == off.reloads == 0


def test_bootstrap_models_survives_a_discovery_failure(monkeypatch, tmp_path):
    import gateway

    def boom(*_args):
        raise OSError("no route to host")

    monkeypatch.setattr(gateway, "sync_discovered", boom)
    rt = _BootstrapRuntime(tmp_path)
    result = gateway.Runtime.bootstrap_models(rt)
    assert result["status"] == "error"
    assert "no route to host" in rt.bootstrap_error
    # The gateway keeps starting; the daily refresh retries.
    assert rt.reloads == 0


EFFORT_CATALOG = """
policy:
  aux_preset: low
  request_timeout_seconds: 5
providers:
  fake:
    base_url: PLACEHOLDER
    api_key_env: FAKE_KEY
presets:
  high:
    max_cost: 10.0
    min_context: 0
    require_tools: false
    effort: xhigh
    weights: {aa_intelligence: 1}
models:
  - {id: fake/strong, provider: fake, upstream: strong, cost_in: 1, cost_out: 1,
     seed_rank: 50, context: 200000, tools: true, efforts: [low, medium]}
"""


def _effort_runtime(effort: str | None = None):
    preset = {"max_cost": 0.0}
    if effort:
        preset["effort"] = effort
    return SimpleNamespace(
        catalog=SimpleNamespace(presets={"team": preset}),
        ranks=SimpleNamespace(components=lambda _model_id: {}),
    )


def _effort_model(efforts=None) -> object:
    from catalog import Model

    cfg = {"id": "fake/strong", "provider": "fake", "upstream": "strong"}
    if efforts is not None:
        cfg["efforts"] = efforts
    return Model(cfg)


def test_apply_effort_uses_nearest_supported_level():
    from gateway import _apply_effort

    body = {}
    _apply_effort(_effort_runtime("xhigh"), _effort_model(["low", "high"]),
                  body, {"preset": "team"})
    assert body["reasoning_effort"] == "high"


def test_apply_effort_prefers_a_client_variant_over_the_preset_default():
    from gateway import _apply_effort

    # OpenCode sends the selected variant as `reasoning_effort`; the preset
    # effort is only its default, and the level is still clamped to support.
    body = {"reasoning_effort": "low"}
    _apply_effort(_effort_runtime("xhigh"), _effort_model(["low", "medium"]),
                  body, {"preset": "team"})
    assert body["reasoning_effort"] == "low"
    body = {"reasoning_effort": "xhigh"}
    _apply_effort(_effort_runtime("low"), _effort_model(["low", "medium"]),
                  body, {"preset": "team"})
    assert body["reasoning_effort"] == "medium"
    # An explicit model request keeps its own level, unclamped.
    body = {"reasoning_effort": "minimal"}
    _apply_effort(_effort_runtime("xhigh"), _effort_model(["low"]), body,
                  {"preset": "canonical"})
    assert body["reasoning_effort"] == "minimal"


def test_apply_effort_resolves_a_client_level_without_a_preset_setting():
    from gateway import _apply_effort

    # A client variant still gets the nearest level the routed model accepts.
    body = {"reasoning_effort": "low"}
    _apply_effort(_effort_runtime(), _effort_model(["medium"]), body,
                  {"preset": "team"})
    assert body["reasoning_effort"] == "medium"
    # Non-preset routes never inherit some preset's effort.
    body = {"reasoning_effort": "low"}
    _apply_effort(_effort_runtime("high"), _effort_model(["medium"]), body,
                  {"preset": "canonical"})
    assert body["reasoning_effort"] == "low"


def test_apply_effort_removes_the_parameter_from_non_reasoning_models():
    from gateway import _apply_effort

    body = {"reasoning_effort": "low"}
    _apply_effort(_effort_runtime("high"), _effort_model([]), body,
                  {"preset": "team"})
    assert "reasoning_effort" not in body


def test_apply_effort_sends_the_level_to_models_with_unknown_support():
    from gateway import _apply_effort

    body = {}
    _apply_effort(_effort_runtime("high"), _effort_model(), body,
                  {"preset": "team"})
    assert body["reasoning_effort"] == "high"


def test_client_variant_overrides_the_preset_effort(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    (tmp_path / "catalog.yaml").write_text(
        EFFORT_CATALOG.replace("PLACEHOLDER", stub.base_url))
    (tmp_path / ".env").write_text("")
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json={
            "model": "high",
            "reasoning_effort": "minimal",
            "messages": [{"role": "user", "content": "hi"}],
        }))
        # Without a client variant the preset's own effort still applies.
        r2 = run(c.post("/v1/chat/completions", json={
            "model": "high",
            "messages": [{"role": "user", "content": "hi"}],
        }))
    finally:
        run(c.aclose())

    assert r.status_code == 200 and r2.status_code == 200
    received = stub.httpd.state["received"]
    assert received[0]["model"] == "strong"
    # The client asked for minimal; only low/medium are advertised.
    assert received[0]["reasoning_effort"] == "low"
    # The preset's xhigh maps to the nearest advertised level.
    assert received[1]["reasoning_effort"] == "medium"


def test_bearer_comparison_handles_non_ascii_tokens(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    monkeypatch.setenv("TRACKER_READ_TOKEN", "wörg")
    write_catalog(tmp_path, stub.base_url)
    c = build_client(tmp_path)
    try:
        # A non-ASCII bearer used to raise TypeError inside compare_digest (500).
        # Send latin-1 bytes: HTTP headers are byte strings, not UTF-8.
        wrong = run(c.get("/v1/status",
                          headers={b"authorization": b"Bearer w\xf6rg!"}))
        assert wrong.status_code == 401
        good = run(c.get("/v1/status",
                         headers={b"authorization": b"Bearer w\xf6rg"}))
        assert good.status_code == 200
    finally:
        run(c.aclose())


def test_token_shared_by_tracker_and_router_keeps_its_tracker_scope(monkeypatch):
    import gateway
    from worktracker.config import Settings

    monkeypatch.setenv("TRACKER_ADMIN_TOKEN", "shared")
    monkeypatch.setenv("ROUTER_API_KEY", "shared")
    scopes = gateway._env_token_scopes(Settings.from_env())
    # Router keys must not overwrite admin/read/hook rights for the same token.
    assert scopes["shared"] == "admin"


def test_clamp_output_caps_fitted_reserve_on_upstream_body():
    from gateway import _clamp_output

    body = {"messages": [], "max_tokens": 32000, "max_completion_tokens": 32000}
    rec = {"context": {"clamped": True, "output_reserve": 22197}}
    _clamp_output(body, rec)
    assert body["max_tokens"] == 22197
    assert body["max_completion_tokens"] == 22197
    assert rec["to_upstream"] == {"max_tokens": 22197, "max_completion_tokens": 22197}


def test_clamp_output_leaves_unclamped_or_smaller_requests_alone():
    from gateway import _clamp_output

    body = {"messages": [], "max_tokens": 32000}
    _clamp_output(body, {"context": {"output_reserve": 30000}})  # not clamped
    assert body["max_tokens"] == 32000
    _clamp_output(body, {})  # no context recorded (direct/canonical route)
    assert body["max_tokens"] == 32000
    _clamp_output(body, {"context": {"clamped": True, "output_reserve": 0}})
    assert body["max_tokens"] == 32000
    body = {"messages": [], "max_completion_tokens": 1000}
    _clamp_output(body, {"context": {"clamped": True, "output_reserve": 2000}})
    assert body["max_completion_tokens"] == 1000  # already under the cap


FIT_CATALOG = """
policy:
  aux_kinds: [title, compaction, generate]
  aux_preset: low
  cooldown_seconds: 5
  cooldown_max_seconds: 5
  balance_cache_seconds: 60
  request_timeout_seconds: 5
  max_failovers: 2
providers:
  fake:
    base_url: PLACEHOLDER
    api_key_env: FAKE_KEY
presets:
  low:
    max_cost: 0.0
    min_context: 0
    require_tools: false
    weights: {aa_intelligence: 1}
models:
  - {id: fake/big, provider: fake, upstream: big, cost_in: 0, cost_out: 0, seed_rank: 90, context: 131072, tools: true}
"""


def test_context_fit_caps_upstream_max_tokens(tmp_path, stub, monkeypatch):
    """The fitted output reserve is enforced on the upstream call."""
    monkeypatch.setenv("FAKE_KEY", "k1")
    (tmp_path / "catalog.yaml").write_text(FIT_CATALOG.replace("PLACEHOLDER", stub.base_url))
    (tmp_path / ".env").write_text("")
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json={
            "model": "low",
            "messages": [{"role": "user", "content": "a" * 400_000}],
            "max_tokens": 32000,
        }))
    finally:
        run(c.aclose())

    assert r.status_code == 200
    received = stub.httpd.state["received"][0]
    assert received["model"] == "big"

    rec = json.loads((tmp_path / "state" / "decisions.jsonl")
                     .read_text().strip().splitlines()[-1])
    ctx = rec["context"]
    assert ctx["clamped"] is True
    # A request that only overflows due to padding/reserve is fitted exactly
    # into the largest eligible window, and the upstream call inherits the
    # fitted reserve so generation cannot overflow the context.
    assert ctx["required_context"] == 131072
    assert received["max_tokens"] == ctx["output_reserve"]
    assert 512 <= received["max_tokens"] < 32000
    assert rec["to_upstream"] == {"max_tokens": received["max_tokens"]}
