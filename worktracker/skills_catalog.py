"""Read-only HTTP catalog consumed by OpenCode's ``skills`` config.

Two routes, matching OpenCode's HTTP catalog contract exactly:

* ``GET /skills/<token>/index.json``
* ``GET /skills/<token>/<skill-id>/<file>``

The token is a capability in the path because catalog fetches cannot send
credentials. Only its SHA-256 hash is stored, and the access-log filter masks the
token segment. A router-only deployment has no local database, so it proxies the
same paths to ``TRACKER_REMOTE_URL``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from . import skills

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-cache, no-store", "X-Content-Type-Options": "nosniff"}
_SAFE_TEXT = {
    "Cache-Control": "no-cache",
    "Content-Type": "text/plain; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


def _etag_matches(header: str, etag: str) -> bool:
    if not header:
        return False
    candidates = [item.strip() for item in header.split(",")]
    bare = etag.strip('"')
    return any(item in {"*", etag, f'"{etag}"', f'W/"{bare}"', bare}
               for item in candidates)


def _remote(request: Request) -> str:
    remote = str(getattr(request.app.state, "wt_remote_url", "") or "").rstrip("/")
    parsed = urlsplit(remote)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    return remote


async def _proxy(request: Request) -> Response:
    remote = _remote(request)
    if not remote:
        raise HTTPException(status_code=503,
                            detail="skills catalog is not configured on this deployment")
    target = f"{remote}{request.url.path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    headers = {}
    if request.headers.get("if-none-match"):
        headers["if-none-match"] = request.headers["if-none-match"]
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            upstream = await client.get(target, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502,
                            detail=f"skills catalog upstream unavailable: {exc}") from exc
    out = Response(content=upstream.content, status_code=upstream.status_code)
    for name in ("content-type", "etag", "cache-control", "content-security-policy"):
        if name in upstream.headers:
            out.headers[name] = upstream.headers[name]
    out.headers.setdefault("x-content-type-options", "nosniff")
    return out


@router.get("/skills/{token}/index.json")
async def catalog_index(request: Request, token: str):
    store = getattr(request.app.state, "wt_store", None)
    if store is None:
        return await _proxy(request)
    row = await _run(store.resolve_catalog_token, token)
    if row is None:
        raise HTTPException(status_code=404, detail="not found")
    entries = await _run(store.skill_public_index)
    document = skills.build_index(entries)
    payload = json.dumps(document, separators=(",", ":"), sort_keys=True)
    etag = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers={**_NO_STORE, "ETag": etag})
    return JSONResponse(
        content=document,
        headers={**_NO_STORE, "ETag": etag},
    )


@router.get("/skills/{token}/{skill_id}/{path:path}")
async def catalog_file(request: Request, token: str, skill_id: str, path: str):
    store = getattr(request.app.state, "wt_store", None)
    if store is None:
        return await _proxy(request)
    row = await _run(store.resolve_catalog_token, token)
    if row is None:
        raise HTTPException(status_code=404, detail="not found")
    try:
        safe_path = skills.normalize_path(path)
    except skills.SkillError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc
    if safe_path != path:
        raise HTTPException(status_code=404, detail="not found")
    file_row = await _run(store.skill_public_file, skill_id, safe_path)
    if file_row is None:
        raise HTTPException(status_code=404, detail="not found")
    etag = str(file_row["version"])
    if _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers={**_SAFE_TEXT, "ETag": etag})
    return Response(content=str(file_row["content"]), headers={**_SAFE_TEXT, "ETag": etag})


async def _run(fn, *args, **kwargs) -> Any:
    return await asyncio.to_thread(fn, *args, **kwargs)
