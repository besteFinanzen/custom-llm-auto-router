"""FastAPI routes for automatic GitHub pull-request reviews.

Mounted under ``/worktracker/api`` in the tracker application and in gateway
``all`` mode; router-only deployments never mount these routes.  All stored
secrets stay write-only: configuration responses expose only presence, source
and locked state, never ciphertext or plaintext.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from .api import (
    Auth,
    _int,
    _job_profiles,
    _json,
    _key,
    _preset_names,
    _run,
    _settings,
    _store,
)
from .pr_review import (
    DEFAULT_ACTIONS,
    PUBLIC_JOB_FIELDS,
    clean_base_branches,
    clean_trigger_actions,
    encrypt_github_token,
    encrypt_webhook_secret,
    github_connection_test,
    handle_github_webhook,
    normalize_repo_remote,
    public_secret_state,
    settings_for_app,
)
from .secrets import MasterKeyMissing, SecretError
from .store import TrackerStore

router = APIRouter()

_ALLOWED_FIELDS = frozenset({
    "enabled", "repo_remote", "trigger_actions", "base_branches",
    "selection_kind", "model", "job_profile", "github_token",
    "webhook_secret", "clear_github_token", "clear_webhook_secret",
})


def _public_job(job: Mapping[str, Any]) -> dict[str, Any]:
    return {field: job.get(field) for field in PUBLIC_JOB_FIELDS}


def _webhook_url(request: Request) -> str:
    public = (os.environ.get("TRACKER_PUBLIC_URL") or "").strip().rstrip("/")
    if not public:
        public = (_settings(request).public_url or "").strip().rstrip("/")
    base = public or str(request.base_url).strip().rstrip("/")
    return f"{base}/worktracker/api/webhooks/github"


async def _public_config(request: Request, store: TrackerStore,
                         project: Mapping[str, Any],
                         config: Mapping[str, Any] | None) -> dict[str, Any]:
    data = config or {}
    actions = data.get("trigger_actions")
    if not isinstance(actions, list):
        actions = list(DEFAULT_ACTIONS)
    branches = data.get("base_branches")
    if not isinstance(branches, list):
        branches = []
    profiles = _job_profiles(request)
    job_names = sorted(
        name for name, profile in profiles.items() if profile.get("enabled", True))
    token_state, secret_state = await _run(
        lambda: (public_secret_state(config, "github_token"),
                 public_secret_state(config, "webhook_secret")))
    recent = await _run(store.list_pr_review_jobs, project["key"], 25)
    settings = settings_for_app(request.app)
    return {
        "project_key": project["key"],
        "enabled": bool(data.get("enabled", False)),
        "repo_remote": str(data.get("repo_remote") or ""),
        "trigger_actions": [str(action) for action in actions],
        "base_branches": [str(branch) for branch in branches],
        "selection_kind": str(data.get("selection_kind") or "job"),
        "model": data.get("model"),
        "job_profile": data.get("job_profile"),
        **token_state,
        **secret_state,
        "webhook_url": _webhook_url(request),
        "presets": sorted(_preset_names(request)),
        "jobs": job_names,
        "recent_jobs": [_public_job(job) for job in recent],
        "router_configured": settings.router_configured,
        "worker_enabled": settings.worker_enabled,
    }


async def _project_or_404(store: TrackerStore, resolved_key: str) -> dict[str, Any]:
    project = await _run(store.lookup_project, resolved_key)
    if project is None:
        raise HTTPException(404, f"unknown project {resolved_key}")
    return project


@router.get("/pr-review", dependencies=[Depends(Auth("read"))])
async def get_pr_review(request: Request, key: str | None = None):
    resolved_key = _key(request, key)
    store = _store(request)
    project = await _project_or_404(store, resolved_key)
    config = await _run(store.get_pr_review_config, project["key"])
    return await _public_config(request, store, project, config)


def _validated_update(request: Request, body: Mapping[str, Any],
                      existing: Mapping[str, Any] | None) -> dict[str, Any]:
    values: dict[str, Any] = {}

    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise HTTPException(400, "enabled must be a boolean")
        values["enabled"] = body["enabled"]
    elif existing is None:
        values["enabled"] = False
    enabled = bool(values.get("enabled", existing.get("enabled") if existing else False))

    repo_input = body.get("repo_remote") if "repo_remote" in body else (
        existing.get("repo_remote") if existing else None)
    if not isinstance(repo_input, str) or not repo_input.strip():
        raise HTTPException(400, "repo_remote is required")
    try:
        values["repo_remote"] = normalize_repo_remote(repo_input)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    raw_actions = body.get("trigger_actions") if "trigger_actions" in body else (
        existing.get("trigger_actions") if existing else list(DEFAULT_ACTIONS))
    try:
        values["trigger_actions"] = clean_trigger_actions(
            raw_actions, allow_empty=not enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    raw_branches = body.get("base_branches") if "base_branches" in body else (
        existing.get("base_branches") if existing else [])
    try:
        values["base_branches"] = clean_base_branches(raw_branches)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    raw_kind = body.get("selection_kind") if "selection_kind" in body else (
        existing.get("selection_kind") if existing else "job")
    kind = str(raw_kind or "").strip().lower()
    if kind not in {"model", "job"}:
        raise HTTPException(400, "selection_kind must be 'model' or 'job'")
    if kind == "model":
        raw_model = body.get("model") if "model" in body else (
            existing.get("model") if existing else None)
        model = raw_model.strip() if isinstance(raw_model, str) else ""
        if not model:
            raise HTTPException(400, "model is required when selection_kind is 'model'")
        values.update(selection_kind="model", model=model, job_profile=None)
    else:
        raw_profile = body.get("job_profile") if "job_profile" in body else (
            existing.get("job_profile") if existing else None)
        profile_name = raw_profile.strip() if isinstance(raw_profile, str) else ""
        if not profile_name:
            raise HTTPException(
                400, "job_profile is required when selection_kind is 'job'")
        profile = _job_profiles(request).get(profile_name)
        if not profile:
            raise HTTPException(400, f"unknown job profile '{profile_name}'")
        if not profile.get("enabled", True):
            raise HTTPException(400, f"job profile '{profile_name}' is disabled")
        values.update(selection_kind="job", model=None, job_profile=profile_name)

    token_value = body.get("github_token")
    if token_value is not None and not isinstance(token_value, str):
        raise HTTPException(400, "github_token must be a string")
    secret_value = body.get("webhook_secret")
    if secret_value is not None and not isinstance(secret_value, str):
        raise HTTPException(400, "webhook_secret must be a string")
    for flag in ("clear_github_token", "clear_webhook_secret"):
        if flag in body and not isinstance(body[flag], bool):
            raise HTTPException(400, f"{flag} must be a boolean")
    token = (token_value or "").strip()
    if token:
        try:
            values["github_token_enc"] = encrypt_github_token(token)
        except MasterKeyMissing as exc:
            raise HTTPException(409, str(exc)) from exc
        except SecretError as exc:
            raise HTTPException(400, str(exc)) from exc
    elif body.get("clear_github_token") is True:
        values["github_token_enc"] = None
    secret = (secret_value or "").strip()
    if secret:
        try:
            values["webhook_secret_enc"] = encrypt_webhook_secret(secret)
        except MasterKeyMissing as exc:
            raise HTTPException(409, str(exc)) from exc
        except SecretError as exc:
            raise HTTPException(400, str(exc)) from exc
    elif body.get("clear_webhook_secret") is True:
        values["webhook_secret_enc"] = None
    return values


@router.put("/pr-review", dependencies=[Depends(Auth("admin", require_configured=True))])
async def put_pr_review(request: Request, key: str | None = None):
    resolved_key = _key(request, key)
    store = _store(request)
    project = await _project_or_404(store, resolved_key)
    if project.get("archived"):
        raise HTTPException(409, "archived project: restore it before configuring PR review")
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(400, "body must be an object")
    secret_fields = sorted(
        str(name) for name in body if str(name).endswith("_enc"))
    if secret_fields:
        raise HTTPException(
            400, "secret envelopes are write-only; send github_token or "
                 "webhook_secret instead")
    unknown = sorted(str(name) for name in body if name not in _ALLOWED_FIELDS)
    if unknown:
        raise HTTPException(
            400, "unknown PR review field(s): " + ", ".join(unknown))
    existing = await _run(store.get_pr_review_config, project["key"])
    values = await _run(_validated_update, request, body, existing)
    conflict = await _run(store.get_pr_review_config_by_repo, values["repo_remote"])
    if conflict is not None and conflict["project_key"] != project["key"]:
        raise HTTPException(409, "repo_remote is already configured for another project")
    try:
        saved = await _run(store.upsert_pr_review_config, project["key"], values)
    except ValueError as exc:
        message = str(exc)
        if "already configured" in message:
            raise HTTPException(409, message) from exc
        raise HTTPException(400, message) from exc
    if values.get("enabled") is False:
        await _run(store.supersede_pr_review_jobs_for_project, project["key"])
    return await _public_config(request, store, project, saved)


@router.post("/pr-review/test",
             dependencies=[Depends(Auth("admin", require_configured=True))])
async def test_pr_review_connection(request: Request, key: str | None = None):
    resolved_key = _key(request, key)
    store = _store(request)
    project = await _project_or_404(store, resolved_key)
    factory = getattr(request.app.state, "wt_pr_review_client_factory", None)
    settings = settings_for_app(request.app)
    return await _run(
        github_connection_test, store, settings, project["key"], factory)


@router.get("/pr-review/jobs", dependencies=[Depends(Auth("read"))])
async def list_pr_review_jobs(request: Request, key: str | None = None,
                              limit: int = 25):
    resolved_key = _key(request, key)
    store = _store(request)
    project = await _project_or_404(store, resolved_key)
    rows = await _run(
        store.list_pr_review_jobs, project["key"], _int(limit, 25, 1, 200))
    return {"jobs": [_public_job(row) for row in rows]}


def _find_job(store: TrackerStore, job_id: str) -> dict[str, Any] | None:
    return store.get_pr_review_job(str(job_id))


@router.post("/pr-review/jobs/{job_id}/retry",
             dependencies=[Depends(Auth("admin", require_configured=True))])
async def retry_pr_review_job(request: Request, job_id: str,
                              key: str | None = None):
    resolved_key = _key(request, key)
    store = _store(request)
    project = await _project_or_404(store, resolved_key)
    if project.get("archived"):
        raise HTTPException(
            409, "archived project: restore it before retrying PR review jobs")
    config = await _run(store.get_pr_review_config, project["key"])
    if not config or not config.get("enabled"):
        raise HTTPException(409, "PR review is disabled for this project")
    job = await _run(_find_job, store, job_id)
    if job is None or job.get("project_key") != project["key"]:
        raise HTTPException(404, "PR review job not found for this project")
    if job.get("status") != "failed":
        raise HTTPException(409, "only failed PR review jobs can be retried")
    updated = await _run(store.retry_pr_review_job, job_id)
    if updated is None:
        raise HTTPException(409, "only failed PR review jobs can be retried")
    return {"job": _public_job(updated)}


@router.post("/webhooks/github")
async def github_webhook(request: Request):
    store = _store(request)
    settings = settings_for_app(request.app)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > settings.webhook_max_bytes:
            return JSONResponse(
                status_code=413,
                content={"detail": (
                    f"webhook body exceeds {settings.webhook_max_bytes} bytes")})
        raw.extend(chunk)
    code, payload = await _run(
        handle_github_webhook, store, settings, dict(request.headers), bytes(raw))
    return JSONResponse(status_code=code, content=payload)
