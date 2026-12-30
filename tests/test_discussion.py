"""Discussion preset routing: debate, judge reservation, polls and accounting."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.conftest import run

CATALOG = """
policy:
  aux_kinds: [title, compaction, generate]
  aux_preset: low
  cooldown_seconds: 5
  cooldown_max_seconds: 5
  balance_cache_seconds: 60
  request_timeout_seconds: 5
  max_failovers: 3
providers:
  fake:
    base_url: PLACEHOLDER
    api_key_env: FAKE_KEY
  fake2:
    base_url: PLACEHOLDER
    api_key_env: FAKE2_KEY
presets:
  low:
    max_cost: 0.0
    min_context: 0
    require_tools: false
    weights: {aa_intelligence: 1}
  discuss:
    max_cost: 100.0
    min_context: 0
    require_tools: false
    weights: {aa_intelligence: 1}
    mode: discussion
    discussion: {participants: 2, rounds: 2, judge: auto, show_thinking: true}
models:
  - {id: fake/strong, provider: fake, upstream: strong, canonical: alpha, cost_in: 4, cost_out: 4, seed_rank: 90, context: 200000, tools: true}
  - {id: fake/mid, provider: fake, upstream: mid, canonical: beta, cost_in: 1, cost_out: 1, seed_rank: 50, context: 200000, tools: true}
  - {id: fake2/cheap, provider: fake2, upstream: cheap, canonical: gamma, cost_in: 0, cost_out: 0, seed_rank: 30, context: 200000, tools: true}
