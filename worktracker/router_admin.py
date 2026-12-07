"""Router settings helpers for the tracker admin UI.

Provider CRUD and write-only secrets live in :mod:`worktracker.catalog_admin`.
This module owns the remaining editable catalog sections (presets, policy,
blocklist and per-model overrides) plus the inventory shape the UI renders.
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

from worktracker.catalog_admin import (
    CatalogAdminError,
    catalog_digest,
    load_yaml,
    save_yaml,
)

__all__ = [
    "RouterAdmin",
    "RouterOverrides",
    "validate_blocklist",
    "validate_overrides",
    "validate_policy",
    "validate_presets",
]

_OVERRIDE_NUMERIC = {"cost_in", "cost_out", "context", "output", "seed_rank"}
_OVERRIDE_BOOL = {"enabled", "tools", "image", "alias_only", "blocked"}
_OVERRIDE_OPTIONAL = {"canonical", "rank_override", "cost_override"}

# Preset names double as virtual model ids, so they must not collide with the
# encoded spellings used for provider aliases. Keep them to the same charset the
# dashboard already restricts new routers to.
_PRESET_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ON_NO_MATCH = ("fallback", "error")


def _number(value: Any, field: str, *, minimum: float | None = None) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogAdminError(f"{field} must be a number") from exc
    if minimum is not None and number < minimum:
        raise CatalogAdminError(f"{field} must be >= {minimum}")
    return number


def validate_presets(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or not value:
        raise CatalogAdminError("presets must be a non-empty object")
    out: dict[str, dict[str, Any]] = {}
    for name, preset in value.items():
        name = str(name).strip()
        if not _PRESET_NAME.match(name):
            raise CatalogAdminError(
                "preset names must be lowercase letters, digits, '-' or '_'")
        if not isinstance(preset, dict):
            raise CatalogAdminError(f"preset {name} must be an object")
        record = dict(preset)
        record["max_cost"] = _number(record.get("max_cost", 0), f"{name}.max_cost", minimum=0)
        record["min_context"] = int(_number(
            record.get("min_context", 0), f"{name}.min_context", minimum=0))
        if "require_tools" in record:
            record["require_tools"] = bool(record["require_tools"])
        weights = record.get("weights")
        if weights is not None and not isinstance(weights, dict):
            raise CatalogAdminError(f"{name}.weights must be an object")
        # An explicit ordered allow-list turns the preset into a user-defined
        # router: models are tried in exactly this order, first available wins.
        # Empty/absent keeps the benchmark-scored order computed at request time.
        candidates = record.get("candidates")
        if candidates is not None:
            if not isinstance(candidates, list):
                raise CatalogAdminError(
                    f"{name}.candidates must be a list of model ids")
            ordered: list[str] = []
            for item in candidates:
                model_id = str(item or "").strip()
                if model_id and model_id not in ordered:
                    ordered.append(model_id)
            record["candidates"] = ordered
        on_no_match = record.get("on_no_match")
        if on_no_match is not None:
            mode = str(on_no_match).strip().lower()
            if mode not in _ON_NO_MATCH:
                raise CatalogAdminError(
                    f"{name}.on_no_match must be one of {'/'.join(_ON_NO_MATCH)}")
            record["on_no_match"] = mode
        out[name] = record
    return out


def validate_policy(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CatalogAdminError("policy must be an object")
    out = dict(value)
    for field in ("max_failovers", "request_timeout_seconds", "output_reserve_tokens"):
        if field in out:
            out[field] = int(_number(out[field], field, minimum=0))
    for field in ("context_headroom",):
        if field in out:
            out[field] = _number(out[field], field, minimum=1.0)
    for field in ("canonical_fallback_preset", "aux_preset"):
        if field in out and out[field] not in (None, ""):
            out[field] = str(out[field]).strip()
    if "only_no_train" in out:
        out["only_no_train"] = bool(out["only_no_train"])
    discovery = out.get("discovery")
    if discovery is not None and not isinstance(discovery, dict):
        raise CatalogAdminError("policy.discovery must be an object")
    return out


def validate_blocklist(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CatalogAdminError("blocklist must be a list of model ids")
    out: list[str] = []
    for item in value:
        model_id = str(item or "").strip()
        if model_id and model_id not in out:
            out.append(model_id)
    return out


def validate_overrides(value: Any) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CatalogAdminError("model_overrides must be an object")
    out: dict[str, dict[str, Any]] = {}
    for raw_id, raw in value.items():
        model_id = str(raw_id or "").strip()
        if not model_id or not isinstance(raw, dict):
            raise CatalogAdminError("each model override must be an object keyed by model id")
        record: dict[str, Any] = {}
        for field, item in raw.items():
            if field in _OVERRIDE_NUMERIC:
                record[field] = _number(item, f"{model_id}.{field}", minimum=0)
            elif field in _OVERRIDE_BOOL:
                record[field] = bool(item)
            elif field in _OVERRIDE_OPTIONAL:
                if item in (None, ""):
                    record[field] = None
                elif field == "canonical":
                    record[field] = str(item).strip() or None
                else:
                    record[field] = _number(item, f"{model_id}.{field}")
            elif field in {"provider", "upstream", "api_key", "key", "token", "secret"}:
                raise CatalogAdminError(f"{model_id}.{field} cannot be overridden")
        out[model_id] = record
    return out


class RouterOverrides:
    """Durable layer of catalog sections edited through the UI.

    A container image ships ``catalog.yaml`` read-only, so the admin UI cannot
    rewrite it. Instead the validated sections are stored in PostgreSQL and the
    runtime reload reapplies them over whatever catalog the image provides:
    when the shipped file changes (a deploy ships new defaults) the stored
    ``base_digest`` no longer matches, so the overrides replace the shipped
    sections instead of merging with them and stale values never linger.
    """

    _SECTIONS = ("presets", "policy", "blocklist", "model_overrides")

    def __init__(self, base: RouterAdmin, store: Any) -> None:
        self.base = base
        self.store = store

    def _stored(self) -> dict[str, Any] | None:
        try:
            return self.store.router_overrides()
        except Exception:
            # A tracker outage must not take the router control plane down; the
            # UI simply shows the shipped catalog in that case.
            return None

    def _applied(self) -> dict[str, Any]:
        try:
            digest = catalog_digest(self.base.path)
            data = load_yaml(self.base.path)
        except OSError:
            # An unreadable catalog must not take the control plane down; a save
            # then reports the reason, and the reload surfaces the loader error.
            return self.base.settings()
        stored = self._stored()
        if stored and stored["base_digest"] == digest:
            data.update(stored["sections"])
        return data

    def settings(self) -> dict[str, Any]:
        data = self._applied()
        return {
            "presets": data.get("presets") or {},
            "policy": data.get("policy") or {},
            "blocklist": list(data.get("blocklist") or []),
            "model_overrides": data.get("model_overrides") or {},
        }

    def _save(self, overrides: dict[str, Any], base_digest: str) -> None:
        try:
            self.store.save_router_overrides(overrides, base_digest)
        except Exception as exc:
            raise CatalogAdminError(f"could not store catalog edits: {exc}") from exc

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        stored = self._stored()
        try:
            base_digest = catalog_digest(self.base.path)
        except OSError as exc:
            raise CatalogAdminError(f"could not read catalog.yaml: {exc}") from exc
        overrides = dict(stored["sections"]) if stored else {}
        if "presets" in payload:
            overrides["presets"] = validate_presets(payload["presets"])
        if "policy" in payload:
            overrides["policy"] = validate_policy(payload["policy"])
        if "blocklist" in payload:
            overrides["blocklist"] = validate_blocklist(payload["blocklist"])
        if "model_overrides" in payload:
            overrides["model_overrides"] = validate_overrides(payload["model_overrides"])
        overrides = {key: value for key, value in overrides.items()
                     if key in self._SECTIONS}
        self._save(overrides, base_digest)
        return self.settings()

    def discard(self) -> dict[str, Any]:
        """Drop every stored edit and fall back to the shipped catalog."""
        try:
            digest = catalog_digest(self.base.path)
        except OSError as exc:
            raise CatalogAdminError(f"could not read catalog.yaml: {exc}") from exc
        self._save({}, digest)
        return self.settings()


class RouterAdmin:
    def __init__(self, catalog_path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(catalog_path)

    def settings(self) -> dict[str, Any]:
        data = load_yaml(self.path)
        return {
            "presets": data.get("presets") or {},
            "policy": data.get("policy") or {},
            "blocklist": list(data.get("blocklist") or []),
            "model_overrides": data.get("model_overrides") or {},
        }

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = load_yaml(self.path)
        if "presets" in payload:
            data["presets"] = validate_presets(payload["presets"])
        if "policy" in payload:
            data["policy"] = validate_policy(payload["policy"])
        if "blocklist" in payload:
            data["blocklist"] = validate_blocklist(payload["blocklist"])
        if "model_overrides" in payload:
            data["model_overrides"] = validate_overrides(payload["model_overrides"])
        save_yaml(self.path, data)
        return self.settings()
