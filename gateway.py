"""llm-auto-router gateway: OpenAI-compatible proxy with policy routing.

POST /v1/chat/completions  model: "low" | "medium" | "high" | "orchestrator" | "coder" | "auto"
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
import random
import secrets
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

import balance as balance_mod
import bandit as bandit_mod
import features as features_mod
import policy as policy_mod
from admission import admission_prior, probe_config, probe_summary
from catalog import ROOT, Catalog, Model, load_dotenv
from discovery import load_discovered
from selector import (
    Ranks,
    blended_cost,
    context_error,
    context_requirement,
    effective,
    preset_estimate,
    rank_for_request,
)
from selector import score as selector_score
from sse import normalize_sse_stream
from state import State
from titles import TitleCache
from tracker import PostgresUsage
from worktracker import attribution
from worktracker import jobs as job_profiles
from worktracker.api import page as worktracker_page
from worktracker.api import router as worktracker_router
from worktracker.api import waka as worktracker_waka
from worktracker.budgets import BudgetGate, RemoteBudgetClient
from worktracker.budgets import payload as budget_payload
from worktracker.config import Settings as WorktrackerSettings
from worktracker.jobs import start_scheduler as start_learning_scheduler
from worktracker.refresh_scheduler import start_scheduler
from worktracker.store import TrackerStore

FAILOVER_STATUSES = {401, 403, 408, 409, 429, 500, 502, 503, 504}
APP_MODE = (os.environ.get("APP_MODE") or "all").strip().lower()
if APP_MODE not in {"all", "router", "tracker"}:
    APP_MODE = "all"
EST_CHARS_PER_TOKEN = 4
DECISIONS_MAX_BYTES = 64 * 1024 * 1024
MAX_REJECTED_LOGGED = 40
# Provider-share cap: rolling in-memory serve counter, bounded to avoid growth.
DEFAULT_PROVIDER_SHARE_WINDOW_SECONDS = 3600.0
SERVE_WINDOW_MAX_ENTRIES = 5000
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
    "status": {"router", "read"},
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
        out[key] = "router"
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
                if secrets.compare_digest(token, env_token):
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

        # 3. No auth configured anywhere -> open for backward compatibility
        if not _any_v1_auth_configured(settings, store):
            return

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


ERROR_CLASSES = ("timeout", "connection", "upstream_4xx", "upstream_5xx",
                 "invalid_response")


def _upstream_error_class(status: int, kind: str | None = None) -> str:
    """Structured failure class safe to persist in ``rec["tried"]``.

    Upstream error bodies are free-form and may echo request content, so they
    never reach the decision log.  This keeps only the HTTP status and one of
    :data:`ERROR_CLASSES`.
    """
    if kind in ERROR_CLASSES:
        return str(kind)
    if status >= 500:
        return "upstream_5xx"
    if status >= 400:
        return "upstream_4xx"
    if status > 0:
        return "invalid_response"
    return "connection"


class UpstreamFail(Exception):
    def __init__(self, status: int, detail: str, latency_ms: int | None = None,
                 ttft_ms: int | None = None, kind: str | None = None):
        self.status = status
        self.detail = detail[:500]
        self.latency_ms = latency_ms
        self.ttft_ms = ttft_ms
        self.error_class = _upstream_error_class(status, kind)


class Runtime:
    """Swappable app context so /v1/reload can hot-reload config and ranks."""

    def __init__(self, config_dir: pathlib.Path, state_dir: pathlib.Path,
                 mode: str = "all"):
        load_dotenv(config_dir / ".env")
        self.config_dir = config_dir
        self.mode = mode
        self.wt_settings = WorktrackerSettings.from_env()
        self.catalog = Catalog.load(config_dir / "catalog.yaml")
        self.state = State(state_dir)
        self.started_at = time.time()
        self.ranks = Ranks(state_dir)
        self.client = httpx.AsyncClient(timeout=self._timeout())
        self.decisions_file = state_dir / "decisions.jsonl"
        self.titles = TitleCache(state_dir / "titles.json")
        self.discovered: dict[str, Model] = {}
        self.models: dict[str, Model] = {}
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
        self._priors_at = 0.0
        self._priors: dict[str, float] = {}
        # Learned LinUCB snapshot for the shadow.  Refreshed off the request path
        # by the background loop; ``None`` until the first load, so a request
        # never waits on the database or the state file.
        self.bandit_state: bandit_mod.BanditState | None = None
        self.bandit_loaded_at = 0.0
        # Successful serves for the rolling provider-share cap.  In memory only:
        # a restart starts empty and `_provider_share` falls back to the state
        # file's request counts.  The deque cap bounds memory under heavy traffic.
        self.serves: deque[tuple[float, str]] = deque(maxlen=SERVE_WINDOW_MAX_ENTRIES)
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
        self._refresh_models()

    def _refresh_models(self) -> None:
        if (self.catalog.policy.get("discovery") or {}).get("enabled", True):
            self.discovered = load_discovered(self.state.path, self.catalog)
        else:
            self.discovered = {}
        self.models = {**self.discovered, **self.catalog.models}  # curated wins

    def _timeout(self) -> httpx.Timeout:
        return httpx.Timeout(connect=10.0,
                             read=float(self.catalog.policy.get("request_timeout_seconds", 300)),
                             write=60.0, pool=60.0)

    @property
    def policy(self) -> dict:
        return self.catalog.policy

    def reload(self) -> None:
        self.catalog = Catalog.load(self.config_dir / "catalog.yaml")
        self.ranks.load()
        self.job_defaults = job_profiles.load_defaults(self.config_dir)
        self._metrics_at = 0.0
        self._priors_at = 0.0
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

    def admission_priors(self) -> dict[str, float]:
        """Fresh admission priors, cached like observed metrics.

        A pure file read through ``admission.admission_prior`` so router-only
        deployments (no database) still give the policy independent evidence.
        """
        now = time.monotonic()
        if now - self._priors_at > 60:
            try:
                conf = probe_config(self.catalog)
                self._priors = (admission_prior(self.state.path, conf["ttl_hours"])
                                if conf.get("enabled", True) else {})
                self._priors_at = now
            except Exception as exc:
                self.worktracker_error = f"{type(exc).__name__}: {exc}"
                self._priors = {}
        return self._priors

    def record_serve(self, provider: str) -> None:
        """Count one successful serve for the rolling provider-share metric.

        Called from ``track_usage`` only, i.e. after a model actually answered.
        The timestamp uses the wall clock so entries age with the configured
        window; the deque cap drops the oldest entries first.
        """
        if provider:
            self.serves.append((time.time(), str(provider)))

    def serve_counts(self, window_seconds: float) -> dict[str, int]:
        """Per-provider successful serves inside the trailing `window_seconds`.

        Entries are pruned in place, so the deque only ever holds the live
        window.  The counter is deliberately not persisted: a restart yields an
        empty window and callers fall back to the state file.
        """
        cutoff = time.time() - max(0.0, float(window_seconds))
        while self.serves and self.serves[0][0] < cutoff:
            self.serves.popleft()
        counts: dict[str, int] = {}
        for _, provider in self.serves:
            counts[provider] = counts.get(provider, 0) + 1
        return counts

    def refresh_bandit(self) -> None:
        """Reload the learned LinUCB snapshot (never called on the request path).

        PostgreSQL mode reads ``router_bandit_arms`` under the store lock;
        router-only file mode reads ``state/bandit.json``.  A failing query or a
        missing/corrupt file leaves the previous snapshot in place, so routing
        and the shadow keep working.  The background loop runs this through
        ``asyncio.to_thread``, so a slow database never adds request latency.
        """
        from worktracker import bandit_store

        try:
            store = self.worktracker
            if store is not None:
                # psycopg connections are single-threaded; share the store lock
                # rather than opening a second connection just to read arms.
                with store._lock:
                    state = bandit_store.load_bandit_state(
                        store._conn, self.state.path)
            else:
                state = bandit_store.load_bandit_state(None, self.state.path)
        except Exception as exc:  # a refresh failure must not break serving
            self.worktracker_error = f"{type(exc).__name__}: {exc}"
            logging.getLogger("uvicorn.error").warning(
                "bandit snapshot refresh failed: %s: %s", type(exc).__name__, exc)
            return
        self.bandit_state = state
        self.bandit_loaded_at = time.time()

    def bandit_view(self, x: Any, *, epsilon: float = 0.0
                    ) -> bandit_mod.BanditView | None:
        """Read-only learned view for one request vector, or None before a load."""
        state = self.bandit_state
        if state is None:
            return None
        return bandit_mod.BanditView(state=state, x=x, epsilon=epsilon)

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
        self.record_serve(model.provider)
        await self.state.add_usage(
            model.provider, tokens_in, tokens_out, cost_usd=cost_usd,
            preset=rec.get("preset") or "direct", model=model.id,
            session=rec.get("session"), kind=rec.get("kind"))
        event = {
            "id": rec.get("request_id") or str(uuid.uuid4()),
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
            # Optional routing-policy columns.  Older tracker schemas ignore
            # unknown keys; newer ones persist them.
            "task_class": rec.get("task_class"),
            "p_hat": rec.get("p_hat"),
            "propensity": rec.get("propensity"),
            "decision_id": rec.get("decision_id"),
            "user_turns": rec.get("user_turns"),
            "tool_calls": rec.get("tool_calls"),
            "is_correction": rec.get("is_correction"),
            "metadata": {
                "attribution_warnings": rec.get("attribution_warnings") or [],
                "budget_warnings": rec.get("budget_warnings") or [],
                "escalated": bool(rec.get("escalated")),
                "preset_requested": rec.get("preset_requested"),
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
                await self.client.post(
                    f"{self.remote_url}/worktracker/api/usage", json=event,
                    headers=headers, timeout=5.0)
            except Exception as exc:
                self.worktracker_error = f"remote mirror: {type(exc).__name__}: {exc}"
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

    async def track_failure(self, model: Model, rec: dict, error: str) -> None:
        """Record failed upstream attempts for latency/success routing metrics.

        ``error`` is a structured class from :func:`_upstream_error_class`, never
        the upstream body: those are free-form and may echo request content.
        """
        rec["outcome"] = "error"
        if not self.worktracker:
            return
        try:
            await asyncio.to_thread(
                self.worktracker.record_model_stat, model.provider, model.id, False,
                rec.get("latency_ms"), rec.get("ttft_ms"), error[:500])
        except Exception as exc:
            self.worktracker_error = f"{type(exc).__name__}: {exc}"


def err(status: int, msg: str, typ: str = "router_error") -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"error": {"message": msg, "type": typ, "code": str(status)}})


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
    out: dict[str, object] = {
        "enabled": bool((rt.catalog.policy.get("discovery") or {}).get("enabled", True)),
        "models": len(rt.discovered)}
    path = rt.state.path / "discovered.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
            out["fetched_at"] = data.get("fetched_at")
            out["providers"] = data.get("providers", {})
        except Exception:
            pass
    try:
        out["probe"] = probe_summary(rt.state.path,
                                     probe_config(rt.catalog)["ttl_hours"])
    except Exception as exc:
        out["probe"] = {"error": f"{type(exc).__name__}: {exc}"}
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
                           preset_name: str | None = None) -> float:
    """Worst-case dollars for this request against the priciest eligible model.

    Used as a budget reservation before routing, so concurrent requests cannot
    all slip under a hard cap while the cache is warm.  Only models the request's
    preset could actually select count: the same blended cost ceiling as
    `selector.rank_candidates` (``max_cost`` over ``0.75*in + 0.25*out``) and the
    catalog blocklist are applied, so a free-only preset never reserves paid
    prices.  Discovered models count too: a refreshed catalog can offer models
    the curated list does not.
    """
    preset = (rt.catalog.presets.get(preset_name or "")
              or rt.catalog.presets[_any_preset(rt)])
    ceiling = float(preset.get("max_cost") or 0.0)
    ctx = context_requirement(preset, rt.catalog.policy, body)
    tin = int(ctx.get("prompt_tokens") or 0)
    tout = int(ctx.get("output_reserve") or 0)
    worst = 0.0
    for model in rt.models.values():
        if model.id in rt.catalog.blocklist:
            continue
        cin, cout, _, _ = effective(model, rt.ranks)
        if blended_cost(cin, cout) > ceiling:
            continue
        worst = max(worst, tin / 1e6 * cin + tout / 1e6 * cout)
    return round(worst, 6)


def _reserve_preset_name(rt: Runtime, requested: str, kind: str) -> str:
    """Preset whose cost ceiling bounds this request's budget reservation."""
    if requested.startswith("direct/"):
        return _any_preset(rt)
    name = requested.split("/", 1)[1] if requested.startswith("router/") else requested
    if name not in rt.catalog.presets:
        return _any_preset(rt)
    if kind in (rt.policy.get("aux_kinds") or []):
        return str(rt.policy.get("aux_preset") or name)
    return name


