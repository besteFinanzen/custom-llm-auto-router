"""models.dev provider catalogue helpers.

models.dev is a catalogue, not a protocol translator. Only providers whose
published package is OpenAI-compatible can be added directly to this gateway;
native-only providers stay visible but are marked unsupported.
"""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
from typing import Any

OPENAI_PACKAGES = {
    "@ai-sdk/openai-compatible",
    "@ai-sdk/openai",
    "@ai-sdk/azure",
}


def _cost(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tools(model: dict[str, Any]) -> bool:
    return bool(model.get("tool_call") or model.get("toolCall"))


def _image(model: dict[str, Any]) -> bool:
    modalities = model.get("modalities") or {}
    inputs = modalities.get("input") if isinstance(modalities, dict) else None
    return bool(isinstance(inputs, list) and "image" in inputs)


def _efforts(model: dict[str, Any]) -> list[str] | None:
    """Reasoning effort levels advertised by models.dev, if any."""
    options = model.get("reasoning_options")
    if isinstance(options, list):
        for option in options:
            if not isinstance(option, dict) or option.get("type") != "effort":
                continue
            values = option.get("values")
            if isinstance(values, list) and values:
                return [str(value) for value in values]
    reasoning = model.get("reasoning")
    if reasoning is True:
        return ["low", "medium", "high"]
    if reasoning is False:
        return []
    return None


def model_record(model: dict[str, Any]) -> dict[str, Any]:
    limit = model.get("limit") or {}
    cost = model.get("cost") or {}
    canonical = str(model.get("canonical_model_id") or "").strip() or None
    return {
        "id": str(model.get("id") or ""),
        "name": str(model.get("name") or model.get("id") or ""),
        "family": str(model.get("family") or ""),
        "canonical": canonical,
        "cost_in": _cost(cost.get("input")),
        "cost_out": _cost(cost.get("output")),
        "context": _int(limit.get("context"), 0),
        "output": _int(limit.get("output"), 0),
        "tools": _tools(model),
        "image": _image(model),
        "efforts": _efforts(model),
        "release_date": model.get("release_date"),
    }


def provider_record(provider_id: str, provider: dict[str, Any]) -> dict[str, Any]:
    npm = str(provider.get("npm") or "")
    models = provider.get("models") or {}
    return {
        "id": provider_id,
        "name": str(provider.get("name") or provider_id),
        "npm": npm,
        "compatible": npm in OPENAI_PACKAGES,
        "api": str(provider.get("api") or ""),
        "env": [str(x) for x in (provider.get("env") or [])],
        "doc": str(provider.get("doc") or ""),
        "models": len(models) if isinstance(models, dict) else 0,
    }


def providers(data: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for provider_id, provider in (data or {}).items():
        if isinstance(provider, dict):
            out.append(provider_record(str(provider_id), provider))
    return sorted(out, key=lambda item: (not item["compatible"], item["name"].lower()))


def provider_models(
    data: dict[str, Any], provider_id: str
) -> list[dict[str, Any]]:
    provider = (data or {}).get(provider_id) or {}
    models = provider.get("models") or {}
    if not isinstance(models, dict):
        return []
    return [model_record(model) for model in models.values() if isinstance(model, dict)]


def search_providers(data: dict[str, Any], query: str, *, compatible_only: bool = True) -> list[dict[str, Any]]:
    needle = query.strip().lower()
    out = []
    for provider in providers(data):
        if compatible_only and not provider["compatible"]:
            continue
        haystack = f"{provider['id']} {provider['name']} {' '.join(provider['env'])}".lower()
        if not needle or needle in haystack:
            out.append(provider)
    return out


def write_snapshot(path: pathlib.Path | str, data: dict[str, Any]) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {"version": 1, "providers": data}
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".modelsdev-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_snapshot(path: pathlib.Path | str) -> dict[str, Any]:
    file = pathlib.Path(path)
    if not file.exists():
        return {}
    try:
        payload = json.loads(file.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return {}
    providers_data = payload.get("providers")
    return providers_data if isinstance(providers_data, dict) else {}
