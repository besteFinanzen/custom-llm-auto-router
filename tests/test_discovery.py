"""Discovery + fuzzy rank composition tests."""
import datetime
import json

import httpx
import pytest

from catalog import Catalog, Model
from discovery import _metadata, load_discovered, sync_discovered
from refresh import compose
from tests.conftest import build_client, run, write_catalog

DISCOVERY_YAML = """
policy:
  discovery: {{enabled: true, seed_rank: 40, exclude_patterns: [embed]}}
providers:
  fake:
    base_url: {url}
    api_key_env: ""
    discovery: {{default_cost_in: 0, default_cost_out: 0, default_context: 64000}}
presets:
  low: {{max_cost: 0.0, min_context: 0, require_tools: false, weights: {{aa_intelligence: 1}}}}
models:
  - {{id: fake/curated, provider: fake, upstream: curated, cost_in: 0, cost_out: 0, seed_rank: 50, context: 200000, tools: true}}
"""

PLAIN_YAML = """
policy: {}
providers:
  fake: {base_url: "http://127.0.0.1:9/v1", api_key_env: ""}
presets:
  low: {max_cost: 0, min_context: 0, require_tools: false, weights: {aa_intelligence: 1}}
models: []
"""

# No exclude_patterns: exercises the built-in DEFAULT_EXCLUDES list, plus
# mode-based admission and per-provider exclude_ids.
ADMISSION_YAML = """
policy:
  discovery: {{enabled: true, seed_rank: 40}}
providers:
  fake:
    base_url: {url}
    api_key_env: ""
    discovery:
      default_cost_in: 0
      default_cost_out: 0
      default_context: 200000
      exclude_ids: [auto-llm, agentic, thinker]
presets:
  low: {{max_cost: 0.0, min_context: 0, require_tools: false, weights: {{aa_intelligence: 1}}}}
models: []
"""


def _write(tmp_path, text):
    p = tmp_path / "catalog.yaml"
    p.write_text(text)
    (tmp_path / ".env").write_text("")
    return p


def test_sync_discovered_filters_and_defaults(tmp_path, stub):
    stub.httpd.state["models"] = ["curated", "fresh", "text-embedding-3-small"]
    (tmp_path / "state").mkdir()
    catalog = Catalog.load(_write(tmp_path, DISCOVERY_YAML.format(url=stub.base_url)))
    with httpx.Client() as c:
        out = sync_discovered(catalog, tmp_path / "state", c)
    assert set(out["models"]) == {"fake/fresh"}  # curated skipped, embedding excluded
    m = out["models"]["fake/fresh"]
    assert m["seed_rank"] == 40
    assert m["cost_in"] == 0 and m["context"] == 64000
    assert load_discovered(tmp_path / "state")["fake/fresh"].provider == "fake"


def test_sync_discovered_uses_provider_pricing_and_limits(tmp_path, stub):
    stub.httpd.state["models"] = [
        {
            "id": "paid",
            "cost": {"text": {"input": {"price": 1.5}, "output": {"price": 6}}},
            "limit": {"context": 123456, "output": 7890},
            "capabilities": {"tools": {"supported": False}},
            "modalities": {"input": ["text", "image/png"]},
        },
        {"id": "unknown-price"},
    ]
    (tmp_path / "state").mkdir()
    catalog = Catalog.load(_write(tmp_path, DISCOVERY_YAML.format(url=stub.base_url)))
    catalog.providers["fake"].discovery = {
        "default_cost_in": 999, "default_cost_out": 999,
        "default_context": 64000, "default_output": 4096,
    }
    with httpx.Client() as c:
        out = sync_discovered(catalog, tmp_path / "state", c)

    paid = out["models"]["fake/paid"]
    assert paid["cost_in"] == 1.5
    assert paid["cost_out"] == 6
    assert paid["context"] == 123456
    assert paid["output"] == 7890
    assert paid["tools"] is False
    assert paid["image"] is True

    unknown = out["models"]["fake/unknown-price"]
    assert unknown["cost_in"] == 999
    assert unknown["cost_out"] == 999
    assert unknown["context"] == 64000
    assert unknown["output"] == 4096