"""

QUESTION_TOOL = {
    "type": "function",
    "function": {
        "name": "question",
        "description": "Ask the user a question",
        "parameters": {"type": "object", "properties": {}},
    },
}
OTHER_TOOL = {
    "type": "function",
    "function": {
        "name": "read",
        "description": "Read a file",
        "parameters": {"type": "object", "properties": {}},
    },
}


def _write_catalog(tmp_path, stub_url, catalog=CATALOG):
    (tmp_path / "catalog.yaml").write_text(catalog.replace("PLACEHOLDER", stub_url))
    (tmp_path / ".env").write_text("")


def _client(tmp_path, stub, monkeypatch, catalog=CATALOG):
    from gateway import create_app

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    _write_catalog(tmp_path, stub.base_url, catalog)
    app = create_app(tmp_path, tmp_path / "state")
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router")
    return client, app


def _body(**extra):
    return {
        "model": "discuss",
        "messages": [{"role": "user", "content": "solve this"}],
        **extra,
    }


def _stream(client, body):
    async def go():
        async with client.stream("POST", "/v1/chat/completions", json=body) as r:
            raw = b"".join([chunk async for chunk in r.aiter_bytes()])
            return r.status_code, raw
    return run(go())


class FakeTracker:
    def __init__(self):
        self.events = []
        self.stats = []

    def record_usage_event(self, event):
        self.events.append(event)
        return event["id"]

    def record_model_stat(self, *args, **kwargs):
        self.stats.append((args, kwargs))

    def record_rejected(self, payload):
        return None


@pytest.fixture
def discussion_client(tmp_path, stub, monkeypatch):
    client, app = _client(tmp_path, stub, monkeypatch)
    yield client, app
    run(client.aclose())


def test_discussion_runs_rounds_then_judge_and_records_each_call(discussion_client, stub):
    client, app = discussion_client
    tracker = FakeTracker()
    rt = app.state.wt_runtime
    rt.worktracker = tracker

    r = run(client.post("/v1/chat/completions", json=_body(tools=[OTHER_TOOL])))

    assert r.status_code == 200
    payload = r.json()
    assert payload["choices"][0]["message"]["content"] == "hello from strong"
    transcript = payload["choices"][0]["message"]["reasoning_content"]
    assert "=== Round 1 ===" in transcript
    assert "=== Round 2 ===" in transcript
    assert "hello from mid" in transcript
    assert "hello from cheap" in transcript
    meta = payload["discussion"]
    assert meta["mode"] == "discussion"
    assert meta["judge"] == "fake/strong"
    assert meta["rounds"] == 2
    assert meta["participants"] == ["fake/mid", "fake2/cheap"]
    assert meta["total_cost_usd"] > 0
    assert meta["total_cost_usd"] >= meta["participant_cost_usd"]

    received = stub.httpd.state["received"]
    # 2 participants x 2 rounds + 1 judge, never the judge as a participant.
    assert [item["model"] for item in received].count("strong") == 1
    assert [item["model"] for item in received].count("mid") == 2
    assert [item["model"] for item in received].count("cheap") == 2
    participant_calls = [item for item in received if item["model"] != "strong"]
    judge_call = next(item for item in received if item["model"] == "strong")
    assert all("tools" not in item for item in participant_calls)
    assert judge_call["tools"] == [OTHER_TOOL]

    # Every upstream call is a separate usage event sharing the parent id.
    assert len(tracker.events) == 5
    ids = [event["id"] for event in tracker.events]
    assert len(set(ids)) == 5
    parent_ids = {event["metadata"]["parent_request_id"] for event in tracker.events}
    assert len(parent_ids) == 1
    roles = [event["metadata"]["discussion_role"] for event in tracker.events]
    assert roles.count("participant") == 4
    assert roles.count("judge") == 1
    assert sum(event["cost"] for event in tracker.events) == pytest.approx(
        meta["total_cost_usd"], abs=1e-6)


def test_discussion_streams_transcript_as_reasoning_then_judge(discussion_client, stub):
    client, _app = discussion_client
    stub.httpd.state["behavior"]["strong"] = "sse"

    status, raw = _stream(client, _body(stream=True))
    assert status == 200
    text = raw.decode()
    frames = []
    for block in text.split("\n\n"):
        if not block.startswith("data:"):
            continue
        data = block[5:].strip()
        if data == "[DONE]":
            frames.append("[DONE]")
        else:
            frames.append(json.loads(data))

    reasoning = "".join(
        (frame.get("choices") or [{}])[0].get("delta", {}).get("reasoning_content", "")
        for frame in frames if isinstance(frame, dict))
    assert "=== Round 1 ===" in reasoning
    assert "hello from mid" in reasoning
    content = "".join(
        (frame.get("choices") or [{}])[0].get("delta", {}).get("content", "")
        for frame in frames if isinstance(frame, dict))
    assert "hi" in content
    metadata_frames = [
        frame for frame in frames
        if isinstance(frame, dict) and frame.get("discussion")]
    assert metadata_frames
    assert metadata_frames[-1]["discussion"]["judge"] == "fake/strong"
    assert metadata_frames[-1]["discussion"]["total_cost_usd"] > 0
    assert frames[-1] == "[DONE]"


def test_discussion_canonical_judge_group_is_reserved_and_fails_over(
        tmp_path, stub, monkeypatch):
    catalog = """policy:
  aux_preset: low
  cooldown_seconds: 5
  balance_cache_seconds: 60
  request_timeout_seconds: 5
providers:
  fake: {base_url: PLACEHOLDER, api_key_env: FAKE_KEY}
  fake2: {base_url: PLACEHOLDER, api_key_env: FAKE2_KEY}
presets:
  low: {max_cost: 0, weights: {aa_intelligence: 1}}
  discuss:
    max_cost: 100
    weights: {aa_intelligence: 1}
    mode: discussion
    discussion: {participants: 2, rounds: 1}
models:
  - {id: fake/strong, provider: fake, upstream: alpha1, canonical: alpha, cost_in: 1, cost_out: 1, seed_rank: 90, context: 200000, tools: true}
  - {id: fake2/strong2, provider: fake2, upstream: alpha2, canonical: alpha, cost_in: 1, cost_out: 1, seed_rank: 85, context: 200000, tools: true}
  - {id: fake/mid, provider: fake, upstream: mid, canonical: beta, cost_in: 1, cost_out: 1, seed_rank: 50, context: 200000, tools: true}
  - {id: fake2/cheap, provider: fake2, upstream: cheap, canonical: gamma, cost_in: 0, cost_out: 0, seed_rank: 30, context: 200000, tools: true}
