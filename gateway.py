"""llm-auto-router gateway: OpenAI-compatible proxy with policy routing.

POST /v1/chat/completions  model: "low" | "medium" | "high" | "orchestrator" | "coder"
                           ("router/<preset>" tolerated; "direct/<provider>/<upstream>" bypasses routing)
                           header x-oc-kind: primary|compaction|title|generate
                           (aux kinds are forced to policy.aux_preset)
GET  /v1/models            list exposed virtual models
GET  /v1/status            selector view: providers, balances, cooldowns, usage, ranks
GET  /v1/spend             live spending snapshot (today, all-time, providers, recent)
GET  /v1/history           durable PostgreSQL history (range, projects, breakdowns)
GET  /dashboard            live spending dashboard (HTML)
GET  /dashboard/history    long-range usage and work dashboard (HTML)
POST /v1/work/events       record human/AI work activity (no prompts or responses)
POST /v1/reload            re-read catalog.yaml + state/ranks.json
POST /v1/reset-failures    clear failure counters, backoff and cooldowns
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pathlib
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

import balance as balance_mod
from catalog import ROOT, Catalog, Model, apply_provider_secrets, load_dotenv, normalize_data_policy
from discovery import load_discovered, sync_discovered
from model_index import ModelIndex
from selector import (
    Ranks,
    cache_input_cost,
    context_error,
    context_requirement,
    effective,
    efforts_for,
    largest_context,
    nearest_effort,
    preset_estimate,
    rank_for_request,
)
from sse import StreamNormalizer, delta_chars
from state import State
from titles import TitleCache
from tracker import PostgresUsage
from worktracker import attribution
from worktracker import jobs as job_profiles
from worktracker import skills as skill_registry
from worktracker.api import page as worktracker_page
from worktracker.api import router as worktracker_router
from worktracker.api import waka as worktracker_waka
from worktracker.budgets import BudgetGate, RemoteBudgetClient, free_only_payload
from worktracker.budgets import payload as budget_payload
from worktracker.catalog_admin import catalog_digest, load_yaml
from worktracker.config import Settings as WorktrackerSettings
from worktracker.pr_review import start_pr_review_worker, stop_pr_review_worker
from worktracker.pr_review_api import router as pr_review_router
from worktracker.refresh_scheduler import start_alerts, start_scheduler
from worktracker.router_admin import apply_sections
from worktracker.secrets import SecretStore
from worktracker.security_headers import install_security_headers
from worktracker.skills_api import router as skills_router
from worktracker.skills_catalog import router as skills_catalog
from worktracker.store import TrackerStore

FAILOVER_STATUSES = {401, 403, 408, 409, 429, 500, 502, 503, 504}
APP_MODE = (os.environ.get("APP_MODE") or "all").strip().lower()
if APP_MODE not in {"all", "router", "tracker"}:
    APP_MODE = "all"
EST_CHARS_PER_TOKEN = 4
DECISIONS_MAX_BYTES = 64 * 1024 * 1024


def _cached_tokens(usage: dict) -> int:
    """Prompt tokens served from a provider cache, when reported.

    DeepSeek exposes ``prompt_cache_hit_tokens``; OpenAI-compatible providers
    use ``prompt_tokens_details.cached_tokens``. Cached input is much cheaper
    than fresh input, so billing it at the normal input price overstates spend.
    """
    value = usage.get("prompt_cache_hit_tokens")
    if value is None:
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict):
            value = details.get("cached_tokens")
    if value is None:
        value = usage.get("cache_read_input_tokens")
    if value is None:
        return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


MAX_REJECTED_LOGGED = 40
HOST = os.environ.get("ROUTER_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", os.environ.get("ROUTER_PORT", "4141")))
DASHBOARD_URL = f"http://{HOST}:{PORT}/dashboard"

# --------------------------------------------------------------------------- /v1 auth
# Router API keys: ROUTER_API_KEY (single) or ROUTER_API_KEYS (comma-separated).
# A key authenticates Bearer tokens on /v1 routes.  When no key is configured
# anywhere (no env key and no active DB key), /v1 stays open for backward
# compatibility; creating the first router key in the UI turns enforcement on.
_V1_ALLOWED: dict[str, set[str]] = {
    "router": {"router"},
    "read": {"read"},
    "editor": {"read"},
    "hook": {"hook"},
    "admin": {"router", "read", "hook", "admin"},
}
_V1_REQUIRED: dict[str, set[str]] = {
    "chat": {"router"},
    "models": {"router", "read"},
    "status": {"read"},
    "spend": {"read"},
    "history": {"read"},
    "work": {"hook"},
    "reload": {"admin"},
    "reset": {"admin"},
}


def _extract_bearer(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return None


def _env_router_keys() -> list[str]:
    single = (os.environ.get("ROUTER_API_KEY") or "").strip()
    multi = (os.environ.get("ROUTER_API_KEYS") or "").strip()
    keys: list[str] = []
    if single:
        keys.append(single)
    if multi:
        keys.extend(k.strip() for k in multi.split(",") if k.strip())
    return keys


def _env_token_scopes(settings) -> dict[str, str]:
    """Map a bearer token to its scope from env tracker tokens + router keys."""
    out: dict[str, str] = {}
    if settings is None:
        return out
    for token, scope in settings.tokens().items():
        if token:
            out[token] = scope
    for key in _env_router_keys():
        # A token that is both a tracker token and a router key keeps its
        # tracker scope: overwriting it with "router" would silently drop
        # admin/read/hook rights. Admin already includes router access.
        out.setdefault(key, "router")
    return out


def _v1_scope_allows(token_scope: str, required: set[str]) -> bool:
    if token_scope == "admin":
        return True
    return bool(_V1_ALLOWED.get(token_scope, set()) & required)


def _any_v1_auth_configured(settings, store) -> bool:
    if settings and settings.tokens():
        return True
    if settings and settings.router_auth_enabled:
        return True
    if store is not None:
        try:
            if store.has_active_api_keys():
                return True
        except Exception:
            pass
    return False


def v1_auth(required: str = "router"):
    """FastAPI dependency factory: require a bearer key with the given /v1 scope."""

    async def _auth(request: Request):
        settings = getattr(request.app.state, "wt_settings", None)
        store = getattr(request.app.state, "wt_store", None)

        token = _extract_bearer(request)
        token_scope: str | None = None

        if token:
            # 1. Env tokens (tracker tokens + router keys)
            for env_token, scope in _env_token_scopes(settings).items():
                if secrets.compare_digest(token.encode("utf-8"),
                                          str(env_token).encode("utf-8")):
                    token_scope = scope
                    break
            # 2. DB keys (all/tracker mode only)
            if token_scope is None and store is not None:
                try:
                    key = await asyncio.to_thread(store.resolve_api_key, token)
                    if key:
                        token_scope = key["scope"]
                        await asyncio.to_thread(store.touch_api_key, key["id"])
                except Exception:
                    pass

        # 3. No auth configured anywhere. Local development can opt into open
        # mode; remote/unconfigured deployments fail closed.
        if not _any_v1_auth_configured(settings, store):
            if getattr(settings, "router_allow_open", False):
                return
            raise HTTPException(
                status_code=401,
                detail="router auth is not configured; set ROUTER_API_KEY or ROUTER_ALLOW_OPEN=1 for local development",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 4. Missing or invalid token
        if token_scope is None:
            raise HTTPException(
                status_code=401,
                detail="invalid or missing API key",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 5. Scope check
        if not _v1_scope_allows(token_scope, _V1_REQUIRED[required]):
            raise HTTPException(
                status_code=403,
                detail=f"token scope '{token_scope}' cannot perform this action",
            )

    return _auth


class UpstreamFail(Exception):
    def __init__(self, status: int, detail: str, latency_ms: int | None = None,
                 ttft_ms: int | None = None, *, parallel: bool = False,
                 provider_limit: int | None = None,
                 retry_after: float | None = None):
        self.status = status
        self.detail = detail[:500]
        self.latency_ms = latency_ms
        self.ttft_ms = ttft_ms
        # A slot-based concurrency throttle is transient and must be reported as
        # such so the router can fail over (explicit models) or explain the wait.
        self.parallel = parallel
        self.provider_limit = provider_limit
        self.retry_after = retry_after


# A parallel-slot throttle frees in seconds. Retry the same model a couple of
# times (waiting for a provider slot) before spending a failover attempt.
PARALLEL_RETRY_DELAY = 0.5
PARALLEL_RETRIES = 2
_PARALLEL_LIMIT_RE = re.compile(r"current\s+limit\s*:?\s*(\d+)", re.IGNORECASE)
_PARALLEL_HINTS = ("max_parallel_requests", "max concurrent requests",
                   "concurrency limit", "too many concurrent")


def _is_parallel_throttle(status: int, detail: str) -> bool:
    """True when a 429 only reports that the provider's parallel slots are busy.

    Such a throttle is transient and must not count as a model/provider failure
    or take the advertised Retry-After at face value: LiteLLM-based free tiers
    report the whole quota window (e.g. 18000 s) for a slot that frees in
    seconds.
    """
    if status != 429:
        return False
    text = detail.lower()
    return any(hint in text for hint in _PARALLEL_HINTS)


def _parallel_limit(detail: str) -> int | None:
    """Extract ``Current limit: N`` from a provider's parallel-throttle body."""
    match = _PARALLEL_LIMIT_RE.search(detail)
    if not match:
        return None
    value = int(match.group(1))
    return value if 0 < value <= 256 else None


class ProviderGate:
    """Track and cap concurrent upstream requests for one provider.

    The cap starts unlimited. A provider that reports ``max_parallel_requests``
    teaches the gate its limit on the first throttle; later requests queue here
    instead of racing into another 429. In-flight work is counted even before a
    limit is known, so learning the limit immediately accounts for requests
    that are already running.

    The gate is per process. Run one router worker per upstream key; separate
    workers or replicas each allow the learned cap.
    """

    # An abandoned streaming generator must not hold a slot forever; after this
    # long the lease is reclaimed.
    STALE_LEASE_SECONDS = 3600.0

    def __init__(self) -> None:
        self._active: dict[int, float] = {}
        self._limit = 0
        self._next_token = 0
        self._cond = asyncio.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def inflight(self) -> int:
        return len(self._active)

    def _reap(self) -> bool:
        cutoff = time.monotonic() - self.STALE_LEASE_SECONDS
        removed = False
        for token, started in list(self._active.items()):
            if started < cutoff:
                self._active.pop(token, None)
                removed = True
        return removed

    async def acquire(self) -> int:
        async with self._cond:
            while True:
                if self._reap():
                    # A stale lease freed a slot; let the other waiters re-check.
                    self._cond.notify_all()
                if not self._limit or len(self._active) < self._limit:
                    break
                await self._cond.wait()
            self._next_token += 1
            token = self._next_token
            self._active[token] = time.monotonic()
            return token

    async def try_acquire(self) -> int | None:
        """Take a slot only if one is free right now; never queue.

        Explicitly requested models must not make a caller wait behind a
        provider's concurrency limit: the router should skip that model and try
        the next candidate instead.
        """
        async with self._cond:
            if self._reap():
                self._cond.notify_all()
            if self._limit and len(self._active) >= self._limit:
                return None
            self._next_token += 1
            token = self._next_token
            self._active[token] = time.monotonic()
            return token

    async def release(self, token: int) -> None:
        async with self._cond:
            if self._active.pop(token, None) is not None:
                self._cond.notify_all()

    async def set_limit(self, limit: int) -> None:
        if limit <= 0:
            return
        async with self._cond:
            # Only tighten: another pool sharing the key may advertise a larger
            # limit, and raising the cap automatically would re-trigger 429s.
            if not self._limit or limit < self._limit:
                self._limit = limit
                self._cond.notify_all()