def _any_preset(rt: Runtime) -> str:
    for name in ("medium", *rt.catalog.presets):
        if name in rt.catalog.presets:
            return name
    return next(iter(rt.catalog.presets))


def _provider_counts_from(mapping: Any) -> dict[str, int]:
    """Positive request counts from a ``{provider: {reqs: n}}`` state mapping."""
    if not isinstance(mapping, dict):
        return {}
    counts: dict[str, int] = {}
    for pid, item in mapping.items():
        value = _positive_number(item.get("reqs")) if isinstance(item, dict) else 0.0
        if value > 0:
            counts[str(pid)] = int(value)
    return counts


def _provider_share(rt: Runtime) -> dict[str, float]:
    """Each provider's share of recent requests (empty until something is served).

    Primary source: successful serves in the rolling window
    ``policy.routing.provider_share_window_seconds`` (default 3600 s).  That
    counter is in memory only, so after a restart - or when the window is
    empty - this falls back to today's ``state.data["usage"]`` request counts,
    then to the lifetime ``state.data["totals"]`` counts.  Day buckets reset at
    local midnight and old ones are pruned, so the fallback never reaches far
    back.  When all three are empty the policy sees no shares and the cap stays
    inert.  Request counts (not spend) make the cap meaningful for free pools.
    """
    routing = rt.policy.get("routing") or {}
    window = _positive_number(routing.get("provider_share_window_seconds"))
    if window <= 0:
        window = DEFAULT_PROVIDER_SHARE_WINDOW_SECONDS
    counts = rt.serve_counts(window)
    if not counts:
        usage = rt.state.data.get("usage") or {}
        counts = _provider_counts_from(usage.get(rt.state._today()) or {})
    if not counts:
        counts = _provider_counts_from(rt.state.data.get("totals") or {})
    total = sum(counts.values())
    if total <= 0:
        return {}
    return {pid: value / total for pid, value in counts.items()}


