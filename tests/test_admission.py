"""Admission tests: specs, checks, quarantine, TTL, paid guard, atomic write."""
from __future__ import annotations

import datetime
import json

import httpx
import pytest

from admission import (
    DEFAULT_SPECS,
    NEEDLE_CODE,
    PROBES,
    ProbeResult,
    admission_prior,
    admit,
    prior_mean_from,
    probe_config,
    probe_is_fresh,
    probe_models,
    probe_quarantined,
    probe_summary,
    run,
)
from catalog import Catalog, Model

PROBE_YAML = """
policy:
  discovery:
    enabled: true
    probe:
      enabled: {enabled}
      ttl_hours: {ttl}
      timeout_seconds: 5
      max_models_per_cycle: {cap}
      max_tokens: 32
      quarantine_seconds: {quarantine}
      retry_seconds: {retry}
providers:
  fake:
    base_url: http://probe.test/v1
    api_key_env: ""
    discovery: {{default_cost_in: 0, default_cost_out: 0, default_context: 64000}}
presets:
  low: {{max_cost: 0.0, min_context: 0, require_tools: false, weights: {{aa_intelligence: 1}}}}
models: []
"""


def _catalog(tmp_path, cap=8, ttl_hours=24, enabled=True,
             quarantine=21600, retry=3600):
    (tmp_path / "catalog.yaml").write_text(PROBE_YAML.format(
        enabled=enabled, ttl=ttl_hours, cap=cap, quarantine=quarantine, retry=retry))
    (tmp_path / ".env").write_text("")
    return Catalog.load(tmp_path / "catalog.yaml")


def _record(mid, **kw):
    rec = {"id": f"fake/{mid}", "provider": "fake", "upstream": mid,
           "cost_in": 0, "cost_out": 0, "context": 64000, "output": 8192,
           "tools": True, "tools_declared": False}
    rec.update(kw)
    return rec


def _model(mid="m1", **kw):
    return Model(_record(mid, **kw))


def _prepare(tmp_path, models, cap=8, ttl_hours=24, enabled=True,
             quarantine=21600, retry=3600):
    state = tmp_path / "state"
    state.mkdir()
    (state / "discovered.json").write_text(json.dumps({"models": models}))
    return _catalog(tmp_path, cap=cap, ttl_hours=ttl_hours, enabled=enabled,
                    quarantine=quarantine, retry=retry), state


def _kind(body):
    if "tools" in body:
        return "tool_call"
    prompt = body["messages"][0]["content"]
    if NEEDLE_CODE in prompt:
        return "needle"
    return "json_validity" if "JSON" in prompt else "chat"


def _reply(content=None, reasoning=None, finish="stop", tool_calls=None):
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={
        "choices": [{"index": 0, "message": message, "finish_reason": finish}]})


def _tool_reply():
    return _reply(tool_calls=[{"id": "c1", "type": "function",
                               "function": {"name": "router_probe_tool",
                                            "arguments": '{"value": "pong"}'}}],
                  finish="tool_calls")


def _entry(state, mid):
    return json.loads((state / "probes.json").read_text())["models"][mid]


def _iso(offset_hours=0):
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=offset_hours)).isoformat()


def _store(state, models):
    (state / "probes.json").write_text(json.dumps({"version": 2, "models": models}))


def _stored(ok=True, checked_at=None, *, checks=None, failures=None,
            quarantine=None, retry=None, prior=None):
    return {"ok": ok,
            "checks": checks if checks is not None else {"chat": ok is True},
            "latency_ms": 5, "checked_at": checked_at or _iso(), "error": None,
            "failures": failures or {}, "quarantine_until": quarantine,
            "reason": None, "retry_after": retry, "prior_mean": prior}


# --------------------------------------------------------------------------- #
# specs
# --------------------------------------------------------------------------- #
def test_probe_specs_needle_is_expensive_and_off_by_default():
    assert [spec.name for spec in PROBES] == ["chat", "tool_call", "json_validity", "needle"]
    needle = PROBES[3]
    assert needle.cost_class == "expensive"
    assert needle.min_context == 200000
    assert [spec.name for spec in DEFAULT_SPECS] == ["chat", "tool_call", "json_validity"]
    # the haystack is roughly 90k tokens
    assert len(needle.body["messages"][0]["content"]) > 300000