def test_load_discovered_skips_curated_duplicates(tmp_path):
    catalog = Catalog.load(_write(tmp_path, DISCOVERY_YAML.format(
        url="http://127.0.0.1:9/v1")))
    state = tmp_path / "state"
    state.mkdir()
    (state / "discovered.json").write_text(json.dumps({"models": {
        "fake/curated-dup": {"id": "fake/curated-dup", "provider": "fake",
                             "upstream": "curated"},
        "fake/new": {"id": "fake/new", "provider": "fake", "upstream": "new"},
    }}))
    assert set(load_discovered(state, catalog)) == {"fake/new"}


def _preload_discovered(tmp_path):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "discovered.json").write_text(json.dumps({"models": {
        "fake/discovered": {"id": "fake/discovered", "provider": "fake", "upstream": "disc",
                            "cost_in": 0, "cost_out": 0, "seed_rank": 99,
                            "context": 200000, "tools": True}}, "providers": {}}))


def test_gateway_routes_to_discovered(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    _preload_discovered(tmp_path)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "low", "messages": [{"role": "user", "content": "hi"}]}))
        assert r.status_code == 200
        assert r.headers["x-router-model"] == "fake/discovered"
        assert stub.httpd.state["received"][-1]["model"] == "disc"
        status = run(c.get("/v1/status")).json()
        assert status["discovery"]["models"] == 1
    finally:
        run(c.aclose())