def _budget_utilisation(rec: dict) -> tuple[float, bool]:
    """Peak cost-budget utilisation and whether the gate blocked the request.

    Reads ``rec["budget"]`` (the ``budget_check`` payload).  Only cost budgets
    with a positive finite limit count; rate/token budgets and malformed entries
    are ignored.  A missing or corrupt payload yields ``(0.0, False)`` so the
    configured ``lambda_budget`` stays in force and routing never raises.
    """
    budget = rec.get("budget")
    if not isinstance(budget, dict):
        return 0.0, False
    blocked = bool(budget.get("blocked"))
    peak = 0.0
    for item in budget.get("budgets") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("metric") or "").lower() not in ("cost", "cost_usd"):
            continue
        limit = _positive_number(item.get("limit"))
        if limit <= 0:
            continue
        peak = max(peak, _positive_number(item.get("used")) / limit)
    return peak, blocked


def _effective_lambdas(policy: dict, preset: dict, rec: dict) -> policy_mod.Lambdas:
    """Resolved weights, with ``budget`` floored by live budget pressure.

    The configured value (including preset ``lambdas`` and
    ``lambda_overrides``) is a floor, never a replacement: pressure can only
    make paid turns more expensive.  The shared catalog dict is not mutated.
    """
    lambdas = policy_mod.lambdas_for(preset, policy)
    utilisation, blocked = _budget_utilisation(rec)
    pressure = policy_mod.lambda_budget(utilisation, blocked)
    if pressure <= lambdas.budget:
        return lambdas
    return policy_mod.Lambdas(budget=pressure, time=lambdas.time, steer=lambdas.steer)