class Runtime:
    """Swappable app context so /v1/reload can hot-reload config and ranks."""

    def __init__(self, config_dir: pathlib.Path, state_dir: pathlib.Path,
                 mode: str = "all"):
        load_dotenv(config_dir / ".env")
        self.config_dir = config_dir
        self.mode = mode
        self.wt_settings = WorktrackerSettings.from_env()
        self.catalog = self._load_catalog()
        self.provider_secrets = SecretStore(state_dir / "provider-secrets.json")
        self.provider_secret_status = apply_provider_secrets(
            self.catalog, self.provider_secrets)
        self.state = State(state_dir)
        self.started_at = time.time()
        self.ranks = Ranks(state_dir)
        self.client = httpx.AsyncClient(timeout=self._timeout())
        self.decisions_file = state_dir / "decisions.jsonl"
        self.titles = TitleCache(state_dir / "titles.json")
        self.discovered: dict[str, Model] = {}
        self.models: dict[str, Model] = {}
        self.model_index = ModelIndex(self.models, self.catalog.presets, self.ranks)
        self.rate_events: dict[str, tuple[int, float]] = {}
        self.discussion_pending: dict[str, dict[str, Any]] = {}
        self.discussion_judge_turns: dict[str, dict[str, Any]] = {}
        self.bootstrap_cache: tuple[float, str, str, str] | None = None
        self.bootstrap_sent: dict[str, float] = {}
        self.tracker_error: str | None = None
        self.worktracker_error: str | None = None
        self.worktracker: TrackerStore | None = None
        self.budget: BudgetGate | RemoteBudgetClient | None = None
        self.remote_url = (os.environ.get("TRACKER_REMOTE_URL") or "").rstrip("/")
        self.remote_token = (self.wt_settings.hook_token
                             or self.wt_settings.editor_key
                             or self.wt_settings.admin_token)
        self._metrics_at = 0.0
        self._metrics: dict[str, dict] = {}
        self._provider_gates: dict[str, ProviderGate] = {}
        self.job_defaults = job_profiles.load_defaults(config_dir)
        # Standard for managed deployments; retain the original local aliases.
        database_url = (self.wt_settings.database_url or
                        os.environ.get("DATABASE_URL") or
                        os.environ.get("ROUTER_DATABASE_URL") or "").strip()
        self.tracker: PostgresUsage | None = None
        if database_url:
            try:
                self.tracker = PostgresUsage(database_url)
                self.tracker.migrate_state(self.state.data)
            except Exception as exc:
                self.tracker_error = f"{type(exc).__name__}: {exc}"
                logging.getLogger("uvicorn.error").error(
                    "PostgreSQL usage store unavailable: %s", self.tracker_error)
                if self.tracker:
                    self.tracker.close()
                self.tracker = None
        # The tracker owns heartbeats, commits, budgets and the rich usage
        # columns.  In router-only split mode it is intentionally remote so the
        # router never writes a half-configured local analytics database.
        if mode != "router" and self.wt_settings.database_url:
            try:
                self.worktracker = TrackerStore(self.wt_settings.database_url,
                                               self.wt_settings)
            except Exception as exc:
                self.worktracker_error = f"{type(exc).__name__}: {exc}"
                logging.getLogger("uvicorn.error").error(
                    "Worktracker store unavailable: %s", self.worktracker_error)
                self.worktracker = None
        if self.worktracker:
            self.budget = BudgetGate(self.worktracker, self.wt_settings)
        elif self.remote_url:
            self.budget = RemoteBudgetClient(
                self.remote_url, self.remote_token,
                fail_closed=self.wt_settings.budget_fail_closed)
        # The initial catalog load above happens before PostgreSQL is available.
        # Reload now so durable custom routers and other stored edits are visible
        # immediately after a process restart, not only after a manual reload.
        self.reload()

    def _refresh_models(self) -> None:
        if (self.catalog.policy.get("discovery") or {}).get("enabled", True):
            self.discovered = load_discovered(self.state.path, self.catalog)
        else:
            self.discovered = {}
        self.models = {**self.discovered, **self.catalog.models}  # curated wins
        self.catalog.apply_overrides(self.models)
        self._remap_candidate_ids()
        self.model_index = ModelIndex(
            self.models, self.catalog.presets, self.ranks,
            providers=self.catalog.providers,
            policy=self.catalog.policy,
            blocklist=self.catalog.blocklist)

    def bootstrap_models(self) -> dict:
        """Fill an empty model pool from provider discovery at startup.

        The shipped catalog carries no models, so a fresh state directory would
        otherwise answer 404 for every model until the daily refresh runs.  This
        blocks the lifespan once, and only when the pool is genuinely empty.
        Those calls land in ``state/discovered.json``; later refreshes reuse it.
        """
        if self.models:
            return {"status": "skipped", "reason": "models already loaded"}
        if not (self.catalog.policy.get("discovery") or {}).get("enabled", True):
            return {"status": "skipped", "reason": "discovery disabled"}
        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                sync_discovered(self.catalog, self.state.path, client)
        except Exception as exc:
            # One unreachable provider must not keep the gateway from starting;
            # the daily refresh retries and the error is visible in /v1/status.
            self.bootstrap_error = f"{type(exc).__name__}: {exc}"
            logging.getLogger("uvicorn.error").warning(
                "initial model discovery failed: %s", self.bootstrap_error)
            return {"status": "error", "error": self.bootstrap_error}
        self.reload()
        return {"status": "ok", "models": len(self.models)}

    def _timeout(self) -> httpx.Timeout:
        return httpx.Timeout(connect=10.0,
                             read=float(self.catalog.policy.get("request_timeout_seconds", 300)),
                             write=60.0, pool=60.0)

    @property
    def policy(self) -> dict:
        return self.catalog.policy

    def _load_catalog(self) -> Catalog:
        """Load catalog.yaml, layering catalogue edits stored in the tracker.

        The image ships catalog.yaml read-only, so the admin UI persists its
        presets, policy, blocklist, model overrides and providers in
        PostgreSQL instead. A digest change carries custom routers and other
        operator additions forward while the new shipped defaults win; provider
        records always merge per id, so an operator-added provider keeps its
        config and a shipped one keeps any stored balance cap.
        """
        path = self.config_dir / "catalog.yaml"
        store = getattr(self, "worktracker", None)
        if store is not None:
            try:
                stored = store.router_overrides()
                if stored:
                    digest = catalog_digest(path)
                    merged, migrated = apply_sections(
                        load_yaml(path), stored.get("sections") or {},
                        stale=stored.get("base_digest") != digest)
                    if migrated is not None:
                        # Persist the compacted edits with the current digest so
                        # the control plane and the next reload agree. A write
                        # failure is harmless: the same migration runs again.
                        try:
                            store.save_router_overrides(migrated, digest)
                        except Exception:
                            pass
                    return Catalog(merged)
            except Exception as exc:
                self.worktracker_error = f"{type(exc).__name__}: {exc}"
        return Catalog.load(path)

    def _remap_candidate_ids(self) -> None:
        """Point pinned routers at the discovery-pool ids.

        Discovery exposes provider-namespaced upstreams
        (``openrouter/deepseek/deepseek-v4.1-flash``) while older curated
        entries were ``provider/upstream`` (``openrouter/deepseek-v4.1-flash``).
        Without this, every candidate in a UI-created router would count as
        missing after the pool became discovery-driven. An ambiguous suffix is
        left alone so the dashboard can flag it; the stored list is only
        rewritten when the operator saves the router again.
        """
        by_provider: dict[str, list[Model]] = {}
        for model in self.models.values():
            by_provider.setdefault(model.provider, []).append(model)
        for preset in self.catalog.presets.values():
            candidates = preset.get("candidates") if isinstance(preset, dict) else None
            if not isinstance(candidates, list):
                continue
            remapped: list[str] = []
            for raw in candidates:
                model_id = str(raw)
                if model_id in self.models:
                    remapped.append(model_id)
                    continue
                provider, _, rest = model_id.partition("/")
                matches = [model.id for model in by_provider.get(provider, [])
                           if rest and (model.upstream == rest or
                                        model.upstream.endswith("/" + rest))]
                remapped.append(matches[0] if len(matches) == 1 else model_id)
            preset["candidates"] = remapped

    def reload(self) -> None:
        self.catalog = self._load_catalog()
        self.provider_secret_status = apply_provider_secrets(
            self.catalog, self.provider_secrets)
        self.ranks.load()
        self.job_defaults = job_profiles.load_defaults(self.config_dir)
        self._metrics_at = 0.0
        self._refresh_models()

    def job_profiles(self) -> dict[str, dict]:
        overrides: list[dict] = []
        if self.worktracker:
            try:
                overrides = self.worktracker.list_jobs()
            except Exception as exc:
                self.worktracker_error = f"{type(exc).__name__}: {exc}"
        return job_profiles.merge(self.job_defaults, overrides)

    def job_profile(self, name: str) -> dict | None:
        return self.job_profiles().get(name)

    def provider_gate(self, provider_id: str) -> ProviderGate:
        """Return the concurrency gate shared by every request to a provider."""
        gate = self._provider_gates.get(provider_id)
        if gate is None:
            gate = ProviderGate()
            self._provider_gates[provider_id] = gate
        return gate

    def model_metrics(self) -> dict[str, dict]:
        if not self.worktracker:
            return {}
        now = time.monotonic()
        if now - self._metrics_at > 60:
            try:
                self._metrics = self.worktracker.observed_metrics(24 * 60)
                self._metrics_at = now
            except Exception as exc:
                self.worktracker_error = f"{type(exc).__name__}: {exc}"
        return self._metrics

    def log_decision(self, rec: dict) -> None:
        # 500 candidates x every failed request is what turned this log into
        # hundreds of MB; keep a useful head and record the total instead.
        if len(rec.get("rejected") or []) > MAX_REJECTED_LOGGED:
            rec = {**rec, "rejected_total": len(rec["rejected"]),
                   "rejected": rec["rejected"][:MAX_REJECTED_LOGGED]}
        try:
            if self.decisions_file.exists() and self.decisions_file.stat().st_size > DECISIONS_MAX_BYTES:
                self.decisions_file.replace(self.decisions_file.with_suffix(".jsonl.1"))
        except OSError:
            pass
        with self.decisions_file.open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    async def track_usage(self, model: Model, tokens_in: int, tokens_out: int,
                          cost_usd: float, rec: dict, *, estimated: bool,
                          stream: bool) -> None:
        """Update routing aggregates, then persist the durable event.

        A database outage must not take down model routing. Failures are logged
        and surfaced in /v1/status rather than silently discarded.
        """
        await self.state.add_usage(
            model.provider, tokens_in, tokens_out, cost_usd=cost_usd,
            preset=rec.get("preset") or "direct", model=model.id,
            session=rec.get("session"), kind=rec.get("kind"))
        event = {
            "id": rec.get("event_id") or rec.get("request_id") or str(uuid.uuid4()),
            "ts": rec.get("ts"),
            "session": rec.get("session"),
            "project_id": rec.get("project_id"),
            "project_root": rec.get("project_root"),
            "worktree": rec.get("worktree"),
            "kind": rec.get("kind") or "primary",
            "requested_preset": rec.get("preset_requested"),
            "preset": rec.get("preset") or "direct",
            "provider": model.provider,
            "model": model.id,
            "in": tokens_in,
            "out": tokens_out,
            "cost": cost_usd,
            "estimated": estimated,
            "latency_ms": rec.get("latency_ms"),
            "stream": stream,
            "branch": rec.get("branch"),
            "session_directory": rec.get("session_directory"),
            "device": rec.get("device"),
            "tool": rec.get("tool"),
            "tool_version": rec.get("tool_version"),
            "job": rec.get("job"),
            "agent": rec.get("agent"),
            "git_head": rec.get("git_head"),
            "repo_remote": rec.get("repo_remote"),
            "ttft_ms": rec.get("ttft_ms"),
            "outcome": rec.get("outcome") or "success",
            "metadata": {
                "attribution_warnings": rec.get("attribution_warnings") or [],
                "budget_warnings": rec.get("budget_warnings") or [],
                "escalated": bool(rec.get("escalated")),
                "preset_requested": rec.get("preset_requested"),
                "cached_tokens": int((rec.get("usage") or {}).get("cached") or 0),
                # Route provenance without schema changes: direct/preset/canonical/alias.
                "requested_model": rec.get("requested_model"),
                "route_kind": rec.get("route_kind"),
                "canonical_model": rec.get("canonical_model"),
                "cost_source": rec.get("cost_source"),
                # Discussion preset calls share the parent request id while each
                # upstream call gets a unique event id; role/round metadata lets
                # the tracker attribute cost without rewriting usage history.
                "parent_request_id": rec.get("request_id"),
                "discussion_role": rec.get("discussion_role"),
                "discussion_round": rec.get("discussion_round"),
                "discussion_participant": rec.get("discussion_participant"),
                "discussion_preset": rec.get("discussion_preset"),
                "discussion_tool_continuation": bool(
                    rec.get("discussion_tool_continuation")),
            },
        }
        if self.worktracker:
            try:
                await asyncio.to_thread(self.worktracker.record_usage_event, event)
                await asyncio.to_thread(
                    self.worktracker.record_model_stat, model.provider, model.id, True,
                    rec.get("latency_ms"), rec.get("ttft_ms"))
                self.worktracker_error = None
            except Exception as exc:
                self.worktracker_error = f"{type(exc).__name__}: {exc}"
                logging.getLogger("uvicorn.error").exception(
                    "failed to persist worktracker usage event for %s", model.id)
        elif self.remote_url:
            try:
                headers = ({"authorization": f"Bearer {self.remote_token}"}
                           if self.remote_token else {})
                response = await self.client.post(
                    f"{self.remote_url}/worktracker/api/usage", json=event,
                    headers=headers, timeout=5.0)
                if response.status_code >= 400:
                    raise RuntimeError(
                        f"remote mirror returned HTTP {response.status_code}")
            except Exception as exc:
                self.worktracker_error = f"remote mirror: {type(exc).__name__}: {exc}"
                logging.getLogger("uvicorn.error").exception(
                    "failed to mirror usage event to %s", self.remote_url)
        if not self.tracker:
            return
        try:
            # New records were written above with the rich attribution columns;
            # the legacy insert is a no-op for the same id and keeps old readers
            # (history/spend) compatible when only DATABASE_URL is configured.
            await asyncio.to_thread(self.tracker.record_usage, event)
            self.tracker_error = None
        except Exception as exc:
            self.tracker_error = f"{type(exc).__name__}: {exc}"
            logging.getLogger("uvicorn.error").exception(
                "failed to persist usage event for %s", model.id)

    async def track_failure(self, model: Model, rec: dict, error: str,
                            status: int = 0) -> None:
        """Record failed upstream attempts for latency/success routing metrics."""
        rec["outcome"] = "error"
        if not self.worktracker:
            return
        try:
            await asyncio.to_thread(
                self.worktracker.record_model_stat, model.provider, model.id, False,
                rec.get("latency_ms"), rec.get("ttft_ms"), error[:500], status)
        except Exception as exc:
            self.worktracker_error = f"{type(exc).__name__}: {exc}"