"""
    client, _app = _client(tmp_path, stub, monkeypatch, catalog)
    stub.httpd.state["behavior"]["alpha1"] = "err"
    try:
        r = run(client.post("/v1/chat/completions", json=_body()))
    finally:
        run(client.aclose())
    assert r.status_code == 200
    meta = r.json()["discussion"]
    assert meta["judge"] == "fake2/strong2"
    assert meta["participants"] == ["fake/mid", "fake2/cheap"]
    models = [item["model"] for item in stub.httpd.state["received"]]
    assert models.count("alpha1") == 1
    assert models.count("alpha2") == 1
    assert "alpha2" not in models[:2]


def test_short_pool_with_question_tool_polls_then_resumes(discussion_client, stub):
    client, app = discussion_client
    catalog_body = _body(tools=[QUESTION_TOOL], stream=False)
    # Override the config to ask for more participants than exist.
    rt = app.state.wt_runtime
    rt.catalog.presets["discuss"]["discussion"]["participants"] = 3

    headers = {"x-oc-session": "sess-poll"}
    first = run(client.post("/v1/chat/completions", json=catalog_body, headers=headers))
    assert first.status_code == 200
    assert stub.httpd.state["received"] == []
    message = first.json()["choices"][0]["message"]
    assert first.json()["choices"][0]["finish_reason"] == "tool_calls"
    call = message["tool_calls"][0]
    assert call["function"]["name"] == "question"
    args = json.loads(call["function"]["arguments"])
    question = args["questions"][0]
    assert question["header"] == "Discussion participants"
    labels = [option["label"] for option in question["options"]]
    assert labels == ["Use 2 participants", "Cancel"]
    assert first.headers["x-router-discussion-poll"] == "1"

    resumed_messages = [
        *catalog_body["messages"],
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "Use 2 participants"},
    ]
    second = run(client.post(
        "/v1/chat/completions",
        json={**catalog_body, "messages": resumed_messages}, headers=headers))
    assert second.status_code == 200
    meta = second.json()["discussion"]
    assert len(meta["participants"]) == 2
    assert meta["rounds"] == 2
    # 2 participants x 2 rounds + judge.
    assert len(stub.httpd.state["received"]) == 5


def test_short_pool_without_question_tool_shrinks_to_two(discussion_client, stub):
    client, app = discussion_client
    rt = app.state.wt_runtime
    rt.catalog.presets["discuss"]["discussion"]["participants"] = 3

    r = run(client.post("/v1/chat/completions", json=_body()))
    assert r.status_code == 200
    meta = r.json()["discussion"]
    assert meta["participants"] == ["fake/mid", "fake2/cheap"]
    assert meta["rounds"] == 2


def test_discussion_with_fewer_than_two_participants_errors(tmp_path, stub, monkeypatch):
    catalog = """policy:
  aux_preset: low
  balance_cache_seconds: 60
providers:
  fake: {base_url: PLACEHOLDER, api_key_env: FAKE_KEY}
presets:
  low: {max_cost: 0, weights: {aa_intelligence: 1}}
  discuss:
    max_cost: 100
    weights: {aa_intelligence: 1}
    mode: discussion
    discussion: {participants: 2, rounds: 1}
models:
  - {id: fake/strong, provider: fake, upstream: strong, canonical: alpha, cost_in: 1, cost_out: 1, seed_rank: 90, context: 200000, tools: true}
  - {id: fake/mid, provider: fake, upstream: mid, canonical: beta, cost_in: 1, cost_out: 1, seed_rank: 50, context: 200000, tools: true}
