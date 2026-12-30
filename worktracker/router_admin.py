"""Router settings helpers for the tracker admin UI.

Provider CRUD and write-only secrets live in :mod:`worktracker.catalog_admin`.
This module owns the remaining editable catalog sections (presets, policy,
blocklist, per-model overrides and per-provider balance caps) plus the inventory
shape the UI renders.
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

from catalog import EFFORT_LEVELS
from worktracker.catalog_admin import (
    CatalogAdminError,
    catalog_digest,
    load_yaml,
    save_yaml,
    validate_provider,
)
from worktracker.secrets import SecretStore, origin_of

__all__ = [
    "RouterAdmin",
    "RouterOverrides",
    "apply_sections",
    "validate_blocklist",
    "validate_overrides",
    "validate_policy",
    "validate_presets",
    "validate_provider_balance",
    "validate_provider_overrides",
]

_OVERRIDE_NUMERIC = {"cost_in", "cost_out", "context", "output", "seed_rank"}
_OVERRIDE_BOOL = {"enabled", "tools", "image", "alias_only", "blocked"}
_OVERRIDE_OPTIONAL = {"canonical", "rank_override", "cost_override"}

# Preset names double as virtual model ids, so they must not collide with the
# encoded spellings used for provider aliases. Keep them to the same charset the
# dashboard already restricts new routers to.
_PRESET_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ON_NO_MATCH = ("fallback", "error")
_DISCUSSION_FIELDS = ("participants", "rounds", "judge", "show_thinking")
_DISCUSSION_DEFAULTS = {"participants": 3, "rounds": 2, "judge": "auto", "show_thinking": True}
_DISCUSSION_MAX_PARTICIPANTS = 16
_DISCUSSION_MAX_ROUNDS = 10

# Balance types and the numeric caps each one understands. The UI renders one
# field per entry, and anything outside the map is dropped on save.
_BALANCE_TYPES = ("none", "budget", "rate_only", "openrouter", "deepseek")
_BALANCE_FIELDS: dict[str, tuple[str, ...]] = {
    "none": (),
    "budget": ("daily_tokens", "daily_cost_usd"),
    "rate_only": ("daily_requests",),
    "openrouter": (),
    "deepseek": ("min_balance",),
}
_BALANCE_INT = {"daily_tokens", "daily_requests"}


def _number(value: Any, field: str, *, minimum: float | None = None) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogAdminError(f"{field} must be a number") from exc
    if minimum is not None and number < minimum:
        raise CatalogAdminError(f"{field} must be >= {minimum}")
    return number


def _int_field(value: Any, field: str, *, minimum: int = 0,
               maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise CatalogAdminError(f"{field} must be an integer")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CatalogAdminError(f"{field} must be an integer") from exc
    if not number.is_integer():
        raise CatalogAdminError(f"{field} must be an integer")
    result = int(number)
    if result < minimum:
        raise CatalogAdminError(f"{field} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise CatalogAdminError(f"{field} must be <= {maximum}")
    return result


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
        # Strict booleans: a quoted "false" must not silently become `True`,
        # e.g. enabling paid escalation on a free-only router.
        for bool_field in ("require_tools", "escalate", "prefer_coverage"):
            if bool_field in record:
                value = record[bool_field]
                if not isinstance(value, bool):
                    raise CatalogAdminError(
                        f"{name}.{bool_field} must be a boolean")
                record[bool_field] = value
        effort = record.get("effort")
        if effort in (None, ""):
            record.pop("effort", None)
        else:
            level = str(effort).strip().lower()
            if level not in EFFORT_LEVELS:
                raise CatalogAdminError(
                    f"{name}.effort must be one of {', '.join(EFFORT_LEVELS)}")
            record["effort"] = level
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
        raw_mode = record.get("mode")
        mode = str(raw_mode).strip().lower() if raw_mode not in (None, "") else ""
        if mode and mode != "discussion":
            raise CatalogAdminError(f"{name}.mode must be 'discussion' when set")
        if mode:
            record["mode"] = mode
        else:
            record.pop("mode", None)
        discussion = record.get("discussion")
        if discussion is not None:
            if mode != "discussion":
                raise CatalogAdminError(
                    f"{name}.discussion requires mode: discussion")
            if not isinstance(discussion, dict):
                raise CatalogAdminError(f"{name}.discussion must be an object")
            unknown = sorted(set(discussion) - set(_DISCUSSION_FIELDS))
            if unknown:
                raise CatalogAdminError(
                    f"{name}.discussion has unknown field(s): {', '.join(unknown)}")
            normalized = dict(_DISCUSSION_DEFAULTS)
            if "participants" in discussion:
                normalized["participants"] = _int_field(
                    discussion["participants"], f"{name}.discussion.participants",
                    minimum=2, maximum=_DISCUSSION_MAX_PARTICIPANTS)
            if "rounds" in discussion:
                normalized["rounds"] = _int_field(
                    discussion["rounds"], f"{name}.discussion.rounds",
                    minimum=1, maximum=_DISCUSSION_MAX_ROUNDS)
            if "judge" in discussion:
                judge = str(discussion["judge"] or "").strip().lower()
                if judge != "auto":
                    raise CatalogAdminError(
                        f"{name}.discussion.judge must be 'auto'")
                normalized["judge"] = judge
            if "show_thinking" in discussion:
                if not isinstance(discussion["show_thinking"], bool):
                    raise CatalogAdminError(
                        f"{name}.discussion.show_thinking must be a boolean")
                normalized["show_thinking"] = discussion["show_thinking"]
            record["discussion"] = normalized
        elif mode == "discussion":
            record["discussion"] = dict(_DISCUSSION_DEFAULTS)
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


def validate_provider_balance(value: Any) -> dict[str, Any]:
    """Validate one provider's ``balance`` block (its daily cap / balance source).

    An empty value clears the cap (``{"type": "none"}``). Only the fields the
    chosen type understands are kept, so the stored override stays small and a
    provider edit cannot smuggle arbitrary keys into the catalog.
    """
    if value in (None, ""):
        return {"type": "none"}
    if not isinstance(value, dict):
        raise CatalogAdminError("balance must be an object")
    kind = str(value.get("type") or "none").strip().lower()
    if kind not in _BALANCE_TYPES:
        raise CatalogAdminError("balance.type must be one of " + ", ".join(_BALANCE_TYPES))
    out: dict[str, Any] = {"type": kind}
    for field in _BALANCE_FIELDS[kind]:
        raw = value.get(field)
        if raw in (None, ""):
            continue
        number = _number(raw, f"balance.{field}", minimum=0)
        out[field] = int(number) if field in _BALANCE_INT else number
    return out


def validate_provider_overrides(value: Any) -> dict[str, dict[str, Any]]:
    """Validate the stored per-provider override map.

    A record carrying only ``balance`` is a cap patch applied over a shipped
    provider. Anything else is a complete provider record (an operator addition
    or an edit), validated exactly like the provider form so a stored patch can
    never carry an unknown field into the catalog.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CatalogAdminError("providers must be an object")
    out: dict[str, dict[str, Any]] = {}
    for raw_id, raw in value.items():
        provider_id = str(raw_id or "").strip()
        if not provider_id or not isinstance(raw, dict):
            raise CatalogAdminError(
                "each provider override must be an object keyed by provider id")
        if set(raw) <= {"balance"}:
            out[provider_id] = {"balance": validate_provider_balance(raw.get("balance"))}
        else:
            out[provider_id] = validate_provider(provider_id, raw)
    return out