_BOOTSTRAP_CACHE_SECONDS = 60.0


def _bootstrap_sources(rt: Runtime) -> tuple[str, str, str]:
    """Return ``(skill_id, version, text)`` for the setup instructions."""
    now = time.time()
    cached = rt.bootstrap_cache
    if cached and cached[0] > now:
        return cached[1], cached[2], cached[3]
    skill_id, version, text = "router-setup", "builtin", skill_registry.DEFAULT_BOOTSTRAP
    if rt.worktracker is not None:
        try:
            row = rt.worktracker.skill_bootstrap_active()
        except Exception:
            row = None
        if row:
            skill_id = str(row["id"])
            version = str(row["version"])
            text = str(row["content"])
    rt.bootstrap_cache = (now + _BOOTSTRAP_CACHE_SECONDS, skill_id, version, text)
    return skill_id, version, text


def _bootstrap_key(request: Request, meta: dict[str, Any]) -> str:
    for name in ("session", "device"):
        value = str(meta.get(name) or "")
        if value:
            return f"{name}:{value[:128]}"
    host = request.client.host if request.client else "unknown"
    return f"ip:{host}"


def _claim_bootstrap(rt: Runtime, request: Request, meta: dict[str, Any]) -> bool:
    throttle = max(0.0, float(rt.wt_settings.skills_bootstrap_throttle_s))
    key = _bootstrap_key(request, meta)
    now = time.time()
    last = rt.bootstrap_sent.get(key)
    if last is not None and throttle and now - last < throttle:
        return False
    rt.bootstrap_sent[key] = now
    if len(rt.bootstrap_sent) > 5_000:
        cutoff = now - max(throttle, 3_600.0)
        rt.bootstrap_sent = {name: seen for name, seen in rt.bootstrap_sent.items()
                             if seen >= cutoff}
    return True


def _append_bootstrap(body: dict[str, Any], text: str) -> bool:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    marker = "Router setup required"
    for message in messages:
        if (isinstance(message, dict) and message.get("role") == "system"
                and marker in str(message.get("content") or "")):
            return False
    messages.append({"role": "system", "content": text})
    return True


def err(status: int, msg: str, typ: str = "router_error") -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"error": {"message": msg, "type": typ, "code": str(status)}})


async def _read_json_limited(request: Request, limit: int) -> tuple[Any, bool]:
    """Read a JSON body with a hard byte ceiling before decoding it."""
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            return None, True
    return json.loads(raw), False


def _rate_key(request: Request) -> str:
    token = _extract_bearer(request)
    if token:
        return "token:" + str(hash(token))
    host = request.client.host if request.client else "unknown"
    return "ip:" + host


def _rate_limited(rt: Runtime, key: str) -> bool:
    try:
        limit = int(rt.catalog.policy.get("rate_limit_per_minute") or 120)
    except (TypeError, ValueError):
        limit = 120
    if limit <= 0:
        return False
    now = time.monotonic()
    if len(rt.rate_events) > 4096:
        rt.rate_events = {
            item: value for item, value in rt.rate_events.items()
            if now - value[1] < 60
        }
        while len(rt.rate_events) > 4096:
            rt.rate_events.pop(next(iter(rt.rate_events)), None)
    count, started = rt.rate_events.get(key, (0, now))
    if now - started >= 60:
        count, started = 0, now
    if count >= limit:
        return True
    rt.rate_events[key] = (count + 1, started)
    return False


def _json_all_time(rt: Runtime) -> dict:
    """Legacy JSON aggregate fallback when PostgreSQL is not configured."""
    total = {"in": 0, "out": 0, "tokens": 0, "reqs": 0, "cost": 0.0}
    for value in (rt.state.data.get("totals") or {}).values():
        total["in"] += int(value.get("in") or 0)
        total["out"] += int(value.get("out") or 0)
        total["reqs"] += int(value.get("reqs") or 0)
        total["cost"] += float(value.get("cost") or 0.0)
    total["tokens"] = total["in"] + total["out"]
    total["cost"] = round(total["cost"], 10)
    return total


def _sync_history_projects(data: dict, registry: list[dict]) -> dict:
    """Merge the tracker's canonical project registry into ``/v1/history``.

    The history dashboard aggregates usage events directly, while project
    names, colours and aliases live in the tracker registry.  Annotating the
    usage rows with that metadata keeps both surfaces on the same project
    identity; registry-only projects are included so a project created in the
    tracker shows up on the dashboard immediately.
    """
    aliases: dict[str, dict] = {}
    for project in registry:
        aliases[str(project["key"])] = project
        for value in project.get("aliases") or []:
            aliases[str(value)] = project

    merged: dict[str, dict] = {}

    def blank(key: str, root: str | None = None) -> dict:
        return {"id": key, "root": root, "in": 0, "out": 0, "tokens": 0,
                "reqs": 0, "cost": 0.0, "last_ts": None}

    for row in data.get("projects") or []:
        raw = str(row.get("id") or "")
        match = aliases.get(raw)
        key = str(match["key"]) if match else raw
        item = merged.setdefault(key, blank(key))
        item["in"] += int(row.get("in") or 0)
        item["out"] += int(row.get("out") or 0)
        item["tokens"] += int(row.get("tokens") or
                               (int(row.get("in") or 0) + int(row.get("out") or 0)))
        item["reqs"] += int(row.get("reqs") or 0)
        item["cost"] = round(item["cost"] + float(row.get("cost") or 0), 10)
        last = row.get("last_ts")
        if last and (item["last_ts"] is None or str(last) > str(item["last_ts"])):
            item["last_ts"] = last
        if not item["root"]:
            item["root"] = row.get("root")

    for project in registry:
        key = str(project["key"])
        item = merged.setdefault(key, blank(key, project.get("root_path")))
        if not item["root"]:
            item["root"] = project.get("root_path")
        item["name"] = project.get("display_name") or key
        item["color"] = project.get("color")
        if project.get("archived"):
            item["archived"] = True

    data["projects"] = sorted(
        merged.values(),
        key=lambda item: (-float(item.get("cost") or 0),
                          -int(item.get("reqs") or 0),
                          str(item.get("name") or item.get("id") or "")))
    return data


