"""Admin API for the router catalog, providers and write-only keys.

The tracker already exposes usage views; these routes are the control plane.
They are intentionally thin: validation and file handling live in
``catalog_admin``/``router_admin``, and the gateway runtime is only used for
inventory and reloads.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from balance import capacity_reason
from selector import (
    effective,
    efforts_for,
    eligibility_reason,
    preset_estimate,
    rank_candidates,
    score,
)
from worktracker import modelsdev
from worktracker.catalog_admin import CatalogAdmin, CatalogAdminError, catalog_digest
from worktracker.netguard import OutboundURLError
from worktracker.provider_probe import ProbeError, probe_models
from worktracker.router_admin import (
    RouterAdmin,
    RouterOverrides,
    validate_provider_balance,
)
from worktracker.secrets import MasterKeyMissing, SecretError, SecretStore, load_master_key

router = APIRouter()


def _auth(scope: str, *, require_configured: bool = True):
    async def dependency(request: Request) -> str:
        from worktracker.api import Auth
        return await Auth(scope, require_configured=require_configured)(request)

    return dependency


def _path(request: Request) -> pathlib.Path:
    root = getattr(request.app.state, "wt_config_dir", None)
    if root is None:
        raise HTTPException(409, "catalog directory is not configured")
    return pathlib.Path(root) / "catalog.yaml"


def _admin(request: Request) -> CatalogAdmin:
    runtime = getattr(request.app.state, "wt_runtime", None)
    state_dir = pathlib.Path(
        getattr(request.app.state, "wt_state_dir", None) or _path(request).parent)
    if runtime is not None:
        return CatalogAdmin(
            _path(request),
            secret_store=runtime.provider_secrets,
            modelsdev_path=runtime.state.path / "models_dev.json",
        )
    return CatalogAdmin(
        _path(request),
        secret_store=SecretStore(state_dir / "provider-secrets.json"),
        modelsdev_path=state_dir / "models_dev.json",
    )


MODELS_DEV_URL = "https://models.dev/api.json"


async def _fetch_modelsdev() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        response = await client.get(MODELS_DEV_URL, headers={"accept": "application/json"})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload:
        raise ValueError("models.dev returned an empty catalog")
    return payload


async def _ensure_modelsdev(admin: CatalogAdmin) -> dict[str, Any]:
    """Use the private snapshot, fetching it once when refresh has not run yet."""
    data = modelsdev.load_snapshot(admin.modelsdev_path)
    if data:
        return data
    try:
        data = await _fetch_modelsdev()
    except Exception as exc:
        raise HTTPException(
            502, "models.dev catalog is unavailable; retry after the router refresh"
        ) from exc
    await asyncio.to_thread(modelsdev.write_snapshot, admin.modelsdev_path, data)
    return data


def _runtime(request: Request):
    runtime = getattr(request.app.state, "wt_runtime", None)
    if runtime is None:
        raise HTTPException(409, "router runtime requires APP_MODE=all")
    return runtime


def _reload(request: Request) -> None:
    runtime = getattr(request.app.state, "wt_runtime", None)
    if runtime is None:
        return
    try:
        runtime.reload()
    except Exception as exc:
        # The catalog file is already on disk; surface the real reason instead of
        # letting Starlette turn it into an opaque "Internal Server Error".
        raise HTTPException(500, f"saved, but reload failed: {exc}") from exc


def _require_all(request: Request) -> None:
    if getattr(request.app.state, "wt_app_mode", "") != "all":
        raise HTTPException(409, "router editing requires APP_MODE=all")


async def _body(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "request body must be JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "request body must be an object")
    return payload


def _encryption() -> dict[str, Any]:
    try:
        loaded = load_master_key()
    except SecretError as exc:
        return {"configured": False, "error": str(exc)}
    if loaded is None:
        return {"configured": False}
    return {"configured": True, "path": str(loaded[1])}


def _router_admin(request: Request) -> RouterOverrides | RouterAdmin:
    """Editable catalog sections, honouring edits stored in the tracker."""
    store = getattr(request.app.state, "wt_store", None)
    base = RouterAdmin(_path(request))
    if store is None:
        return base
    runtime = getattr(request.app.state, "wt_runtime", None)
    if runtime is not None:
        secret_store = runtime.provider_secrets
    else:
        state_dir = pathlib.Path(
            getattr(request.app.state, "wt_state_dir", None) or _path(request).parent)
        secret_store = SecretStore(state_dir / "provider-secrets.json")
    return RouterOverrides(base, store, secret_store=secret_store)


def _provider_config(request: Request, provider_id: str) -> dict[str, Any]:
    """The effective provider config, including edits stored in the tracker."""
    data = _router_admin(request).applied()
    providers = data.get("providers")
    cfg = providers.get(provider_id) if isinstance(providers, dict) else None
    if not isinstance(cfg, dict):
        raise CatalogAdminError(f"unknown provider: {provider_id}")
    return cfg


def _provider_present(request: Request, provider_id: str) -> bool:
    data = _router_admin(request).applied()
    providers = data.get("providers")
    return isinstance(providers, dict) and provider_id in providers


def _counts(runtime) -> dict[str, int]:
    counts: dict[str, int] = {}
    for model in runtime.models.values():
        counts[model.provider] = counts.get(model.provider, 0) + 1
    return counts


@router.get("/settings/router", dependencies=[Depends(_auth("read"))])
async def router_overview(request: Request):
    admin = _admin(request)
    runtime = getattr(request.app.state, "wt_runtime", None)
    counts = _counts(runtime) if runtime is not None else {}
    router_admin = _router_admin(request)
    settings = router_admin.settings()
    data = {
        "writable": getattr(request.app.state, "wt_app_mode", "") == "all",
        "providers": admin.providers(counts, data=router_admin.applied()),
        "encryption": _encryption(),
        **settings,
    }
    if runtime is not None:
        data["discovery"] = _discovery(runtime)
        data["models"] = {
            "curated": len(runtime.catalog.models),
            "discovered": len(runtime.discovered),
            "canonical": len(runtime.model_index.canonical_groups),
        }
        data["status"] = {
            "providers": {
                pid: {
                    "enabled": provider.enabled,
                    "balance_cached": runtime.state.balance_any(pid),
                    **runtime.provider_secret_status.get(pid, {}),
                }
                for pid, provider in runtime.catalog.providers.items()
            },
        }
    return data


def _discovery(runtime) -> dict[str, Any]:
    import json

    out: dict[str, Any] = {
        "enabled": bool((runtime.catalog.policy.get("discovery") or {}).get("enabled", True)),
        "models": len(runtime.discovered),
    }
    path = runtime.state.path / "discovered.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
            out["fetched_at"] = data.get("fetched_at")
            out["providers"] = data.get("providers", {})
        except Exception:
            pass
    return out


@router.get("/settings/router/models", dependencies=[Depends(_auth("read"))])
async def router_models(request: Request, q: str = "", provider: str | None = None,
                        source: str | None = None, kind: str | None = None,
                        available: bool | None = None):
    runtime = _runtime(request)
    items = runtime.model_index.list_models(runtime.state)
    overrides = runtime.catalog.model_overrides
    blocked = runtime.catalog.blocklist
    needle = q.strip().lower()
    out = []
    for item in items:
        model_id = str(item.get("id") or "")
        router_meta = item.get("router") or {}
        if provider and str(router_meta.get("provider") or "") != provider:
            continue
        if source and str(router_meta.get("source") or "") != source:
            continue
        if kind and str(router_meta.get("kind") or item.get("kind") or "") != kind:
            continue
        if available is not None and bool(router_meta.get("available", item.get("available"))) is not available:
            continue
        if needle and needle not in model_id.lower() and needle not in str(
                router_meta.get("canonical") or "").lower() and needle not in str(
                router_meta.get("provider") or "").lower() and needle not in str(
                router_meta.get("upstream") or "").lower():
            continue
        enriched = dict(item)
        enriched["router"] = dict(router_meta)
        enriched["override"] = overrides.get(model_id) or {}
        enriched["blocked"] = model_id in blocked
        out.append(enriched)
    return {"models": out, "count": len(out),
            "benchmarks": runtime.ranks.benchmark_names()}


def _recent_errors(runtime, limit: int) -> list[dict[str, Any]]:
    """Tail the decision log for failures, newest first.

    The log is the router's own record of why a call failed, so the health page
    can show the same reasons the routing loop saw without a separate database.
    """
    path = pathlib.Path(getattr(runtime, "decisions_file", None)
                        or runtime.state.path / "decisions.jsonl")
    if not path.exists():
        return []
    from collections import deque

    lines: deque[str] = deque(maxlen=max(limit * 10, limit))
    try:
        with path.open(errors="replace") as handle:
            for line in handle:
                lines.append(line)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except Exception:
            continue
        if not (record.get("error") or record.get("outcome") == "error"):
            continue
        out.append({
            "ts": record.get("ts"),
            "request_id": record.get("request_id"),
            "requested": record.get("requested"),
            "preset": record.get("preset"),
            "chosen": record.get("chosen"),
            "error": record.get("error") or record.get("outcome"),
            "tried": (record.get("tried") or [])[-3:],
            "rejected": (record.get("rejected") or [])[:3],
        })
        if len(out) >= limit:
            break
    return out


@router.get("/settings/router/health", dependencies=[Depends(_auth("read"))])
async def router_health(request: Request, limit: int = 20):
    """Per-model, per-provider and per-router availability for the dashboard.

    A model can be missing from routing for several independent reasons; this
    endpoint reports the first one the selector would use, plus the raw cooldown
    and failure counters so an operator can tell a short cooldown from a broken
    provider.
    """
    runtime = _runtime(request)
    state = runtime.state
    catalog = runtime.catalog
    providers = catalog.providers
    policy = catalog.policy or {}
    blocklist = set(catalog.blocklist or [])
    failures_policy = policy.get("failures") or {}

    models_out: list[dict[str, Any]] = []
    for model_id, model in runtime.models.items():
        cost_in, cost_out, context, tools = effective(model, runtime.ranks)
        reason = eligibility_reason(model, runtime.ranks, state, providers,
                                    policy, blocklist)
        cooldown = state.cooldown_remaining(model_id)
        if reason is None:
            status = "available"
        elif cooldown > 0 or "cooling down" in reason:
            status = "cooling"
        elif "blocklist" in reason:
            status = "blocked"
        elif "disabled" in reason:
            status = "disabled"
        else:
            status = "unavailable"
        failure = state.get_model_failures(model_id)
        models_out.append({
            "id": model_id,
            "provider": model.provider,
            "upstream": model.upstream,
            "status": status,
            "reason": reason,
            "enabled": bool(model.enabled),
            "cooldown_remaining": round(cooldown, 1),
            "failures": failure["count"],
            "last_error": failure["last_error"],
            "cost_in": cost_in,
            "cost_out": cost_out,
            "context": context,
            "tools": tools,
            "efforts": efforts_for(model, runtime.ranks),
        })

    providers_out: list[dict[str, Any]] = []
    for provider_id, provider in providers.items():
        reason = None
        if not provider.enabled:
            reason = (f"missing {provider.api_key_env}"
                      if provider.api_key_env and not provider.api_key
                      else "disabled in catalog")
        else:
            reason = capacity_reason(provider, state)
            if (reason is None and failures_policy.get("enabled", True)
                    and state.is_provider_failed(provider_id, failures_policy)):
                reason = "excluded after consecutive failures"
        failure = state.get_provider_failures(provider_id)
        providers_out.append({
            "id": provider_id,
            "enabled": bool(provider.enabled),
            "status": "available" if reason is None else "unavailable",
            "reason": reason,
            "balance": provider.balance,
            "failures": failure["count"],
            "last_error": failure["last_error"],
            "models": sum(1 for model in runtime.models.values()
                          if model.provider == provider_id),
        })

    routers_out: list[dict[str, Any]] = []
    for name, preset in catalog.presets.items():
        estimate = preset_estimate(catalog, name, runtime.ranks, state, runtime.models)
        routers_out.append({
            "id": name,
            "max_cost": preset.get("max_cost"),
            "min_context": preset.get("min_context"),
            "require_tools": bool(preset.get("require_tools")),
            "effort": preset.get("effort") or None,
            "candidates": estimate["candidates"],
            "available": estimate["available"],
            "cooling": estimate["cooling"],
            "top_model": estimate.get("top_model"),
            "approx_cost_per_1m": estimate.get("approx_cost_per_1m"),
            "reason": None if estimate["available"] else "no eligible candidate",
        })

    limit = max(1, min(int(limit), 100))
    counts: dict[str, int] = {}
    for item in models_out:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "models": models_out,
        "providers": providers_out,
        "routers": routers_out,
        "errors": _recent_errors(runtime, limit),
        "counts": counts,
    }


@router.get("/settings/router/presets/{name}/candidates",
            dependencies=[Depends(_auth("read"))])
async def preset_candidates(name: str, request: Request):
    """Benchmark-ranked eligible models for a preset, ignoring any pinned order.

    The dashboard uses this to seed/snapshot a user-defined router in the default
    benchmark order before the operator reorders it.
    """
    runtime = _runtime(request)
    preset = runtime.catalog.presets.get(name)
    if preset is None:
        raise HTTPException(404, f"unknown preset {name}")
    candidates, _ = rank_candidates(
        runtime.catalog, name, runtime.ranks, runtime.state, runtime.models,
        required_context=0, ignore_order=True)
    out = []
    for model in candidates:
        cost_in, cost_out, context, _ = effective(model, runtime.ranks)
        raw_score = score(model, preset, runtime.ranks, None)
        out.append({
            "id": model.id,
            "provider": model.provider,
            "upstream": model.upstream,
            "canonical": getattr(model, "canonical", None),
            "score": round(raw_score, 4) if raw_score is not None else None,
            "cost_in": cost_in,
            "cost_out": cost_out,
            "context": context,
        })
    return {"preset": name, "candidates": out, "count": len(out)}


@router.post("/settings/router/presets/{name}/rename",
             dependencies=[Depends(_auth("admin"))])
async def rename_preset(name: str, request: Request):
    """Rename a router, keeping its candidates, weights and caps under the new id."""
    _require_all(request)
    payload = await _body(request)
    new = str(payload.get("name") or "").strip()
    store = getattr(request.app.state, "wt_store", None)
    if store is None:
        raise HTTPException(409, "no tracker store to rename a preset; edit catalog.yaml instead")
    previous = store.router_overrides()
    admin = RouterOverrides(RouterAdmin(_path(request)), store)
    try:
        admin.rename_preset(name, new)
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        _reload(request)
    except HTTPException:
        # A rename the runtime will not load must not linger: put the stored
        # edits back exactly as they were before the attempt.
        if previous is not None:
            store.save_router_overrides(previous["sections"], catalog_digest(_path(request)))
        _reload_quietly(request)
        raise
    return {"ok": True, "preset": new}


@router.put("/settings/router/settings",
            dependencies=[Depends(_auth("admin"))])
async def router_settings(request: Request):
    _require_all(request)
    payload = await _body(request)
    path = _path(request)
    store = getattr(request.app.state, "wt_store", None)
    admin = _router_admin(request)
    if store is None:
        # No tracker store: edit the catalog file in place as before.
        snapshot = path.read_bytes() if path.exists() else None
        try:
            admin.update(payload)
        except CatalogAdminError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            # Disk or serialization failures (e.g. a read-only catalog.yaml)
            # must name the cause rather than surface as a bare 500.
            raise HTTPException(500, f"could not save catalog: {exc}") from exc
        try:
            _reload(request)
        except HTTPException:
            if snapshot is not None:
                path.write_bytes(snapshot)
                _reload_quietly(request)
            raise
        return {"ok": True}
    # The tracker keeps the edits durable; the catalog itself may be read-only.
    previous = store.router_overrides()
    stored = dict(previous["sections"]) if previous else {}
    try:
        admin.update(payload)
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        _reload(request)
    except HTTPException:
        # A rejected catalog must not linger: put the previous edits back.
        store.save_router_overrides(stored, catalog_digest(path))
        _reload_quietly(request)
        raise
    return {"ok": True}


def _reload_quietly(request: Request) -> None:
    runtime = getattr(request.app.state, "wt_runtime", None)
    if runtime is not None:
        try:
            runtime.reload()
        except Exception:
            pass


@router.delete("/settings/router/overrides",
               dependencies=[Depends(_auth("admin"))])
async def router_discard_overrides(request: Request):
    """Forget every catalog edit and fall back to the shipped defaults."""
    _require_all(request)
    store = getattr(request.app.state, "wt_store", None)
    if store is None:
        raise HTTPException(409, "no tracker store to reset; edit catalog.yaml instead")
    try:
        RouterOverrides(RouterAdmin(_path(request)), store).discard()
    except CatalogAdminError as exc:
        raise HTTPException(500, str(exc)) from exc
    _reload(request)
    return {"ok": True}


@router.get("/settings/router/catalog", dependencies=[Depends(_auth("read"))])
async def router_catalog(request: Request, q: str = "", compatible: bool = True):
    admin = _admin(request)
    await _ensure_modelsdev(admin)
    try:
        return {"providers": admin.catalog(q, compatible_only=compatible)}
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/settings/router/catalog/{provider_id}",
            dependencies=[Depends(_auth("read"))])
async def router_catalog_prefill(request: Request, provider_id: str):
    admin = _admin(request)
    await _ensure_modelsdev(admin)
    try:
        return admin.prefill(provider_id)
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/settings/router/providers", dependencies=[Depends(_auth("admin"))])
async def router_provider_create(request: Request):
    payload = await _body(request)
    provider_id = str(payload.get("id") or "").strip()
    if not provider_id:
        raise HTTPException(400, "provider id is required")
    return await _provider_upsert(request, provider_id, payload)


@router.put("/settings/router/providers/{provider_id}",
            dependencies=[Depends(_auth("admin"))])
async def router_provider_update(request: Request, provider_id: str):
    return await _provider_upsert(request, provider_id, await _body(request))


async def _provider_upsert(request: Request, provider_id: str, payload: dict[str, Any]):
    _require_all(request)
    admin = _router_admin(request)
    try:
        if isinstance(admin, RouterOverrides):
            # The image ships catalog.yaml read-only, so provider edits live in
            # the tracker's durable override layer and are reapplied on reload.
            record = admin.upsert_provider(provider_id, payload)
            result = _admin(request).redact(provider_id, record)
        else:
            result = _admin(request).upsert(provider_id, payload)
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True, "provider": result}


@router.delete("/settings/router/providers/{provider_id}",
               dependencies=[Depends(_auth("admin"))])
async def router_provider_delete(request: Request, provider_id: str):
    _require_all(request)
    admin = _router_admin(request)
    try:
        if isinstance(admin, RouterOverrides):
            admin.delete_provider(provider_id)
        else:
            _admin(request).delete(provider_id)
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True}


@router.put("/settings/router/providers/{provider_id}/balance",
            dependencies=[Depends(_auth("admin"))])
async def router_provider_balance(request: Request, provider_id: str):
    """Set a provider's daily cap / balance source without rewriting catalog.yaml.

    On a deployment the shipped catalog is read-only, so the cap is stored in the
    durable override layer and reapplied on reload. A writable catalog (no store)
    falls back to editing the file directly.
    """
    _require_all(request)
    payload = await _body(request)
    if not _provider_present(request, provider_id):
        raise HTTPException(404, f"unknown provider: {provider_id}")
    admin = _router_admin(request)
    balance: Any
    try:
        if isinstance(admin, RouterOverrides):
            balance = admin.set_provider_balance(provider_id, payload.get("balance"))
        else:
            result = _admin(request).upsert(
                provider_id, {"balance": validate_provider_balance(payload.get("balance"))})
            balance = result.get("balance")
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True, "balance": balance}


@router.delete("/settings/router/providers/{provider_id}/balance",
               dependencies=[Depends(_auth("admin"))])
async def router_provider_balance_clear(request: Request, provider_id: str):
    _require_all(request)
    if not _provider_present(request, provider_id):
        raise HTTPException(404, f"unknown provider: {provider_id}")
    admin = _router_admin(request)
    try:
        if isinstance(admin, RouterOverrides):
            admin.clear_provider_balance(provider_id)
        else:
            _admin(request).upsert(provider_id, {"balance": {"type": "none"}})
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True}


@router.put("/settings/router/providers/{provider_id}/key",
            dependencies=[Depends(_auth("admin"))])
async def router_provider_key(request: Request, provider_id: str):
    _require_all(request)
    payload = await _body(request)
    key = str(payload.get("key") or "")
    try:
        cfg = _provider_config(request, provider_id)
        result = _admin(request).set_key(provider_id, key, cfg=cfg)
    except MasterKeyMissing as exc:
        raise HTTPException(409, str(exc)) from exc
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True, "provider": result}


@router.delete("/settings/router/providers/{provider_id}/key",
               dependencies=[Depends(_auth("admin"))])
async def router_provider_key_delete(request: Request, provider_id: str):
    _require_all(request)
    try:
        cfg = _provider_config(request, provider_id)
        result = _admin(request).clear_key(provider_id, cfg=cfg)
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True, "provider": result}


@router.post("/settings/router/providers/{provider_id}/migrate-key",
             dependencies=[Depends(_auth("admin"))])
async def router_provider_key_migrate(request: Request, provider_id: str):
    _require_all(request)
    try:
        result = _admin(request).migrate_inline_key(provider_id)
    except MasterKeyMissing as exc:
        raise HTTPException(409, str(exc)) from exc
    except CatalogAdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    _reload(request)
    return {"ok": True, "provider": result}


@router.post("/settings/router/providers/{provider_id}/test",
             dependencies=[Depends(_auth("admin"))])
async def router_provider_test(request: Request, provider_id: str):
    runtime = _runtime(request)
    provider = runtime.catalog.providers.get(provider_id)
    if provider is None:
        raise HTTPException(404, f"unknown provider: {provider_id}")
    try:
        result = await asyncio.to_thread(
            probe_models,
            provider.base_url,
            models_url=provider.models_url,
            headers=provider.auth_headers(),
            allow_private=provider.allow_private,
        )
    except ProbeError as exc:
        raise HTTPException(400, str(exc)) from exc
    return result


@router.post("/settings/router/discover", dependencies=[Depends(_auth("admin"))])
async def router_discover(request: Request):
    runtime = _runtime(request)
    from discovery import sync_discovered

    client = httpx.Client()
    try:
        result = await asyncio.to_thread(
            sync_discovered, runtime.catalog, runtime.state.path, client)
    except (OutboundURLError, OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        client.close()
    runtime.reload()
    return {"ok": True, "discovery": result,
            "models": len(runtime.discovered)}
