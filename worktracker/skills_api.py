"""Admin API for the skill registry.

Only the tracker deployment can store skills; the router-only deployment serves
the read-only catalog by proxying to ``TRACKER_REMOTE_URL``.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.datastructures import UploadFile

from . import skills
from .api import Auth, _json
from .config import Settings
from .store import TrackerStore

router = APIRouter()

ADMIN = Depends(Auth("admin", require_configured=True))


def _store(request: Request) -> TrackerStore:
    store = getattr(request.app.state, "wt_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="work tracker database is not configured")
    return store


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "wt_settings", Settings.from_env())


async def _run(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


def _actor(request: Request) -> str:
    return f"admin:{request.client.host if request.client else ''}"


def _bad(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc).strip("'"))
    if isinstance(exc, skills.SkillError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


async def _payload(request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return body


async def _read_upload(request: Request) -> tuple[str, str, dict[str, str]]:
    """Read folder, zip or markdown-editor uploads into a validated file map."""
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        form = await request.form(
            max_files=skills.MAX_FILES + 2, max_fields=20,
            max_part_size=skills.MAX_ARCHIVE_BYTES)
        skill_id = str(form.get("id") or "").strip().lower()
        display_name = str(form.get("display_name") or "").strip()
        archive = form.get("archive")
        if isinstance(archive, UploadFile):
            data = await archive.read(skills.MAX_ARCHIVE_BYTES + 1)
            if len(data) > skills.MAX_ARCHIVE_BYTES:
                raise skills.SkillError(
                    f"archive exceeds {skills.MAX_ARCHIVE_BYTES} bytes")
            files = await _run(skills.read_zip, data)
        else:
            items: list[tuple[str, bytes]] = []
            for item in form.getlist("files"):
                if not isinstance(item, UploadFile):
                    continue
                data = await item.read(skills.MAX_FILE_BYTES + 1)
                if len(data) > skills.MAX_FILE_BYTES:
                    raise skills.SkillError(
                        f"{item.filename}: file exceeds {skills.MAX_FILE_BYTES} bytes")
                items.append((item.filename or "", data))
            files = await _run(skills.collect_files, items)
    else:
        body = await _payload(request)
        skill_id = str(body.get("id") or "").strip().lower()
        display_name = str(body.get("display_name") or "").strip()
        markdown = body.get("markdown")
        if not isinstance(markdown, str):
            raise HTTPException(status_code=400, detail="markdown must be a string")
        files = await _run(skills.collect_files, [(skills.ENTRY, markdown.encode("utf-8"))])
    skill_id = await _run(skills.validate_id, skill_id)
    await _run(skills.entry_meta, files, skill_id)
    return skill_id, display_name, files


async def _scan_version(store: TrackerStore, settings: Settings, skill_id: str,
                        version: str, files: dict[str, str], actor: str) -> dict[str, Any]:
    try:
        report = await _run(
            skills.scan_files, files,
            scanner_url=settings.skills_scanner_url,
            scanner_token=settings.skills_scanner_token,
            timeout=float(settings.skills_scanner_timeout),
            skill_id=skill_id)
        return await _run(store.skill_set_scan, skill_id, version, report, actor=actor)
    except skills.ScannerUnavailable as exc:
        return await _run(store.skill_set_scan, skill_id, version, {},
                          error=str(exc), actor=actor)


async def _create(request: Request) -> dict[str, Any]:
    store = _store(request)
    settings = _settings(request)
    actor = _actor(request)
    try:
        skill_id, display_name, files = await _read_upload(request)
        version_row = await _run(
            store.skill_create_version, skill_id, files,
            display_name=display_name, actor=actor)
    except (skills.SkillError, KeyError) as exc:
        raise _bad(exc) from exc
    version = str(version_row["version"])
    scanned = await _scan_version(store, settings, skill_id, version, files, actor)
    detail = await _run(store.skill_get, skill_id)
    return {"skill": detail, "version": scanned}


# ---------------------------------------------------------------- static routes
@router.get("/skills", dependencies=[ADMIN])
async def list_skills(request: Request):
    store = _store(request)
    settings = _settings(request)
    skills_rows, tokens, bootstrap = await asyncio.gather(
        _run(store.skill_list),
        _run(store.list_catalog_tokens),
        _run(store.skill_bootstrap_active),
    )
    return {
        "skills": skills_rows,
        "tokens": tokens,
        "bootstrap": bootstrap,
        "scanner": {
            "configured": bool(settings.skills_scanner_url),
            "timeout_seconds": settings.skills_scanner_timeout,
        },
        "limits": {
            "max_files": skills.MAX_FILES,
            "max_file_bytes": skills.MAX_FILE_BYTES,
            "max_total_bytes": skills.MAX_TOTAL_BYTES,
            "max_archive_bytes": skills.MAX_ARCHIVE_BYTES,
        },
    }


@router.get("/skills/audit", dependencies=[ADMIN])
async def skill_audit(request: Request, limit: int = 100):
    return {"events": await _run(_store(request).skill_audit_list, limit)}


@router.get("/skills/catalog", dependencies=[ADMIN])
async def catalog_settings(request: Request):
    store = _store(request)
    settings = _settings(request)
    base = (settings.public_url or str(request.base_url)).rstrip("/")
    return {
        "url_template": f"{base}/skills/<token>/",
        "tokens": await _run(store.list_catalog_tokens),
        "scanner": {
            "configured": bool(settings.skills_scanner_url),
            "url": settings.skills_scanner_url,
            "timeout_seconds": settings.skills_scanner_timeout,
        },
    }


@router.post("/skills/catalog/tokens", dependencies=[ADMIN])
async def create_catalog_token(request: Request):
    body = await _payload(request)
    store = _store(request)
    settings = _settings(request)
    raw, token_id = await _run(
        store.create_catalog_token, str(body.get("label") or "")[:120], _actor(request))
    base = (settings.public_url or str(request.base_url)).rstrip("/")
    return {"id": token_id, "token": raw, "url": f"{base}/skills/{raw}/"}


@router.delete("/skills/catalog/tokens/{token_id}", dependencies=[ADMIN])
async def revoke_catalog_token(request: Request, token_id: str):
    if not await _run(_store(request).revoke_catalog_token, token_id):
        raise HTTPException(status_code=404, detail="token not found or already revoked")
    return {"revoked": True}


@router.get("/skills/bootstrap/preview", dependencies=[ADMIN])
async def bootstrap_preview(request: Request):
    store = _store(request)
    router_url = str(request.base_url).rstrip("/")
    active = await _run(store.skill_bootstrap_active)
    text = active["content"] if active else skills.DEFAULT_BOOTSTRAP
    return {
        "source": "registry" if active else "builtin",
        "skill_id": active["id"] if active else "router-setup",
        "version": active["version"] if active else "builtin",
        "text": skills.render_bootstrap(text, router_url=router_url),
    }


# ---------------------------------------------------------------- uploads
@router.post("/skills", dependencies=[ADMIN])
async def create_skill(request: Request):
    return await _create(request)


@router.post("/skills/{skill_id}/versions", dependencies=[ADMIN])
async def create_version(request: Request, skill_id: str):
    # The id may also come from the multipart/JSON body; the path is authoritative.
    try:
        requested, display_name, files = await _read_upload(request)
        if requested != skill_id:
            raise skills.SkillError(
                f"body id {requested!r} does not match the URL id {skill_id!r}")
        store = _store(request)
        actor = _actor(request)
        version_row = await _run(store.skill_create_version, skill_id, files,
                                 display_name=display_name, actor=actor)
        scanned = await _scan_version(store, _settings(request), skill_id,
                                      str(version_row["version"]), files, actor)
        return {"skill": await _run(store.skill_get, skill_id), "version": scanned}
    except (skills.SkillError, KeyError) as exc:
        raise _bad(exc) from exc


@router.get("/skills/{skill_id}", dependencies=[ADMIN])
async def get_skill(request: Request, skill_id: str):
    row = await _run(_store(request).skill_get, skill_id)
    if row is None:
        raise HTTPException(status_code=404, detail="skill not found")
    row["audit"] = await _run(_store(request).skill_audit_list, 50, skill_id)
    return row


@router.get("/skills/{skill_id}/versions/{version}", dependencies=[ADMIN])
async def get_version(request: Request, skill_id: str, version: str):
    store = _store(request)
    row = await _run(store.skill_version, skill_id, version)
    if row is None:
        raise HTTPException(status_code=404, detail="version not found")
    row["files"] = await _run(store.skill_files, skill_id, version)
    return row


@router.get("/skills/{skill_id}/versions/{version}/file", dependencies=[ADMIN])
async def get_version_file(request: Request, skill_id: str, version: str, path: str):
    try:
        safe_path = skills.normalize_path(path)
    except skills.SkillError as exc:
        raise _bad(exc) from exc
    row = await _run(_store(request).skill_file, skill_id, version, safe_path)
    if row is None:
        raise HTTPException(status_code=404, detail="file not found")
    return row


@router.post("/skills/{skill_id}/versions/{version}/scan", dependencies=[ADMIN])
async def rescan_version(request: Request, skill_id: str, version: str):
    store = _store(request)
    files = await _run(store.skill_file_contents, skill_id, version)
    if not files:
        raise HTTPException(status_code=404, detail="version not found")
    row = await _scan_version(store, _settings(request), skill_id, version,
                              files, _actor(request))
    return {"version": row}


@router.post("/skills/{skill_id}/activate", dependencies=[ADMIN])
async def activate_version(request: Request, skill_id: str):
    body = await _payload(request)
    version = str(body.get("version") or "").strip()
    if not version:
        raise HTTPException(status_code=400, detail="version is required")
    try:
        row = await _run(_store(request).skill_activate, skill_id, version,
                         actor=_actor(request), reason=str(body.get("reason") or ""),
                         force=bool(body.get("force")))
    except (skills.SkillError, KeyError) as exc:
        raise _bad(exc) from exc
    return {"skill": row}


@router.post("/skills/{skill_id}/archive", dependencies=[ADMIN])
async def archive_skill(request: Request, skill_id: str):
    if not await _run(_store(request).skill_archive, skill_id, actor=_actor(request)):
        raise HTTPException(status_code=404, detail="skill not found or already archived")
    return {"archived": True}


@router.post("/skills/{skill_id}/bootstrap", dependencies=[ADMIN])
async def set_bootstrap(request: Request, skill_id: str):
    body = await _payload(request)
    enabled = bool(body.get("enabled", True))
    try:
        await _run(_store(request).skill_set_bootstrap, skill_id, enabled,
                   actor=_actor(request))
    except (skills.SkillError, KeyError) as exc:
        raise _bad(exc) from exc
    return {"skill": await _run(_store(request).skill_get, skill_id)}