def _discovery_status(rt: Runtime) -> dict:
    out = {"enabled": bool((rt.catalog.policy.get("discovery") or {}).get("enabled", True)),
           "models": len(rt.discovered)}
    path = rt.state.path / "discovered.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
            out["fetched_at"] = data.get("fetched_at")
            out["providers"] = data.get("providers", {})
        except Exception:
            pass
    return out


class DirectModel(Model):
    """Ad-hoc model for direct/<provider>/<upstream> requests (no routing)."""


def _extra_headers(rec: dict) -> dict[str, str]:
    headers: dict[str, str] = {}
    warnings = rec.get("budget_warnings") or []
    if warnings:
        text = ", ".join(
            f"{item.get('metric')} {item.get('pct', 0):.0f}%"
            for item in warnings[:4])
        headers["x-worktracker-budget-warning"] = text[:500]
    if rec.get("attribution_warnings"):
        headers["x-worktracker-attribution-warning"] = (
            f"{len(rec['attribution_warnings'])} missing field(s)")
    return headers


def _request_cost_estimate(rt: Runtime, body: dict,
                           model: Model | None = None) -> float:
    """Dollars for this request against the model it will actually try first.

    Budget reservations must not use the globally most expensive model: an
    unknown-priced model in the catalog would otherwise block every request
    with a huge false estimate, even when the selected model is free.
    """
    ctx = context_requirement(rt.catalog.presets[_any_preset(rt)], rt.catalog.policy, body)
    tin = int(ctx.get("prompt_tokens") or 0)
    tout = int(ctx.get("output_reserve") or 0)
    if model is None:
        return 0.0
    cin, cout, _, _ = effective(model, rt.ranks)
    return round(tin / 1e6 * cin + tout / 1e6 * cout, 6)


def _any_preset(rt: Runtime) -> str:
    for name in ("medium", *rt.catalog.presets):
        if name in rt.catalog.presets:
            return name
    return next(iter(rt.catalog.presets))


def _is_free_model(rt: Runtime, model: Model) -> bool:
    cost_in, cost_out, _, _ = effective(model, rt.ranks)
    return float(cost_in) <= 0 and float(cost_out) <= 0


def _trusts_reported_cost(rt: Runtime, model: Model) -> bool:
    """Whether a provider's ``usage.cost`` reflects real spend for this model.

    Free allocations can still be proxied by a gateway that computes a nominal
    price (e-Infra runs LiteLLM), so a nonzero reported cost is not evidence
    that the operator was charged.
    """
    provider = rt.catalog.providers.get(model.provider)
    return bool(getattr(provider, "trust_reported_cost", True))


def _known_model(rt: Runtime, provider: str, upstream: str) -> Model | None:
    for model in rt.models.values():
        if model.provider == provider and model.upstream == upstream:
            return model
    return None


def _filter_free_only(rt: Runtime, candidates: list[Model]) -> tuple[list[Model], list[dict]]:
    """Keep only zero-priced models for projects with a $0 cost budget."""
    kept: list[Model] = []
    rejected: list[dict] = []
    for model in candidates:
        target = model
        if str(model.id).startswith("direct/"):
            known = _known_model(rt, model.provider, model.upstream)
            if known is None:
                rejected.append({"id": model.id,
                                 "reason": "free-only budget: unknown model price"})
                continue
            target = known
        if _is_free_model(rt, target):
            kept.append(model)
        else:
            rejected.append({"id": model.id, "reason": "free-only budget: paid model"})
    return kept, rejected


def _filter_no_train(rt: Runtime, candidates: list[Model]) -> tuple[list[Model], list[dict]]:
    """Keep only models whose provider declares it never trains on prompts.

    ``trains_on_data`` is an operator declaration (``catalog.yaml`` provider
    field). Anything other than an explicit ``no`` is excluded: an unknown
    provider must not be treated as safe by accident.
    """
    kept: list[Model] = []
    rejected: list[dict] = []
    for model in candidates:
        target = model
        if str(model.id).startswith("direct/"):
            known = _known_model(rt, model.provider, model.upstream)
            if known is not None:
                target = known
        provider = rt.catalog.providers.get(target.provider)
        declared = normalize_data_policy(getattr(provider, "trains_on_data", "unknown"))
        if declared == "no":
            kept.append(model)
        else:
            rejected.append({
                "id": model.id,
                "reason": f"no-training-data policy: provider {target.provider} is {declared}",
            })
    return kept, rejected


def _merge_candidates(primary: list[Model], secondary: list[Model]) -> list[Model]:
    """Concatenate candidates, keeping the first occurrence of each model id.

    Canonical group members stay ahead of fallback-preset candidates so same-model
    failover is always attempted before switching to a different model.
    """
    seen: set[str] = set()
    merged: list[Model] = []
    for model in [*primary, *secondary]:
        if model.id in seen:
            continue
        seen.add(model.id)
        merged.append(model)
    return merged


def _rejection_summary(rejected: list[dict], limit: int = 4) -> str:
    """Short, human-readable sample of why candidates were rejected.

    Naming the actual reasons turns the opaque "no eligible model" into something
    actionable (e.g. which provider is over budget or cooling down).
    """
    parts = [f"{item.get('id')}: {item.get('reason')}" for item in rejected[:limit]]
    extra = len(rejected) - limit
    text = "; ".join(parts)
    if extra > 0:
        text += f"; (+{extra} more)"
    return text


def _concurrency_payload(model_id: str | None, limit: int | None,
                         retry_after: float | None, explicit: bool) -> dict:
    """Structured 429 for a model blocked by its provider's parallel-slot cap."""
    wait = max(1, round(float(retry_after or 0)))
    who = f"model '{model_id}'" if model_id else "the requested model"
    message = f"{who} is unavailable: too many concurrent connections"
    if limit:
        message += f" (provider limit {limit})"
    message += f"; retry in about {wait}s"
    if explicit:
        message += ("; retry shortly, or route through a preset so the router "
                    "can pick another model")
    else:
        message += ("; retry shortly, the model cools down briefly and the router "
                    "skips it on the next attempt")
    return {"error": {"message": message, "type": "concurrency_error",
                      "code": "concurrency_limited", "model": model_id,
                      "limit": limit, "retry_after": wait}}


def _unknown_model_message(rt: Runtime, requested: str) -> str:
    presets = ", ".join(rt.catalog.presets) or "(none)"
    canonical = ", ".join(sorted(rt.model_index.canonical_groups)[:3]) or "(none)"
    aliases = ", ".join(sorted(rt.model_index.aliases)[:3]) or "(none)"
    return (f"unknown model '{requested}'. use a preset ({presets}), a canonical id "
            f"({canonical}), an alias ({aliases}), or direct/<provider>/<upstream>")


def _apply_effort(rt: Runtime, model: Model, body: dict, rec: dict) -> None:
    """Apply reasoning effort to the upstream request.

    An explicit client value wins over the routed preset's default, so a client
    that offers variants (``router/coder#high``) can pick the level per request.
    A preset without an effort leaves a client-supplied value untouched. Models
    that publish supported levels get the nearest one; models known not to
    support effort never receive the parameter, and unknown models pass the
    requested level through so providers with implicit support still work.
    """
    preset = rt.catalog.presets.get(str(rec.get("preset") or "")) or {}
    client = body.get("reasoning_effort")
    # A client-sent level (an OpenCode variant) overrides the preset default, but
    # only on preset routes: explicit model requests keep their level untouched.
    requested = (str(client).strip().lower()
                 if preset and isinstance(client, str) else "")
    if not requested:
        requested = str(preset.get("effort") or "").strip().lower()
    if not requested:
        return
    supported = efforts_for(model, rt.ranks)
    if supported == []:
        body.pop("reasoning_effort", None)
        return
    if supported is None:
        body["reasoning_effort"] = requested
        return
    chosen = nearest_effort(requested, supported)
    if chosen:
        body["reasoning_effort"] = chosen
    else:
        body.pop("reasoning_effort", None)


def _clamp_output(body: dict, rec: dict) -> None:
    """Cap the upstream ``max_tokens`` to the fitted output reserve.

    When routing fitted an oversized request by shrinking the output reserve
    (``context.clamped``), the client's original ``max_tokens`` could still let
    the model overflow the context window if the real prompt is bigger than the
    estimate.  Rewriting it to the fitted reserve keeps the generation inside
    the model's context; the change is recorded for the decision log.
    """
    ctx = rec.get("context") or {}
    if not ctx.get("clamped"):
        return
    cap = int(ctx.get("output_reserve") or 0)
    if cap <= 0:
        return
    for key in ("max_tokens", "max_completion_tokens"):
        value = body.get(key)
        if value is not None and int(value) > cap:
            body[key] = cap
            rec.setdefault("to_upstream", {})[key] = cap