def test_blocklist_excludes_discovered(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    cat = tmp_path / "catalog.yaml"
    cat.write_text(cat.read_text() + "\nblocklist: [fake/discovered]\n")
    _preload_discovered(tmp_path)
    c = build_client(tmp_path)
    try:
        r = run(c.post("/v1/chat/completions",
                       json={"model": "low", "messages": [{"role": "user", "content": "hi"}]}))
        assert r.status_code == 200
        assert r.headers["x-router-model"] == "fake2/cheap"
    finally:
        run(c.aclose())


def test_compose_matches_family_exact_and_unknown(tmp_path):
    catalog = Catalog.load(_write(tmp_path, PLAIN_YAML))
    models = {
        "e-infra/kimi": Model({"id": "e-infra/kimi", "provider": "fake", "upstream": "kimi"}),
        "openrouter/moonshotai/kimi-k2": Model({"id": "openrouter/moonshotai/kimi-k2",
                                                "provider": "fake", "upstream": "moonshotai/kimi-k2"}),
        "mystery/foo": Model({"id": "mystery/foo", "provider": "fake", "upstream": "foo-bar-9000"}),
    }
    aa = {"data": [
        {"slug": "moonshotai/kimi-k2", "name": "Kimi K2",
         "artificial_analysis_intelligence_index": 50},
        {"slug": "moonshotai/kimi-k2-thinking", "name": "Kimi K2 Thinking",
         "artificial_analysis_intelligence_index": 80},
        {"slug": "deepseek/deepseek-v4-pro", "name": "DeepSeek V4 Pro",
         "artificial_analysis_intelligence_index": 65},
    ]}
    oc = {"weeklyRetention": [{"model": "kimi-k2", "retentionPercent": 40}],
          "leaderboard": {"pastWeek": [{"model": "kimi-k2", "tokens": 1000},
                                       {"model": "deepseek-v4-pro", "tokens": 500}]}}
    out = compose(catalog, models, aa, oc, None, {})

    e = out["models"]["e-infra/kimi"]
    assert e["match"]["aa"]["how"] == "family"
    assert e["match"]["aa"]["slug"] == "moonshotai/kimi-k2-thinking"
    assert e["aa_intelligence"] == 80

    o = out["models"]["openrouter/moonshotai/kimi-k2"]
    assert o["match"]["aa"]["how"] == "exact"
    assert o["aa_intelligence"] == 50
    assert o["oc_retention"] == 40
    assert o["oc_popularity"] == 100

    m = out["models"]["mystery/foo"]
    assert m["match"]["aa"]["how"] == "none"
    assert m["match"]["oc"]["how"] == "none"
    assert "mystery/foo" in out["unmatched"]

    assert any(r["id"] == "e-infra/kimi" and r["how"] == "family" for r in out["review"])


# --------------------------------------------------------------------------- #
# metadata parsing (A1)
# --------------------------------------------------------------------------- #
def test_metadata_reads_einfra_max_input_and_output():
    dconf = {"default_cost_in": 0, "default_cost_out": 0, "default_context": 131072,
             "default_output": 8192}
    meta = _metadata({"id": "kimi-k3.1-pro", "max_input_tokens": 1048576,
                      "max_output_tokens": 1048576}, dconf)
    assert meta["context"] == 1048576
    assert meta["output"] == 262144  # clamped to discovery.max_output_cap
    assert meta["cost_in"] == 0 and meta["cost_out"] == 0
    assert meta["tools"] is True and meta["tools_declared"] is False


def test_metadata_clamps_output_to_context_and_configured_cap():
    meta = _metadata({"max_input_tokens": 100000, "max_output_tokens": 900000}, {})
    assert meta["output"] == 100000
    capped = _metadata({"limit": {"context": 1000000, "output": 900000}}, {},
                       max_output_cap=4096)
    assert capped["output"] == 4096


def test_metadata_reads_openrouter_shape():
    item = {"id": "vendor/model", "limit": {"context": 123456, "output": 7890},
            "pricing": {"prompt": 0.0000015, "completion": 0.000006}}
    meta = _metadata(item, {})
    assert meta["context"] == 123456
    assert meta["output"] == 7890
    assert meta["cost_in"] == pytest.approx(1.5)
    assert meta["cost_out"] == pytest.approx(6.0)


def test_metadata_missing_everything_uses_provider_defaults():
    meta = _metadata({"id": "bare"}, {"default_cost_in": 999, "default_cost_out": 999,
                                      "default_context": 64000, "default_output": 4096,
                                      "default_tools": False})
    assert (meta["cost_in"], meta["cost_out"]) == (999, 999)
    assert (meta["context"], meta["output"]) == (64000, 4096)
    assert meta["tools"] is False and meta["tools_declared"] is False


def test_metadata_never_falls_back_to_zero_limit():
    meta = _metadata({"max_input_tokens": 0, "max_output_tokens": 0},
                     {"default_context": 64000, "default_output": 4096})
    assert (meta["context"], meta["output"]) == (64000, 4096)


# --------------------------------------------------------------------------- #
# admission filtering (A2)
# --------------------------------------------------------------------------- #
def test_sync_discovered_admission_filters(tmp_path, stub):
    stub.httpd.state["models"] = [
        {"id": "kimi-k3.1-pro", "mode": "chat"},
        {"id": "thinker", "mode": "chat"},          # per-provider exclude_ids
        {"id": "agentic", "mode": "chat"},          # per-provider exclude_ids
        {"id": "canary-v2", "mode": "audio_transcription"},
        {"id": "voice", "type": "audio_transcription"},
        {"id": "multilingual-e5-large-instruct"},   # embedding, no "embed" substring
        {"id": "bge-m3"},
        {"id": "text-embedding-3-small"},
        {"id": "vision-model", "mode": "vision"},
        {"id": "untyped"},
    ]
    (tmp_path / "state").mkdir()
    catalog = Catalog.load(_write(tmp_path, ADMISSION_YAML.format(url=stub.base_url)))
    with httpx.Client() as c:
        out = sync_discovered(catalog, tmp_path / "state", c)
    assert set(out["models"]) == {"fake/kimi-k3.1-pro", "fake/vision-model", "fake/untyped"}
    assert out["providers"]["fake"]["excluded"] == 7


def test_sync_discovered_parses_einfra_limits(tmp_path, stub):
    stub.httpd.state["models"] = [{"id": "kimi-k3.1-pro", "mode": "chat",
                                   "max_input_tokens": 1048576,
                                   "max_output_tokens": 1048576}]
    state = tmp_path / "state"
    state.mkdir()
    catalog = Catalog.load(_write(tmp_path, ADMISSION_YAML.format(url=stub.base_url)))
    with httpx.Client() as c:
        out = sync_discovered(catalog, state, c)
    rec = out["models"]["fake/kimi-k3.1-pro"]
    assert rec["context"] == 1048576
    assert rec["output"] == 262144


# --------------------------------------------------------------------------- #
# probe results applied by load_discovered (A3)
# --------------------------------------------------------------------------- #
def _probe_entry(ok, checked_at, *, tools=True, json_ok=True):
    return {"ok": ok,
            "checks": {"chat": ok, "tool_call": tools, "json_validity": json_ok},
            "latency_ms": 1, "checked_at": checked_at, "error": None}


def _iso(offset_hours=0):
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=offset_hours)).isoformat()