_POLICY_PRESET_REFS = ("aux_preset", "canonical_fallback_preset")


def apply_sections(data: dict[str, Any], sections: dict[str, Any], *,
                   stale: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Layer stored router sections over a shipped catalog.

    Stored sections are a patch, not a replacement: presets, policy and model
    overrides merge over the shipped values, blocklists union, and provider
    records merge per id (a complete record for an operator-added or edited
    provider, or just a balance cap for a shipped one).  That also means a
    compacted migration result can be persisted without hiding shipped presets
    on the next load.

    When the shipped catalog changed since the edits were saved, only the
    operator's own additions survive: custom routers (presets the new catalog
    does not ship), policy references to those routers, blocklist entries,
    model overrides, provider records for providers the new catalog does not
    ship, and balance caps for the ones it does. Shipped defaults win, because a
    deploy is expected to change them; previously a digest change discarded
    everything, which made UI-created routers vanish after a deploy.

    The second return value is the compacted section map to persist with the
    new digest, or ``None`` when the caller is already up to date.  Callers save
    it best-effort so a transient tracker outage does not lose the routers.
    """
    merged = dict(data)
    providers = sections.get("providers")
    if isinstance(providers, dict) and providers:
        current = dict(merged.get("providers") or {})
        shipped_providers = data.get("providers") or {}
        for provider_id, record in providers.items():
            if not isinstance(record, dict):
                continue
            base = dict(current.get(provider_id) or {})
            if stale and provider_id in shipped_providers:
                # A new catalog supersedes stored edits to a provider it ships;
                # only the balance cap carries forward, as it always has.
                if "balance" in record:
                    base["balance"] = record["balance"]
            else:
                base.update(record)
            current[provider_id] = base
        merged["providers"] = current

    shipped_presets = data.get("presets") or {}
    stored_presets = sections.get("presets") or {}
    custom = {name: preset for name, preset in stored_presets.items()
              if not stale or name not in shipped_presets}
    merged["presets"] = {**shipped_presets, **custom}

    shipped_policy = data.get("policy") or {}
    stored_policy = sections.get("policy") or {}
    policy = dict(shipped_policy)
    kept_policy: dict[str, Any] = {}
    for key, value in stored_policy.items():
        if stale and (key not in _POLICY_PRESET_REFS or value not in custom):
            continue
        policy[key] = value
        kept_policy[key] = value
    merged["policy"] = policy

    shipped_blocklist: list[str] = []
    for item in data.get("blocklist") or []:
        model_id = str(item or "").strip()
        if model_id and model_id not in shipped_blocklist:
            shipped_blocklist.append(model_id)
    added_blocklist: list[str] = []
    for item in sections.get("blocklist") or []:
        model_id = str(item or "").strip()
        if (model_id and model_id not in shipped_blocklist
                and model_id not in added_blocklist):
            added_blocklist.append(model_id)
    merged["blocklist"] = [*shipped_blocklist, *added_blocklist]

    shipped_overrides = data.get("model_overrides") or {}
    stored_overrides = sections.get("model_overrides") or {}
    merged["model_overrides"] = {**shipped_overrides, **stored_overrides}

    if not stale:
        return merged, None

    migrated: dict[str, Any] = {}
    if custom:
        migrated["presets"] = custom
    if kept_policy:
        migrated["policy"] = kept_policy
    if added_blocklist:
        migrated["blocklist"] = added_blocklist
    if stored_overrides:
        migrated["model_overrides"] = stored_overrides
    if isinstance(providers, dict) and providers:
        # Operator-added providers survive a catalog upgrade. A stored edit of a
        # provider the new catalog ships is superseded by the shipped defaults;
        # only its balance cap is carried forward, as before.
        shipped_providers = data.get("providers") or {}
        kept: dict[str, Any] = {}
        for provider_id, record in providers.items():
            if not isinstance(record, dict):
                continue
            if provider_id not in shipped_providers:
                kept[provider_id] = record
            elif "balance" in record:
                kept[provider_id] = {"balance": record["balance"]}
        if kept:
            migrated["providers"] = kept
    return merged, migrated


class RouterOverrides:
    """Durable layer of catalog sections edited through the UI.

    A container image ships ``catalog.yaml`` read-only, so the admin UI cannot
    rewrite it. Instead the validated sections are stored in PostgreSQL and the
    runtime reload reapplies them over whatever catalog the image provides.
    When the shipped file changes, custom routers and other operator additions
    are carried forward while the new shipped defaults win; see
    :func:`apply_sections`.
    """

    _SECTIONS = ("presets", "policy", "blocklist", "model_overrides", "providers")

    def __init__(self, base: RouterAdmin, store: Any, *,
                 secret_store: SecretStore | None = None) -> None:
        self.base = base
        self.store = store
        self.secret_store = secret_store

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
        if not stored:
            return data
        sections = stored.get("sections") or {}
        data, migrated = apply_sections(
            data, sections, stale=stored.get("base_digest") != digest)
        if migrated is not None:
            # Stamp the carried-forward edits with the current catalog so the
            # next load (and preset rename) sees live overrides again. A tracker
            # write failure must not hide the migrated routers, so this stays
            # best-effort; the next load simply retries.
            try:
                self.store.save_router_overrides(migrated, digest)
            except Exception:
                pass
        return data

    def _live_sections(self) -> tuple[dict[str, Any], str]:
        """Stored sections safe to write back, plus the current catalog digest.

        A stale row is compacted first, so a single balance or settings change
        can never promote the previous catalog's defaults by re-stamping them.
        """
        try:
            digest = catalog_digest(self.base.path)
            data = load_yaml(self.base.path)
        except OSError as exc:
            raise CatalogAdminError(f"could not read catalog.yaml: {exc}") from exc
        stored = self._stored()
        if not stored:
            return {}, digest
        sections = dict(stored.get("sections") or {})
        if stored.get("base_digest") == digest:
            return sections, digest
        _, migrated = apply_sections(data, sections, stale=True)
        return dict(migrated or {}), digest

    def applied(self) -> dict[str, Any]:
        """The shipped catalog with any stored edits layered on top."""
        return self._applied()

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

    def _store_sections(self, overrides: dict[str, Any]) -> None:
        try:
            base_digest = catalog_digest(self.base.path)
        except OSError as exc:
            raise CatalogAdminError(f"could not read catalog.yaml: {exc}") from exc
        overrides = {key: value for key, value in overrides.items()
                     if key in self._SECTIONS}
        self._save(overrides, base_digest)

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        overrides, _ = self._live_sections()
        if "presets" in payload:
            overrides["presets"] = validate_presets(payload["presets"])
        if "policy" in payload:
            overrides["policy"] = validate_policy(payload["policy"])
        if "blocklist" in payload:
            overrides["blocklist"] = validate_blocklist(payload["blocklist"])
        if "model_overrides" in payload:
            overrides["model_overrides"] = validate_overrides(payload["model_overrides"])
        if "providers" in payload:
            merged = dict(overrides.get("providers") or {})
            for provider_id, record in validate_provider_overrides(
                    payload["providers"]).items():
                merged[provider_id] = {**merged.get(provider_id, {}), **record}
            overrides["providers"] = merged
        self._store_sections(overrides)
        return self.settings()

    def rename_preset(self, old: str, new: str) -> dict[str, Any]:
        """Rename a preset in place, keeping its settings and references.

        The stored preset map keeps the same record under the new key, policy
        fallbacks that named the old key are repointed, and job profiles that
        referenced it are updated in the tracker store. A collision or unknown
        name is rejected before anything is written.
        """
        old = str(old or "").strip()
        new = str(new or "").strip()
        if not _PRESET_NAME.match(new):
            raise CatalogAdminError(
                "preset names must be lowercase letters, digits, '-' or '_'")
        data = self._applied()
        presets = dict(data.get("presets") or {})
        if old not in presets:
            raise CatalogAdminError(f"unknown preset {old}")
        if new == old:
            return self.settings()
        if new in presets:
            raise CatalogAdminError(f"preset {new} already exists")
        # Move the *stored* record, not the merged view. Writing the merged map
        # here would snapshot every shipped preset into the overrides; stored
        # presets are a patch, so only operator-created routers belong there.
        stored = self._stored()
        if stored is None:
            raise CatalogAdminError(
                f"preset {old} ships with catalog.yaml and cannot be renamed here; "
                "create your own router instead")
        overrides, _ = self._live_sections()
        stored_presets = overrides.get("presets")
        if not isinstance(stored_presets, dict) or old not in stored_presets:
            raise CatalogAdminError(
                f"preset {old} ships with catalog.yaml and cannot be renamed here; "
                "create your own router instead")
        stored_presets = dict(stored_presets)
        stored_presets[new] = stored_presets.pop(old)
        overrides["presets"] = stored_presets
        policy = dict(data.get("policy") or {})
        repointed = False
        for field in ("canonical_fallback_preset", "aux_preset"):
            if policy.get(field) == old:
                policy[field] = new
                repointed = True
        if repointed:
            overrides["policy"] = validate_policy(policy)
        self._store_sections(overrides)
        rename = getattr(self.store, "rename_job_preset", None)
        if callable(rename):
            try:
                rename(old, new)
            except Exception:
                # Job profiles are advisory metadata; a tracker hiccup must not
                # roll back the router rename itself.
                pass
        return self.settings()

    def set_provider_balance(self, provider_id: str, balance: Any) -> dict[str, Any]:
        """Store a provider's balance cap, merging into any existing patch."""
        validated = validate_provider_balance(balance)
        overrides, _ = self._live_sections()
        providers = dict(overrides.get("providers") or {})
        record = dict(providers.get(provider_id) or {})
        record["balance"] = validated
        providers[provider_id] = record
        overrides["providers"] = providers
        self._store_sections(overrides)
        return validated

    def clear_provider_balance(self, provider_id: str) -> None:
        """Drop a provider's stored balance cap, restoring the shipped one."""
        overrides, _ = self._live_sections()
        providers = dict(overrides.get("providers") or {})
        record = dict(providers.get(provider_id) or {})
        record.pop("balance", None)
        if record:
            providers[provider_id] = record
        else:
            providers.pop(provider_id, None)
        if providers:
            overrides["providers"] = providers
        else:
            overrides.pop("providers", None)
        self._store_sections(overrides)

    def provider_config(self, provider_id: str) -> dict[str, Any] | None:
        """The effective config of one provider, shipped or stored."""
        providers = self._applied().get("providers")
        if not isinstance(providers, dict):
            return None
        cfg = providers.get(provider_id)
        return cfg if isinstance(cfg, dict) else None

    def upsert_provider(self, provider_id: str,
                        payload: dict[str, Any]) -> dict[str, Any]:
        """Store a complete provider record without rewriting catalog.yaml.

        The record is validated like the provider form, so a stored edit cannot
        smuggle unknown fields into the catalog. A changed base-URL origin drops
        the encrypted key, exactly as the file-backed path does.
        """
        existing = self.provider_config(provider_id)
        record = validate_provider(provider_id, payload, existing=existing)
        if existing and existing.get("base_url") and record.get("base_url"):
            try:
                if origin_of(str(existing["base_url"])) != origin_of(str(record["base_url"])):
                    self._drop_key(provider_id)
            except Exception:
                pass
        overrides, _ = self._live_sections()
        providers = dict(overrides.get("providers") or {})
        providers[provider_id] = record
        overrides["providers"] = providers
        self._store_sections(overrides)
        return record

    def delete_provider(self, provider_id: str) -> None:
        """Drop an operator-added provider; shipped providers are disabled instead."""
        data = self._applied()
        providers = data.get("providers") or {}
        if not isinstance(providers.get(provider_id), dict):
            raise CatalogAdminError(f"unknown provider: {provider_id}")
        used = [
            str(item.get("id"))
            for item in (data.get("models") or [])
            if isinstance(item, dict) and str(item.get("provider")) == provider_id
        ]
        if used:
            raise CatalogAdminError(
                "provider is referenced by curated models: " + ", ".join(used[:8])
            )
        shipped = load_yaml(self.base.path).get("providers") or {}
        if provider_id in shipped:
            raise CatalogAdminError(
                f"provider {provider_id} ships with catalog.yaml and cannot be deleted "
                "here; disable it instead")
        overrides, _ = self._live_sections()
        stored = dict(overrides.get("providers") or {})
        stored.pop(provider_id, None)
        if stored:
            overrides["providers"] = stored
        else:
            overrides.pop("providers", None)
        self._store_sections(overrides)
        self._drop_key(provider_id)

    def _drop_key(self, provider_id: str) -> None:
        if self.secret_store is None:
            return
        try:
            self.secret_store.delete(provider_id)
        except Exception:
            pass

    def discard(self) -> dict[str, Any]:
        """Drop every stored edit and fall back to the shipped catalog."""
        self._store_sections({})
        return self.settings()


class RouterAdmin:
    def __init__(self, catalog_path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(catalog_path)

    def applied(self) -> dict[str, Any]:
        """The catalog as stored on disk (no durable override layer)."""
        try:
            return load_yaml(self.path)
        except OSError:
            return {}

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
