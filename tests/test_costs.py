"""Approximate preset costs and actual per-request cost accounting."""
from __future__ import annotations

import datetime
import json

from tests.conftest import CATALOG, build_client, run
from tests.test_gateway import BODY, stream


def test_models_expose_approximate_cost(client):
    r = run(client.get("/v1/models"))
    assert r.status_code == 200
    by_id = {m["id"]: m for m in r.json()["data"]}
    high = by_id["high"]["router"]
    assert high["top_model"] == "fake/strong"
    assert high["approx_cost_per_1m"] == 4.0
    assert high["max_cost"] == 10.0
    low = by_id["low"]["router"]
    assert low["top_model"] == "fake2/cheap"
    assert low["approx_cost_per_1m"] == 0.0


def test_actual_cost_logged_and_aggregated(client, tmp_path):
    r = run(client.post("/v1/chat/completions", json=BODY))
    assert r.status_code == 200
    assert r.headers["x-router-model"] == "fake/strong"
    cost = float(r.headers["x-router-cost-usd"])
    assert cost > 0

    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    assert rec["chosen"] == "fake/strong"
    assert rec["cost_usd"] == cost == 0.000072
    assert rec["usage"] == {"in": 11, "out": 7, "cached": 0, "estimated": False}
    assert rec["price"] == {"in": 4.0, "out": 4.0}

    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["totals"]["fake"]["reqs"] == 1
    assert state["totals"]["fake"]["cost"] == cost
    assert state["by_preset"]["high"]["reqs"] == 1
    assert state["by_preset"]["high"]["cost"] == cost
    assert state["by_model"]["fake/strong"]["cost"] == cost

    status = run(client.get("/v1/status")).json()
    assert status["costs"]["totals"]["fake"]["cost"] == cost
    assert status["costs"]["by_preset"]["high"]["reqs"] == 1
    assert status["preset_estimates"]["high"]["approx_cost_per_1m"] == 4.0