async def proxy_call(rt: Runtime, model: Model, body: dict, stream: bool, rec: dict, *,
                     explicit: bool = False) -> Response:
    """Send one upstream attempt.

    ``explicit`` marks canonical/alias/direct routes: a provider concurrency
    throttle must skip that model and fail over instead of retrying or queueing,
    because the caller asked for that specific model rather than a preset.
    """
    prov = rt.catalog.providers[model.provider]
    t0 = time.time()

    # ---- pre-flight: skip models/providers already excluded by failure thresholds ----
    failure_policy = rt.policy.get("failures") or {}
    if failure_policy.get("enabled", True):
        if rt.state.is_model_failed(model.id, failure_policy):
            raise UpstreamFail(503, f"model {model.id} excluded after consecutive failures")
        if rt.state.is_provider_failed(prov.id, failure_policy):
            raise UpstreamFail(503, f"provider {prov.id} excluded after consecutive failures")

    upstream_body = dict(body)
    _apply_effort(rt, model, upstream_body, rec)
    _clamp_output(upstream_body, rec)
    if stream and prov.stream_usage:
        options = dict(upstream_body.get("stream_options") or {})
        options["include_usage"] = True
        upstream_body["stream_options"] = options

    async def send(payload: dict):
        req = rt.client.build_request("POST", f"{prov.base_url}/chat/completions",
                                      json=payload, headers=prov.auth_headers())
        return await rt.client.send(req, stream=True)

    gate = rt.provider_gate(prov.id)
    slot: int | None = None

    async def parallel_cooldown() -> float:
        """Cool the model briefly and record the concurrency reason for routing."""
        seconds = float(failure_policy.get("parallel_cooldown_seconds", 2))
        await rt.state.set_cooldown(model.id, seconds,
                                    "too many concurrent connections")
        return seconds

    async def take_slot() -> None:
        nonlocal slot
        if slot is not None:
            return
        if explicit:
            slot = await gate.try_acquire()
            if slot is None:
                retry_after = await parallel_cooldown()
                raise UpstreamFail(
                    429,
                    f"too many concurrent connections to provider {prov.id}"
                    + (f" (provider limit {gate.limit})" if gate.limit else ""),
                    parallel=True, provider_limit=gate.limit or None,
                    retry_after=retry_after)
        else:
            slot = await gate.acquire()

    async def drop_slot() -> None:
        nonlocal slot
        if slot is not None:
            token, slot = slot, None
            await gate.release(token)

    async def close_response(response) -> None:
        """Close an upstream response and always return its provider slot."""
        try:
            await response.aclose()
        finally:
            await drop_slot()

    async def transport_failure(exc: Exception) -> UpstreamFail:
        """Back the model off after a transport error and describe the failure."""
        err_text = f"transport error: {exc}"
        await rt.state.record_model_failure(model.id, prov.id, err_text, 0)
        base = float(failure_policy.get("backoff_base_seconds", 60))
        mult = float(failure_policy.get("backoff_multiplier", 2.0))
        cap = float(failure_policy.get("backoff_max_seconds", 900))
        n = rt.state.get_model_failures(model.id).get("count", 1)
        backoff_cd = min(base * (mult ** max(n - 1, 0)), cap)
        rt.state.set_backoff(model.id, backoff_cd, mult, prov.id)
        await rt.state.set_cooldown(model.id, backoff_cd)
        return UpstreamFail(0, err_text, latency_ms=int((time.time() - t0) * 1000))

    parallel_retries = 0
    while True:
        await take_slot()
        try:
            resp = await send(upstream_body)
            # A few OpenAI-compatible endpoints reject stream_options instead of
            # ignoring it. Retry once without usage reporting; the fallback token
            # estimate still works and the provider can set stream_usage: false.
            if stream and resp.status_code == 400 and "stream_options" in upstream_body:
                await resp.aclose()
                upstream_body.pop("stream_options", None)
                resp = await send(upstream_body)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            await drop_slot()
            fail = await transport_failure(exc)
            raise fail from exc
        except BaseException:
            await drop_slot()
            raise

        if resp.status_code >= 400:
            try:
                raw = await resp.aread()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                fail = await transport_failure(exc)
                raise fail from exc
            finally:
                await close_response(resp)
            err_text = raw.decode("utf-8", "replace")
            if _is_parallel_throttle(resp.status_code, err_text):
                limit = _parallel_limit(err_text)
                if limit is not None:
                    await gate.set_limit(limit)
                if explicit:
                    # The caller named this model. Do not queue/retry it: cool it
                    # down and let the request loop skip to the next candidate.
                    retry_after = await parallel_cooldown()
                    raise UpstreamFail(
                        resp.status_code, err_text,
                        latency_ms=int((time.time() - t0) * 1000),
                        parallel=True, provider_limit=limit or gate.limit or None,
                        retry_after=retry_after)
                parallel_retries += 1
                if parallel_retries <= PARALLEL_RETRIES:
                    # Wait for a real slot (the gate may have just learned its
                    # limit) and retry this model instead of failing over and
                    # multiplying the provider's load.
                    await asyncio.sleep(PARALLEL_RETRY_DELAY * parallel_retries)
                    continue
                retry_after = await parallel_cooldown()
                raise UpstreamFail(
                    resp.status_code, err_text,
                    latency_ms=int((time.time() - t0) * 1000),
                    parallel=True, provider_limit=limit or gate.limit or None,
                    retry_after=retry_after)
            elif resp.status_code in FAILOVER_STATUSES:
                retry_after = resp.headers.get("retry-after")

                # ---- record consecutive failure (model counter + provider counter) ----
                await rt.state.record_model_failure(model.id, prov.id, err_text,
                                                    resp.status_code)

                # ---- apply exponential backoff (multiplier^n) ----
                mult = float(failure_policy.get("backoff_multiplier", 2.0))
                base = float(failure_policy.get("backoff_base_seconds", 60))
                cap = float(failure_policy.get("backoff_max_seconds", 900))
                n = rt.state.get_model_failures(model.id).get("count", 1)
                backoff_cd = min(base * (mult ** max(n - 1, 0)), cap)
                if retry_after:
                    try:
                        backoff_cd = min(float(retry_after), cap)
                    except ValueError:  # non-numeric Retry-After (HTTP date) -> keep backoff
                        backoff_cd = min(base * (mult ** max(n - 1, 0)), cap)
                rt.state.set_backoff(model.id, backoff_cd, mult, prov.id)
                await rt.state.set_cooldown(model.id, backoff_cd)
            raise UpstreamFail(resp.status_code, err_text,
                               latency_ms=int((time.time() - t0) * 1000))
        break

    cost_in, cost_out, _, _ = effective(model, rt.ranks)
    cache_in = cache_input_cost(model, rt.ranks)

    def cost_of(tin: int, tout: int, cached: int = 0) -> float:
        cached = min(max(cached, 0), tin)
        return round(
            ((tin - cached) * cost_in + cached * cache_in + tout * cost_out) / 1e6, 6)

    est_in = len(json.dumps(body)) // EST_CHARS_PER_TOKEN
    if stream:
        async def gen():
            ttft_ms: int | None = None
            normalizer = StreamNormalizer()
            try:
                # Decode upstream content-encoding (gzip/deflate/br) so the
                # downstream sees plain SSE. Some upstreams (DeepSeek) gzip
                # event streams; forwarding raw bytes without the encoding
                # header makes clients fail with "stream ended without
                # finish_reason".
                async def upstream_bytes():
                    nonlocal ttft_ms
                    async for chunk in resp.aiter_bytes():
                        if ttft_ms is None:
                            ttft_ms = int((time.time() - t0) * 1000)
                        yield chunk

                # Hold finish_reason back until the stream ends so providers
                # that keep sending deltas after it do not crash strict
                # OpenAI-compatible clients. The normalizer also collects
                # provider-reported usage and output characters for billing.
                async for chunk in upstream_bytes():
                    for frame in normalizer.feed(chunk):
                        yield frame
                    if normalizer.done:
                        break
                else:
                    for frame in normalizer.finish():
                        yield frame
            finally:
                await close_response(resp)
                reported = normalizer.usage

                def as_int(*keys: str) -> int | None:
                    for key in keys:
                        value = reported.get(key)
                        if isinstance(value, bool) or value is None:
                            continue
                        try:
                            return max(int(value), 0)
                        except (TypeError, ValueError):
                            continue
                    return None

                tin = as_int("prompt_tokens", "input_tokens")
                tout = as_int("completion_tokens", "output_tokens")
                estimated = tin is None or tout is None
                if tin is None:
                    tin = est_in
                if tout is None:
                    # Count assistant content/tool-argument characters, not raw
                    # SSE bytes: framing and JSON overhead made old estimates
                    # visibly inflate spend.
                    tout = max(normalizer.output_chars // EST_CHARS_PER_TOKEN, 1)
                cached = min(_cached_tokens(reported), tin)
                cost = cost_of(tin, tout, cached)
                if _trusts_reported_cost(rt, model):
                    reported_cost = reported.get("cost")
                    if isinstance(reported_cost, (int, float)) and not isinstance(reported_cost, bool):
                        cost = round(max(float(reported_cost), 0.0), 10)
                rec.update(chosen=model.id, latency_ms=int((time.time() - t0) * 1000),
                           ttft_ms=ttft_ms, stream=True,
                           usage={"in": tin, "out": tout, "cached": cached,
                                  "estimated": estimated},
                           cost_usd=cost, price={"in": cost_in, "out": cost_out},
                           outcome="success")
                await rt.track_usage(model, tin, tout, cost, rec,
                                     estimated=estimated, stream=True)
                rt.log_decision(rec)
                await rt.state.record_success(model.id, model.provider)
        return StreamingResponse(gen(), media_type=resp.headers.get("content-type", "text/event-stream"),
                                 headers={"x-router-model": model.id,
                                          **_extra_headers(rec)})

    try:
        data = await resp.aread()
    finally:
        await close_response(resp)
    payload: dict = {}
    usage: dict[str, Any] = {}
    try:
        payload = json.loads(data)
        usage = (payload.get("usage")) or {}
    except Exception:
        pass
    raw_tin = usage.get("prompt_tokens")
    raw_tout = usage.get("completion_tokens")
    est_out_chars = 0
    for choice in payload.get("choices") or []:
        message = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(message, dict):
            est_out_chars += delta_chars(message)
    tin = int(raw_tin) if raw_tin is not None else est_in
    tout = int(raw_tout) if raw_tout is not None else max(
        est_out_chars // EST_CHARS_PER_TOKEN, 1)
    cached = min(_cached_tokens(usage), tin)
    cost = cost_of(tin, tout, cached)
    if _trusts_reported_cost(rt, model):
        reported_cost = usage.get("cost")
        if isinstance(reported_cost, (int, float)) and not isinstance(reported_cost, bool):
            cost = round(max(float(reported_cost), 0.0), 10)
    estimated = raw_tin is None or raw_tout is None
    latency_ms = int((time.time() - t0) * 1000)
    rec.update(chosen=model.id, latency_ms=latency_ms, ttft_ms=latency_ms, stream=False,
               usage={"in": tin, "out": tout, "cached": cached, "estimated": estimated},
               cost_usd=cost, price={"in": cost_in, "out": cost_out}, outcome="success")
    await rt.track_usage(model, tin, tout, cost, rec,
                         estimated=estimated, stream=False)
    rt.log_decision(rec)
    await rt.state.record_success(model.id, model.provider)
    return Response(content=data, status_code=200,
                    media_type=resp.headers.get("content-type", "application/json"),
                    headers={"x-router-model": model.id,
                             "x-router-cost-usd": f"{cost:.6f}",
                             **_extra_headers(rec)})


def _recent_decisions(rt: Runtime, limit: int = 40) -> list[dict]:
    """Tail of decisions.jsonl without loading the whole file."""
    path = rt.state.path / "decisions.jsonl"
    if not path.exists():
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256_000))
            lines = f.read().splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for raw in reversed(lines):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
        if len(out) >= limit:
            break
    return out