def _state_with(tmp_path, models, probes):
    state = tmp_path / "state"
    state.mkdir()
    (state / "discovered.json").write_text(json.dumps({"models": models}))
    (state / "probes.json").write_text(json.dumps({"version": 1, "models": probes}))
    return state


def test_load_discovered_quarantines_fresh_chat_failure(tmp_path):
    catalog = Catalog.load(_write(tmp_path, DISCOVERY_YAML.format(
        url="http://127.0.0.1:9/v1")))
    state = _state_with(tmp_path, {
        "fake/failing": {"id": "fake/failing", "provider": "fake", "upstream": "failing"},
        "fake/stale": {"id": "fake/stale", "provider": "fake", "upstream": "stale"},
        "fake/healthy": {"id": "fake/healthy", "provider": "fake", "upstream": "healthy"},
    }, {
        "fake/failing": _probe_entry(False, _iso()),
        "fake/stale": _probe_entry(False, _iso(-48)),
        "fake/healthy": _probe_entry(True, _iso()),
    })
    out = load_discovered(state, catalog)
    assert set(out) == {"fake/stale", "fake/healthy"}  # stale failure is forgiven


def test_load_discovered_drops_while_quarantine_is_open(tmp_path):
    catalog = Catalog.load(_write(tmp_path, DISCOVERY_YAML.format(
        url="http://127.0.0.1:9/v1")))
    state = _state_with(tmp_path, {
        "fake/quarantined": {"id": "fake/quarantined", "provider": "fake",
                             "upstream": "quarantined"},
    }, {
        # stale check, but the quarantine window (longer than the TTL here)
        # is still open, so the model must stay out of rotation
        "fake/quarantined": {**_probe_entry(False, _iso(-48)),
                             "quarantine_until": _iso(2)},
    })
    assert load_discovered(state, catalog) == {}


def test_load_discovered_revokes_undeclared_tools_only(tmp_path):
    catalog = Catalog.load(_write(tmp_path, DISCOVERY_YAML.format(
        url="http://127.0.0.1:9/v1")))
    state = _state_with(tmp_path, {
        "fake/no-tools": {"id": "fake/no-tools", "provider": "fake", "upstream": "no-tools",
                          "tools": True, "tools_declared": False},
        "fake/declared": {"id": "fake/declared", "provider": "fake", "upstream": "declared",
                          "tools": True, "tools_declared": True},
        "fake/bad-json": {"id": "fake/bad-json", "provider": "fake", "upstream": "bad-json",
                          "tools": True, "tools_declared": False},
    }, {
        "fake/no-tools": _probe_entry(True, _iso(), tools=False),
        "fake/declared": _probe_entry(True, _iso(), tools=False),
        "fake/bad-json": _probe_entry(True, _iso(), json_ok=False),
    })
    out = load_discovered(state, catalog)
    assert out["fake/no-tools"].tools is False
    assert out["fake/declared"].tools is True
    assert "fake/bad-json" in out  # a failed JSON check never quarantines