"""
    monkeypatch.setenv("FAKE_KEY", "k1")
    _write_catalog(tmp_path, stub.base_url, catalog)
    from gateway import create_app
    app = create_app(tmp_path, tmp_path / "state")
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router")
    try:
        r = run(client.post(
            "/v1/chat/completions", json=_body(tools=[QUESTION_TOOL])))
    finally:
        run(client.aclose())
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "discussion_short_pool"
    assert stub.httpd.state["received"] == []


def test_short_pool_cancel_does_not_run(discussion_client, stub):
    client, app = discussion_client
    rt = app.state.wt_runtime
    rt.catalog.presets["discuss"]["discussion"]["participants"] = 3
    body = _body(tools=[QUESTION_TOOL])
    headers = {"x-oc-session": "sess-cancel"}
    first = run(client.post("/v1/chat/completions", json=body, headers=headers))
    call = first.json()["choices"][0]["message"]["tool_calls"][0]
    messages = [
        *body["messages"],
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "Cancel"},
    ]
    second = run(client.post(
        "/v1/chat/completions", json={**body, "messages": messages}, headers=headers))
    assert second.status_code == 409
    assert second.json()["error"]["type"] == "discussion_cancelled"
    assert stub.httpd.state["received"] == []


@pytest.mark.parametrize("tool_name,tool", [
    ("read", OTHER_TOOL),
    ("question", QUESTION_TOOL),
])
def test_judge_tool_result_continuation_does_not_restart_debate(
        discussion_client, stub, tool_name, tool):
    client, _app = discussion_client
    stub.httpd.state["behavior"]["strong"] = f"json_tool_call:{tool_name}"
    first = run(client.post("/v1/chat/completions", json=_body(tools=[tool])))
    assert first.status_code == 200
    call = first.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == f"call_stub_{tool_name}"
    # 2 participants x 2 rounds + the judge tool call.
    assert len(stub.httpd.state["received"]) == 5

    stub.httpd.state["behavior"]["strong"] = "ok"
    messages = [
        {"role": "user", "content": "solve this"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "tool result"},
    ]
    second = run(client.post(
        "/v1/chat/completions", json={**_body(tools=[tool]), "messages": messages}))
    assert second.status_code == 200
    payload = second.json()
    assert payload["choices"][0]["message"]["content"] == "hello from strong"
    meta = payload["discussion"]
    assert meta["tool_continuation"] is True
    assert meta["judge"] == "fake/strong"
    assert meta["participants"] == ["fake/mid", "fake2/cheap"]
    assert meta["rounds"] == 2
    assert meta["total_cost_usd"] > 0
    received = stub.httpd.state["received"]
    assert len(received) == 6
    assert received[-1]["model"] == "strong"


def test_fresh_tool_history_without_debate_runs_full_discussion(
        discussion_client, stub):
    client, _app = discussion_client
    call = {
        "id": "call_fresh_read",
        "type": "function",
        "function": {"name": "read", "arguments": "{}"},
    }
    body = _body(tools=[OTHER_TOOL], messages=[
        {"role": "user", "content": "solve this"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "file contents"},
    ])
    r = run(client.post("/v1/chat/completions", json=body))
    assert r.status_code == 200
    meta = r.json()["discussion"]
    assert meta["participants"] == ["fake/mid", "fake2/cheap"]
    assert meta["rounds"] == 2
    assert "tool_continuation" not in meta
    assert len(stub.httpd.state["received"]) == 5


def test_judge_upstream_failure_returns_structured_error(discussion_client, stub):
    client, _app = discussion_client
    stub.httpd.state["behavior"]["strong"] = "err"
    r = run(client.post("/v1/chat/completions", json=_body(tools=[OTHER_TOOL])))
    assert r.status_code == 503
    error = r.json()["error"]
    assert error["type"] == "discussion_upstream_error"
    assert error["discussion"]["participants"] == ["fake/mid", "fake2/cheap"]
    assert error["discussion"]["rounds"] == 2
    # Participants still ran both rounds; only the judge failed.
    models = [item["model"] for item in stub.httpd.state["received"]]
    assert models.count("mid") == 2
    assert models.count("cheap") == 2
    assert models.count("strong") == 1


def test_discussion_cost_cap_stops_debate_early(discussion_client, stub):
    client, app = discussion_client
    rt = app.state.wt_runtime
    rt.catalog.presets["discuss"]["discussion"]["rounds"] = 4
    rt.policy["discussion_max_cost_usd"] = 0.000001
    r = run(client.post("/v1/chat/completions", json=_body()))
    assert r.status_code == 200
    meta = r.json()["discussion"]
    assert meta["rounds"] == 1
    assert meta["stopped_early"] == "cost_cap"


@pytest.mark.parametrize("show_thinking", [False, "false", "0"])
def test_discussion_show_thinking_false_omits_transcript(
        discussion_client, stub, show_thinking):
    client, app = discussion_client
    rt = app.state.wt_runtime
    rt.catalog.presets["discuss"]["discussion"]["show_thinking"] = show_thinking
    r = run(client.post("/v1/chat/completions", json=_body()))
    assert r.status_code == 200
    message = r.json()["choices"][0]["message"]
    assert "reasoning_content" not in message
    assert r.json()["discussion"]["judge"] == "fake/strong"


def test_poll_rejects_unrecognised_answer(discussion_client, stub):
    client, app = discussion_client
    rt = app.state.wt_runtime
    rt.catalog.presets["discuss"]["discussion"]["participants"] = 3
    body = _body(tools=[QUESTION_TOOL], stream=False)
    headers = {"x-oc-session": "sess-bad-answer"}
    first = run(client.post("/v1/chat/completions", json=body, headers=headers))
    call = first.json()["choices"][0]["message"]["tool_calls"][0]
    messages = [
        *body["messages"],
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": "do not cancel"},
    ]
    second = run(client.post(
        "/v1/chat/completions", json={**body, "messages": messages}, headers=headers))
    assert second.status_code == 400
    assert second.json()["error"]["type"] == "discussion_bad_answer"
    assert stub.httpd.state["received"] == []


def test_free_coding_router_discussion_orders_free_pool_and_reserves_judge(
        tmp_path, stub, monkeypatch):
    from gateway import create_app

    catalog = """policy:
  aux_preset: low
  cooldown_seconds: 5
  balance_cache_seconds: 60
  request_timeout_seconds: 5
