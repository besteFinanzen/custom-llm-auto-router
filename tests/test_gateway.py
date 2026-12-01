"""End-to-end gateway behaviour against a scriptable stub upstream."""
from __future__ import annotations

import datetime
import json
import time

import pytest

import gateway
from state import State
from tests.conftest import build_client, run, write_catalog

BODY = {"model": "high", "messages": [{"role": "user", "content": "hi"}]}


def enable_routing(tmp_path, *, shadow: bool = True, traffic_pct: float = 0.0,
                   floors: dict | None = None, budget_lambda: float = 0.0,
                   overrides: dict | None = None, cap: float | None = None):
    """Insert an enabled ``policy.routing`` block into the test catalog."""
    path = tmp_path / "catalog.yaml"
    text = path.read_text()
    floors = floors or {"mechanical": 0.0, "standard": 0.0, "hard": 0.0}
    block = ("policy:\n"
             "  routing:\n"
             "    enabled: true\n"
             f"    shadow: {'true' if shadow else 'false'}\n"
             f"    traffic_pct: {traffic_pct}\n"
             f"    lambdas: {{budget: {budget_lambda}, time: 0.0, steer: 0.0}}\n"
             f"    lambda_overrides: {json.dumps(overrides or {})}\n"
             f"    floors: {json.dumps(floors)}\n")
    if cap is not None:
        block += f"    provider_share_cap: {cap}\n"
    path.write_text(text.replace("policy:\n", block, 1))
    return path


