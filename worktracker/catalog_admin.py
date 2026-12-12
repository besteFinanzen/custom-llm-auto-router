"""Catalog/provider administration helpers.

This module owns the non-request parts of the provider UI: YAML validation,
redacted provider views, write-only secret handling, and models.dev prefill.
The FastAPI layer stays thin and can therefore be tested without a running
gateway.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import re
import tempfile
from typing import Any

import yaml

from worktracker import modelsdev
from worktracker.netguard import OutboundURLError, validate_url
from worktracker.secrets import (
    MasterKeyMissing,
    SecretBox,
    SecretError,
    SecretStore,
    load_master_key,
    origin_of,
)

PROVIDER_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
SECRET_FIELDS = {"api_key", "key", "token", "secret", "password"}
DATA_POLICY_VALUES = ("no", "yes", "unknown")
REDACTED = "[redacted]"


class CatalogAdminError(ValueError):
    """A user-correctable catalog or provider error."""


def load_yaml(path: pathlib.Path | str) -> dict[str, Any]:
    path = pathlib.Path(path)
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise CatalogAdminError(f"catalog.yaml is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise CatalogAdminError("catalog.yaml must contain an object")
    return data


def catalog_digest(path: pathlib.Path | str) -> str:
    """Stable fingerprint of a catalog file so overrides can track its version.

    Returns ``""`` when the file does not exist yet. Edits made through the
    admin UI record the digest they were based on; when the image ships a new
    ``catalog.yaml`` the fingerprints differ and the stored edits apply as a
    layer on top of the new defaults instead of silently overriding them.
    """
    path = pathlib.Path(path)
    if not path.exists():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_yaml(path: pathlib.Path | str, data: dict[str, Any]) -> None:
    path = pathlib.Path(path)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    tmp: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".catalog-", suffix=".tmp")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        raise CatalogAdminError(f"could not write {path}: {exc}") from exc
    finally:
        if tmp is not None and os.path.exists(tmp):
            os.unlink(tmp)


def _provider_map(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    providers = data.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise CatalogAdminError("catalog providers must be an object")
    return providers


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def validate_base_url(value: Any, *, field: str = "base_url") -> str:
    raw = str(value or "").strip()
    try:
        validate_url(raw, resolve=False, allow_private=True)
    except OutboundURLError as exc:
        raise CatalogAdminError(f"{field}: {exc}") from exc
    return raw


def validate_provider(provider_id: str, payload: dict[str, Any],
                      *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate one provider record and return a clean copy."""
    if not PROVIDER_ID.match(str(provider_id or "")):
        raise CatalogAdminError(
            "provider id must start with a letter or digit and contain only "
            "lowercase letters, digits, '.', '_' or '-'"
        )
    merged = {**(existing or {}), **(payload or {})}
    base_url = validate_base_url(merged.get("base_url"), field="base_url")
    out = dict(merged)
    out["base_url"] = base_url
    if "models_url" in out and out["models_url"] not in (None, ""):
        out["models_url"] = validate_base_url(out["models_url"], field="models_url")
    env = str(out.get("api_key_env") or "").strip()
    if env and not ENV_NAME.match(env):
        raise CatalogAdminError("api_key_env must be an uppercase environment variable name")
    if env:
        out["api_key_env"] = env
    else:
        out.pop("api_key_env", None)
    if "enabled" in out:
        out["enabled"] = _bool(out["enabled"], True)
    if "priority" in out:
        try:
            out["priority"] = int(out["priority"])
        except (TypeError, ValueError) as exc:
            raise CatalogAdminError("priority must be an integer") from exc
    if "allow_private" in out:
        out["allow_private"] = _bool(out["allow_private"])
    if "trust_reported_cost" in out:
        out["trust_reported_cost"] = _bool(out["trust_reported_cost"], True)
    if "trains_on_data" in out:
        declared = str(out["trains_on_data"] or "").strip().lower()
        if declared not in DATA_POLICY_VALUES:
            raise CatalogAdminError(
                "trains_on_data must be one of: no, yes, unknown")
        out["trains_on_data"] = declared
    if "headers" in out and out["headers"] is not None:
        headers = out["headers"]
        if not isinstance(headers, dict):
            raise CatalogAdminError("headers must be an object")
        out["headers"] = {str(k): str(v) for k, v in headers.items()}
    if "discovery" in out and out["discovery"] is not None and not isinstance(
            out["discovery"], dict):
        raise CatalogAdminError("discovery must be an object")
    if "balance" in out and out["balance"] is not None and not isinstance(
            out["balance"], dict):
        raise CatalogAdminError("balance must be an object")
    # Inline secrets are never accepted from the UI. A legacy value already in
    # YAML is kept only until the explicit migration path removes it.
    for field in SECRET_FIELDS:
        if field in payload:
            raise CatalogAdminError(
                f"{field} must be sent through the write-only key endpoint, not catalog YAML"
            )
    return out