def test_probe_config_defaults(tmp_path):
    (tmp_path / "catalog.yaml").write_text(
        "policy: {}\nproviders: {}\npresets: {}\nmodels: []\n")
    conf = probe_config(Catalog.load(tmp_path / "catalog.yaml"))
    assert conf == {"enabled": True, "ttl_hours": 24.0, "timeout_seconds": 20.0,
                    "max_models_per_cycle": 8, "max_tokens": 64,
                    "quarantine_seconds": 21600.0, "retry_seconds": 3600.0}


# --------------------------------------------------------------------------- #
# single probe checks
# --------------------------------------------------------------------------- #
def _run(tmp_path, handler, spec_name="chat", context=64000, timeout_s=5):
    catalog = _catalog(tmp_path)
    spec = next(item for item in PROBES if item.name == spec_name)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return run(_model(context=context), catalog.providers["fake"], spec,
               client=client, timeout_s=timeout_s)


def test_run_chat_content_pass(tmp_path):
    result = _run(tmp_path, lambda request: _reply(content="pong"))
    assert result.ok is True
    assert result.error is None


def test_run_chat_reasoning_with_null_content_passes(tmp_path):
    result = _run(tmp_path, lambda request: _reply(
        content=None, reasoning="thinking...", finish="length"))
    assert result.ok is True


def test_run_chat_missing_finish_reason_fails(tmp_path):
    def handler(request):
        return httpx.Response(200, json={"choices": [
            {"message": {"content": "pong"}, "finish_reason": None}]})

    result = _run(tmp_path, handler)
    assert result.ok is False
    assert result.detail == "missing finish_reason"


def test_run_http_error_is_a_failure(tmp_path):
    result = _run(tmp_path, lambda request: httpx.Response(500, json={}))
    assert result.ok is False
    assert result.error == "HTTP 500"


def test_run_timeout_is_inconclusive(tmp_path):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    result = _run(tmp_path, handler)
    assert result.ok is None
    assert result.error == "timeout"


def test_run_connection_error_is_inconclusive(tmp_path):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    result = _run(tmp_path, handler)
    assert result.ok is None
    assert result.error == "connection"


def test_run_invalid_json_body_is_a_failure(tmp_path):
    result = _run(tmp_path, lambda request: httpx.Response(200, content=b"nope"))
    assert result.ok is False
    assert result.error == "invalid_json"


# --------------------------------------------------------------------------- #
# admit()
# --------------------------------------------------------------------------- #
def test_admit_runs_default_specs_and_passes(tmp_path):
    catalog = _catalog(tmp_path)
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        kind = _kind(body)
        if kind == "tool_call":
            return _tool_reply()
        if kind == "json_validity":
            return _reply(content='{"router_probe": true}')
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = admit(_model(), catalog.providers["fake"], client=client, timeout_s=5)
    assert outcome["admitted"] is True
    assert outcome["passed"] == outcome["total"] == 3
    assert [result.name for result in outcome["results"]] == [
        "chat", "tool_call", "json_validity"]
    assert len(bodies) == 3
    assert all(body["max_tokens"] <= 64 and body["temperature"] == 0 for body in bodies)
    assert all(len(body["messages"][0]["content"]) < 5000 for body in bodies)


def test_admit_chat_failure_stops_early(tmp_path):
    catalog = _catalog(tmp_path)
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: (calls.append(request), httpx.Response(500, json={}))[1]))
    outcome = admit(_model(), catalog.providers["fake"], client=client, timeout_s=5)
    assert outcome["admitted"] is False
    assert len(outcome["results"]) == 1
    assert len(calls) == 1


def test_admit_needle_only_when_context_allows(tmp_path):
    catalog = _catalog(tmp_path)

    def handler(request):
        body = json.loads(request.content)
        if _kind(body) == "needle":
            return _reply(content=NEEDLE_CODE)
        if _kind(body) == "tool_call":
            return _tool_reply()
        if _kind(body) == "json_validity":
            return _reply(content='{"router_probe": true}')
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    small = admit(_model(context=64000), catalog.providers["fake"], client=client,
                  specs=PROBES, timeout_s=5)
    large = admit(_model(context=300000), catalog.providers["fake"], client=client,
                  specs=PROBES, timeout_s=5)
    assert [result.name for result in small["results"]] == [
        "chat", "tool_call", "json_validity"]
    assert "needle" not in [result.name for result in small["results"]]
    assert large["results"][-1].name == "needle"
    assert large["results"][-1].ok is True
    assert large["total"] == 4