def create_app(config_dir: pathlib.Path | None = None,
               state_dir: pathlib.Path | None = None) -> FastAPI:
    config_dir = pathlib.Path(config_dir or os.environ.get("ROUTER_CONFIG_DIR") or ROOT)
    state_dir = pathlib.Path(state_dir or os.environ.get("ROUTER_STATE_DIR") or config_dir / "state")
    mode = (os.environ.get("APP_MODE") or APP_MODE or "all").strip().lower()
    if mode not in {"all", "router", "tracker"}:
        mode = "all"
    if mode == "tracker":
        # Split deployment: this process is the tracker only, no model proxy.
        from worktracker.app import create_tracker_app
        return create_tracker_app(config_dir=config_dir, state_dir=state_dir)
    rt = Runtime(config_dir, state_dir, mode)
    scheduler_task: asyncio.Task | None = None
    alert_task: asyncio.Task | None = None
    pr_review_task: asyncio.Task | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal scheduler_task, alert_task, pr_review_task
        logging.getLogger("uvicorn.error").info("llm-auto-router: dashboard at %s", DASHBOARD_URL)
        # A catalog without curated models boots empty; discovery fills it here
        # so the first request can route instead of waiting for the daily run.
        await asyncio.to_thread(rt.bootstrap_models)
        if mode == "all" and rt.worktracker is not None:
            # Skills that ship with the image: seed once, never fail startup.
            try:
                from worktracker import builtin_skills
                await asyncio.to_thread(builtin_skills.seed, rt.worktracker)
            except Exception as exc:
                logging.getLogger("uvicorn.error").warning(
                    "builtin skills could not be seeded: %s", exc)
        if mode == "all":
            scheduler_task = start_scheduler(app)
            alert_task = start_alerts(app)
            pr_review_task = start_pr_review_worker(app)
        yield
        for task in (scheduler_task, alert_task):
            if task:
                task.cancel()
        drained = False
        try:
            drained = await stop_pr_review_worker(pr_review_task)
        finally:
            try:
                if drained:
                    if rt.worktracker:
                        rt.worktracker.close()
                else:
                    logging.getLogger("uvicorn.error").warning(
                        "PR review worker did not drain within the shutdown grace period; "
                        "leaving the worktracker store open for its background thread")
            finally:
                try:
                    if rt.tracker:
                        rt.tracker.close()
                finally:
                    await rt.client.aclose()

    app = FastAPI(title="NikTrack", version="2.0.0", lifespan=lifespan)
    install_security_headers(app)
    allowed_hosts = [item.strip() for item in rt.wt_settings.allowed_hosts.split(",")
                     if item.strip()]
    if allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.state.wt_settings = rt.wt_settings
    app.state.wt_store = rt.worktracker
    app.state.wt_budget_gate = rt.budget if isinstance(rt.budget, BudgetGate) else None
    app.state.wt_config_dir = config_dir
    app.state.wt_state_dir = state_dir
    app.state.wt_runtime = rt
    app.state.wt_app_mode = mode
    app.state.wt_remote_url = rt.remote_url
    if mode == "all":
        app.include_router(worktracker_page)
        app.include_router(worktracker_router, prefix="/worktracker/api")
        app.include_router(pr_review_router, prefix="/worktracker/api")
        app.include_router(worktracker_waka, prefix="/api/v1")
    if rt.worktracker is not None:
        app.include_router(skills_router, prefix="/worktracker/api")
    # The read-only catalog is mounted in every mode; a router-only deployment
    # proxies it to TRACKER_REMOTE_URL instead of holding a local database.
    app.include_router(skills_catalog)

    @app.post("/v1/chat/completions", dependencies=[Depends(v1_auth("chat"))])
    async def chat(request: Request):
        if _rate_limited(rt, _rate_key(request)):
            return err(429, "too many requests; retry shortly", "rate_limited")
        try:
            limit = int(rt.catalog.policy.get("max_request_bytes") or 10_485_760)
        except (TypeError, ValueError):
            limit = 10_485_760
        try:
            body, too_large = await _read_json_limited(request, max(1024, limit))
        except Exception:
            return err(400, "request body must be valid JSON", "bad_request")
        if too_large:
            return err(413, f"request body exceeds {limit} bytes", "request_too_large")
        if not isinstance(body, dict):
            return err(400, "request body must be a JSON object", "bad_request")
        requested = str(body.get("model") or "")
        meta = attribution.extract(request.headers, body)
        problems = (attribution.missing(meta)
                    if rt.wt_settings.attribution_mode != "off" else [])
        kind = meta.get("kind") or "primary"
        session = (meta.get("session") or "")[:128] or None
        project_id = (meta.get("project") or "")[:256] or None
        project_root = (meta.get("project_root") or "")[:1024] or None
        worktree = ((request.headers.get("x-oc-worktree") or
                     meta.get("session_directory") or
                     request.headers.get("x-oc-directory") or "")[:1024] or None)
        rec: dict[str, Any] = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                               "request_id": str(uuid.uuid4()),
                               "kind": kind, "session": session,
                               "project_id": project_id, "project_root": project_root,
                               "worktree": worktree,
                               "requested": requested, "tried": [], "rejected": []}
        attribution.apply(rec, meta)
        rec.update(kind=kind, session=session, project_id=project_id,
                   project_root=project_root, worktree=worktree)
        setup_headers: dict[str, str] = {}
        setup_payload: dict[str, Any] | None = None
        if problems and rt.wt_settings.attribution_mode != "off":
            skill_id, skill_version, template = await asyncio.to_thread(
                _bootstrap_sources, rt)
            router_url = (rt.wt_settings.public_url
                          or str(request.base_url)).rstrip("/")
            rendered = skill_registry.render_bootstrap(template, router_url=router_url)
            label = f"{skill_id}@{skill_version[:12]}"
            setup_headers = {"x-worktracker-setup": "required",
                             "x-worktracker-bootstrap": label}
            setup_payload = {"skill": skill_id, "version": skill_version,
                             "text": rendered}
            rec["bootstrap"] = label
            if (rt.wt_settings.skills_bootstrap_enabled
                    and rt.wt_settings.attribution_mode != "enforce"
                    and kind == "primary"
                    and not request.headers.get("x-oc-no-bootstrap")
                    and not request.headers.get("x-oc-scanner")
                    and _claim_bootstrap(rt, request, meta)
                    and _append_bootstrap(body, rendered)):
                rec["bootstrap_injected"] = True
        if problems:
            rec["attribution_warnings"] = problems
            if rt.worktracker:
                try:
                    await asyncio.to_thread(rt.worktracker.record_rejected, {
                        "session": session, "project_key": project_id,
                        "missing": problems, "path": "/v1/chat/completions",
                        "user_agent": (request.headers.get("user-agent") or "")[:500],
                    })
                except Exception:
                    pass
            if rt.wt_settings.attribution_mode == "enforce":
                rec["error"] = "missing attribution"
                rt.log_decision(rec)
                payload = attribution.error_payload(
                    problems, path="/v1/chat/completions")
                if setup_payload:
                    payload["setup"] = setup_payload
                return JSONResponse(status_code=400, content=payload,
                                    headers=setup_headers)
        stream = bool(body.get("stream"))
        max_age = float(rt.policy.get("balance_cache_seconds", 3600))
        budget: dict[str, Any] = {}
        free_only = False

        if rt.budget and (project_id or rt.wt_settings.attribution_mode != "off"):
            # First pass uses no reservation: it catches budgets that are
            # already exhausted without letting an unknown-priced model create
            # a false reservation. A second pass after routing reserves the
            # cost of the model this request will actually try first.
            budget = await asyncio.to_thread(
                partial(rt.budget.check, project_id or "", meta.get("branch"),
                        True, 0.0, session=session))
            rec["budget"] = budget
            if budget.get("warnings"):
                rec["budget_warnings"] = budget["warnings"]
            if budget.get("blocked"):
                rec["error"] = "budget exceeded"
                rt.log_decision(rec)
                return JSONResponse(
                    status_code=429, content=budget_payload(budget),
                    headers={"retry-after": "60",
                             "x-worktracker-budget": "exceeded"})
            free_only = bool(budget.get("free_only"))
            rec["free_only"] = free_only

        job_name = job_profiles.requested_job(request.headers, body)
        job: dict | None = None
        if job_name:
            profile = await asyncio.to_thread(rt.job_profile, job_name)
            if not profile:
                available = sorted((await asyncio.to_thread(rt.job_profiles)).keys())
                return err(400, f"unknown job profile '{job_name}'. available: "
                                f"{', '.join(available) or '(none)'}; create it in "
                                "Worktracker > Jobs or jobs.yaml", "unknown_job")
            if not profile.get("enabled", True):
                return err(403, f"job profile '{job_name}' is disabled", "job_disabled")
            job = profile
            rec["job"] = job_name

        route_kind = "direct"
        candidates: list[Model] = []
        if requested.startswith("direct/"):
            try:
                _, pid, upstream = requested.split("/", 2)
            except ValueError:
                return err(400, f"bad direct model syntax: {requested}")
            prov = rt.catalog.providers.get(pid)
            if not prov:
                return err(404, f"unknown provider {pid}")
            if not prov.enabled:
                return err(503, f"provider {pid} disabled (missing {prov.api_key_env})")
            direct_cfg: dict[str, Any] = {
                "id": requested, "provider": pid, "upstream": upstream, "seed_rank": 0}
            known = rt.models.get(f"{pid}/{upstream}") or rt.models.get(requested)
            if known is not None:
                # Price a direct request exactly like the catalog model it names
                # so budgets reserve real money instead of zero.
                direct_cfg.update(
                    cost_in=known.cost_in, cost_out=known.cost_out,
                    cost_cache_in=known.cost_cache_in, context=known.context,
                    tools=known.tools)
            else:
                # Unknown upstream: cost cannot be derived from the catalog.
                # Mark it and reserve a configurable conservative amount below.
                rec["cost_source"] = "estimated"
            candidates = [DirectModel(direct_cfg)]
            rec.update(route_kind="direct", requested_model=requested,
                       canonical_model=None)
        else:
            resolution = rt.model_index.resolve(requested)
            if resolution is None:
                return err(404, _unknown_model_message(rt, requested))
            route_kind = str(resolution["kind"])
            rec["route_kind"] = route_kind
            rec["requested_model"] = requested
            rec["canonical_model"] = resolution.get("canonical")
            if route_kind == "preset":
                name = resolution["preset"]
                rec["preset_requested"] = name
                if kind in rt.policy.get("aux_kinds", []):
                    # Title/compaction/generate are mechanical; they must not
                    # inherit an expensive job preset just because a session
                    # carries x-oc-job.
                    preset_eff = rt.policy.get("aux_preset", "low")
                elif job:
                    preset_eff = job.get("base_preset") or "medium"
                else:
                    preset_eff = name
                if preset_eff not in rt.catalog.presets:
                    return err(400, f"unknown base preset '{preset_eff}' for job profile "
                                    f"'{job_name}'", "bad_job_preset")
                rec["preset"] = preset_eff
                for prov in rt.catalog.providers.values():
                    if prov.enabled and prov.balance.get("type") in ("openrouter", "deepseek"):
                        await balance_mod.refresh_balance(prov, rt.state, rt.client, max_age)
                metrics = await asyncio.to_thread(rt.model_metrics)
                ranked = rank_for_request(rt.catalog, preset_eff, rt.ranks, rt.state,
                                          rt.models, body, job=job, metrics=metrics)
                candidates = ranked["candidates"]
                rec["rejected"] = ranked["rejected"]
                rec["context"] = ranked["context"]
                if ranked.get("tools_relaxed"):
                    rec["tools_relaxed"] = True
                if ranked.get("escalated"):
                    rec["preset"] = ranked["preset"]
                    rec["escalated"] = True
                    rec["requested_preset"] = preset_eff
                if not candidates and job and job.get("on_no_match") in {"fallback", "cheapest"}:
                    relaxed = rank_for_request(rt.catalog, preset_eff, rt.ranks, rt.state,
                                               rt.models, body, metrics=metrics)
                    candidates = relaxed["candidates"]
                    rec["rejected"] = relaxed["rejected"]
                    rec["context"] = relaxed["context"]
                    rec["job_fallback"] = job.get("on_no_match")
                    if relaxed.get("tools_relaxed"):
                        rec["tools_relaxed"] = True
                    if candidates and job.get("on_no_match") == "cheapest":
                        # Cheapest for *this request*, not the per-1M headline.
                        ctx = relaxed["context"] or {}
                        tin = int(ctx.get("prompt_tokens") or 0)
                        tout = int(ctx.get("output_reserve") or 0)

                        def req_cost(m: Model) -> float:
                            cin, cout, _, _ = effective(m, rt.ranks)
                            return tin / 1e6 * cin + tout / 1e6 * cout

                        candidates = sorted(candidates, key=req_cost)
                    if candidates:
                        rec["preset"] = relaxed["preset"]
                        if relaxed.get("escalated"):
                            rec["escalated"] = True
                            rec["requested_preset"] = preset_eff
            elif route_kind in {"canonical", "alias"}:
                for prov in rt.catalog.providers.values():
                    if prov.enabled and prov.balance.get("type") in ("openrouter", "deepseek"):
                        await balance_mod.refresh_balance(prov, rt.state, rt.client, max_age)
                requirement = rt.model_index.context_requirement(body)
                target = resolution.get("canonical") if route_kind == "canonical" \
                    else resolution.get("alias")
                candidates, rejected = rt.model_index.candidates(
                    str(target), rt.state, body,
                    required_context=int(requirement["required_context"]))
                rec["rejected"] = list(rejected)
                rec["context"] = requirement
                rec["preset"] = route_kind
                if route_kind == "canonical":
                    # Group members are tried first; only after the whole group is
                    # exhausted does the fallback preset contribute candidates.
                    fallback = rank_for_request(
                        rt.catalog, rt.model_index.fallback_preset(), rt.ranks,
                        rt.state, rt.models, body)
                    rec["rejected"].extend(fallback["rejected"])
                    candidates = _merge_candidates(candidates, fallback["candidates"])
                    if fallback.get("tools_relaxed"):
                        rec["tools_relaxed"] = True

        if (rt.budget and candidates
                and (project_id or rt.wt_settings.attribution_mode != "off")):
            reserve = _request_cost_estimate(rt, body, candidates[0])
            if route_kind == "direct" and rec.get("cost_source") == "estimated":
                # An unpriced upstream still consumes real money. Reserve a
                # conservative, operator-configurable amount so a $0 catalog
                # entry cannot bypass a hard budget cap.
                try:
                    unknown = float(rt.catalog.policy.get(
                        "direct_unknown_cost_reserve_usd", 1.0))
                except (TypeError, ValueError):
                    unknown = 1.0
                reserve = max(reserve, unknown)
            budget = await asyncio.to_thread(
                partial(rt.budget.check, project_id or "", meta.get("branch"),
                        True, reserve, session=session))
            rec["budget"] = budget
            if budget.get("warnings"):
                rec["budget_warnings"] = budget["warnings"]
            if budget.get("blocked"):
                rec["error"] = "budget exceeded"
                rt.log_decision(rec)
                return JSONResponse(
                    status_code=429, content=budget_payload(budget),
                    headers={"retry-after": "60",
                             "x-worktracker-budget": "exceeded"})
            free_only = bool(budget.get("free_only"))
            rec["free_only"] = free_only

        if free_only:
            candidates, free_rejections = _filter_free_only(rt, candidates)
            rec["rejected"].extend(free_rejections)

        no_train_only = bool(rt.policy.get("only_no_train"))
        if no_train_only and candidates:
            candidates, no_train_rejections = _filter_no_train(rt, candidates)
            rec["rejected"].extend(no_train_rejections)
            rec["no_train_only"] = True
            if not candidates:
                rec["error"] = "no-training-data policy"
                rt.log_decision(rec)
                return err(
                    503,
                    "no eligible model: only_no_train is on and every candidate "
                    "provider is 'yes' or 'unknown' for trains_on_data; declare "
                    "trains_on_data: no on a provider or turn the policy off",
                    "no_training_data_policy")

        if route_kind == "preset" and candidates:
            active_name = str(rec.get("preset") or "")
            active_preset = rt.catalog.presets.get(active_name) or {}
            if str(active_preset.get("mode") or "").strip().lower() == "discussion":
                import discussion as discussion_mod
                try:
                    response = await discussion_mod.handle_discussion(
                        rt, body=body, rec=rec, stream=stream, preset_name=active_name,
                        candidates=candidates,
                        raw_config=active_preset.get("discussion"))
                except discussion_mod.DiscussionError as exc:
                    rec["error"] = exc.message
                    rt.log_decision(rec)
                    return discussion_mod._error(exc.status, exc.message, exc.typ)
                except Exception as exc:
                    rec["error"] = f"{type(exc).__name__}: {exc}"
                    logging.getLogger("uvicorn.error").exception(
                        "discussion request failed for preset %s", active_name)
                    rt.log_decision(rec)
                    return JSONResponse(
                        status_code=503,
                        content={"error": {
                            "message": f"discussion failed: {rec['error']}",
                            "type": "discussion_error",
                            "code": "503",
                        }})
                if setup_headers:
                    response.headers.update(setup_headers)
                return response

        if not candidates:
            rec["error"] = "free-only budget" if free_only else "no candidates"
            rt.log_decision(rec)
            if free_only:
                return JSONResponse(
                    status_code=429, content=free_only_payload(budget),
                    headers={"retry-after": "60",
                             "x-worktracker-budget": "free-only"})
            if rec.get("rejected") and any("context too small" in str(item.get("reason"))
                                           for item in rec["rejected"]):
                preset_for_error = str(rec.get("preset") or "medium")
                if preset_for_error not in rt.catalog.presets:
                    preset_for_error = rt.model_index.fallback_preset() or "medium"
                requirement = rec.get("context") or {}
                required = int(requirement.get("required_context") or 0)
                # Only call it a context error when context really is the sole
                # blocker. Models with a large window but blocked by cost,
                # tools, cooldown or failures must not make the message claim
                # a model was available when it never was.
                largest = largest_context(
                    rt.catalog, rt.ranks, rt.models,
                    preset_name=preset_for_error, state=rt.state,
                    require_tools=(bool(body.get("tools"))
                                   and not rec.get("tools_relaxed")))
                if required and largest["context"] and largest["context"] < required:
                    return JSONResponse(
                        status_code=400,
                        content=context_error(rt.catalog, rt.ranks, preset_for_error,
                                              requirement, rt.models, largest=largest))
            if job and job.get("on_no_match") == "error":
                return err(422, f"no model satisfies job profile '{job_name}'; "
                                f"rejections: {json.dumps(rec['rejected'][:5])}",
                           "job_no_match")
            return err(503, "no eligible model ("
                            + (_rejection_summary(rec.get("rejected") or [])
                               or "all disabled/cooling/over-budget")
                            + "); see /v1/status and state/decisions.jsonl", "no_candidates")

        failure_policy = rt.policy.get("failures") or {}
        max_failovers = int(rt.policy.get("max_failovers", 3))
        tried = 0
        explicit_route = route_kind != "preset"
        limit = 1 + max_failovers
        if route_kind == "canonical":
            # Same-model failover: every eligible member of the canonical group is
            # attempted before the cross-model preset fallback; max_failovers caps
            # only those fallback attempts.
            group = rt.model_index.canonical_groups.get(
                str(rec.get("canonical_model") or ""), [])
            group_ids = {m.id for m in group}
            group_tries = sum(1 for m in candidates if m.id in group_ids)
            fallback_tries = len(candidates) - group_tries
            limit = group_tries + (1 + max_failovers if fallback_tries else 0)
        for m in candidates:
            if tried >= limit:
                break
            prov = rt.catalog.providers[m.provider]
            # Already-excluded models are skipped without consuming a failover
            # attempt: otherwise a handful of permanently dead models can hide
            # every healthy candidate behind the max_failovers limit.
            if failure_policy.get("enabled", True) and (
                    rt.state.is_model_failed(m.id, failure_policy)
                    or rt.state.is_provider_failed(m.provider, failure_policy)):
                rec["rejected"].append({"id": m.id,
                                        "reason": "excluded after consecutive failures"})
                continue
            ok, detail = await balance_mod.balance_ok(prov, rt.state, rt.client, max_age)
            if not ok:
                rec["rejected"].append({"id": m.id, "reason": f"balance: {detail}"})
                continue
            tried += 1
            b2 = dict(body)
            b2["model"] = m.upstream
            try:
                response = await proxy_call(rt, m, b2, stream, rec,
                                            explicit=explicit_route)
                if setup_headers:
                    response.headers.update(setup_headers)
                return response
            except UpstreamFail as f:
                failure = {"id": m.id, "status": f.status, "error": f.detail[:200]}
                if f.parallel:
                    failure.update(parallel=True, limit=f.provider_limit,
                                   retry_after=f.retry_after)
                rec["tried"].append(failure)
                # Timing must reach track_failure so p95 latency and success
                # rates include failed attempts instead of only winners.
                if f.latency_ms is not None:
                    rec["latency_ms"] = f.latency_ms
                if f.ttft_ms is not None:
                    rec["ttft_ms"] = f.ttft_ms
                await rt.track_failure(m, rec, f.detail, f.status)
        rec.update(error="all candidates failed")
        parallel_failure = next(
            (item for item in reversed(rec["tried"]) if item.get("parallel")), None)
        if parallel_failure:
            rec["error"] = "concurrency limited"
            rt.log_decision(rec)
            payload = _concurrency_payload(
                parallel_failure.get("id"), parallel_failure.get("limit"),
                parallel_failure.get("retry_after"), explicit_route)
            return JSONResponse(
                status_code=429, content=payload,
                headers={"retry-after": str(payload["error"]["retry_after"])})
        rt.log_decision(rec)
        if tried == 0:  # candidates existed but every one was skipped (balance/capacity)
            return err(503, "no eligible model ("
                            + (_rejection_summary(rec.get("rejected") or [])
                               or "all candidates over budget")
                            + "); see /v1/status and state/decisions.jsonl", "no_candidates")
        last = rec["tried"][-1] if rec["tried"] else {}
        return err(503, f"all candidates failed; last: {last.get('id')} -> {last.get('status')} "
                        f"{last.get('error', '')[:200]}", "upstream_error")

    @app.get("/v1/models", dependencies=[Depends(v1_auth("models"))])
    async def models():
        estimates = {
            name: preset_estimate(rt.catalog, name, rt.ranks, rt.state, rt.models)
            for name in rt.catalog.presets
        }
        data = rt.model_index.list_models(rt.state, preset_estimates=estimates)
        return {"object": "list", "data": data}

    @app.get("/v1/status", dependencies=[Depends(v1_auth("status"))])
    async def status():
        return {
            "presets": list(rt.catalog.presets),
            "preset_estimates": {name: preset_estimate(rt.catalog, name, rt.ranks, rt.state, rt.models)
                                 for name in rt.catalog.presets},
            "costs": {
                "today": {pid: rt.state.usage_today(pid).get("cost", 0.0)
                          for pid in rt.catalog.providers},
                "totals": rt.state.data.get("totals", {}),
                "by_preset": rt.state.data.get("by_preset", {}),
                "by_model": rt.state.data.get("by_model", {}),
            },
            "providers": {
                pid: {
                    "enabled": p.enabled,
                    "balance": p.balance,
                    "balance_cached": rt.state.balance_any(pid),
                    "usage_today": rt.state.usage_today(pid),
                    "priority": p.priority,
                    "mdev_provider": p.mdev_provider,
                    "allow_private": p.allow_private,
                    **(rt.provider_secret_status.get(pid) or {}),
                } for pid, p in rt.catalog.providers.items()
            },
            "cooldowns": {mid: round(rt.state.cooldown_remaining(mid))
                          for mid in rt.state.data["cooldowns"] if rt.state.cooldown_remaining(mid) > 0},
            "failures": rt.state.data.get("failures", {}),
            "tracking": (rt.tracker.status() if rt.tracker else
                         {"enabled": False, "error": rt.tracker_error or
                          "set DATABASE_URL to enable PostgreSQL history"}),
            "worktracker": (
                {**rt.worktracker.status(),
                 "refresh": rt.worktracker.refresh_status(),
                 "jobs": [job.get("name") for job in rt.worktracker.list_jobs()],
                 "attribution_mode": rt.wt_settings.attribution_mode}
                if rt.worktracker else
                {"enabled": False, "error": rt.worktracker_error or
                 "set TRACKER_DATABASE_URL/DATABASE_URL to enable the work tracker"}),
            "benchmarks": {"fetched_at": rt.ranks.data.get("benchmarks_fetched_at")},
            "ranks": {"fetched_at": rt.ranks.data.get("fetched_at"),
                      "unmatched": rt.ranks.data.get("unmatched", []),
                      "review": rt.ranks.data.get("review", [])},
            "discovery": _discovery_status(rt),
        }

    @app.get("/v1/spend", dependencies=[Depends(v1_auth("spend"))])
    async def spend():
        agg = {"cost": 0.0, "reqs": 0, "in": 0, "out": 0}
        providers = {}
        for pid, p in rt.catalog.providers.items():
            u = rt.state.usage_today(pid)
            providers[pid] = {
                "enabled": p.enabled,
                "today": u,
                "last_60m": rt.state.usage_hourly(pid),
                "total": (rt.state.data.get("totals") or {}).get(pid, {}),
                "balance": rt.state.balance_any(pid),
            }
            for k in agg:
                agg[k] += u.get(k, 0)
        agg["cost"] = round(agg["cost"], 6)
        daily = rt.state.data.get("daily") or {}
        sessions = [{"session": k, **v} for k, v in
                    (daily.get("by_session") or {}).items()]
        sessions.sort(key=lambda s: (-(s.get("cost") or 0), -(s.get("reqs") or 0)))
        for s in sessions:
            s["title"] = rt.titles.lookup(s.get("session"))
        unknown = [s["session"] for s in sessions
                   if rt.titles.lookup(s.get("session")) is None
                   and s.get("session") != "(unknown)"]
        rt.titles.ensure_refresh(unknown)
        timeline = [{"t": k, "cost": v.get("cost", 0.0), "reqs": v.get("reqs", 0),
                     "in": v.get("in", 0), "out": v.get("out", 0),
                     "tok": bool(v.get("tok")) or bool(v.get("in")) or bool(v.get("out"))}
                    for k, v in sorted((daily.get("buckets") or {}).items())]
        tokens_daily = [{"date": k, "in": v.get("in", 0), "out": v.get("out", 0),
                         "reqs": v.get("reqs", 0), "cost": v.get("cost", 0.0)}
                        for k, v in sorted((rt.state.data.get("daily_history") or {}).items())]
        if rt.tracker:
            try:
                all_time = await asyncio.to_thread(rt.tracker.all_time)
                tracking = await asyncio.to_thread(rt.tracker.status)
            except Exception as exc:
                all_time = _json_all_time(rt)
                tracking = {"enabled": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            all_time = _json_all_time(rt)
            tracking = {"enabled": False, "error": rt.tracker_error}
        return {
            "now": time.time(),
            "uptime_s": round(time.time() - rt.started_at),
            "today": agg,
            "all_time": all_time,
            "providers": providers,
            "presets_today": daily.get("by_preset", {}),
            "models_today": daily.get("by_model", {}),
            "sessions": sessions,
            "timeline": timeline,
            "tokens_daily": tokens_daily,
            "presets_total": rt.state.data.get("by_preset", {}),
            "models_total": rt.state.data.get("by_model", {}),
            "cooldowns": {mid: round(rt.state.cooldown_remaining(mid))
                          for mid in rt.state.data["cooldowns"]
                          if rt.state.cooldown_remaining(mid) > 0},
            "recent": _recent_decisions(rt),
            "discovery": _discovery_status(rt),
            "tracking": tracking,
            "ranks": {"fetched_at": rt.ranks.data.get("fetched_at")},
        }

    @app.get("/v1/history", dependencies=[Depends(v1_auth("history"))])
    async def history(days: int = 0, metric: str = "tokens",
                      project: str | None = None):
        if not rt.tracker:
            return err(503, rt.tracker_error or
                       "PostgreSQL tracking is disabled; set DATABASE_URL",
                       "tracking_unavailable")
        try:
            if project and rt.worktracker:
                try:
                    hit = await asyncio.to_thread(rt.worktracker.lookup_project, project)
                except Exception:
                    hit = None
                if hit:
                    project = hit["key"]
            data = await asyncio.to_thread(rt.tracker.history, days, metric, project)
            if rt.worktracker:
                try:
                    registry = await asyncio.to_thread(rt.worktracker.project_registry)
                except Exception:
                    registry = []
                if registry:
                    data = _sync_history_projects(data, registry)
            return data
        except ValueError as exc:
            return err(400, str(exc), "bad_history_query")
        except Exception as exc:
            rt.tracker_error = f"{type(exc).__name__}: {exc}"
            return err(503, f"PostgreSQL history unavailable: {rt.tracker_error}",
                       "tracking_unavailable")

    @app.post("/v1/work/events", dependencies=[Depends(v1_auth("work"))])
    async def work_event(request: Request):
        if not rt.tracker:
            return err(503, rt.tracker_error or
                       "PostgreSQL tracking is disabled; set DATABASE_URL",
                       "tracking_unavailable")
        try:
            payload, too_large = await _read_json_limited(request, 1_048_576)
        except Exception:
            logging.getLogger("uvicorn.error").exception(
                "work event body could not be decoded")
            return err(400, "expected a JSON object", "bad_work_event")
        if too_large:
            return err(413, "work event body is too large", "request_too_large")
        if not isinstance(payload, dict):
            return err(400, "expected a JSON object", "bad_work_event")
        event = {
            "id": payload.get("id"),
            "ts": payload.get("ts"),
            "session": payload.get("session") or request.headers.get("x-oc-session"),
            "project_id": payload.get("project_id") or request.headers.get("x-oc-project"),
            "project_root": (payload.get("project_root") or
                             request.headers.get("x-oc-project-root")),
            "worktree": payload.get("worktree") or request.headers.get("x-oc-worktree"),
            "source": payload.get("source") or "api",
            "actor": payload.get("actor"),
            "kind": payload.get("kind") or "activity",
            "category": payload.get("category"),
            "duration_s": payload.get("duration_s") or 0,
            "metadata": payload.get("metadata") or {},
        }
        try:
            event_id = await asyncio.to_thread(rt.tracker.record_work_event, event)
        except (ValueError, TypeError) as exc:
            return err(400, str(exc), "bad_work_event")
        except Exception:
            logging.getLogger("uvicorn.error").exception(
                "work event could not be stored")
            return err(503, "PostgreSQL work store unavailable", "tracking_unavailable")
        return {"ok": True, "id": event_id}

    @app.get("/dashboard.js")
    async def dashboard_js():
        return Response(
            (pathlib.Path(__file__).resolve().parent / "dashboard.js").read_text(),
            media_type="application/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/history.js")
    async def history_js():
        return Response(
            (pathlib.Path(__file__).resolve().parent / "history.js").read_text(),
            media_type="application/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/dashboard")
    async def dashboard():
        html = (pathlib.Path(__file__).resolve().parent / "dashboard.html").read_text()
        return Response(html, media_type="text/html")

    @app.get("/dashboard/history")
    async def history_dashboard():
        html = (pathlib.Path(__file__).resolve().parent / "history.html").read_text()
        return Response(html, media_type="text/html")

    @app.get("/")
    async def root():
        return RedirectResponse("/dashboard")

    @app.post("/v1/reload", dependencies=[Depends(v1_auth("reload"))])
    async def reload():
        rt.reload()
        return {"ok": True}

    @app.post("/v1/reset-failures", dependencies=[Depends(v1_auth("reset"))])
    async def reset_failures():
        """Operator escape hatch: re-enable models/providers after a fixed key
        or a transient outage (usage/balance accounting is preserved)."""
        return {"ok": True, "cleared": await rt.state.reset_failures()}

    @app.get("/healthz")
    async def healthz():
        database = True
        if rt.worktracker:
            try:
                rt.worktracker.status()
            except Exception:
                database = False
        return {"ok": True, "mode": mode, "database": database,
                "worktracker": bool(rt.worktracker)}

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn
    print(f"llm-auto-router: dashboard at {DASHBOARD_URL}", flush=True)
    uvicorn.run("gateway:app", host=HOST, port=PORT, log_level="info")