class CatalogAdmin:
    def __init__(self, path: pathlib.Path | str, *,
                 secret_store: SecretStore | None = None,
                 master_key_path: str | os.PathLike[str] | None = None,
                 modelsdev_path: pathlib.Path | str | None = None) -> None:
        self.path = pathlib.Path(path)
        self.secret_store = secret_store or SecretStore(self.path.parent / "provider-secrets.json")
        self.master_key_path = master_key_path
        self.modelsdev_path = (
            pathlib.Path(modelsdev_path)
            if modelsdev_path is not None
            else self.path.parent / "models_dev.json"
        )

    # ---- provider views -------------------------------------------------
    def providers(self, model_counts: dict[str, int] | None = None, *,
                  data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Redacted provider list.

        ``data`` lets a caller pass an already-merged catalog (shipped file plus
        any durable override layer) so the UI sees the effective configuration.
        """
        source = load_yaml(self.path) if data is None else data
        providers = source.get("providers") or {}
        if not isinstance(providers, dict):
            return []
        return [
            self.redact(str(pid), cfg or {}, model_counts=model_counts)
            for pid, cfg in sorted(providers.items())
        ]

    def provider(self, provider_id: str) -> dict[str, Any]:
        data = load_yaml(self.path)
        cfg = _provider_map(data).get(provider_id)
        if not isinstance(cfg, dict):
            raise CatalogAdminError(f"unknown provider: {provider_id}")
        return cfg

    def redact(self, provider_id: str, cfg: dict[str, Any],
               *, model_counts: dict[str, int] | None = None) -> dict[str, Any]:
        status = self.key_status(provider_id, cfg)
        out = {
            "id": provider_id,
            "name": str(cfg.get("name") or provider_id),
            "base_url": str(cfg.get("base_url") or ""),
            "models_url": str(cfg.get("models_url") or ""),
            "api_key_env": str(cfg.get("api_key_env") or ""),
            "enabled": _bool(cfg.get("enabled"), True),
            "priority": int(cfg.get("priority", 0) or 0),
            "mdev_provider": str(cfg.get("mdev_provider") or ""),
            "allow_private": _bool(cfg.get("allow_private"), False),
            "trust_reported_cost": _bool(cfg.get("trust_reported_cost"), True),
            "trains_on_data": (
                str(cfg.get("trains_on_data") or "").strip().lower()
                if str(cfg.get("trains_on_data") or "").strip().lower()
                in DATA_POLICY_VALUES else "unknown"
            ),
            "balance": cfg.get("balance") if isinstance(cfg.get("balance"), dict) else {"type": "none"},
            "discovery": cfg.get("discovery") if isinstance(cfg.get("discovery"), dict) else {},
            "headers": sorted(str(k) for k in (cfg.get("headers") or {}) if str(k)),
            **status,
        }
        if model_counts is not None:
            out["models"] = int(model_counts.get(provider_id, 0))
        return out

    def key_status(self, provider_id: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = cfg if cfg is not None else self.provider(provider_id)
        env = str(cfg.get("api_key_env") or "")
        inline = bool(cfg.get("api_key"))
        envelope = self.secret_store.get(provider_id)
        source = "none"
        configured = False
        if env and os.environ.get(env):
            source = "env"
            configured = True
        if inline:
            source = "inline"
            configured = True
        if envelope is not None:
            source = "secret"
            configured = True
        locked = False
        error = None
        if envelope is not None:
            try:
                locked = self._box() is None
            except SecretError as exc:
                # An unreadable or malformed master key must leave the provider
                # view usable; the UI shows the reason instead of a 500.
                locked = True
                error = str(exc)
        status = {
            "has_key": configured,
            "key_source": "locked" if locked else source,
            "key_locked": locked,
        }
        if error:
            status["key_error"] = error
        return status

    # ---- mutations ------------------------------------------------------
    def upsert(self, provider_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = load_yaml(self.path)
        providers = _provider_map(data)
        existing = providers.get(provider_id)
        if existing is not None and not isinstance(existing, dict):
            existing = None
        record = validate_provider(provider_id, payload, existing=existing)
        # A changed origin invalidates the encrypted key by construction. Remove
        # it so a stale envelope cannot be silently paired with a new host.
        if existing and existing.get("base_url") and record.get("base_url"):
            try:
                if origin_of(str(existing["base_url"])) != origin_of(str(record["base_url"])):
                    self.secret_store.delete(provider_id)
            except Exception:
                pass
        providers[provider_id] = record
        save_yaml(self.path, data)
        return self.redact(provider_id, record)

    def delete(self, provider_id: str) -> None:
        data = load_yaml(self.path)
        providers = _provider_map(data)
        if provider_id not in providers:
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
        del providers[provider_id]
        self.secret_store.delete(provider_id)
        save_yaml(self.path, data)

    # ---- write-only secrets --------------------------------------------
    def _box(self) -> SecretBox | None:
        loaded = load_master_key(self.master_key_path)
        return SecretBox(loaded[0]) if loaded else None

    def set_key(self, provider_id: str, key: str,
                *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        key = (key or "").strip()
        if not key:
            raise CatalogAdminError("key must not be empty")
        cfg = cfg if cfg is not None else self.provider(provider_id)
        try:
            box = self._box()
        except SecretError as exc:
            raise MasterKeyMissing(f"master key is not usable: {exc}") from exc
        if box is None:
            raise MasterKeyMissing(
                "master key is not configured; mount it before saving provider keys"
            )
        envelope = box.encrypt(key, provider_id=provider_id,
                               base_url=str(cfg.get("base_url") or ""))
        self.secret_store.set(provider_id, envelope)
        return self.redact(provider_id, cfg)

    def clear_key(self, provider_id: str,
                  *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = cfg if cfg is not None else self.provider(provider_id)
        self.secret_store.delete(provider_id)
        return self.redact(provider_id, cfg)

    def migrate_inline_key(self, provider_id: str) -> dict[str, Any]:
        """Encrypt a legacy literal api_key and remove it from YAML."""
        data = load_yaml(self.path)
        cfg = _provider_map(data).get(provider_id)
        if not isinstance(cfg, dict):
            raise CatalogAdminError(f"unknown provider: {provider_id}")
        plaintext = str(cfg.get("api_key") or "")
        if not plaintext:
            return self.redact(provider_id, cfg)
        box = self._box()
        if box is None:
            raise MasterKeyMissing(
                "master key is not configured; mount it before migrating provider keys"
            )
        envelope = box.encrypt(plaintext, provider_id=provider_id,
                               base_url=str(cfg.get("base_url") or ""))
        self.secret_store.set(provider_id, envelope)
        del cfg["api_key"]
        save_yaml(self.path, data)
        return self.redact(provider_id, cfg)

    # ---- models.dev -----------------------------------------------------
    def catalog(self, query: str = "", *, compatible_only: bool = True) -> list[dict[str, Any]]:
        data = modelsdev.load_snapshot(self.modelsdev_path)
        return modelsdev.search_providers(data, query, compatible_only=compatible_only)

    def prefill(self, provider_id: str) -> dict[str, Any]:
        data = modelsdev.load_snapshot(self.modelsdev_path)
        provider = data.get(provider_id)
        if not isinstance(provider, dict):
            raise CatalogAdminError(f"unknown models.dev provider: {provider_id}")
        record = modelsdev.provider_record(provider_id, provider)
        if not record["compatible"]:
            raise CatalogAdminError(
                f"{record['name']} uses {record['npm'] or 'a native SDK'}; "
                "only OpenAI-compatible providers can be added directly"
            )
        api = str(record.get("api") or "").rstrip("/")
        return {
            "id": provider_id,
            "name": record["name"],
            "base_url": api,
            "api_key_env": record["env"][0] if record["env"] else "",
            "mdev_provider": provider_id,
            "enabled": True,
            "priority": 0,
            "trains_on_data": "unknown",
            "trust_reported_cost": True,
            "discovery": {"enabled": True},
            "models": modelsdev.provider_models(data, provider_id),
        }

    def provider_models(self, provider_id: str) -> list[dict[str, Any]]:
        data = modelsdev.load_snapshot(self.modelsdev_path)
        return modelsdev.provider_models(data, provider_id)
