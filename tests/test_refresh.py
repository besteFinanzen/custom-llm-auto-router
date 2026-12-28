"""Ranks refresh: ':free' models must never inherit paid prices."""
from __future__ import annotations

from catalog import Model
from refresh import compose, mdev_record


def _model(mid="openrouter/free-x", upstream="vendor/model:free", **kw):
    cfg = {"id": mid, "provider": "openrouter", "upstream": upstream,
           "cost_in": 0, "cost_out": 0, "context": 32768, "tools": True}
    cfg.update(kw)
    return Model(cfg)


def test_mdev_record_uses_exact_free_variant():
    m = _model()
    mdev = {"openrouter": {"models": {
        "vendor/model": {"cost": {"input": 5, "output": 10}},
        "vendor/model:free": {"cost": {"input": 0, "output": 0}},
    }}}
    rec = mdev_record(mdev, "openrouter", m)
    assert rec["cost"] == {"input": 0, "output": 0}


def test_mdev_record_supports_google_models():
    m = Model({"id": "google/gemini-test", "provider": "google",
               "upstream": "gemini-test"})
    mdev = {"google": {"models": {
        "gemini-test": {"cost": {"input": 0.3, "output": 2.5},
                        "limit": {"context": 1048576, "output": 65536},
                        "tool_call": True},
    }}}

    rec = mdev_record(mdev, "google", m)

    assert rec["cost"] == {"input": 0.3, "output": 2.5}
    assert rec["limit"] == {"context": 1048576, "output": 65536}
    assert rec["tool_call"] is True


def test_mdev_record_never_falls_back_to_paid_base():
    m = _model()
    mdev = {"openrouter": {"models": {
        "vendor/model": {"cost": {"input": 5, "output": 10}},
    }}}
    assert mdev_record(mdev, "openrouter", m) is None


def test_compose_forces_free_variant_cost_zero():
    m = _model()
    old = {"openrouter/free-x": {"data": {"cost_in": 0.5, "cost_out": 0.5,
                                          "context": 1000}}}
    out = compose(None, {"openrouter/free-x": m}, None, None, None, old)
    data = out["models"]["openrouter/free-x"]["data"]
    assert data["cost_in"] == 0.0
    assert data["cost_out"] == 0.0
    assert data["context"] == 1000  # non-cost metadata is preserved


def test_compose_stores_cache_read_price():
    m = _model(mid="deepseek/chat", provider="deepseek",
               upstream="deepseek-chat", mdev_id="deepseek-v4-flash")
    mdev = {"deepseek": {"models": {"deepseek-v4-flash": {
        "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
    }}}}
    out = compose(None, {"deepseek/chat": m}, None, None, mdev, {})
    data = out["models"]["deepseek/chat"]["data"]
    assert data["cost_in"] == 0.15
    assert data["cost_cache_in"] == 0.003


def test_mdev_record_uses_provider_mdev_mapping():
    from catalog import Catalog

    catalog = Catalog({"providers": {
        "acme": {"base_url": "https://acme.example/v1", "mdev_provider": "openrouter"},
    }})
    m = _model(mid="acme/model", upstream="acme-model")
    mdev = {"openrouter": {"models": {
        "acme-model": {"cost": {"input": 1, "output": 2}},
    }}}
    rec = mdev_record(mdev, "acme", m, catalog)
    assert rec["cost"] == {"input": 1, "output": 2}


def test_compose_keeps_paid_prices_for_non_free_models():
    m = _model(mid="openrouter/paid", upstream="vendor/model")
    old = {"openrouter/paid": {"data": {"cost_in": 1.5, "cost_out": 2.5}}}
    out = compose(None, {"openrouter/paid": m}, None, None, None, old)
    data = out["models"]["openrouter/paid"]["data"]
    assert data["cost_in"] == 1.5
    assert data["cost_out"] == 2.5


def test_compose_shares_confident_benchmark_with_canonical_alias():
    matched = Model({"id": "openrouter/gpt-oss", "provider": "openrouter",
                     "upstream": "openai/gpt-oss-120b", "canonical": "gpt-oss-120b"})
    local = Model({"id": "saia/local-model-x", "provider": "saia",
                   "upstream": "mystery-local", "canonical": "gpt-oss-120b"})
    aa = {"data": [{"slug": "openai/gpt-oss-120b", "name": "GPT-OSS 120B",
                    "artificial_analysis_intelligence_index": 70,
                    "artificial_analysis_coding_index": 65}]}
    out = compose(None, {"openrouter/gpt-oss": matched, "saia/gpt-oss": local},
                  aa, None, None, {})
    entry = out["models"]["saia/local-model-x"]
    assert entry["aa_intelligence"] == 70
    assert entry["aa_coding"] == 65
    assert entry["match"]["aa"]["how"] == "canonical"
    assert entry["match"]["aa"]["from"] == "openrouter/gpt-oss"
    assert entry["benchmark_sources"]["aa_intelligence"]["from"] == "openrouter/gpt-oss"
    assert entry["benchmark_sources"]["aa_coding"]["from"] == "openrouter/gpt-oss"
    assert "saia/local-model-x" not in out["unmatched"]