def _output_tokens_per_model(rt: Runtime) -> dict[str, float]:
    """Mean completion tokens per model from existing usage aggregates.

    Feeds ``stats["output_tokens"]`` so the policy can scale latency by how much
    a request asks the model to write.  Only models with completed requests are
    included; the policy falls back to the unscaled p50 for the rest (no
    imputation), and models with zero requests never gain a latency estimate.
    """
    out: dict[str, float] = {}
    for model_id, agg in (rt.state.data.get("by_model") or {}).items():
        if not isinstance(agg, dict):
            continue
        reqs = _positive_number(agg.get("reqs"))
        tokens = _positive_number(agg.get("out"))
        if reqs > 0 and tokens > 0:
            out[str(model_id)] = tokens / reqs
    return out


def _positive_number(value: Any) -> float:
    """A non-negative number from the state file, or 0 for missing/corrupt data."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value))


def _traffic_hit(routing: dict, request_id: str | None) -> bool:
    """Whether this request may serve the policy order (``traffic_pct`` rollout)."""
    raw = routing.get("traffic_pct", 0.0)
    try:
        pct = float(raw)
    except (TypeError, ValueError):
        return False
    if pct > 1.0:  # tolerate percentages such as ``5`` for 5%
        pct /= 100.0
    if pct <= 0:
        return False
    if pct >= 1.0:
        return True
    return random.Random(request_id or "").random() < pct


def _seed_bandit_state(rt: Runtime, dim: int) -> bandit_mod.BanditState:
    """Per-request working copy of the cached learned arms.

    Requests run concurrently, so the shared snapshot must stay read-only.
    ``arm_from_parts`` copies (and revalidates) each matrix; candidates then get
    fresh per-request priors on top of the learned evidence.
    """
    state = bandit_mod.new_state(dim)
    snapshot = rt.bandit_state
    if snapshot is None:
        return state
    for key, arm in snapshot.arms.items():
        if arm.dim != dim:
            continue
        state.arms[key] = bandit_mod.arm_from_parts(
            key, dim=dim, a_inv=arm.a_inv, b=arm.b, n=arm.n, alpha=arm.alpha,
            prior_mean=arm.prior_mean, prior_n=arm.prior_n,
            updated_at=arm.updated_at, free=arm.free)
    state.repairs = snapshot.repairs
    return state


def _bandit_shadow(rt: Runtime, features: Any, selection: policy_mod.Selection,
                   preset: dict, stats: dict[str, Any], rec: dict) -> dict[str, Any]:
    """Score the post-filter candidates with the shadow LinUCB and log the pick.

    Shadow only: nothing here changes what is served.  Arms start from the cached
    learned snapshot (``Runtime.refresh_bandit``) and unknown candidates are
    seeded from the admission pass rate and the static rank score, so a fresh
    router still logs a meaningful choice.  ``bandit.enabled`` never enables
    serving here (that needs ``policy.routing.traffic_pct > 0`` and a real serving
    path).  ``arm`` is the canonical ``provider|upstream`` id and ``choice`` /
    ``scores_top5`` are the display ids a human reads in ``state/decisions.jsonl``.
    """
    conf = bandit_mod.config_from_policy(rt.policy)
    vector = features_mod.as_vector(features, conf.dim)
    state = _seed_bandit_state(rt, conf.dim)
    admission = stats.get("admission_prior") or {}
    free_ids: list[str] = []
    for item in selection.scored:
        model = item.model
        arm = bandit_mod.arm_id(model)
        mean, prior_n = bandit_mod.prior_for(
            model.id, admission=admission.get(model.id),
            static=selector_score(model, preset, rt.ranks) / 100.0,
            prior_n=conf.prior_n, prior_n_cold=conf.prior_n_cold)
        is_free = item.cost_usd <= 0 and item.blended <= 0
        bandit_mod.ensure_arm(state, arm, prior_mean=mean, prior_n=prior_n, free=is_free)
        if is_free:
            free_ids.append(arm)
    seed = str(rec.get("request_id") or rec.get("session") or "router")
    arm, propensity, scores, explored = bandit_mod.choose(
        state, vector, free_ids=free_ids, epsilon=conf.epsilon,
        rng=random.Random(seed), explore_floor=conf.explore_share_floor)
    top = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:5]
    return {
        "arm": arm,
        "choice": bandit_mod.display_of(arm) if arm else None,
        "propensity": round(propensity, 6),
        "explored": bool(explored),
        "alpha": round(conf.alpha(bandit_mod.total_updates(state)), 4),
        "scores_top5": [{"model": bandit_mod.display_of(key), "score": round(value, 4)}
                        for key, value in top],
    }


def _policy_candidates(rt: Runtime, body: dict, rec: dict, candidates: list[Model], *,
                       preset_name: str, job: dict | None,
                       metrics: dict[str, dict]) -> tuple[list[Model], dict | None]:
    """Cost-per-successful-turn reordering, shadow-first.

    Returns the candidates to try and a decision-log record.  The static order is
    preserved unless the policy is enabled, is not shadowed and the request falls
    inside ``traffic_pct``.  Any failure keeps today's order, so routing never
    depends on the policy layer (and ``APP_MODE=router`` needs no database).
    """
    routing = rt.policy.get("routing") or {}
    if not routing.get("enabled", False) or not candidates:
        return candidates, None
    if (rec.get("kind") or "primary") in (rt.policy.get("aux_kinds") or []):
        return candidates, None
    try:
        preset = dict(rt.catalog.presets.get(preset_name) or {})
        preset.setdefault("name", preset_name)
        meta = {"kind": rec.get("kind"), "session": rec.get("session"),
                "project": rec.get("project_id"),
                "task_class": rec.get("task_class")}
        features = features_mod.build(body, meta, policy=rt.policy, preset=preset,
                                      job=job)
        bandit_conf = bandit_mod.config_from_policy(rt.policy)
        vector = features_mod.as_vector(features, bandit_conf.dim)
        # The 12-dim vector is operational metadata (no text): the replay in
        # worktracker.bandit_store rebuilds task observations from it.
        logged = rec.get("metadata")
        rec["metadata"] = {**(logged if isinstance(logged, dict) else {}),
                           "features": vector}
        stats = {"admission_prior": rt.admission_priors(),
                 "provider_share": _provider_share(rt),
                 "output_tokens": _output_tokens_per_model(rt)}
        # Budget pressure is a floor on the configured per-preset value: near or
        # over a cost cap, paid turns must look more expensive than free ones.
        lambdas = _effective_lambdas(rt.policy, preset, rec)
        # The learned snapshot is cached: select() only reads it, and the
        # background loop refreshes it outside this request.
        selection = policy_mod.select(
            candidates, features=features, preset=preset, policy=rt.policy,
            ranks=rt.ranks, stats=stats, metrics=metrics, lambdas=lambdas,
            bandit=rt.bandit_view(vector, epsilon=bandit_conf.epsilon))
        served_by_policy = (not selection.shadow
                            and selection.chosen is not None
                            and _traffic_hit(routing, rec.get("request_id")))
        kept = {item.model.id for item in selection.scored}
        benched_ids = [item.model.id for item in selection.benched]
        chosen_id = selection.chosen.id if selection.chosen else None
        served = selection.ordered if served_by_policy else candidates
        routing_rec: dict[str, Any] = {
            "task_class": features.task_class,
            "hard": selection.hard,
            "floor": round(selection.floor, 4),
            "lambdas": {"budget": round(lambdas.budget, 4), "time": lambdas.time,
                        "steer": lambdas.steer},
            "chosen": chosen_id,
            "chosen_provider": (selection.chosen.provider if selection.chosen else None),
            "shadow": selection.shadow,
            "shadow_chosen": selection.shadow_chosen,
            "served_model": served[0].id if served else None,
            "served_by_policy": served_by_policy,
            "would_change": bool(chosen_id and chosen_id != candidates[0].id),
            # Failover tail: eligible but below the floor / over the share cap.
            "benched": benched_ids[:10],
            "floor_unmet": selection.floor_unmet,
            "arm": chosen_id,
            "p_hat": round(selection.p_hat, 4),
            "propensity": round(selection.propensity, 4),
            "explored": selection.explored,
            "rejected": [model.id for model in candidates
                         if model.id not in kept and model.id not in benched_ids][:10],
            "candidates": [
                {"id": item.model.id, "p_hat": round(item.p_hat, 4),
                 "latency_s": round(item.latency_s, 3), "cost_usd": round(item.cost_usd, 6),
                 "blended": round(item.blended, 4), "ucb": round(item.ucb, 4),
                 "source": item.source}
                for item in selection.scored[:10]],
        }
        routing_rec["candidate_top5"] = routing_rec["candidates"][:5]
        rec["task_class"] = features.task_class
        rec["hard"] = selection.hard
        rec["floor"] = routing_rec["floor"]
        rec["shadow"] = selection.shadow
        rec["chosen"] = chosen_id
        rec["shadow_chosen"] = routing_rec["shadow_chosen"]
        rec["served_model"] = routing_rec["served_model"]
        rec["floor_unmet"] = routing_rec["floor_unmet"]
        rec["p_hat"] = routing_rec["p_hat"]
        rec["propensity"] = routing_rec["propensity"]
        rec["arm"] = chosen_id
        rec["explored"] = selection.explored
        rec["decision_id"] = rec.get("request_id")
        rec["lambdas"] = {"budget": lambdas.budget, "time": lambdas.time,
                          "steer": lambdas.steer}
        rec["user_turns"] = features.user_turns
        rec["tool_calls"] = features.tool_calls
        rec["is_correction"] = features.is_correction
        try:
            routing_rec["bandit"] = _bandit_shadow(
                rt, features, selection, preset, stats, rec)
        except Exception as exc:  # shadow bugs must never take routing down
            logging.getLogger("uvicorn.error").warning(
                "bandit shadow skipped: %s: %s", type(exc).__name__, exc)
            routing_rec["bandit"] = {"error": type(exc).__name__}
        return served, routing_rec
    except Exception as exc:  # policy bugs must never take routing down
        logging.getLogger("uvicorn.error").warning(
            "routing policy skipped: %s: %s", type(exc).__name__, exc)
        return candidates, None


def _mark_served(rec: dict, model: Model) -> None:
    """Record the model that actually answered, after any failover.

    The policy logs its planned choice under `routing`; the top-level fields are
    what `worktracker.store` and `bandit_store` read, so they must follow the
    served model (otherwise the bandit credits the arm that failed over).

    The top-level ``propensity`` is the probability that the *logging* policy
    served this arm: the static order is deterministic (``1.0``), while a
    policy-served arm keeps the policy's probability under
    ``routing.propensity`` for shadow diagnostics.  When failover replaces the
    policy's pick with another arm, the row is not a draw from the policy
    distribution at all, so it logs ``0.0`` and ``routing.failover`` is set:
    ``bandit_report`` gives such a row no influence on SNIPS, while the direct
    method still sees it.
    """
    rec["chosen"] = model.id
    routing = rec.get("routing")
    if not isinstance(routing, dict):
        return
    rec["served_model"] = model.id
    rec["arm"] = bandit_mod.arm_id(model)
    planned = routing.get("served_model")
    if planned is None:
        planned = routing.get("chosen")
    failover = planned is not None and model.id != planned
    routing["failover"] = failover
    if not routing.get("served_by_policy"):
        rec["propensity"] = 1.0
    elif failover:
        rec["propensity"] = 0.0
    else:
        rec["propensity"] = routing.get("propensity")


async def proxy_call(rt: Runtime, model: Model, body: dict, stream: bool, rec: dict) -> Response:
    prov = rt.catalog.providers[model.provider]
    t0 = time.time()

    # ---- pre-flight: skip models/providers already excluded by failure thresholds ----
    failure_policy = rt.policy.get("failures") or {}
    if failure_policy.get("enabled", True):
        if rt.state.is_model_failed(model.id, failure_policy):
            raise UpstreamFail(503, f"model {model.id} excluded after consecutive failures")
        if rt.state.is_provider_failed(prov.id, failure_policy):
            raise UpstreamFail(503, f"provider {prov.id} excluded after consecutive failures")

    try:
        req = rt.client.build_request("POST", f"{prov.base_url}/chat/completions",
                                      json=body, headers=prov.auth_headers())
        resp = await rt.client.send(req, stream=True)
        if resp.status_code >= 400:
            raw = await resp.aread()
            await resp.aclose()
            if resp.status_code in FAILOVER_STATUSES:
                retry_after = resp.headers.get("retry-after")

                # ---- record consecutive failure (model counter + provider counter) ----
                err_text = raw.decode("utf-8", "replace")
                await rt.state.record_model_failure(model.id, prov.id, err_text, resp.status_code)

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
            raise UpstreamFail(resp.status_code, raw.decode("utf-8", "replace"),
                               latency_ms=int((time.time() - t0) * 1000))
    except UpstreamFail:
        raise
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        err_text = f"transport error: {exc}"
        await rt.state.record_model_failure(model.id, prov.id, err_text, 0)
        base = float(failure_policy.get("backoff_base_seconds", 60))
        mult = float(failure_policy.get("backoff_multiplier", 2.0))
        cap = float(failure_policy.get("backoff_max_seconds", 900))
        n = rt.state.get_model_failures(model.id).get("count", 1)
        backoff_cd = min(base * (mult ** max(n - 1, 0)), cap)
        rt.state.set_backoff(model.id, backoff_cd, mult, prov.id)
        await rt.state.set_cooldown(model.id, backoff_cd)
        kind = ("timeout" if isinstance(exc, httpx.TimeoutException)
                else "connection")
        raise UpstreamFail(0, f"transport error: {exc}",
                           latency_ms=int((time.time() - t0) * 1000),
                           kind=kind) from exc

    cost_in, cost_out, _, _ = effective(model, rt.ranks)

    def cost_of(tin: int, tout: int) -> float:
        return round(tin / 1e6 * cost_in + tout / 1e6 * cost_out, 6)

    est_in = len(json.dumps(body)) // EST_CHARS_PER_TOKEN
    if stream:
        async def gen():
            n = 0
            ttft_ms: int | None = None
            try:
                # Decode upstream content-encoding (gzip/deflate/br) so the
                # downstream sees plain SSE. Some upstreams (DeepSeek) gzip
                # event streams; forwarding raw bytes without the encoding
                # header makes clients fail with "stream ended without
                # finish_reason".
                async def upstream_bytes():
                    nonlocal n, ttft_ms
                    async for chunk in resp.aiter_bytes():
                        if ttft_ms is None:
                            ttft_ms = int((time.time() - t0) * 1000)
                        n += len(chunk)
                        yield chunk

                # Hold finish_reason back until the stream ends so providers
                # that keep sending deltas after it do not crash strict
                # OpenAI-compatible clients.
                async for chunk in normalize_sse_stream(upstream_bytes()):
                    yield chunk
            finally:
                await resp.aclose()
                tout = max(n // (EST_CHARS_PER_TOKEN * 2), 1)
                cost = cost_of(est_in, tout)
                rec.update(chosen=model.id, latency_ms=int((time.time() - t0) * 1000),
                           ttft_ms=ttft_ms, stream=True,
                           usage={"in": est_in, "out": tout, "estimated": True},
                           cost_usd=cost, price={"in": cost_in, "out": cost_out},
                           outcome="success")
                _mark_served(rec, model)
                await rt.track_usage(model, est_in, tout, cost, rec,
                                     estimated=True, stream=True)
                rt.log_decision(rec)
                await rt.state.record_success(model.id, model.provider)
        return StreamingResponse(gen(), media_type=resp.headers.get("content-type", "text/event-stream"),
                                 headers={"x-router-model": model.id,
                                          **_extra_headers(rec)})

    try:
        data = await resp.aread()
    finally:
        await resp.aclose()
    usage: dict[str, Any] = {}
    try:
        usage = (json.loads(data).get("usage")) or {}
    except Exception:
        pass
    tin = int(usage.get("prompt_tokens") or est_in)
    tout = int(usage.get("completion_tokens") or len(data) // (EST_CHARS_PER_TOKEN * 2))
    cost = cost_of(tin, tout)
    latency_ms = int((time.time() - t0) * 1000)
    rec.update(chosen=model.id, latency_ms=latency_ms, ttft_ms=latency_ms, stream=False,
               usage={"in": usage.get("prompt_tokens"), "out": usage.get("completion_tokens")},
               cost_usd=cost, price={"in": cost_in, "out": cost_out}, outcome="success")
    _mark_served(rec, model)
    await rt.track_usage(model, tin, tout, cost, rec,
                         estimated=not bool(usage.get("prompt_tokens")),
                         stream=False)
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


def start_background_tasks(app: FastAPI) -> list[asyncio.Task]:
    """Start the refresh and learning loops as independent tasks.

    They are separate on purpose: ``TRACKER_REFRESH_ENABLED=0`` must not stop
    ingest/outcomes/prune/bandit, and ``TRACKER_LEARNING_ENABLED=0`` must not
    stop refresh.  Each starter applies its own toggle, and each returns one task
    (or ``None`` when disabled), so ``all`` mode starts each loop exactly once.
    """
    tasks = []
    for starter in (start_scheduler, start_learning_scheduler):
        task = starter(app)
        if task is not None:
            tasks.append(task)
    return tasks


async def _bandit_refresh_loop(rt: Runtime) -> None:
    """Reload the shadow snapshot, then sleep ``bandit.refresh_seconds``.

    The load is a blocking file read or database query, so it runs in a worker
    thread; request handlers only ever see the cached snapshot.
    """
    while True:
        await asyncio.to_thread(rt.refresh_bandit)
        seconds = bandit_mod.config_from_policy(rt.policy).refresh_seconds
        await asyncio.sleep(max(1.0, float(seconds)))


def start_bandit_refresh(app: FastAPI) -> asyncio.Task:
    """Start the snapshot refresher (needed in both ``all`` and ``router``)."""
    return asyncio.create_task(_bandit_refresh_loop(app.state.wt_runtime))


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
    scheduler_tasks: list[asyncio.Task] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal scheduler_tasks
        logging.getLogger("uvicorn.error").info("llm-auto-router: dashboard at %s", DASHBOARD_URL)
        if mode in {"all", "router"}:
            # The snapshot refresher runs in both proxy modes: router-only has no
            # database, but it still reads state/bandit.json for the shadow.
            scheduler_tasks = [start_bandit_refresh(app)]
            if mode == "all":
                scheduler_tasks.extend(start_background_tasks(app))
        yield
        for task in scheduler_tasks:
            task.cancel()
        if rt.worktracker:
            rt.worktracker.close()
        if rt.tracker:
            rt.tracker.close()
        await rt.client.aclose()

    app = FastAPI(title="llm-auto-router", lifespan=lifespan)
    app.state.wt_settings = rt.wt_settings
    app.state.wt_store = rt.worktracker
    app.state.wt_budget_gate = rt.budget if isinstance(rt.budget, BudgetGate) else None
    app.state.wt_config_dir = config_dir
    app.state.wt_state_dir = state_dir
    app.state.wt_runtime = rt
    app.state.wt_app_mode = mode
    if mode == "all":
        app.include_router(worktracker_page)
        app.include_router(worktracker_router, prefix="/worktracker/api")
        app.include_router(worktracker_waka, prefix="/api/v1")

    @app.post("/v1/chat/completions", dependencies=[Depends(v1_auth("chat"))])
    async def chat(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "request body must be valid JSON", "bad_request")
        if not isinstance(body, dict):
            return err(400, "request body must be a JSON object", "bad_request")
        requested = str(body.get("model") or "")
        meta = attribution.extract(request.headers, body)
        task_class = (request.headers.get("x-oc-task-class") or "").strip().lower()
        if task_class:
            meta["task_class"] = task_class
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
        if meta.get("task_class"):
            # Explicit client hint; authoritative over the derived hard rule.
            rec["task_class"] = meta["task_class"]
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
                return JSONResponse(
                    status_code=400,
                    content=attribution.error_payload(problems, path="/v1/chat/completions"))
        stream = bool(body.get("stream"))
        max_age = float(rt.policy.get("balance_cache_seconds", 3600))

        if rt.budget and (project_id or rt.wt_settings.attribution_mode != "off"):
            # Without a project there is nothing to cap, but the check still
            # runs so account-wide/fail-closed behaviour is identical for
            # un-attributed clients.
            reserve = (_request_cost_estimate(
                rt, body, _reserve_preset_name(rt, requested, kind))
                if project_id else 0.0)
            budget = await asyncio.to_thread(
                partial(rt.budget.check, project_id or "", meta.get("branch"),
                        True, reserve))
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
            candidates: list[Model] = [DirectModel({"id": requested, "provider": pid,
                                                    "upstream": upstream, "seed_rank": 0})]
        else:
            name = requested.split("/", 1)[1] if requested.startswith("router/") else requested
            if name not in rt.catalog.presets:
                return err(404, f"unknown model '{requested}'. use a preset "
                                f"({', '.join(rt.catalog.presets)}) or direct/<provider>/<upstream>")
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

            candidates, routing_rec = _policy_candidates(
                rt, body, rec, candidates, preset_name=rec.get("preset") or preset_eff,
                job=job, metrics=metrics)
            if routing_rec:
                rec["routing"] = routing_rec

        if not candidates:
            rec["error"] = "no candidates"
            rt.log_decision(rec)
            if rec.get("rejected") and any("context too small" in str(item.get("reason"))
                                           for item in rec["rejected"]):
                return JSONResponse(
                    status_code=400,
                    content=context_error(rt.catalog, rt.ranks, rec.get("preset") or "medium",
                                          rec.get("context") or {}, rt.models))
            if job and job.get("on_no_match") == "error":
                return err(422, f"no model satisfies job profile '{job_name}'; "
                                f"rejections: {json.dumps(rec['rejected'][:5])}",
                           "job_no_match")
            return err(503, "no eligible model (all disabled/cooling/over-budget); see "
                            "/v1/status and state/decisions.jsonl", "no_candidates")

        failure_policy = rt.policy.get("failures") or {}
        tried = 0
        limit = 1 + int(rt.policy.get("max_failovers", 3))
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
                return await proxy_call(rt, m, b2, stream, rec)
            except UpstreamFail as f:
                rec["tried"].append({"id": m.id, "status": f.status,
                                     "error": f.error_class})
                # Timing must reach track_failure so p95 latency and success
                # rates include failed attempts instead of only winners.
                if f.latency_ms is not None:
                    rec["latency_ms"] = f.latency_ms
                if f.ttft_ms is not None:
                    rec["ttft_ms"] = f.ttft_ms
                await rt.track_failure(m, rec, f.error_class)
        rec.update(error="all candidates failed")
        rt.log_decision(rec)
        if tried == 0:  # candidates existed but every one failed the balance check
            return err(503, "no eligible model (all candidates over budget); see "
                            "/v1/status and state/decisions.jsonl", "no_candidates")
        last = rec["tried"][-1] if rec["tried"] else {}
        return err(502, f"all candidates failed; last: {last.get('id')} -> {last.get('status')} "
                        f"{last.get('error', '')[:200]}", "upstream_error")

    @app.get("/v1/models", dependencies=[Depends(v1_auth("models"))])
    async def models():
        now = int(time.time())
        data = []
        for name in rt.catalog.presets:
            data.append({"id": name, "object": "model", "created": now, "owned_by": "router",
                         "router": preset_estimate(rt.catalog, name, rt.ranks, rt.state, rt.models)})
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
            payload = await request.json()
        except Exception:
            return err(400, "expected a JSON object", "bad_work_event")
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
        except Exception as exc:
            rt.tracker_error = f"{type(exc).__name__}: {exc}"
            return err(503, f"PostgreSQL work store unavailable: {rt.tracker_error}",
                       "tracking_unavailable")
        return {"ok": True, "id": event_id}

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