# --------------------------------------------------------------------------- #
# priors
# --------------------------------------------------------------------------- #
def test_prior_mean_from_clamps():
    assert prior_mean_from([ProbeResult("chat", True), ProbeResult("tool_call", True)]) == 0.95
    assert prior_mean_from([ProbeResult("chat", False)]) == 0.35
    assert prior_mean_from([ProbeResult("chat", True),
                            ProbeResult("tool_call", False)]) == pytest.approx(0.65)
    assert prior_mean_from([ProbeResult("chat", None)]) == 0.35
    assert prior_mean_from([]) == 0.35


def test_admission_prior_reads_fresh_unquarantined_entries(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    _store(state, {
        "fake/ok": _stored(True, checks={"chat": True, "tool_call": True,
                                         "json_validity": False}),
        "fake/stale": _stored(True, _iso(-48), checks={"chat": True}),
        "fake/quarantined": _stored(True, checks={"chat": True},
                                    quarantine=_iso(2)),
        "fake/precomputed": _stored(True, prior=0.8),
    })
    prior = admission_prior(state, 24.0)
    assert prior["fake/ok"] == pytest.approx(0.75)
    assert prior["fake/precomputed"] == 0.8
    assert "fake/stale" not in prior
    assert "fake/quarantined" not in prior


# --------------------------------------------------------------------------- #
# probe_models cycle
# --------------------------------------------------------------------------- #
def test_probe_models_all_pass_and_writes_state(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/m1": _record("m1")})
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        kind = _kind(body)
        if kind == "tool_call":
            return _tool_reply()
        if kind == "json_validity":
            return _reply(content='{"router_probe": true}')
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)

    assert summary["probed"] == 1 and summary["ok"] == 1 and summary["failed"] == 0
    entry = _entry(state, "fake/m1")
    assert entry["ok"] is True
    assert entry["checks"] == {"chat": True, "tool_call": True, "json_validity": True}
    assert entry["error"] is None
    assert entry["prior_mean"] == 0.95
    assert isinstance(entry["latency_ms"], int)
    payload = json.loads((state / "probes.json").read_text())
    assert payload["version"] == 2 and payload["updated_at"]
    assert list(state.glob(".probes-*")) == []  # atomic write left no temp file
    assert len(seen) == 3


def test_probe_models_first_failure_sets_retry_without_quarantine(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/m1": _record("m1")})
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    entry = _entry(state, "fake/m1")
    assert summary["failed"] == 1 and summary["quarantined"] == 0
    assert entry["ok"] is False
    assert entry["failures"] == {"chat": 1}
    assert entry["quarantine_until"] is None
    assert entry["retry_after"] is not None
    assert len(calls) == 1

    # inside the retry window the model is not hammered again
    again = probe_models(catalog, state, client)
    assert again["skipped_retry"] == 1 and again["probed"] == 0
    assert len(calls) == 1


def test_probe_models_two_consecutive_failures_quarantine(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/m1": _record("m1")})
    _store(state, {"fake/m1": _stored(False, _iso(-48), failures={"chat": 1})})

    def handler(request):
        return httpx.Response(500, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    entry = _entry(state, "fake/m1")
    assert summary["quarantined"] == 1
    assert entry["failures"] == {"chat": 2}
    assert entry["reason"] == "chat failed 2x"
    assert probe_quarantined(entry, datetime.datetime.now().timestamp())
    assert entry["retry_after"] is None

    # quarantined models are skipped entirely until the window closes
    skipped = probe_models(catalog, state, client)
    assert skipped["skipped_quarantined"] == 1 and skipped["probed"] == 0


def test_probe_models_reprobes_after_quarantine_expires(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/m1": _record("m1")})
    # quarantined an hour ago, but the window ended 30 minutes ago; the old
    # failing result is still inside the 24h TTL, so only the dedicated
    # quarantine-expiry path can make it due again.
    _store(state, {"fake/m1": _stored(False, _iso(-1), failures={"chat": 2},
                                      quarantine=_iso(-0.5))})
    probed = []

    def handler(request):
        body = json.loads(request.content)
        probed.append(body["model"])
        if _kind(body) == "tool_call":
            return _tool_reply()
        if _kind(body) == "json_validity":
            return _reply(content='{"router_probe": true}')
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    assert summary["probed"] == 1 and summary["ok"] == 1
    assert probed[0] == "m1"
    assert _entry(state, "fake/m1")["failures"] == {}
    assert _entry(state, "fake/m1")["quarantine_until"] is None


def test_probe_models_timeout_is_inconclusive(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/m1": _record("m1")})
    _store(state, {"fake/m1": _stored(False, _iso(-48), failures={"chat": 1})})

    def handler(request):
        raise httpx.ConnectTimeout("slow", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    entry = _entry(state, "fake/m1")
    assert summary["inconclusive"] == 1 and summary["quarantined"] == 0
    assert entry["ok"] is None
    assert entry["error"] == "timeout"
    assert entry["failures"] == {"chat": 1}  # counter untouched
    assert entry["quarantine_until"] is None


def test_probe_models_ttl_expiry_reprobes_only_stale(tmp_path):
    catalog, state = _prepare(tmp_path, {
        "fake/fresh": _record("fresh"), "fake/stale": _record("stale")})
    _store(state, {
        "fake/fresh": _stored(True, _iso()),
        "fake/stale": _stored(True, _iso(-48)),
    })
    probed = []

    def handler(request):
        body = json.loads(request.content)
        probed.append(body["model"])
        if _kind(body) == "tool_call":
            return _tool_reply()
        if _kind(body) == "json_validity":
            return _reply(content='{"router_probe": true}')
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    assert summary["skipped_fresh"] == 1 and summary["probed"] == 1
    assert set(probed) == {"stale"}


def test_probe_models_bounds_cycle_and_prioritises_new(tmp_path):
    catalog, state = _prepare(tmp_path, {
        "fake/aaa-stale": _record("aaa-stale"), "fake/zzz-new": _record("zzz-new")}, cap=1)
    _store(state, {"fake/aaa-stale": _stored(True, _iso(-48))})
    probed = []

    def handler(request):
        body = json.loads(request.content)
        probed.append(body["model"])
        if _kind(body) == "tool_call":
            return _tool_reply()
        if _kind(body) == "json_validity":
            return _reply(content='{"router_probe": true}')
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    assert summary["probed"] == 1
    assert set(probed) == {"zzz-new"}  # never-probed first


def test_probe_models_skips_paid_models(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/paid": _record("paid", cost_in=1.0)})
    calls = []

    def handler(request):
        calls.append(request)
        return _reply(content="pong")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_models(catalog, state, client)
    assert summary["probed"] == 0 and summary["skipped_paid"] == 1
    assert calls == []
    assert json.loads((state / "probes.json").read_text())["models"] == {}


def test_probe_models_paid_allowed_when_provider_opts_in(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/paid": _record("paid", cost_in=1.0)})
    catalog.providers["fake"].discovery["probe_paid"] = True
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: _reply(content="pong")))
    summary = probe_models(catalog, state, client)
    assert summary["probed"] == 1 and summary["skipped_paid"] == 0


def test_probe_models_disabled_does_nothing(tmp_path):
    catalog, state = _prepare(tmp_path, {"fake/m1": _record("m1")}, enabled=False)
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: (calls.append(request), _reply(content="pong"))[1]))
    summary = probe_models(catalog, state, client)
    assert summary["enabled"] is False and summary["probed"] == 0
    assert calls == []
    assert not (state / "probes.json").exists()


def test_probe_models_ignores_unknown_provider(tmp_path):
    catalog, state = _prepare(tmp_path, {
        "ghost/m1": {"id": "ghost/m1", "provider": "ghost", "upstream": "m1",
                     "cost_in": 0, "cost_out": 0}})
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: pytest.fail("must not send a request")))
    summary = probe_models(catalog, state, client)
    assert summary["probed"] == 0


# --------------------------------------------------------------------------- #
# status summary
# --------------------------------------------------------------------------- #
def test_probe_summary_counts_quarantine(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "probes.json").write_text(json.dumps({
        "version": 2, "updated_at": _iso(), "models": {
            "fake/ok": _stored(True),
            "fake/bad": _stored(False),
            "fake/quarantined": _stored(False, quarantine=_iso(2)),
            "fake/old-quarantine": _stored(False, quarantine=_iso(-2)),
        }}))
    summary = probe_summary(state, 24.0)
    assert summary["probed"] == 4
    assert summary["ok"] == 1
    assert summary["quarantined"] == 1
    assert summary["last_run"] is not None
    assert probe_is_fresh(_stored(True), 24.0, datetime.datetime.now().timestamp())