def test_streaming_cost_logged(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "sse"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200 and b"data: [DONE]" in raw
    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    assert rec["stream"] is True
    assert rec["cost_usd"] > 0
    assert rec["usage"]["estimated"] is True
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["totals"]["fake"]["reqs"] == 1


def test_streaming_cost_estimates_from_content_chars(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "sse"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200 and b"data: [DONE]" in raw

    # Usage reporting is requested from the upstream.
    assert stub.httpd.state["received"][-1]["stream_options"]["include_usage"] is True

    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    assert rec["usage"]["estimated"] is True
    # The stream carries "hi" = 2 output characters. The old byte-based
    # estimate counted SSE framing/JSON too and produced ~20 tokens.
    assert rec["usage"]["out"] == 1
    tin = rec["usage"]["in"]
    assert rec["cost_usd"] == round((tin * 4 + 1 * 4) / 1e6, 6)


def test_streaming_uses_reported_usage(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "sse_after_finish"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200 and b"data: [DONE]" in raw

    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    assert rec["usage"] == {"in": 3, "out": 4, "cached": 0, "estimated": False}
    assert rec["cost_usd"] == 0.000028


def test_streaming_uses_provider_reported_cost(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "sse_reported_cost"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200 and b"data: [DONE]" in raw

    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    # OpenRouter reports the actual USD cost in usage.cost; prefer it over
    # recomputing from catalog prices.
    assert rec["cost_usd"] == 0.0123456789
    assert rec["usage"] == {"in": 100, "out": 50, "cached": 0, "estimated": False}


def _untrusted_cost_client(tmp_path, stub, monkeypatch):
    """A client whose ``fake`` provider ignores gateway-reported usage.cost."""
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    catalog = CATALOG.replace(
        "  fake:\n    base_url: PLACEHOLDER\n    api_key_env: FAKE_KEY",
        "  fake:\n    base_url: PLACEHOLDER\n    api_key_env: FAKE_KEY\n"
        "    trust_reported_cost: false",
    )
    (tmp_path / "catalog.yaml").write_text(catalog.replace("PLACEHOLDER", stub.base_url))
    (tmp_path / ".env").write_text("")
    return build_client(tmp_path)


def test_streaming_can_ignore_provider_reported_cost(stub, tmp_path, monkeypatch):
    # e-Infra's LiteLLM stamps a nominal usage.cost on streaming responses even
    # though the allocation is free; trust_reported_cost: false must bill the
    # catalog price instead.
    c = _untrusted_cost_client(tmp_path, stub, monkeypatch)
    try:
        stub.httpd.state["behavior"]["strong"] = "sse_reported_cost"
        status, raw = stream(c, {**BODY, "stream": True})
        assert status == 200 and b"[DONE]" in raw
        rec = json.loads(
            (tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
        assert rec["cost_usd"] == 0.0006  # 100*$4 + 50*$4 per 1M
        assert rec["price"] == {"in": 4.0, "out": 4.0}
    finally:
        run(c.aclose())


def test_nonstream_can_ignore_provider_reported_cost(stub, tmp_path, monkeypatch):
    c = _untrusted_cost_client(tmp_path, stub, monkeypatch)
    try:
        stub.httpd.state["behavior"]["strong"] = "json_reported_cost"
        r = run(c.post("/v1/chat/completions", json=BODY))
        assert r.status_code == 200
        assert float(r.headers["x-router-cost-usd"]) == 0.0006
    finally:
        run(c.aclose())


def test_streaming_cached_input_is_priced_cheaper(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "sse_cached_usage"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200 and b"data: [DONE]" in raw

    rec = json.loads((tmp_path / "state" / "decisions.jsonl").read_text().strip().splitlines()[-1])
    assert rec["usage"] == {"in": 100, "out": 10, "cached": 80, "estimated": False}
    # fake/strong: $4/M fresh input, $1/M cached input, $4/M output.
    # 20*4 + 80*1 + 10*4 = 200 -> $0.0002
    assert rec["cost_usd"] == 0.0002


def test_cached_tokens_supports_openai_details():
    from gateway import _cached_tokens

    assert _cached_tokens({"prompt_tokens_details": {"cached_tokens": 12}}) == 12
    assert _cached_tokens({"cache_read_input_tokens": 7}) == 7
    assert _cached_tokens({"prompt_cache_hit_tokens": 3}) == 3
    assert _cached_tokens({}) == 0


def test_stream_retries_without_stream_options_on_400(client, stub, tmp_path):
    stub.httpd.state["behavior"]["strong"] = "sse_reject_options"
    status, raw = stream(client, {**BODY, "stream": True})
    assert status == 200 and b"data: [DONE]" in raw

    received = stub.httpd.state["received"]
    assert len(received) == 2
    assert received[0]["stream_options"]["include_usage"] is True
    assert "stream_options" not in received[1]


def test_provider_can_disable_stream_usage(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    (tmp_path / "catalog.yaml").write_text(
        CATALOG.replace("PLACEHOLDER", stub.base_url).replace(
            "api_key_env: FAKE_KEY",
            "api_key_env: FAKE_KEY\n    stream_usage: false"))
    (tmp_path / ".env").write_text("")
    c = build_client(tmp_path)
    stub.httpd.state["behavior"]["strong"] = "sse"
    try:
        status, raw = stream(c, {**BODY, "stream": True})
    finally:
        run(c.aclose())
    assert status == 200 and b"data: [DONE]" in raw
    assert "stream_options" not in stub.httpd.state["received"][-1]


def test_daily_cost_cap(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    (tmp_path / "catalog.yaml").write_text(
        CATALOG.replace("daily_tokens: 1000", "daily_tokens: 1000, daily_cost_usd: 0.01")
               .replace("PLACEHOLDER", stub.base_url))
    (tmp_path / ".env").write_text("")
    today = datetime.date.today().isoformat()
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "state.json").write_text(json.dumps({
        "cooldowns": {},
        "usage": {today: {"fake2": {"in": 0, "out": 0, "reqs": 1, "cost": 0.02}}},
        "balances": {},
    }))
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions", json={**BODY, "model": "low"}))
    finally:
        run(c.aclose())
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "no_candidates"