providers:
  fake: {base_url: PLACEHOLDER, api_key_env: FAKE_KEY}
  fake2: {base_url: PLACEHOLDER, api_key_env: FAKE2_KEY}
presets:
  low: {max_cost: 0, weights: {aa_intelligence: 1}}
  free-coding-router:
    max_cost: 0.0
    min_context: 0
    require_tools: false
    escalate: false
    prefer_coverage: true
    weights: {aa_intelligence: 0.5, aa_coding: 0.5}
    mode: discussion
    discussion: {participants: 2, rounds: 1, judge: auto}
models:
  - {id: fake/paid-champion, provider: fake, upstream: paid, canonical: paid, cost_in: 5, cost_out: 5, seed_rank: 100, context: 200000, tools: true}
  - {id: fake/free-top, provider: fake, upstream: top, canonical: top, cost_in: 0, cost_out: 0, seed_rank: 10, context: 200000, tools: true}
  - {id: fake/free-mid, provider: fake, upstream: mid, canonical: mid, cost_in: 0, cost_out: 0, seed_rank: 20, context: 200000, tools: true}
  - {id: fake2/free-low, provider: fake2, upstream: low, canonical: low, cost_in: 0, cost_out: 0, seed_rank: 30, context: 200000, tools: true}
  - {id: fake2/free-unmeasured, provider: fake2, upstream: unmeasured, canonical: unmeasured, cost_in: 0, cost_out: 0, seed_rank: 99, context: 200000, tools: true}
"""
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    (tmp_path / "catalog.yaml").write_text(catalog.replace("PLACEHOLDER", stub.base_url))
    (tmp_path / ".env").write_text("")
    state = tmp_path / "state"
    state.mkdir()
    (state / "ranks.json").write_text(json.dumps({"models": {
        "fake/paid-champion": {"aa_intelligence": 99, "aa_coding": 99},
        "fake/free-top": {"aa_intelligence": 80, "aa_coding": 80},
        "fake/free-mid": {"aa_intelligence": 40, "aa_coding": 40},
        "fake2/free-low": {"aa_intelligence": 95},
    }}))
    app = create_app(tmp_path, state)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router")
    try:
        r = run(client.post("/v1/chat/completions", json={
            "model": "free-coding-router",
            "messages": [{"role": "user", "content": "plan and code"}],
        }))
    finally:
        run(client.aclose())

    assert r.status_code == 200
    meta = r.json()["discussion"]
    # Complete benchmark coverage outranks a higher partial score; unmeasured
    # models follow measured ones; the paid model is never considered.
    assert meta["judge"] == "fake/free-top"
    assert meta["participants"] == ["fake/free-mid", "fake2/free-low"]
    received = [item["model"] for item in stub.httpd.state["received"]]
    assert "paid" not in received
    assert received.count("top") == 1