def last_decision(tmp_path):
    log = (tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()
    return json.loads(log[-1])


def add_free_model(tmp_path, model_id: str = "fake2/cheap2",
                   upstream: str = "cheap2", rank: int = 20) -> None:
    """Append a second zero-cost arm so epsilon exploration is never one-hot."""
    path = tmp_path / "catalog.yaml"
    line = (f"  - {{id: {model_id}, provider: fake2, upstream: {upstream}, "
            f"cost_in: 0, cost_out: 0, seed_rank: {rank}, context: 200000, "
            f"tools: true}}\n")
    path.write_text(path.read_text().rstrip() + "\n" + line)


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
    assert rec["tried"][0]["error"] == "upstream_4xx"

    # strong is cooling down: next request goes straight to mid
    r2 = run(client.post("/v1/chat/completions", json=BODY))
    assert r2.json()["choices"][0]["message"]["content"] == "hello from mid"
    assert [b["model"] for b in stub.httpd.state["received"]] == ["strong", "mid", "mid"]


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


def test_403_fails_over_and_cools_down(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "403"
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"
    log = (tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()
    rec = json.loads(log[-1])
    assert rec["chosen"] == "fake/mid"
    assert rec["tried"] and rec["tried"][0]["status"] == 403
    assert rec["tried"][0]["error"] == "upstream_4xx"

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
    assert r.status_code == 502
    assert len(stub.httpd.state["received"]) == 3  # one try each, then give up


def test_provider_failures_counted_once(client, stub, tmp_path):
    """A failed attempt bumps the provider counter exactly once, not twice."""
    stub.httpd.state["behavior"].update({"strong": "err", "mid": "err", "cheap": "err"})
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 502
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


def test_policy_shadow_logs_choice_without_changing_order(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"
    rec = last_decision(tmp_path)
    routing = rec["routing"]
    assert routing["shadow"] is True
    assert routing["served_by_policy"] is False
    assert routing["served_model"] == "fake/strong"
    assert routing["chosen"] == "fake2/cheap"
    assert routing["shadow_chosen"] == "fake2/cheap"
    assert routing["would_change"] is True
    assert rec["shadow"] is True
    assert rec["served_model"] == "fake/strong"
    assert rec["task_class"] == "standard"


def test_policy_traffic_pct_serves_the_policy_order(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake2/cheap"
    rec = last_decision(tmp_path)
    assert rec["routing"]["served_by_policy"] is True
    assert rec["routing"]["served_model"] == "fake2/cheap"


def test_policy_is_skipped_for_aux_kinds(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY,
                       headers={"x-oc-kind": "title"}))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake2/cheap"
    assert "routing" not in last_decision(tmp_path)


def test_policy_exception_falls_back_to_static_order(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0)

    def boom(*args, **kwargs):
        raise RuntimeError("policy failure")

    monkeypatch.setattr(gateway.policy_mod, "select", boom)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"
    assert "routing" not in last_decision(tmp_path)


def test_budget_reserve_counts_discovered_models(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "discovered.json").write_text(json.dumps({
        "models": {"fake/pricey": {
            "id": "fake/pricey", "provider": "fake", "upstream": "pricey",
            "cost_in": 9, "cost_out": 9, "seed_rank": 1, "context": 100000}}}))
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    try:
        body = {**BODY, "max_tokens": 32768}
        reserve = gateway._request_cost_estimate(rt, body, "high")
        assert "fake/pricey" in rt.models
    finally:
        run(rt.client.aclose())
    # The curated models alone would reserve well under a cent.
    assert reserve > 0.1


def test_budget_reserve_respects_the_preset_ceiling(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "discovered.json").write_text(json.dumps({
        "models": {"fake/pricey": {
            "id": "fake/pricey", "provider": "fake", "upstream": "pricey",
            "cost_in": 1000, "cost_out": 1000, "seed_rank": 1, "context": 100000}}}))
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    try:
        # `low` is free-only (max_cost 0): the paid catalog must not reserve.
        assert gateway._request_cost_estimate(rt, BODY, "low") == 0.0
        # `high` (max_cost 10) includes the curated paid models but not the
        # $1000 discovered outlier above the ceiling.
        high = gateway._request_cost_estimate(rt, BODY, "high")
        assert 0.0 < high < 0.05
    finally:
        run(rt.client.aclose())


def test_explicit_task_class_header_reaches_the_policy(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY,
                       headers={"x-oc-task-class": "mechanical"}))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    rec = last_decision(tmp_path)
    assert rec["task_class"] == "mechanical"
    assert rec["routing"]["task_class"] == "mechanical"
    assert rec["routing"]["hard"] is False


def test_bandit_shadow_is_logged_next_to_the_served_policy(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"  # serving is untouched
    rec = last_decision(tmp_path)
    band = rec["routing"]["bandit"]
    assert set(band) == {"arm", "choice", "propensity", "explored", "alpha", "scores_top5"}
    assert band["arm"] == "fake|strong"
    assert band["choice"] == "fake/strong"
    assert band["propensity"] == 1.0  # the greedy arm here is paid, never explored
    assert band["explored"] is False
    assert 0.15 <= band["alpha"] <= 0.60
    assert {item["model"] for item in band["scores_top5"]} == {
        "fake/strong", "fake/mid", "fake2/cheap"}
    features = rec["metadata"]["features"]
    assert len(features) == 12
    assert all(isinstance(value, (int, float)) for value in features)


def test_bandit_failure_keeps_the_served_model(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)

    def boom(*args, **kwargs):
        raise RuntimeError("bandit failure")

    monkeypatch.setattr(gateway.bandit_mod, "choose", boom)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"
    rec = last_decision(tmp_path)
    assert rec["routing"]["bandit"] == {"error": "RuntimeError"}
    assert rec["routing"]["served_model"] == "fake/strong"
    assert rec["served_model"] == "fake/strong"


def test_bandit_shadow_uses_the_learned_snapshot(tmp_path, stub, monkeypatch):
    import httpx

    import bandit

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        assert run(client.post("/v1/chat/completions", json=BODY)).status_code == 200
        vector = last_decision(tmp_path)["metadata"]["features"]
        state = bandit.new_state()
        bandit.ensure_arm(state, "fake2|cheap", prior_mean=0.5, prior_n=8)
        bandit.ensure_arm(state, "fake|strong", prior_mean=0.5, prior_n=8)
        for _ in range(40):
            bandit.observe(state, "fake2|cheap", vector, 1.0, gamma=1.0)
            bandit.observe(state, "fake|strong", vector, 0.0, gamma=1.0)
        (tmp_path / "state" / "bandit.json").write_text(bandit.to_json(state))
        rt.refresh_bandit()
        assert rt.bandit_state is not None
        assert rt.bandit_loaded_at > 0
        assert run(client.post("/v1/chat/completions", json=BODY)).status_code == 200
    finally:
        run(client.aclose())
    band = last_decision(tmp_path)["routing"]["bandit"]
    # The learned arm (reward 1.0 for cheap, 0.0 for strong) beats the static
    # prior-only choice; this is still shadow-only.
    assert band["arm"] == "fake2|cheap"
    assert band["choice"] == "fake2/cheap"
    assert last_decision(tmp_path)["served_model"] == "fake/strong"


def test_bandit_snapshot_tolerates_missing_and_corrupt_state(tmp_path, stub, monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "bandit.json").write_text("{not json")
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    rt.refresh_bandit()  # corrupt file -> empty state, not an exception
    assert rt.bandit_state is not None
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    band = last_decision(tmp_path)["routing"]["bandit"]
    assert band["arm"] == "fake|strong"  # falls back to the priors


def test_bandit_refresh_failure_keeps_the_previous_snapshot(tmp_path, stub, monkeypatch):
    import httpx  # noqa: F401  # create_app needs httpx installed; imported for clarity

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    rt.refresh_bandit()
    before = rt.bandit_state
    assert before is not None

    def boom(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr("worktracker.bandit_store.load_bandit_state", boom)
    rt.refresh_bandit()
    assert rt.bandit_state is before


def test_failover_records_the_served_model_and_canonical_arm(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    stub.httpd.state["behavior"]["strong"] = "429"
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"
    rec = last_decision(tmp_path)
    # Top-level fields follow the model that actually answered.
    assert rec["chosen"] == "fake/mid"
    assert rec["served_model"] == "fake/mid"
    assert rec["arm"] == "fake|mid"
    # The policy's plan is untouched by failover.
    assert rec["routing"]["chosen"] == "fake2/cheap"
    assert rec["routing"]["shadow_chosen"] == "fake2/cheap"
    assert rec["routing"]["served_model"] == "fake/strong"


def test_streaming_failover_records_the_served_model_and_canonical_arm(tmp_path, stub,
                                                                      monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    stub.httpd.state["behavior"]["strong"] = "429"
    stub.httpd.state["behavior"]["mid"] = "sse"
    c = build_client(tmp_path)
    try:
        status, raw = stream(c, {**BODY, "stream": True})
    finally:
        run(c.aclose())
    assert status == 200
    assert b"data: [DONE]" in raw
    rec = last_decision(tmp_path)
    assert rec["stream"] is True
    assert rec["chosen"] == "fake/mid"
    assert rec["served_model"] == "fake/mid"
    assert rec["arm"] == "fake|mid"
    assert rec["routing"]["shadow_chosen"] == "fake2/cheap"


def test_floor_leader_failure_falls_back_to_a_benched_model(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    path = tmp_path / "catalog.yaml"
    # 0.85 clears the 0.80 hard floor; 0.60 does not, but stays in the tail.
    text = path.read_text().replace("seed_rank: 90", "seed_rank: 85")
    path.write_text(text.replace("seed_rank: 50", "seed_rank: 60"))
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0,
                   floors={"mechanical": 0.0, "standard": 0.80, "hard": 0.80})
    stub.httpd.state["behavior"]["strong"] = "429"
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY,
                       headers={"x-oc-task-class": "hard"}))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hello from mid"
    rec = last_decision(tmp_path)
    assert rec["routing"]["chosen"] == "fake/strong"
    assert rec["routing"]["floor_unmet"] is True
    assert rec["routing"]["benched"] == ["fake/mid", "fake2/cheap"]
    assert rec["chosen"] == rec["served_model"] == "fake/mid"
    assert rec["arm"] == "fake|mid"
    assert r.status_code != 502


def test_serving_path_without_floor_candidates_keeps_the_static_order(tmp_path, stub,
                                                                     monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0,
                   floors={"mechanical": 0.0, "standard": 0.99, "hard": 0.99})
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"
    rec = last_decision(tmp_path)
    routing = rec["routing"]
    assert routing["chosen"] is None
    assert routing["served_by_policy"] is False
    assert routing["served_model"] == "fake/strong"
    assert routing["floor_unmet"] is True
    assert routing["benched"] == ["fake/strong", "fake/mid", "fake2/cheap"]
    # The request still succeeds on the static order.
    assert rec["served_model"] == "fake/strong"


def test_hard_ineligible_models_never_enter_the_failover_tail(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0,
                   floors={"mechanical": 0.0, "standard": 0.80, "hard": 0.80})
    path = tmp_path / "catalog.yaml"
    path.write_text(path.read_text() + "\nblocklist:\n  - fake/mid\n")
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json=BODY))
    finally:
        run(c.aclose())
    assert r.status_code == 200
    rec = last_decision(tmp_path)
    assert "fake/mid" not in rec["routing"]["benched"]
    assert "fake/mid" not in rec["routing"]["candidate_top5"]
    assert rec["routing"]["benched"] == ["fake2/cheap"]
    assert rec["routing"]["chosen"] == "fake/strong"


def test_traffic_hit_is_a_deterministic_fractional_bucket():
    routing = {"traffic_pct": 0.5}
    assert gateway._traffic_hit(routing, "req-1") is True
    assert gateway._traffic_hit(routing, "req-1") is True  # same id, same verdict
    assert gateway._traffic_hit(routing, "req-0") is False
    assert gateway._traffic_hit({"traffic_pct": 1.0}, None) is True
    assert gateway._traffic_hit({"traffic_pct": 0}, "req-1") is False


def test_traffic_hit_reads_whole_numbers_as_percent():
    assert gateway._traffic_hit({"traffic_pct": 5}, "req-17") is True
    assert gateway._traffic_hit({"traffic_pct": 5}, "req-10") is False
    assert gateway._traffic_hit({"traffic_pct": 5}, "req-17") == \
        gateway._traffic_hit({"traffic_pct": 0.05}, "req-17")


def test_output_tokens_per_model_uses_existing_usage(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url, extra_state={"by_model": {
        "fake/strong": {"reqs": 2, "out": 1000},
        "fake/mid": {"reqs": 0, "out": 0},
        "fake2/cheap": {"reqs": 4, "out": "unknown"},
    }})
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    try:
        # Mean completion length per completed request; no imputation.
        assert gateway._output_tokens_per_model(rt) == {"fake/strong": 500.0}
    finally:
        run(rt.client.aclose())


def test_budget_utilisation_reads_only_cost_budgets():
    rec = {"budget": {"blocked": False, "budgets": [
        {"metric": "cost", "used": 8.5, "limit": 10.0},
        {"metric": "cost_usd", "used": 3.0, "limit": 10.0},
        {"metric": "tokens", "used": 99, "limit": 100},
        {"metric": "cost", "used": 5.0, "limit": 0},
        {"metric": "cost", "used": 5.0, "limit": None},
        "garbage",
    ]}}
    utilisation, blocked = gateway._budget_utilisation(rec)
    assert utilisation == pytest.approx(0.85)
    assert blocked is False
    assert gateway._budget_utilisation({"budget": {"blocked": True}}) == (0.0, True)
    assert gateway._budget_utilisation({}) == (0.0, False)
    assert gateway._budget_utilisation({"budget": "bad"}) == (0.0, False)


def test_effective_budget_lambda_floors_the_configured_value():
    preset = {"name": "high"}
    zero = {"routing": {"lambdas": {"budget": 0.0, "time": 0.0, "steer": 0.0}}}
    high = {"routing": {"lambdas": {"budget": 5.0, "time": 0.0, "steer": 0.0}}}
    override = {"routing": {"lambdas": {"budget": 0.0},
                            "lambda_overrides": {"high": {"budget": 5.0}}}}

    def pressure(used, limit=10.0, blocked=False):
        return {"budget": {"blocked": blocked,
                           "budgets": [{"metric": "cost", "used": used,
                                        "limit": limit}]}}

    assert gateway._effective_lambdas(zero, preset, pressure(8.5)).budget == 2.0
    assert gateway._effective_lambdas(zero, preset,
                                      pressure(0.0, blocked=True)).budget == 10.0
    # The configured value is a floor, not a replacement.
    assert gateway._effective_lambdas(high, preset, pressure(8.5)).budget == 5.0
    assert gateway._effective_lambdas(override, preset, pressure(8.5)).budget == 5.0
    assert gateway._effective_lambdas(zero, preset, {}).budget == 0.0


def test_budget_pressure_is_logged_in_the_decision(tmp_path, stub, monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime

    class FakeBudget:
        def check(self, *args, **kwargs):
            return {"blocked": False, "warnings": [], "budgets": [
                {"id": "project", "metric": "cost", "used": 8.5,
                 "limit": 10.0, "period": "month"}]}

    rt.budget = FakeBudget()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    rec = last_decision(tmp_path)
    assert rec["budget"]["budgets"][0]["used"] == 8.5
    # 85% of the cost cap => lambda_budget 2.0 (the configured value was 0.0).
    assert rec["routing"]["lambdas"]["budget"] == 2.0
    assert rec["routing"]["lambdas"]["time"] == 0.0


def test_provider_share_uses_window_request_counts(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url, extra_state={"totals": {
        "fake": {"reqs": 1, "cost": 100.0},
        "fake2": {"reqs": 1, "cost": 0.1},
    }})
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    now = time.time()
    try:
        rt.serves.extend([(now, "fake")] + [(now, "fake2")] * 3)
        # Request counts, not lifetime spend: the costly provider is only 25%.
        assert gateway._provider_share(rt) == {"fake": 0.25, "fake2": 0.75}
    finally:
        run(rt.client.aclose())


def test_provider_share_expires_stale_window_entries(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    now = time.time()
    try:
        rt.serves.extend([(now - 7200, "fake")] * 9 + [(now, "fake2")])
        assert gateway._provider_share(rt) == {"fake2": 1.0}
        assert [provider for _, provider in rt.serves] == ["fake2"]
    finally:
        run(rt.client.aclose())


def test_provider_share_falls_back_to_usage_today_then_totals(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    today = rt.state._today()
    try:
        rt.state.data["usage"] = {today: {"fake": {"reqs": 1}, "fake2": {"reqs": 3}}}
        rt.state.data["totals"] = {"fake": {"reqs": 99}, "fake2": {"reqs": 1}}
        assert gateway._provider_share(rt) == {"fake": 0.25, "fake2": 0.75}
        rt.state.data["usage"] = {today: {}}
        shares = gateway._provider_share(rt)
        assert shares["fake"] == pytest.approx(0.99)
        assert shares["fake2"] == pytest.approx(0.01)
        rt.state.data["totals"] = {}
        assert gateway._provider_share(rt) == {}
    finally:
        run(rt.client.aclose())


def test_provider_cap_only_changes_the_logged_order_at_zero_traffic(tmp_path, stub,
                                                                    monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=True, traffic_pct=0.0, cap=0.6)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    now = time.time()
    rt.serves.extend([(now, "fake")] * 7 + [(now, "fake2")] * 3)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    # traffic_pct 0: the static order serves, but the cap shapes the log.
    assert r.headers["x-router-model"] == "fake/strong"
    rec = last_decision(tmp_path)
    assert rec["routing"]["chosen"] == "fake2/cheap"
    assert rec["routing"]["served_by_policy"] is False
    assert rec["routing"]["served_model"] == "fake/strong"
    assert rec["served_model"] == "fake/strong"


def test_router_mode_without_database_still_tracks_provider_share(tmp_path, stub,
                                                                 monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    monkeypatch.setenv("APP_MODE", "router")
    write_catalog(tmp_path, stub.base_url)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    assert rt.mode == "router"
    assert rt.worktracker is None
    rt.record_serve("fake")
    rt.record_serve("fake2")
    assert gateway._provider_share(rt) == {"fake": 0.5, "fake2": 0.5}
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"


def test_shadow_row_logs_static_propensity_and_keeps_policy_value(tmp_path, stub,
                                                                  monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    add_free_model(tmp_path)
    enable_routing(tmp_path, shadow=True, traffic_pct=0.0)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    rt.refresh_bandit()  # epsilon-greedy policy propensity is not one-hot
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"
    rec = last_decision(tmp_path)
    # The static order is deterministic, so its logging probability is 1.0...
    assert rec["propensity"] == 1.0
    assert rec["served_model"] == "fake/strong"
    # ...while the policy's own value stays under routing for diagnostics.
    assert rec["routing"]["propensity"] < 1.0
    assert rec["routing"]["served_by_policy"] is False


def test_policy_served_row_logs_the_policy_propensity(tmp_path, stub, monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    add_free_model(tmp_path)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    rt = app.state.wt_runtime
    rt.refresh_bandit()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    rec = last_decision(tmp_path)
    assert rec["routing"]["served_by_policy"] is True
    assert rec["routing"]["failover"] is False
    assert rec["served_model"] == rec["routing"]["chosen"]
    assert rec["propensity"] == rec["routing"]["propensity"]
    assert rec["propensity"] < 1.0


def test_policy_failover_logs_zero_propensity_and_flags_routing(tmp_path, stub,
                                                               monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    # One free arm, so the policy's pick is deterministic: fake2/cheap.
    stub.httpd.state["behavior"]["cheap"] = "err"
    write_catalog(tmp_path, stub.base_url)
    enable_routing(tmp_path, shadow=False, traffic_pct=1.0)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/mid"
    rec = last_decision(tmp_path)
    # The policy drew fake2/cheap; failover served fake/mid, which is not a
    # policy draw, so it must carry no importance weight.
    assert rec["routing"]["served_by_policy"] is True
    assert rec["routing"]["chosen"] == "fake2/cheap"
    assert rec["routing"]["propensity"] == 1.0
    assert rec["routing"]["failover"] is True
    assert rec["served_model"] == "fake/mid"
    assert rec["arm"] == "fake|mid"
    assert rec["propensity"] == 0.0
    assert rec["tried"][0]["id"] == "fake2/cheap"


def test_mark_served_uses_the_logging_policy_probability():
    model = gateway.Model({"id": "fake/strong", "provider": "fake",
                           "upstream": "strong"})

    static = {"routing": {"served_by_policy": False, "propensity": 0.35,
                          "served_model": "fake/strong"}}
    gateway._mark_served(static, model)
    assert static["propensity"] == 1.0
    assert static["routing"]["propensity"] == 0.35  # untouched
    assert static["routing"]["failover"] is False

    served = {"routing": {"served_by_policy": True, "propensity": 0.35}}
    gateway._mark_served(served, model)
    assert served["propensity"] == 0.35
    assert served["routing"]["failover"] is False

    failed_over = {"routing": {"served_by_policy": True, "propensity": 0.35,
                               "chosen": "fake/other"}}
    gateway._mark_served(failed_over, model)
    assert failed_over["propensity"] == 0.0  # not a policy draw
    assert failed_over["routing"]["propensity"] == 0.35  # untouched
    assert failed_over["routing"]["chosen"] == "fake/other"  # untouched
    assert failed_over["routing"]["failover"] is True


def test_tried_error_is_structured_and_keeps_no_upstream_text(tmp_path, stub,
                                                              monkeypatch):
    import httpx

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    stub.httpd.state["behavior"]["strong"] = "err"
    write_catalog(tmp_path, stub.base_url)
    app = gateway.create_app(tmp_path, tmp_path / "state")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json=BODY))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    rec = last_decision(tmp_path)
    assert rec["tried"] == [{"id": "fake/strong", "status": 500,
                             "error": "upstream_5xx"}]
    assert "boom" not in json.dumps(rec["tried"])


def test_upstream_error_classes_never_include_detail_text():
    fail = gateway.UpstreamFail(429, "prompt text: tell me a secret")
    assert fail.error_class == "upstream_4xx"
    assert gateway.UpstreamFail(503, "x").error_class == "upstream_5xx"
    assert gateway.UpstreamFail(0, "x", kind="timeout").error_class == "timeout"
    assert gateway.UpstreamFail(0, "x").error_class == "connection"
    assert gateway.UpstreamFail(302, "x").error_class == "invalid_response"