def test_ambiguous_donor_does_not_propagate():
    """A base-name exact match that points at two AA records must never donate
    a benchmark to an alias: it does not know which record is correct."""
    donor = Model({"id": "openrouter/gpt-oss", "provider": "openrouter",
                   "upstream": "openai/gpt-oss-120b", "canonical": "gpt-oss-120b"})
    local = Model({"id": "saia/local-model-x", "provider": "saia",
                   "upstream": "mystery-local", "canonical": "gpt-oss-120b"})
    aa = {"data": [{"slug": "vendor-a/gpt-oss-120b", "name": "GPT-OSS 120B (A)",
                    "artificial_analysis_intelligence_index": 70},
                   {"slug": "vendor-b/gpt-oss-120b", "name": "GPT-OSS 120B (B)",
                    "artificial_analysis_intelligence_index": 60}]}
    out = compose(None, {"openrouter/gpt-oss": donor, "saia/gpt-oss": local},
                  aa, None, None, {})
    entry = out["models"]["saia/local-model-x"]
    assert "aa_intelligence" not in entry
    assert "saia/local-model-x" in out["unmatched"]
    # the ambiguous donor itself is flagged for review, not trusted
    assert any(item["id"] == "openrouter/gpt-oss" and item["how"] == "base-ambiguous"
               for item in out["review"])


def test_partial_recipient_provenance_is_preserved():
    """A recipient with its own components keeps its own audit; only the
    missing components are copied and each one records its donor."""
    donor = Model({"id": "openrouter/gpt-oss", "provider": "openrouter",
                   "upstream": "openai/gpt-oss-120b", "canonical": "gpt-oss-120b"})
    partial = Model({"id": "saia/local-model-x", "provider": "saia",
                     "upstream": "mystery-local", "canonical": "gpt-oss-120b"})
    aa = {"data": [
        {"slug": "openai/gpt-oss-120b", "name": "GPT-OSS 120B",
         "artificial_analysis_intelligence_index": 70,
         "artificial_analysis_coding_index": 65},
        {"slug": "mystery-local", "name": "Mystery Local",
         "artificial_analysis_intelligence_index": 40},
    ]}
    out = compose(None, {"openrouter/gpt-oss": donor, "saia/gpt-oss": partial},
                  aa, None, None, {})
    entry = out["models"]["saia/local-model-x"]
    assert entry["aa_intelligence"] == 40          # own value kept
    assert entry["aa_coding"] == 65                # missing one filled from donor
    assert entry["match"]["aa"]["how"] == "exact"  # own audit preserved
    assert "from" not in entry["match"]["aa"]
    assert entry["benchmark_sources"]["aa_coding"]["from"] == "openrouter/gpt-oss"
    assert entry["benchmark_sources"]["aa_coding"]["how"] == "exact"


def test_oc_benchmarks_propagate_via_canonical_alias():
    donor = Model({"id": "openrouter/opus", "provider": "openrouter",
                   "upstream": "anthropic/claude-opus", "oc_id": "claude-opus-4",
                   "canonical": "claude-opus-4"})
    local = Model({"id": "saia/opus", "provider": "saia",
                   "upstream": "mystery-local", "canonical": "claude-opus-4"})
    oc = {"weeklyRetention": {"claude-opus-4": 92.0},
          "leaderboard": {"pastWeek": [{"model": "claude-opus-4", "tokens": 1000}]}}
    out = compose(None, {"openrouter/opus": donor, "saia/opus": local},
                  None, oc, None, {})
    entry = out["models"]["saia/opus"]
    assert entry["oc_retention"] == 92.0
    assert entry["oc_popularity"] == 100.0
    assert entry["match"]["oc"]["how"] == "canonical"
    assert entry["benchmark_sources"]["oc_retention"]["from"] == "openrouter/opus"


def test_models_dev_canonical_model_id_groups_for_benchmark_sharing():
    """Models.dev `canonical_model_id` groups provider copies for sharing even
    when neither catalog entry sets `canonical`."""
    a = Model({"id": "opencode/model-one", "provider": "opencode",
               "upstream": "provider/super-model", "mdev_id": "vendor/model-one"})
    b = Model({"id": "google/model-two", "provider": "google",
               "upstream": "vendor/model-two"})
    mdev = {"opencode": {"models": {
        "vendor/model-one": {"cost": {"input": 0, "output": 0},
                             "canonical_model_id": "vendor/super-model"}}},
            "google": {"models": {
        "vendor/model-two": {"cost": {"input": 0, "output": 0},
                             "canonical_model_id": "vendor/super-model"}}}}
    aa = {"data": [{"slug": "vendor/super-model", "name": "Super Model",
                    "artificial_analysis_intelligence_index": 88}]}
    out = compose(None, {"opencode/model-one": a, "google/model-two": b},
                  aa, None, mdev, {})
    entry = out["models"]["google/model-two"]
    assert entry["aa_intelligence"] == 88
    assert entry["match"]["aa"]["how"] == "canonical"
    assert entry["match"]["aa"]["from"] == "opencode/model-one"
    assert entry["benchmark_sources"]["aa_intelligence"]["matched"] == "vendor/super-model"
    assert out["models"]["opencode/model-one"]["match"]["aa"]["how"] == "exact"


def test_stale_prev_components_never_repropagated():
    """Only components matched during the current fetch are donated; a stale
    component carried from the previous snapshot stays with its own model."""
    donor = Model({"id": "openrouter/gpt-oss", "provider": "openrouter",
                   "upstream": "openai/gpt-oss-120b", "canonical": "gpt-oss-120b"})
    local = Model({"id": "saia/local-model-x", "provider": "saia",
                   "upstream": "mystery-local", "canonical": "gpt-oss-120b"})
    aa = {"data": [{"slug": "openai/gpt-oss-120b", "name": "GPT-OSS 120B",
                    "artificial_analysis_intelligence_index": 70}]}
    old = {"openrouter/gpt-oss": {"aa_coding": 99}}  # stale, no longer in AA data
    out = compose(None, {"openrouter/gpt-oss": donor, "saia/gpt-oss": local},
                  aa, None, None, old)
    entry = out["models"]["saia/local-model-x"]
    assert entry["aa_intelligence"] == 70
    assert "aa_coding" not in entry
    assert entry["match"]["aa"]["how"] == "canonical"
