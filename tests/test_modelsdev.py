from __future__ import annotations

import json
import stat

from worktracker.modelsdev import (
    load_snapshot,
    model_record,
    provider_models,
    providers,
    search_providers,
    write_snapshot,
)

DATA = {
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "npm": "@openrouter/ai-sdk-provider",
        "api": "https://openrouter.ai/api/v1",
        "env": ["OPENROUTER_API_KEY"],
        "models": {
            "deepseek/deepseek-v4.1-flash": {
                "id": "deepseek/deepseek-v4.1-flash",
                "name": "DeepSeek V4.1 Flash",
                "family": "deepseek",
                "canonical_model_id": "deepseek/deepseek-v4.1-flash",
                "tool_call": True,
                "cost": {"input": 0.2, "output": 0.8},
                "limit": {"context": 200000, "output": 8192},
                "modalities": {"input": ["text", "image"]},
            }
        },
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic",
        "npm": "@ai-sdk/anthropic",
        "env": ["ANTHROPIC_API_KEY"],
        "models": {},
    },
    "local": {
        "id": "local",
        "name": "Local",
        "npm": "@ai-sdk/openai-compatible",
        "api": "http://127.0.0.1:11434/v1",
        "env": [],
        "models": {},
    },
}


def test_provider_catalogue_marks_compatibility_and_sorts():
    items = providers(DATA)
    assert [item["id"] for item in items] == ["local", "anthropic", "openrouter"]
    assert items[0]["compatible"] is True
    assert items[1]["compatible"] is False
    assert items[2]["compatible"] is False


def test_model_record_extracts_costs_limits_tools_and_image():
    rec = model_record(DATA["openrouter"]["models"]["deepseek/deepseek-v4.1-flash"])
    assert rec == {
        "id": "deepseek/deepseek-v4.1-flash",
        "name": "DeepSeek V4.1 Flash",
        "family": "deepseek",
        "canonical": "deepseek/deepseek-v4.1-flash",
        "cost_in": 0.2,
        "cost_out": 0.8,
        "context": 200000,
        "output": 8192,
        "tools": True,
        "image": True,
        "efforts": None,
        "release_date": None,
    }
    assert provider_models(DATA, "openrouter") == [rec]


def test_model_record_reads_reasoning_effort_levels():
    explicit = model_record({
        "id": "effort-model",
        "reasoning": True,
        "reasoning_options": [
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "high", "max"]},
        ],
    })
    assert explicit["efforts"] == ["low", "high", "max"]
    assert model_record({"id": "toggle", "reasoning": True})["efforts"] == [
        "low", "medium", "high"]
    assert model_record({"id": "no-effort", "reasoning": False})["efforts"] == []
    assert model_record({"id": "unknown"})["efforts"] is None


def test_search_is_case_insensitive_and_can_include_native():
    assert [p["id"] for p in search_providers(DATA, "open")] == []
    assert [p["id"] for p in search_providers(DATA, "open", compatible_only=False)] == [
        "openrouter"
    ]
    assert [p["id"] for p in search_providers(DATA, "LOCAL")] == ["local"]
    assert [p["id"] for p in search_providers(DATA, "anthropic", compatible_only=False)] == [
        "anthropic"
    ]


def test_snapshot_roundtrip_is_private_and_bounded(tmp_path):
    path = tmp_path / "state" / "models_dev.json"
    write_snapshot(path, DATA)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_snapshot(path) == DATA
    path.write_text(json.dumps({"version": 99}))
    assert load_snapshot(path) == {}
