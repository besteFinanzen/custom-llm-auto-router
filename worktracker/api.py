"""FastAPI routes for the work tracker and the WakaTime-compatible API.

The router app mounts this router when ``APP_MODE`` is ``all``; standalone
tracker deployments mount it from :mod:`worktracker.app`.  All database work
runs in a worker thread, keeping the async routing path responsive.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import datetime as dt
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import pathlib
import re
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Mapping
from typing import Any, ClassVar
from urllib.parse import urlsplit

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from starlette.requests import ClientDisconnect

from . import attention, benchmarks, notify
from . import auth as web_auth
from . import jobs as job_profiles
from . import passkeys as web_passkeys
from .config import Settings
from .store import TrackerStore, UsageConflict, _iso, parse_ts, redact_paths, utcnow

UI_DIR = pathlib.Path(__file__).with_name("ui")
UI_PATH = UI_DIR / "index.html"
ASSET_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".woff2": "font/woff2",
}

# Server-sent events: how many chunks a stream yields before closing and how
# long to wait between them.  Kept as module constants so tests can shrink the
# cadence instead of sleeping for real.
EVENT_POLL_SECONDS = 5.0
EVENT_MAX_CHUNKS = 120

router = APIRouter()
waka = APIRouter()
page = APIRouter()


#: Query-string credential names that legacy clients may still send.  Only the
#: WakaTime-compatible prefix accepts them; everywhere else the token must be a
#: header so it cannot leak through proxy logs or browser history.
_QUERY_TOKEN_KEYS = ("api_key", "token")
_SECRET_QUERY_KEYS = frozenset(
    {"api_key", "token", "setup_token", "access_token", "password", "secret"})
_SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:" + "|".join(sorted(map(re.escape, _SECRET_QUERY_KEYS)))
    + r")=)[^&#]*")
#: Catalog tokens are part of the path, so mask them before access logging.
_SECRET_PATH_RE = re.compile(r"(/skills/)skc_[A-Za-z0-9_-]+")


def _query_auth_allowed(request: Request) -> bool:
    path = request.url.path
    return path.startswith("/api/v1") or path.startswith("/wakatime")


def _token(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization.split(" ", 1)[1]).decode("utf-8", "replace")
            return decoded.split(":", 1)[0]
        except Exception:
            return ""
    if authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    header = request.headers.get("x-api-key")
    if header:
        return header
    if _query_auth_allowed(request):
        for key in _QUERY_TOKEN_KEYS:
            value = request.query_params.get(key)
            if value:
                return value
    return ""


def _redact_url(value: str) -> str:
    """Mask credential-bearing query values and paths before a URL is logged."""
    return _SECRET_PATH_RE.sub(r"\1redacted", _SECRET_QUERY_RE.sub(r"\1redacted", value))


class _AccessLogRedactor(logging.Filter):
    """Strip credential-bearing query values from uvicorn access log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(
                _redact_url(item) if isinstance(item, str) else item for item in args)
        elif isinstance(args, Mapping):
            record.args = {key: _redact_url(value) if isinstance(value, str) else value
                           for key, value in args.items()}
        return True


logging.getLogger("uvicorn.access").addFilter(_AccessLogRedactor())


def _session_token(request: Request) -> str:
    for name in (web_auth.secure_cookie_name(True), web_auth.SESSION_COOKIE):
        value = request.cookies.get(name)
        if value:
            return value
    return ""


async def _session(request: Request) -> dict | None:
    """Resolve the browser session cookie, touching it at most once a minute."""
    store = getattr(request.app.state, "wt_store", None)
    raw = _session_token(request)
    if store is None or not raw:
        return None
    try:
        row = await _run(store.resolve_web_session, web_auth.session_hash(raw))
        if not row:
            return None
        await _run(store.touch_web_session, str(row["id"]))
        return row
    except Exception:
        return None


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _allow_open(settings: Settings | None) -> bool:
    """Open mode is opt-in via ``TRACKER_ALLOW_OPEN=1`` (never the default)."""
    return bool(getattr(settings, "allow_open", False)) or _env_flag("TRACKER_ALLOW_OPEN")


def _origin_tuple(value: str) -> tuple[str, str, int] | None:
    parsed = urlsplit(value)
    if not parsed.scheme or not parsed.hostname:
        return None
    scheme = parsed.scheme.lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else 0
    return scheme, parsed.hostname.lower(), port


def _allowed_origins(request: Request) -> set[tuple[str, str, int]]:
    settings = _settings(request)
    values = [str(request.base_url)]
    if settings.public_url:
        values.append(settings.public_url)
    forwarded = _forwarded_proto(request)
    if forwarded in {"http", "https"}:
        host = request.headers.get("host") or request.url.netloc
        values.append(f"{forwarded}://{host}")
    return {origin for origin in (_origin_tuple(value) for value in values) if origin}


def _origin_ok(request: Request) -> bool:
    """CSRF guard for cookie-authenticated unsafe requests.

    A browser must prove the request came from this origin either through
    ``Origin`` or through ``Sec-Fetch-Site``.  A missing ``Origin`` is only
    tolerated when the browser explicitly marks the request same-origin; header
    token clients never reach this function.
    """
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return True
    origin = request.headers.get("origin")
    if origin:
        parsed = _origin_tuple(origin)
        return parsed is not None and parsed in _allowed_origins(request)
    site = request.headers.get("sec-fetch-site", "").strip().lower()
    return site in {"same-origin", "none"}


class Auth:
    """Scope check with an explicit hierarchy.

    admin > editor > hook > read; ``router`` is inference-only and can never
    read tracker data.  Hook tokens may write hook endpoints but do not imply
    read access.  WakaTime-compatible ingestion is a hook-style write: the
    heartbeat routes and the ``/api/v1/users/current`` bootstrap accept
    ``hook`` tokens, so the documented "editor or hook token" WakaTime setup
    works; heavier read routes (summaries, durations, projects) still require
    ``read`` or better.  Open mode requires ``TRACKER_ALLOW_OPEN=1`` and is
    refused by routes with ``require_configured`` set (all administrative
    mutations).

    ``_ALLOWED[token_scope]`` is the set of required scopes that token scope
    satisfies.  ``admin`` satisfies everything and is short-circuited.

    A valid ``niktrack_session`` cookie is equivalent to the owner's admin
    token.  API tokens keep working unchanged for the router, hooks and scripts.
    """

    _ALLOWED: ClassVar[dict[str, set[str]]] = {
        "router": {"router"},
        "hook": {"hook"},
        "read": {"read"},
        "editor": {"editor", "hook", "read"},
    }

    def __init__(self, *scopes: str, require_configured: bool = False):
        self.scopes = set(scopes)
        self.require_configured = require_configured

    def _allowed(self, token_scope: str) -> bool:
        if token_scope == "admin":
            return True
        return bool(self._ALLOWED.get(token_scope, set()) & self.scopes)

    async def __call__(self, request: Request) -> str:
        settings: Settings | None = getattr(request.app.state, "wt_settings", None)
        if settings is None:
            if self.require_configured:
                raise HTTPException(status_code=409,
                                    detail="tracker not configured: set TRACKER_ADMIN_TOKEN first")
            if _allow_open(None):
                return "open"
            raise HTTPException(status_code=401,
                                detail="invalid or missing credentials")
        store = getattr(request.app.state, "wt_store", None)
        token = _token(request)

        # 1. Env tokens (bootstrap / root credentials)
        env_scope = settings.tokens().get(token)
        if env_scope:
            if self._allowed(env_scope):
                return env_scope
            raise HTTPException(status_code=403,
                                detail=f"token scope '{env_scope}' cannot perform this action")

        # 2. DB-backed keys (generated from the UI)
        if store is not None:
            key = await _run(store.resolve_api_key, token)
            if key:
                if self._allowed(key["scope"]):
                    await _run(store.touch_api_key, key["id"])
                    return key["scope"]
                raise HTTPException(status_code=403,
                                    detail=f"key scope '{key['scope']}' cannot perform this action")

        # 3. Browser session cookie (the single owner account)
        session = await _session(request)
        if session:
            if request.method not in {"GET", "HEAD", "OPTIONS"} and not _origin_ok(request):
                raise HTTPException(status_code=403, detail="cross-origin request refused")
            if self._allowed("admin"):
                return "admin"
            raise HTTPException(status_code=403, detail="the owner account cannot perform this action")

        # 4. No credential matched.  A deployment with no password and no tokens
        #    stays closed unless TRACKER_ALLOW_OPEN=1 explicitly opts in.
        has_env = bool(settings.tokens())
        has_db = await _run(store.has_active_api_keys) if store is not None else False
        has_owner = await _run(store.has_owner) if store is not None else False
        if not has_env and not has_db and not has_owner and _allow_open(settings):
            if self.require_configured:
                raise HTTPException(status_code=409,
                                    detail="tracker not configured: set TRACKER_ADMIN_TOKEN first")
            return "open"
        if not has_env and not has_db and not has_owner and self.require_configured:
            raise HTTPException(status_code=409,
                                detail="tracker not configured: set TRACKER_ADMIN_TOKEN first")
        raise HTTPException(status_code=401, detail="invalid or missing credentials")



def _store(request: Request) -> TrackerStore:
    store = getattr(request.app.state, "wt_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="work tracker database is not configured")
    return store


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "wt_settings", Settings.from_env())


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


async def _run(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


def _redact(request: Request, value: Any) -> Any:
    """Apply ``TRACKER_REDACT_PATHS`` to an API response fragment."""
    return redact_paths(value, _settings(request).redact_paths)


def _bad(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc).strip("'"))
    if isinstance(exc, UsageConflict):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


MAX_JSON_BYTES = 4 * 1024 * 1024


async def _json(request: Request, limit: int = MAX_JSON_BYTES) -> Any:
    """Parse a JSON body with a hard byte ceiling before decoding it.

    The streaming read keeps a slow or chunked sender from buffering an
    unbounded body in memory, and the Content-Length fast path rejects an
    oversized declared body before any bytes are read.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="request body is too large")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            raise HTTPException(status_code=413, detail="request body is too large")
    try:
        return json.loads(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="body must be valid JSON") from exc


# ---------------------------------------------------------------- overview / UI
def _index_html() -> str:
    if not UI_PATH.exists():
        raise HTTPException(status_code=404, detail="UI assets missing")
    return UI_PATH.read_text(encoding="utf-8")


def _page_response(noindex: bool = False) -> HTMLResponse:
    headers = {"Cache-Control": "no-store"}
    if noindex:
        headers["X-Robots-Tag"] = "noindex, nofollow"
        headers["Referrer-Policy"] = "no-referrer"
    return HTMLResponse(_index_html(), headers=headers)


@page.get("/assets/{path:path}", include_in_schema=False)
async def ui_asset(path: str):
    root = (UI_DIR / "assets").resolve()
    target = (root / path).resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="asset not found")
    media = ASSET_TYPES.get(target.suffix, "application/octet-stream")
    # The UI is a handful of small modules. `max-age=0, must-revalidate` is not
    # enough behind a CDN that rewrites max-age (Cloudflare's Browser Cache TTL
    # pinned the old modules for hours after a deploy), so do not store at all.
    return FileResponse(target, media_type=media,
                        headers={"Cache-Control": "no-store"})


@page.get("/worktracker", include_in_schema=False)
async def legacy_worktracker():
    return RedirectResponse("/", status_code=308)


@page.get("/dashboard", include_in_schema=False)
async def legacy_dashboard():
    return RedirectResponse("/", status_code=308)


@page.get("/dashboard/history", include_in_schema=False)
async def legacy_history():
    return RedirectResponse("/spend", status_code=308)


@page.get("/", include_in_schema=False)
async def ui_home():
    return _page_response()


@page.get("/live", include_in_schema=False)
async def ui_live():
    return _page_response()


@page.get("/health", include_in_schema=False)
async def ui_health():
    return _page_response()


@page.get("/spend", include_in_schema=False)
async def ui_spend():
    return _page_response()


@page.get("/projects", include_in_schema=False)
async def ui_projects():
    return _page_response()


@page.get("/p", include_in_schema=False)
async def ui_project():
    return _page_response()


@page.get("/models", include_in_schema=False)
async def ui_models():
    return _page_response()


@page.get("/skills", include_in_schema=False)
async def ui_skills():
    return _page_response()


@page.get("/settings", include_in_schema=False)
async def ui_settings():
    return _page_response()


@page.get("/share/{token}", include_in_schema=False)
async def ui_share(token: str):
    return _page_response(noindex=True)


# ---------------------------------------------------------------- browser auth
_FAILED_LOGINS: dict[str, tuple[int, float]] = {}
_LOGIN_WINDOW_S = 15 * 60
_LOGIN_MAX_FAILURES = 8


def _trusted_proxy_networks(request: Request) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = getattr(_settings(request), "trusted_proxies", "") or ""
    networks = []
    for item in str(raw).split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


def _peer_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _peer_is_trusted_proxy(request: Request) -> bool:
    networks = _trusted_proxy_networks(request)
    if not networks:
        return False
    try:
        peer = ipaddress.ip_address(_peer_ip(request))
    except ValueError:
        return False
    return any(peer in network for network in networks)


def _client_ip(request: Request) -> str:
    """Return the client address without trusting arbitrary forwarding headers.

    ``X-Forwarded-For`` is only read when the direct peer is configured in
    ``TRACKER_TRUSTED_PROXIES``. The list is walked from right to left, skipping
    trusted proxies, so a client cannot spoof its source address to evade login
    throttling.
    """
    direct = _peer_ip(request)
    forwarded = request.headers.get("x-forwarded-for", "")
    if not forwarded.strip() or not _peer_is_trusted_proxy(request):
        return direct
    networks = _trusted_proxy_networks(request)
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    for hop in reversed(hops):
        try:
            address = ipaddress.ip_address(hop)
        except ValueError:
            continue
        if not any(address in network for network in networks):
            return str(address)
    return direct


def _forwarded_proto(request: Request) -> str:
    """Forwarded protocol, trusted only when the direct peer is a proxy."""
    if not _peer_is_trusted_proxy(request):
        return ""
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})


def _is_loopback(request: Request) -> bool:
    """True when the direct peer is on the loopback interface.

    ``X-Forwarded-For`` is never trusted to *claim* loopback.  Worse, a reverse
    proxy running on the same host makes every remote peer look like loopback,
    so the presence of forwarding headers downgrades the request to "remote"
    and forces the one-time setup token.
    """
    if request.headers.get("x-forwarded-for") or request.headers.get("forwarded"):
        return False
    host = request.client.host if request.client else ""
    return host in _LOOPBACK_HOSTS


def _setup_token_value(request: Request) -> str:
    """Configured one-time setup token (env wins over ``state/setup_token``)."""
    settings = _settings(request)
    if settings.setup_token.strip():
        return settings.setup_token.strip()
    state_dir = getattr(request.app.state, "wt_state_dir", None)
    if state_dir is None:
        return ""
    path = pathlib.Path(state_dir) / "setup_token"
    try:
        if not path.is_file():
            return ""
        # A token readable by group/other is compromised; fail closed instead of
        # accepting it.  Deployments create the file with mode 0600.
        if path.stat().st_mode & 0o077:
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _clear_setup_token(request: Request) -> None:
    """Invalidate the on-disk setup token once the owner account exists."""
    state_dir = getattr(request.app.state, "wt_state_dir", None)
    if state_dir is None:
        return
    try:
        (pathlib.Path(state_dir) / "setup_token").unlink()
    except OSError:
        pass


def _harden(response: Response) -> Response:
    """Security headers for JSON/browser auth responses.

    ``Strict-Transport-Security`` is intentionally left to the TLS-terminating
    reverse proxy (see ``deploy/DOKPLOY.md``): sending it from the app would be
    wrong for plain-HTTP loopback deployments and is a no-op behind a proxy that
    already rewrites headers.
    """
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response



def _check_rate(ip: str) -> None:
    count, first = _FAILED_LOGINS.get(ip, (0, 0.0))
    now = time.monotonic()
    if now - first > _LOGIN_WINDOW_S:
        _FAILED_LOGINS.pop(ip, None)
        return
    if count >= _LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429,
                            detail="too many failed sign-ins; wait 15 minutes")


def _record_failure(ip: str) -> None:
    now = time.monotonic()
    if len(_FAILED_LOGINS) > 2048:
        for key, (_count, first) in list(_FAILED_LOGINS.items()):
            if now - first > _LOGIN_WINDOW_S:
                _FAILED_LOGINS.pop(key, None)
        while len(_FAILED_LOGINS) > 2048:
            _FAILED_LOGINS.pop(next(iter(_FAILED_LOGINS)), None)
    count, first = _FAILED_LOGINS.get(ip, (0, now))
    _FAILED_LOGINS[ip] = (count + 1, first)


def _set_session_cookie(response: Response, request: Request, token: str,
                        max_age: int | None) -> None:
    settings = _settings(request)
    secure = bool(getattr(settings, "require_https", False)) or web_auth.is_secure_request(
        request.url.scheme, _forwarded_proto(request))
    response.set_cookie(
        web_auth.secure_cookie_name(secure), token, max_age=max_age, path="/",
        httponly=True, samesite="lax", secure=secure)


def _clear_session_cookies(response: Response) -> None:
    for name in (web_auth.HOST_SESSION_COOKIE, web_auth.SESSION_COOKIE):
        response.delete_cookie(name, path="/")


def _passkey_host(value: str) -> str:
    parsed = urlsplit(value if "://" in value else f"//{value}")
    return (parsed.hostname or "").lower()


def _passkey_rp_id(request: Request) -> str:
    """Relying-party ID: the public host the browser loaded the page from."""
    settings = _settings(request)
    if settings.public_url:
        host = _passkey_host(settings.public_url)
        if host:
            return host
    host = _passkey_host(request.headers.get("host") or request.url.netloc)
    if not host:
        raise HTTPException(status_code=400, detail="passkeys need a valid host")
    return host


def _passkey_origins(request: Request) -> list[str]:
    """Origins a ceremony may legitimately come from (proxy-aware)."""
    settings = _settings(request)
    values: list[str] = []
    if settings.public_url:
        values.append(settings.public_url.rstrip("/"))
    values.append(str(request.base_url).rstrip("/"))
    forwarded = _forwarded_proto(request)
    if forwarded in {"http", "https"}:
        host = request.headers.get("host") or request.url.netloc
        values.append(f"{forwarded}://{host}".rstrip("/"))
    origins: list[str] = []
    for value in values:
        if value and value not in origins and _origin_tuple(value):
            origins.append(value)
    if not origins:
        raise HTTPException(status_code=400, detail="passkeys need a valid origin")
    return origins


def _passkey_view(row: Mapping) -> dict:
    """Public passkey metadata (the stored public key stays server-side)."""
    return {key: value for key, value in row.items()
            if key not in {"public_key", "credential_id"}}


def _passkey_credential(body: Mapping) -> Mapping:
    credential = body.get("credential")
    if not isinstance(credential, Mapping):
        raise HTTPException(status_code=400, detail="credential is required")
    return credential


def _login_response(request: Request, store: TrackerStore, remember: bool) -> Response:
    token = web_auth.new_session_token()
    expires = utcnow() + dt.timedelta(days=web_auth.SESSION_DAYS if remember else 1)
    store.create_web_session(web_auth.session_hash(token), expires,
                             request.headers.get("user-agent"), _client_ip(request))
    response = _harden(Response(
        json.dumps({"ok": True, "authenticated": True,
                    "expires_at": _iso(expires)}),
        media_type="application/json"))
    _set_session_cookie(response, request, token,
                        web_auth.SESSION_DAYS * 86400 if remember else None)
    return response


@router.get("/auth/status")
async def auth_status(request: Request):
    settings = _settings(request)
    store = getattr(request.app.state, "wt_store", None)
    has_owner = await _run(store.has_owner) if store is not None else False
    has_db = await _run(store.has_active_api_keys) if store is not None else False
    try:
        passkey_count = len(await _run(store.list_passkeys)) if store is not None else 0
    except Exception:
        passkey_count = 0
    session = await _session(request) if store is not None else None
    token = _token(request)
    method = "none"
    if session:
        method = "session"
    elif token and token in settings.tokens():
        method = "token"
    elif token and store is not None and await _run(store.resolve_api_key, token):
        method = "key"
    open_mode = (_allow_open(settings) and not has_owner and not settings.tokens()
                 and not has_db)
    if open_mode and not method:
        method = "open"
    return {
        "setup_required": not has_owner,
        "setup_token_required": not has_owner and not _is_loopback(request),
        "authenticated": bool(method and method != "none"),
        "open": open_mode,
        "method": method,
        "database": store is not None,
        "owner": has_owner,
        "passkeys": passkey_count > 0,
        "passkey_count": passkey_count,
        "app_mode": getattr(request.app.state, "wt_app_mode", "all"),
        "name": "NikTrack",
    }


@router.post("/auth/setup")
async def auth_setup(request: Request):
    store = _store(request)
    if await _run(store.has_owner):
        raise HTTPException(status_code=409, detail="this deployment is already set up")
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(status_code=400, detail="body must be an object")
    # A remote request must present the one-time setup token; only a direct
    # loopback peer may claim an unconfigured deployment without one.  This
    # blocks the classic "first visitor becomes admin" takeover.
    if not _is_loopback(request):
        expected = _setup_token_value(request)
        supplied = str(request.headers.get("x-setup-token")
                       or body.get("setup_token") or "").strip()
        if (not expected or not supplied
                or not hmac.compare_digest(expected.encode("utf-8"),
                                           supplied.encode("utf-8"))):
            raise HTTPException(status_code=403,
                                detail="remote setup requires a valid setup token")
    password = str(body.get("password") or "")
    problem = web_auth.password_problem(password)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    await _run(store.set_owner_password, web_auth.hash_password(password))
    _clear_setup_token(request)
    return _login_response(request, store, True)


@router.post("/auth/login")
async def auth_login(request: Request):
    store = _store(request)
    ip = _client_ip(request)
    _check_rate(ip)
    body = await _json(request)
    password = str(body.get("password") or "")
    owner = await _run(store.owner_hash)
    if not owner:
        raise HTTPException(status_code=409, detail="no password is set yet")
    if not web_auth.verify_password(password, owner):
        _record_failure(ip)
        raise HTTPException(status_code=401, detail="incorrect password")
    _FAILED_LOGINS.pop(ip, None)
    return _login_response(request, store, bool(body.get("remember", True)))


@router.post("/auth/logout")
async def auth_logout(request: Request):
    store = getattr(request.app.state, "wt_store", None)
    raw = _session_token(request)
    if store is not None and raw:
        row = await _run(store.resolve_web_session, web_auth.session_hash(raw))
        if row:
            await _run(store.revoke_web_session, str(row["id"]))
    response = _harden(Response(json.dumps({"ok": True}), media_type="application/json"))
    _clear_session_cookies(response)
    return response


@router.post("/auth/password", dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_change_password(request: Request):
    store = _store(request)
    body = await _json(request)
    owner = await _run(store.owner_hash)
    if owner and not web_auth.verify_password(str(body.get("current") or ""), owner):
        raise HTTPException(status_code=403, detail="current password is incorrect")
    new = str(body.get("new") or "")
    problem = web_auth.password_problem(new)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    await _run(store.set_owner_password, web_auth.hash_password(new))
    keep = _session_token(request)
    if keep:
        row = await _run(store.resolve_web_session, web_auth.session_hash(keep))
        if row:
            await _run(store.revoke_other_web_sessions, str(row["id"]))
    return {"ok": True}


@router.get("/auth/sessions", dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_sessions(request: Request):
    store = _store(request)
    rows = await _run(store.list_web_sessions)
    current = _session_token(request)
    current_row = (await _run(store.resolve_web_session, web_auth.session_hash(current))
                   if current else None)
    current_id = str(current_row["id"]) if current_row else None
    return {"sessions": [{**row, "current": row["id"] == current_id} for row in rows]}


@router.delete("/auth/sessions/{session_id}",
               dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_revoke_session(session_id: str, request: Request):
    store = _store(request)
    if not await _run(store.revoke_web_session, session_id):
        raise HTTPException(status_code=404, detail="unknown session")
    return {"ok": True}


# ---------------------------------------------------------------- passkeys
@router.get("/auth/passkeys",
            dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_passkeys(request: Request):
    store = _store(request)
    rows = await _run(store.list_passkeys)
    return {"passkeys": [_passkey_view(row) for row in rows]}


@router.post("/auth/passkeys/register/options",
             dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_passkey_register_options(request: Request):
    """Start passkey registration for the signed-in owner."""
    store = _store(request)
    existing = await _run(store.list_passkeys)
    challenge, options = web_passkeys.registration_options(
        _passkey_rp_id(request), existing)
    challenge_id = await _run(
        store.create_passkey_challenge,
        web_passkeys.encode_challenge(challenge), "register",
        web_passkeys.CHALLENGE_TTL_S)
    return {"options": options, "challenge_id": challenge_id}


@router.post("/auth/passkeys/register/verify",
             dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_passkey_register_verify(request: Request):
    """Verify the browser's registration response and store the public key."""
    store = _store(request)
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(status_code=400, detail="body must be an object")
    credential = _passkey_credential(body)
    raw = await _run(store.consume_passkey_challenge,
                     str(body.get("challenge_id") or ""), "register")
    if not raw:
        raise HTTPException(status_code=400,
                            detail="this passkey challenge expired; try again")
    try:
        verified = web_passkeys.verify_registration(
            credential, web_passkeys.decode_challenge(raw),
            _passkey_rp_id(request), _passkey_origins(request))
    except web_passkeys.PasskeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = str(body.get("label") or "").strip()[:80] or "Passkey"
    row = await _run(store.add_passkey,
                     web_passkeys.registration_record(
                         verified, web_passkeys.credential_transports(credential)),
                     label, _client_ip(request), request.headers.get("user-agent"))
    return {"ok": True, "passkey": _passkey_view(row)}


@router.post("/auth/passkeys/login/options")
async def auth_passkey_login_options(request: Request):
    """Offer the registered credentials to the browser for a sign-in."""
    store = _store(request)
    existing = await _run(store.list_passkeys)
    if not existing:
        raise HTTPException(status_code=409, detail="no passkeys are registered")
    challenge, options = web_passkeys.authentication_options(
        _passkey_rp_id(request), existing)
    challenge_id = await _run(
        store.create_passkey_challenge,
        web_passkeys.encode_challenge(challenge), "login",
        web_passkeys.CHALLENGE_TTL_S)
    return {"options": options, "challenge_id": challenge_id}


@router.post("/auth/passkeys/login/verify")
async def auth_passkey_login_verify(request: Request):
    """Verify an assertion and exchange it for the normal owner session."""
    store = _store(request)
    ip = _client_ip(request)
    _check_rate(ip)
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(status_code=400, detail="body must be an object")
    credential = _passkey_credential(body)
    credential_id = str(credential.get("id") or credential.get("rawId") or "")
    if not credential_id or len(credential_id) > 2048:
        _record_failure(ip)
        raise HTTPException(status_code=401, detail="unknown passkey")
    row = await _run(store.passkey_by_credential_id, credential_id)
    if not row:
        _record_failure(ip)
        raise HTTPException(status_code=401, detail="unknown passkey")
    raw = await _run(store.consume_passkey_challenge,
                     str(body.get("challenge_id") or ""), "login")
    if not raw:
        raise HTTPException(status_code=400,
                            detail="this passkey challenge expired; try again")
    try:
        verified = web_passkeys.verify_authentication(
            credential, web_passkeys.decode_challenge(raw),
            _passkey_rp_id(request), _passkey_origins(request),
            str(row["public_key"]), int(row["sign_count"] or 0))
    except web_passkeys.PasskeyError as exc:
        _record_failure(ip)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    await _run(store.update_passkey_use, str(row["id"]),
               int(verified.new_sign_count), ip,
               request.headers.get("user-agent"))
    _FAILED_LOGINS.pop(ip, None)
    return _login_response(request, store, bool(body.get("remember", True)))


@router.delete("/auth/passkeys/{passkey_id}",
               dependencies=[Depends(Auth("admin", require_configured=True))])
async def auth_delete_passkey(passkey_id: str, request: Request):
    store = _store(request)
    if not await _run(store.delete_passkey, passkey_id):
        raise HTTPException(status_code=404, detail="unknown passkey")
    return {"ok": True}



@router.get("/overview", dependencies=[Depends(Auth("read"))])
async def overview(request: Request, days: int = 30):
    store = _store(request)
    days = _int(days, 30, 1, 730)
    data = await _run(store.overview, days)
    data["today"] = await _run(store.today_summary)
    data["time"] = await _run(store.time_breakdown, days)
    data["breakdowns"] = {
        "devices": await _run(store.breakdown, "device", days),
        "tools": await _run(store.breakdown, "tool", days),
        "jobs": await _run(store.breakdown, "job", days),
        "kinds": await _run(store.breakdown, "kind", days),
        "providers": await _run(store.breakdown, "provider", days),
    }
    data["timezone"] = _settings(request).timezone
    data["refresh"] = await _run(store.refresh_status)
    return data


@router.get("/config", dependencies=[Depends(Auth("read"))])
async def config(request: Request):
    settings = _settings(request)
    store = getattr(request.app.state, "wt_store", None)
    auth_enabled = bool(settings.tokens())
    router_auth_enabled = settings.router_auth_enabled
    if store is not None:
        has_db_keys = await _run(store.has_active_api_keys)
        auth_enabled = auth_enabled or has_db_keys or await _run(store.has_owner)
        has_router_key = await _run(store.has_router_api_key)
        router_auth_enabled = router_auth_enabled or has_router_key
    return {
        "timezone": settings.timezone,
        "attribution_mode": settings.attribution_mode,
        "idle_timeout_s": settings.idle_timeout_s,
        "heartbeat_interval_s": settings.heartbeat_interval_s,
        "presence_ttl_s": settings.presence_ttl_s,
        "retention_days": settings.retention_days,
        "redact_paths": settings.redact_paths,
        "public_url": settings.public_url,
        "app_mode": getattr(request.app.state, "wt_app_mode", "all"),
        "auth_enabled": auth_enabled,
        "router_auth_enabled": router_auth_enabled,
    }


# ---------------------------------------------------------------- projects
@router.get("/whoami",
            dependencies=[Depends(Auth("read", "hook", "editor", "router"))])
async def whoami(request: Request):
    """Small credential-validation endpoint used by the git hook installer.

    Any valid credential is accepted here, regardless of scope, so a hook token
    can confirm it is live without gaining read access to tracker data.
    """
    settings = _settings(request)
    store = getattr(request.app.state, "wt_store", None)
    token = _token(request)
    session = await _session(request) if store is not None else None
    base = {"ok": True, "mode": getattr(request.app.state, "wt_app_mode", "all"),
            "timezone": settings.timezone, "name": "NikTrack"}
    if session is not None:
        return {**base, "scope": "admin", "source": "session", "name": "owner",
                "can_manage_keys": True, "app_name": "NikTrack"}
    env_scope = settings.tokens().get(token)
    if env_scope:
        return {**base, "scope": env_scope, "source": "env",
                "can_manage_keys": env_scope == "admin"}
    if store is not None:
        key = await _run(store.resolve_api_key, token)
        if key:
            return {**base, "scope": key["scope"], "source": "key",
                    "name": key["name"], "key_id": key["id"],
                    "can_manage_keys": key["scope"] == "admin"}
    return {**base, "scope": "open", "source": "open",
            "can_manage_keys": False}


# ---------------------------------------------------------------- API keys
_KEY_SCOPES = {"router", "read", "editor", "hook", "admin"}


@router.get("/keys", dependencies=[Depends(Auth("admin", require_configured=True))])
async def list_api_keys(request: Request):
    """List all API keys (without hashes or secrets)."""
    store = _store(request)
    keys = await _run(store.list_api_keys)
    return {"keys": keys}


@router.post("/keys", dependencies=[Depends(Auth("admin", require_configured=True))])
async def create_api_key(request: Request):
    """Create a new API key.  The full secret is returned exactly once."""
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(400, "body must be an object")
    name = str(body.get("name") or "").strip()
    scope = str(body.get("scope") or "").strip()
    expires_at = body.get("expires_at")
    if not name:
        raise HTTPException(400, "name is required")
    if scope not in _KEY_SCOPES:
        raise HTTPException(400, f"invalid scope: {scope or '(missing)'}")
    if expires_at is not None:
        try:
            expires_at = dt.datetime.fromisoformat(str(expires_at))
        except ValueError as exc:
            raise HTTPException(400, "expires_at must be an ISO-8601 timestamp") from exc
    store = _store(request)
    try:
        full_key, key_id = await _run(
            store.create_api_key, name, scope, "ui", expires_at)
    except Exception as exc:
        raise _bad(exc) from exc
    return {"key": full_key, "id": key_id, "name": name, "scope": scope,
            "prefix": full_key.split("_")[1],
            "expires_at": expires_at.isoformat() if expires_at else None}


@router.delete("/keys/{key_id}",
               dependencies=[Depends(Auth("admin", require_configured=True))])
async def revoke_api_key(request: Request, key_id: str):
    """Soft-revoke an API key (sets ``revoked_at``)."""
    store = _store(request)
    ok = await _run(store.revoke_api_key, key_id)
    if not ok:
        raise HTTPException(404, "key not found or already revoked")
    return {"ok": True, "id": key_id}


# NOTE: project keys are full git remotes or paths ("host/org/repo",
# "path:/src/app"), so they contain slashes. Those endpoints therefore take the
# key as a query parameter and only key-less paths appear in the route table;
# the path-style aliases below resolve keys without slashes.
async def _projects_list(request: Request, days: int = 30,
                         include_archived: bool = False):
    store = _store(request)
    return _redact(request, {
        "projects": await _run(store.list_projects,
                               _int(days, 30, 0, 730), include_archived)})


async def _projects_create(request: Request):
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(400, "body must be an object")
    store = _store(request)
    try:
        project = await _run(
            store.resolve_project, body.get("key") or body.get("project"),
            body.get("root") or body.get("path"), body.get("remote"),
            body.get("display_name") or body.get("name"), body.get("color"))
        if body.get("display_name") or body.get("name") or body.get("color"):
            project = await _run(store.rename_project, project["key"],
                                 body.get("display_name") or body.get("name")
                                 or project["display_name"], body.get("color"))
    except Exception as exc:
        raise _bad(exc) from exc
    return {"project": _redact(request, project)}


async def _projects_merge(request: Request):
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(400, "body must be an object")
    raw_sources = body.get("sources")
    if raw_sources is None and body.get("source") is not None:
        raw_sources = [body.get("source")]
    if isinstance(raw_sources, str):
        raw_sources = [raw_sources]
    if not isinstance(raw_sources, list) or not all(
            isinstance(source, str) for source in raw_sources):
        raise HTTPException(400, "sources must be a list of project keys")
    sources = [source.strip() for source in raw_sources if source.strip()]
    if not sources:
        raise HTTPException(400, "at least one source project is required")
    if len(sources) > 100:
        raise HTTPException(400, "at most 100 projects can be merged at once")
    target = str(body.get("target") or "").strip()
    if not target:
        raise HTTPException(400, "target is required")
    try:
        return _redact(request, await _run(_store(request).merge_projects, sources, target))
    except Exception as exc:
        raise _bad(exc) from exc


async def _project_archive(request: Request, key: str, archived: bool) -> dict:
    store = _store(request)
    try:
        project = await _run(store.set_project_archived, key, archived)
        if archived:
            await _run(store.supersede_pr_review_jobs_for_project,
                       str(project.get("key") or key))
    except Exception as exc:
        raise _bad(exc) from exc
    return {"project": project}


def _key(request: Request, key: str | None = None) -> str:
    value = (key or request.query_params.get("key") or "").strip()
    if not value:
        raise HTTPException(400, "project key is required (?key=...)")
    return value


async def _project_detail(request: Request, key: str, days: int = 30):
    store = _store(request)
    try:
        data = await _run(store.project_detail, key, _int(days, 30, 1, 730))
    except Exception as exc:
        raise _bad(exc) from exc
    if not data:
        raise HTTPException(404, f"unknown project {key}")
    data["files"] = await _run(store.project_files, key, _int(days, 30, 0, 730))
    data["calendar"] = await _run(store.calendar, _int(days, 30, 1, 730), key)
    return _redact(request, data)


async def _project_aliases(request: Request, key: str):
    return _redact(request,
                   {"aliases": await _run(_store(request).project_aliases, key)})


async def _project_add_alias(request: Request, key: str):
    body = await _json(request)
    kind = str(body.get("kind") or "key")
    value = str(body.get("value") or "").strip()
    if not value:
        raise HTTPException(400, "alias value is required")
    try:
        return _redact(request, await _run(_store(request).add_alias, key, kind, value))
    except Exception as exc:
        raise _bad(exc) from exc


async def _project_commits(request: Request, key: str, days: int = 0, limit: int = 200):
    return _redact(request, {"commits": await _run(
        _store(request).commits, key, _int(days, 0, 0, 730), _int(limit, 200, 1, 1000))})


async def _commit_detail(request: Request, key: str, sha: str):
    data = await _run(_store(request).commit_detail, key, sha)
    if not data:
        raise HTTPException(404, f"unknown commit {sha} in {key}")
    return _redact(request, data)


# --- key-less routes (query parameter `key`) ---------------------------------
@router.get("/projects", dependencies=[Depends(Auth("read"))])
async def list_projects(request: Request, days: int = 30,
                        include_archived: bool = False):
    return await _projects_list(request, days, include_archived)


@router.post("/projects", dependencies=[Depends(Auth("editor"))])
async def create_project(request: Request):
    return await _projects_create(request)


@router.post("/projects/merge", dependencies=[Depends(Auth("editor"))])
async def merge_projects(request: Request):
    return await _projects_merge(request)


@router.get("/project", dependencies=[Depends(Auth("read"))])
async def project_detail(request: Request, days: int = 30, key: str | None = None):
    return await _project_detail(request, _key(request, key), days)


@router.patch("/project", dependencies=[Depends(Auth("editor"))])
async def rename_project(request: Request, key: str | None = None):
    project_key = _key(request, key)
    body = await _json(request)
    try:
        return {"project": _redact(request, await _run(
            _store(request).rename_project, project_key,
            str(body.get("display_name") or body.get("name") or project_key),
            body.get("color")))}
    except Exception as exc:
        raise _bad(exc) from exc


@router.delete("/project", dependencies=[Depends(Auth("editor"))])
async def archive_project(request: Request, key: str | None = None):
    return await _project_archive(request, _key(request, key), True)


@router.post("/project/restore", dependencies=[Depends(Auth("editor"))])
async def restore_project(request: Request, key: str | None = None):
    return await _project_archive(request, _key(request, key), False)


@router.get("/project/aliases", dependencies=[Depends(Auth("read"))])
async def project_aliases(request: Request, key: str | None = None):
    return await _project_aliases(request, _key(request, key))


@router.post("/project/aliases", dependencies=[Depends(Auth("editor"))])
async def add_alias(request: Request, key: str | None = None):
    return await _project_add_alias(request, _key(request, key))


@router.get("/project/commits", dependencies=[Depends(Auth("read"))])
async def project_commits(request: Request, days: int = 0, limit: int = 200,
                          key: str | None = None):
    return await _project_commits(request, _key(request, key), days, limit)


@router.get("/commit", dependencies=[Depends(Auth("read"))])
async def commit_detail(request: Request, sha: str, key: str | None = None):
    return await _commit_detail(request, _key(request, key), sha)


# --- path-style aliases (keys without slashes) -------------------------------
@router.get("/projects/{key}", dependencies=[Depends(Auth("read"))])
async def project_detail_path(key: str, request: Request, days: int = 30):
    return await _project_detail(request, key, days)


@router.patch("/projects/{key}", dependencies=[Depends(Auth("editor"))])
async def rename_project_path(key: str, request: Request):
    return await rename_project(request, key)


@router.delete("/projects/{key}", dependencies=[Depends(Auth("editor"))])
async def archive_project_path(key: str, request: Request):
    return await _project_archive(request, key, True)


@router.post("/projects/{key}/restore", dependencies=[Depends(Auth("editor"))])
async def restore_project_path(key: str, request: Request):
    return await _project_archive(request, key, False)


@router.get("/projects/{key}/aliases", dependencies=[Depends(Auth("read"))])
async def project_aliases_path(key: str, request: Request):
    return await _project_aliases(request, key)


@router.post("/projects/{key}/aliases", dependencies=[Depends(Auth("editor"))])
async def add_alias_path(key: str, request: Request):
    return await _project_add_alias(request, key)


@router.get("/projects/{key}/commits", dependencies=[Depends(Auth("read"))])
async def project_commits_path(key: str, request: Request, days: int = 0, limit: int = 200):
    return await _project_commits(request, key, days, limit)


@router.get("/projects/{key}/commits/{sha}", dependencies=[Depends(Auth("read"))])
async def commit_detail_path(key: str, sha: str, request: Request):
    return await _commit_detail(request, key, sha)


async def _recompute_commit(request: Request, key: str, sha: str):
    try:
        result = await _run(_store(request).recompute_commit, key, sha)
    except Exception as exc:
        raise _bad(exc) from exc
    gate = getattr(request.app.state, "wt_budget_gate", None)
    if gate:
        gate.invalidate()
    return result


@router.post("/commit/recompute", dependencies=[Depends(Auth("editor"))])
async def recompute_commit(request: Request, sha: str, key: str | None = None):
    return await _recompute_commit(request, _key(request, key), sha)


@router.post("/projects/{key}/commits/{sha}/recompute",
             dependencies=[Depends(Auth("editor"))])
async def recompute_commit_path(key: str, sha: str, request: Request):
    return await _recompute_commit(request, key, sha)


@router.get("/commits", dependencies=[Depends(Auth("read"))])
async def timeline(request: Request, days: int = 30, project_key: str | None = None,
                    limit: int = 100):
    return {"commits": await _run(_store(request).timeline,
                                  _int(days, 30, 0, 730), project_key,
                                  _int(limit, 100, 1, 1000))}


# ---------------------------------------------------------------- activity
@router.get("/sessions", dependencies=[Depends(Auth("read"))])
async def sessions(request: Request, days: int = 30, project_key: str | None = None):
    return {"sessions": await _run(_store(request).sessions,
                                   _int(days, 30, 0, 730), project_key)}


@router.get("/presence", dependencies=[Depends(Auth("read"))])
async def presence(request: Request):
    store = _store(request)
    return {"presence": await _run(store.presence),
            "today": await _run(store.today_summary)}


@router.get("/models", dependencies=[Depends(Auth("read"))])
async def models(request: Request, days: int = 30, project_key: str | None = None):
    store = _store(request)
    days = _int(days, 30, 0, 730)
    return {"models": await _run(store.breakdown, "model", days, project_key),
            "providers": await _run(store.breakdown, "provider", days, project_key),
            "observed": await _run(store.observed_metrics)}


@router.get("/providers", dependencies=[Depends(Auth("read"))])
async def provider_models(request: Request, days: int = 30,
                          project_key: str | None = None):
    """Usage and cost of every model, grouped by provider (for the stats page)."""
    store = _store(request)
    return await _run(store.provider_models, _int(days, 30, 0, 730), project_key)


@router.get("/model", dependencies=[Depends(Auth("read"))])
async def model_detail(request: Request, model: str, days: int = 90,
                       project_key: str | None = None):
    """Detailed statistics and cost history for one model."""
    if not model.strip():
        raise HTTPException(400, "model is required")
    store = _store(request)
    return await _run(store.model_detail, model, _int(days, 90, 1, 730), project_key)


@router.get("/stats", dependencies=[Depends(Auth("read"))])
async def stats(request: Request, days: int = 30, project_key: str | None = None):
    store = _store(request)
    days = _int(days, 30, 0, 730)
    return {
        "range": {"days": days, "project_key": project_key},
        "projects": await _run(store.breakdown, "project", days, project_key),
        "branches": await _run(store.breakdown, "branch", days, project_key),
        "devices": await _run(store.breakdown, "device", days, project_key),
        "tools": await _run(store.breakdown, "tool", days, project_key),
        "jobs": await _run(store.breakdown, "job", days, project_key),
        "kinds": await _run(store.breakdown, "kind", days, project_key),
        "time": await _run(store.time_breakdown, days, project_key),
    }


@router.get("/window", dependencies=[Depends(Auth("read"))])
async def window(request: Request, minutes: int = 60, bucket_minutes: int = 1,
                 project_key: str | None = None):
    """Recent totals, minute buckets and newest events (Live and 1h views)."""
    return await _run(_store(request).recent_window, _int(minutes, 60, 1, 10080),
                      _int(bucket_minutes, 1, 1, 60), project_key)


@router.get("/matrix", dependencies=[Depends(Auth("read"))])
async def matrix(request: Request, days: int = 30):
    """Project × model cost matrix for the Spend cross-tab."""
    return {"cells": await _run(_store(request).project_model_matrix,
                                _int(days, 30, 0, 730))}


@router.get("/heatmap", dependencies=[Depends(Auth("read"))])
async def heatmap(request: Request, days: int = 28, project_key: str | None = None):
    return await _run(_store(request).heatmap, _int(days, 28, 1, 730), project_key)


@router.get("/calendar", dependencies=[Depends(Auth("read"))])
async def calendar(request: Request, days: int = 365, project_key: str | None = None):
    return await _run(_store(request).calendar, _int(days, 365, 1, 730), project_key)


@router.get("/day", dependencies=[Depends(Auth("read"))])
async def day(request: Request, date: str | None = None, project_key: str | None = None):
    value = date or dt.datetime.now(_settings(request).tz).date().isoformat()
    try:
        return await _run(_store(request).day_cells, value, project_key)
    except Exception as exc:
        raise _bad(exc) from exc


@router.get("/events", dependencies=[Depends(Auth("read"))])
async def events(request: Request):
    store = _store(request)
    settings = _settings(request)

    async def stream():
        for index in range(EVENT_MAX_CHUNKS):
            if await request.is_disconnected():
                break
            presence_rows = await _run(store.presence)
            today = await _run(store.today_summary)
            chunk = json.dumps({"presence": presence_rows, "today": today,
                                "index": index, "tz": settings.timezone})
            yield f"event: presence\ndata: {chunk}\n\n"
            await asyncio.sleep(EVENT_POLL_SECONDS)

    return StreamingResponse(stream(), media_type="text/event-stream")


# ---------------------------------------------------------------- ingestion
@router.post("/heartbeats", dependencies=[Depends(Auth("editor"))])
async def post_heartbeat(request: Request):
    payload = await _json(request)
    try:
        ids = await _run(_ingest_heartbeats, _store(request), payload)
    except Exception as exc:
        raise _bad(exc) from exc
    return {"responses": ids, "count": len(ids)}


@router.post("/snapshots", dependencies=[Depends(Auth("hook", "editor"))])
async def post_snapshot(request: Request):
    payload = await _json(request)
    try:
        return {"id": await _run(_store(request).record_git_snapshot, payload)}
    except Exception as exc:
        raise _bad(exc) from exc


@router.post("/tool-events", dependencies=[Depends(Auth("hook", "editor"))])
async def post_tool_event(request: Request):
    payload = await _json(request)
    try:
        return {"id": await _run(_store(request).record_tool_event, payload)}
    except Exception as exc:
        raise _bad(exc) from exc


@router.post("/commits", dependencies=[Depends(Auth("hook", "editor"))])
async def post_commit(request: Request):
    payload = await _json(request)
    if not isinstance(payload, Mapping):
        raise HTTPException(400, "body must be an object")
    try:
        commit = await _run(_store(request).record_commit, payload)
    except Exception as exc:
        raise _bad(exc) from exc
    gate = getattr(request.app.state, "wt_budget_gate", None)
    if gate:
        gate.invalidate()
    return {"commit": {**commit, "observed_at": _iso(commit.get("observed_at"))}}


@router.post("/presence", dependencies=[Depends(Auth("editor", "hook"))])
async def post_presence(request: Request):
    payload = await _json(request)
    try:
        return {"presence": await _run(_store(request).upsert_presence, payload)}
    except Exception as exc:
        raise _bad(exc) from exc


@router.post("/usage", dependencies=[Depends(Auth("hook", "editor"))])
async def post_usage(request: Request):
    payload = await _json(request)
    rows = payload if isinstance(payload, list) else [payload]
    store = _store(request)
    ids, rejected = [], []
    for row in rows:
        if not isinstance(row, Mapping):
            rejected.append({"error": "row must be an object"})
            continue
        try:
            ids.append(await _run(store.record_usage_event, row))
        except Exception as exc:
            rejected.append({"id": str(row.get("id") or ""), "error": str(exc)})
    return {"accepted": len(ids), "ids": ids, "rejected": rejected}


@router.get("/usage", dependencies=[Depends(Auth("read"))])
async def list_usage(request: Request, project_key: str = "", days: int = 30,
                     limit: int = 200, offset: int = 0):
    """Per-request usage rows for one project's Requests tab."""
    key = (project_key or "").strip()
    if not key:
        raise HTTPException(400, "project_key is required")
    try:
        rows = await _run(_store(request).usage_events, key,
                          _int(days, 30, 1, 730),
                          _int(limit, 200, 1, 500),
                          _int(offset, 0, 0, 1_000_000))
    except Exception as exc:
        raise _bad(exc) from exc
    return _redact(request, {"usage": rows})


# Declared before the dynamic ``/usage/{event_id}`` route so path matching never
# mistakes the literal segment for an event id.
@router.get("/usage/unassigned", dependencies=[Depends(Auth("read"))])
async def list_unassigned_usage(request: Request, days: int = 30, limit: int = 200):
    """Usage rows that still have no project attribution."""
    rows = await _run(_store(request).unassigned_usage,
                      _int(days, 30, 1, 730), _int(limit, 200, 1, 500))
    return _redact(request, {"usage": rows})


@router.post("/usage/assign", dependencies=[Depends(Auth("editor"))])
async def assign_usage_bulk(request: Request):
    """Assign many stored, unassigned usage events to one project at once."""
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(400, "body must be an object")
    project_key = str(body.get("project_key") or body.get("project") or "").strip()
    if not project_key:
        raise HTTPException(400, "project_key is required")
    event_ids = body.get("event_ids")
    if not isinstance(event_ids, list):
        raise HTTPException(400, "event_ids must be a list of usage event ids")
    try:
        result = await _run(_store(request).assign_usage_projects,
                            event_ids, project_key)
    except Exception as exc:
        raise _bad(exc) from exc
    gate = getattr(request.app.state, "wt_budget_gate", None)
    if gate:
        gate.invalidate()
    return _redact(request, result)


@router.patch("/usage/{event_id}", dependencies=[Depends(Auth("editor"))])
async def assign_usage(event_id: str, request: Request):
    """Assign a stored, unassigned usage event to a project."""
    body = await _json(request)
    if not isinstance(body, Mapping):
        raise HTTPException(400, "body must be an object")
    project_key = str(body.get("project_key") or body.get("project") or "").strip()
    if not project_key:
        raise HTTPException(400, "project_key is required")
    try:
        result = await _run(_store(request).assign_usage_project, event_id, project_key)
    except Exception as exc:
        raise _bad(exc) from exc
    gate = getattr(request.app.state, "wt_budget_gate", None)
    if gate:
        gate.invalidate()
    return _redact(request, result)


# ---------------------------------------------------------------- budgets
@router.get("/budgets", dependencies=[Depends(Auth("read"))])
async def list_budgets(request: Request, project_key: str | None = None):
    return {"budgets": await _run(_store(request).list_budgets, project_key)}


@router.post("/budgets", dependencies=[Depends(Auth("admin", require_configured=True))])
async def upsert_budget(request: Request):
    payload = await _json(request)
    try:
        budget = await _run(_store(request).upsert_budget, payload)
    except Exception as exc:
        raise _bad(exc) from exc
    gate = getattr(request.app.state, "wt_budget_gate", None)
    if gate:
        gate.invalidate()
    return {"budget": budget}


@router.delete("/budgets/{budget_id}", dependencies=[Depends(Auth("admin", require_configured=True))])
async def delete_budget(budget_id: str, request: Request):
    deleted = await _run(_store(request).delete_budget, budget_id)
    gate = getattr(request.app.state, "wt_budget_gate", None)
    if gate:
        gate.invalidate()
    if not deleted:
        raise HTTPException(404, "unknown budget")
    return {"deleted": True}


@router.get("/budget/check", dependencies=[Depends(Auth("read"))])
async def budget_check(request: Request, project_key: str, branch: str | None = None,
                       include_branches: bool = False, session: str | None = None):
    gate = getattr(request.app.state, "wt_budget_gate", None)
    try:
        if include_branches:
            result = await _run(_store(request).budget_check, project_key, branch,
                                None, True)
        else:
            result = await _run(gate.check if gate else _store(request).budget_check,
                                project_key, branch, session=session)
    except Exception as exc:
        raise _bad(exc) from exc
    return result


# ---------------------------------------------------------------- spend health
@router.get("/attention", dependencies=[Depends(Auth("read"))])
async def attention_report(request: Request):
    return await _run(attention.evaluate, _store(request))


def _zero_totals() -> dict:
    return {"requests": 0, "tokens": 0, "cost": 0.0}


@router.get("/features", dependencies=[Depends(Auth("read"))])
async def list_features(request: Request, project_key: str | None = None,
                        days: int = 30):
    store = _store(request)
    days = _int(days, 30, 0, 730)
    items = await _run(store.list_features, project_key)
    totals = await _run(store.feature_totals, project_key, days) if project_key else {}
    for feature in items:
        feature["totals"] = totals.get(feature["id"], _zero_totals())
    return {"features": items, "days": days, "project_key": project_key}


@router.get("/features/suggest", dependencies=[Depends(Auth("read"))])
async def suggest_features(request: Request, project_key: str, days: int = 90):
    return {"suggestions": await _run(_store(request).suggest_features, project_key,
                                      _int(days, 90, 1, 730))}


@router.post("/features", dependencies=[Depends(Auth("editor"))])
async def create_feature(request: Request):
    body = await _json(request)
    project_key = str(body.get("project_key") or "").strip()
    if not project_key:
        raise HTTPException(400, "project_key is required")
    try:
        feature = await _run(_store(request).create_feature, project_key,
                             str(body.get("name") or ""), body.get("color"),
                             body.get("slug"))
        branch = str(body.get("branch") or "").strip()
        if branch:
            await _run(_store(request).link_feature, feature["id"], "branch", branch, "manual")
            feature = await _run(_store(request).update_feature, feature["id"], {})
    except Exception as exc:
        raise _bad(exc) from exc
    return {"feature": feature}


@router.get("/features/{feature_id}", dependencies=[Depends(Auth("read"))])
async def feature_detail(feature_id: str, request: Request, days: int = 90):
    data = await _run(_store(request).feature_usage, feature_id, _int(days, 90, 1, 730))
    if not data:
        raise HTTPException(404, "unknown feature")
    return data


@router.patch("/features/{feature_id}", dependencies=[Depends(Auth("editor"))])
async def update_feature(feature_id: str, request: Request):
    body = await _json(request)
    try:
        return {"feature": await _run(_store(request).update_feature, feature_id, body)}
    except Exception as exc:
        raise _bad(exc) from exc


@router.delete("/features/{feature_id}", dependencies=[Depends(Auth("editor"))])
async def delete_feature(feature_id: str, request: Request):
    if not await _run(_store(request).delete_feature, feature_id):
        raise HTTPException(404, "unknown feature")
    return {"deleted": True}


@router.post("/features/{feature_id}/links", dependencies=[Depends(Auth("editor"))])
async def add_feature_link(feature_id: str, request: Request):
    body = await _json(request)
    try:
        link = await _run(_store(request).link_feature, feature_id,
                          str(body.get("kind") or "branch"),
                          str(body.get("value") or ""),
                          str(body.get("source") or "manual"))
    except Exception as exc:
        raise _bad(exc) from exc
    return {"link": link}


@router.delete("/features/{feature_id}/links/{link_id}",
               dependencies=[Depends(Auth("editor"))])
async def remove_feature_link(feature_id: str, link_id: str, request: Request):
    if not await _run(_store(request).unlink_feature, feature_id, link_id):
        raise HTTPException(404, "unknown link")
    return {"deleted": True}


# ---------------------------------------------------------------- share links
def _bucket_cells(cells: list[dict], granularity: str) -> list[dict]:
    buckets: dict[str, dict] = {}
    for cell in cells:
        try:
            day = dt.date.fromisoformat(str(cell["date"])[:10])
        except ValueError:
            continue
        if granularity == "week":
            start = day - dt.timedelta(days=day.weekday())
        elif granularity == "month":
            start = day.replace(day=1)
        else:
            start = day
        key = start.isoformat()
        item = buckets.setdefault(key, {"date": key, "requests": 0, "tokens": 0,
                                        "cost": 0.0, "active_s": 0.0, "commits": 0})
        item["requests"] += int(cell.get("requests") or 0)
        item["tokens"] += int(cell.get("tokens") or 0)
        item["cost"] += float(cell.get("cost") or 0)
        item["active_s"] += float(cell.get("active_s") or 0)
        item["commits"] += int(cell.get("commits") or 0)
    return [dict(buckets[key], cost=round(buckets[key]["cost"], 10))
            for key in sorted(buckets)]


#: Explicit allowlist for the public share payload.  Everything a share link
#: renders goes through these projections so a new column on a project, commit
#: or feature can never silently leak a path or remote.
_SHARE_COMMIT_FIELDS = ("sha", "message", "branch", "committed_at", "ai")


def _share_feature(feature: dict) -> dict:
    return {
        "name": feature.get("name"),
        "color": feature.get("color"),
        "totals": feature.get("totals") or {},
        "weekly": feature.get("weekly") or [],
        "monthly": feature.get("monthly") or [],
        "branches": feature.get("branches") or [],
    }


def _share_commit(commit: dict) -> dict:
    return {key: commit.get(key) for key in _SHARE_COMMIT_FIELDS if key in commit}


def _share_project(project: dict, link: dict) -> dict:
    detail = project.get("project") or {}
    name = str(detail.get("display_name") or detail.get("name") or "Project")[:120]
    label = str(link.get("label") or "")[:120] or name
    commits = [_share_commit(commit) for commit in project.get("commits") or []]
    return {
        "link": {
            "label": label,
            "created_at": link.get("created_at"),
            "expires_at": link.get("expires_at"),
        },
        "project": {
            # The UI reads ``data.project.project``; keep that shape but only
            # expose an opaque key, never the stored project key (which can be
            # an absolute path or a remote).
            "project": {"display_name": name, "color": detail.get("color"),
                        "key": "shared"},
            "name": name,
            "color": detail.get("color"),
            "label": label,
            "totals": project.get("totals") or {},
            "commits": commits,
        },
    }


def _public_base_url(request: Request) -> str | None:
    """Absolute base URL for share links, or ``None`` when not trusted.

    ``TRACKER_PUBLIC_URL`` is authoritative.  Without it a request ``Host`` is
    only used when it appears in ``TRACKER_ALLOWED_HOSTS``; otherwise the caller
    gets a relative URL instead of a host header injection vector.
    """
    settings = _settings(request)
    if settings.public_url:
        parsed = urlsplit(settings.public_url)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            return settings.public_url.rstrip("/")
        return None
    allowed = {item.strip().lower()
               for item in settings.allowed_hosts.split(",") if item.strip()}
    if not allowed:
        return None
    host = (request.headers.get("host") or request.url.netloc).strip()
    if not host or (host.lower() not in allowed
                    and host.split(":", 1)[0].lower() not in allowed):
        return None
    scheme = request.url.scheme
    forwarded = _forwarded_proto(request)
    if forwarded in {"http", "https"}:
        scheme = forwarded
    return f"{scheme}://{host}".rstrip("/")


@router.get("/share/{token}")
async def share_view(token: str, request: Request):
    """Public, read-only project summary reached through a share token.

    The response is a strict allowlist: no project key, filesystem paths,
    remotes, aliases, sessions or commit metadata beyond the handful of fields
    the shared page renders.
    """
    store = _store(request)
    link = await _run(store.resolve_share_link, token)
    if not link:
        raise HTTPException(404, "this link is invalid, revoked or expired")
    key = link["project_key"]
    project = await _run(store.project_detail, key, 365)
    if not project:
        raise HTTPException(404, "project no longer exists")
    calendar = await _run(store.calendar, 365, key)
    features = []
    for feature in await _run(store.list_features, key):
        usage = await _run(store.feature_usage, feature["id"], 365)
        if not usage or not usage["totals"]["requests"]:
            continue
        features.append(_share_feature({**usage, "name": feature["name"],
                                        "color": feature.get("color")}))
    features.sort(key=lambda item: -(item["totals"].get("cost") or 0))
    cells = calendar["cells"]
    payload = _share_project(project, link)
    payload.update({
        "calendar": cells,
        "daily": _bucket_cells(cells, "day"),
        "weekly": _bucket_cells(cells, "week"),
        "monthly": _bucket_cells(cells, "month"),
        "features": features,
    })
    return payload


@router.get("/settings/shares", dependencies=[Depends(Auth("admin", require_configured=True))])
async def list_shares(request: Request, project_key: str | None = None):
    return {"shares": await _run(_store(request).list_share_links, project_key)}


@router.post("/settings/shares", dependencies=[Depends(Auth("admin", require_configured=True))])
async def create_share(request: Request):
    body = await _json(request)
    project_key = str(body.get("project_key") or "").strip()
    if not project_key:
        raise HTTPException(400, "project_key is required")
    try:
        share = await _run(_store(request).create_share_link, project_key,
                           body.get("label"), body.get("expires_at"))
    except Exception as exc:
        raise _bad(exc) from exc
    base = _public_base_url(request)
    # Without a trusted public URL/host, fall back to a relative link instead of
    # trusting the request Host header.
    share["absolute_url"] = (base + share["url"]) if base else share["url"]
    return {"share": share}


@router.delete("/settings/shares/{link_id}", dependencies=[Depends(Auth("admin", require_configured=True))])
async def delete_share(link_id: str, request: Request):
    if not await _run(_store(request).revoke_share_link, link_id):
        raise HTTPException(404, "unknown share link")
    return {"revoked": True}


# ---------------------------------------------------------------- settings
def _catalog_path(request: Request) -> pathlib.Path:
    config_dir = getattr(request.app.state, "wt_config_dir", None) or pathlib.Path.cwd()
    return pathlib.Path(config_dir) / "catalog.yaml"


#: Provider fields the catalog API may return.  Literal secrets (``api_key``),
#: headers and arbitrary provider options are deliberately excluded.
_CATALOG_PROVIDER_FIELDS = ("id", "name", "base_url", "api_key_env", "enabled",
                            "balance", "discovery", "models_url", "priority")


def _safe_providers(raw: Any) -> list[dict]:
    items: list[dict] = []
    if isinstance(raw, Mapping):
        items = [{"name": name, **dict(value or {})} for name, value in raw.items()]
    elif isinstance(raw, list):
        items = [dict(item) for item in raw if isinstance(item, Mapping)]
    else:
        items = []
    safe: list[dict] = []
    for item in items:
        ident = item.get("id") or item.get("name") or ""
        api_key_env = str(item.get("api_key_env") or "")
        inline = bool(item.get("api_key") or item.get("key"))
        env_key = bool(api_key_env and os.environ.get(api_key_env))
        if inline:
            key_source = "inline"
        elif env_key:
            key_source = "env"
        else:
            key_source = "none"
        entry = {field: item.get(field) for field in _CATALOG_PROVIDER_FIELDS}
        entry.update({"id": ident, "name": item.get("name") or ident,
                      "api_key_env": api_key_env, "has_key": key_source != "none",
                      "key_source": key_source})
        safe.append(entry)
    return safe


@router.get("/settings/catalog", dependencies=[Depends(Auth("read"))])
async def read_catalog(request: Request):
    path = _catalog_path(request)
    if not path.exists():
        return {"available": False, "models": [], "presets": {}, "providers": []}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise HTTPException(400, f"catalog.yaml is not valid YAML: {exc}") from exc
    models = data.get("models") or []
    return {"available": True, "models": models,
            "presets": data.get("presets") or {},
            "providers": _safe_providers(data.get("providers")),
            "path": str(path), "writable": getattr(request.app.state, "wt_app_mode", "") == "all"}


@router.put("/settings/catalog", dependencies=[Depends(Auth("admin", require_configured=True))])
async def write_catalog(request: Request):
    if getattr(request.app.state, "wt_app_mode", "") != "all":
        raise HTTPException(409, "catalog editing requires APP_MODE=all")
    path = _catalog_path(request)
    if not path.exists():
        raise HTTPException(404, "catalog.yaml not found")
    body = await _json(request)
    models = body.get("models")
    presets = body.get("presets")
    if not isinstance(models, list) or not isinstance(presets, dict):
        raise HTTPException(400, "models must be a list and presets an object")
    seen: set[str] = set()
    for item in models:
        if not isinstance(item, dict):
            raise HTTPException(400, "each model must be an object")
        missing = [field for field in ("id", "provider", "cost_in", "cost_out")
                   if item.get(field) in (None, "")]
        if missing:
            raise HTTPException(400, f"model is missing {', '.join(missing)}")
        if item["id"] in seen:
            raise HTTPException(400, f"duplicate model id: {item['id']}")
        seen.add(str(item["id"]))
        try:
            float(item["cost_in"])
            float(item["cost_out"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"invalid price for {item['id']}") from exc
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data["models"] = models
    data["presets"] = presets
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    tmp.replace(path)
    runtime = getattr(request.app.state, "wt_runtime", None)
    reloaded = False
    if runtime is not None:
        try:
            runtime.reload()
            reloaded = True
        except Exception as exc:
            raise HTTPException(500, f"saved, but reload failed: {exc}") from exc
    return {"ok": True, "reloaded": reloaded, "models": len(models)}


@router.get("/settings/alerts", dependencies=[Depends(Auth("admin", require_configured=True))])
async def read_alerts(request: Request):
    store = _store(request)
    return {"smtp": notify.public_config(store),
            "thresholds": attention.thresholds(store),
            "log": await _run(store.recent_alerts, 30)}


@router.put("/settings/alerts", dependencies=[Depends(Auth("admin", require_configured=True))])
async def write_alerts(request: Request):
    store = _store(request)
    body = await _json(request)
    try:
        smtp = notify.save_config(store, body.get("smtp") or {})
    except (TypeError, ValueError) as exc:
        raise _bad(exc) from exc
    thresholds = attention.thresholds(store)
    for key, value in (body.get("thresholds") or {}).items():
        if key in thresholds and isinstance(value, (int, float)):
            thresholds[key] = value
    store.set_setting("alerts.thresholds", thresholds)
    return {"smtp": smtp, "thresholds": thresholds}


@router.post("/settings/alerts/test", dependencies=[Depends(Auth("admin", require_configured=True))])
async def test_alerts(request: Request):
    try:
        return await _run(notify.test_email, _store(request))
    except Exception as exc:
        raise _bad(exc) from exc


@router.post("/settings/alerts/send", dependencies=[Depends(Auth("admin", require_configured=True))])
async def send_alerts(request: Request):
    try:
        sent = await _run(notify.deliver, _store(request))
    except Exception as exc:
        raise _bad(exc) from exc
    return {"sent": len(sent), "items": sent}


@router.get("/benchmarks", dependencies=[Depends(Auth("read"))])
async def benchmark_scores(request: Request):
    state_dir = getattr(request.app.state, "wt_state_dir", None) or pathlib.Path.cwd()
    try:
        data = benchmarks.load(state_dir)
    except Exception as exc:
        return {"models": {}, "sources": {}, "error": str(exc)}
    store = getattr(request.app.state, "wt_store", None)
    return {**data, "refresh": await _run(store.refresh_status) if store else {}}


# ---------------------------------------------------------------- jobs
def _preset_names(request: Request) -> set[str]:
    runtime = getattr(request.app.state, "wt_runtime", None)
    if runtime is not None:
        return set(runtime.catalog.presets.keys())
    return {"low", "medium", "high", "orchestrator", "coder"}


def _job_profiles(request: Request) -> dict:
    config_dir = getattr(request.app.state, "wt_config_dir", pathlib.Path.cwd())
    defaults = job_profiles.load_defaults(config_dir)
    overrides = []
    try:
        overrides = _store(request).list_jobs()
    except Exception:
        pass
    return job_profiles.merge(defaults, overrides)


@router.get("/jobs", dependencies=[Depends(Auth("read"))])
async def list_jobs(request: Request):
    return {"jobs": list(_job_profiles(request).values()),
            "defaults": job_profiles.load_defaults(
                getattr(request.app.state, "wt_config_dir", pathlib.Path.cwd())),
            "presets": sorted(_preset_names(request))}


@router.put("/jobs/{name}", dependencies=[Depends(Auth("admin", require_configured=True))])
async def upsert_job(name: str, request: Request):
    payload = await _json(request)
    try:
        # PUT is a partial update: merge only the stored override, so fields the
        # SPA does not send still follow later edits to jobs.yaml defaults.
        existing = await _run(_store(request).get_job, name) or {}
        clean = job_profiles.validate({**existing, **dict(payload), "name": name},
                                      _preset_names(request))
        saved = await _run(_store(request).upsert_job, clean)
    except Exception as exc:
        raise _bad(exc) from exc
    return {"job": saved}


@router.delete("/jobs/{name}", dependencies=[Depends(Auth("admin", require_configured=True))])
async def delete_job(name: str, request: Request):
    if not await _run(_store(request).delete_job, name):
        raise HTTPException(404, "unknown job profile")
    return {"deleted": True}


@router.post("/jobs/preview", dependencies=[Depends(Auth("read"))])
async def preview_job(request: Request):
    payload = await _json(request)
    if not isinstance(payload, Mapping):
        raise HTTPException(400, "preview body must be a JSON object")
    runtime = getattr(request.app.state, "wt_runtime", None)
    nested = payload.get("job")
    profile: Mapping = nested if isinstance(nested, Mapping) else payload
    prompt = payload.get("prompt")
    body = ({"messages": [{"role": "user", "content": str(prompt)}]}
            if prompt else None)
    try:
        clean = job_profiles.validate(
            {**dict(profile), "name": str(payload.get("name")
                                         or profile.get("name")
                                         or "preview")},
            _preset_names(request))
    except Exception as exc:
        raise _bad(exc) from exc
    if runtime is None:
        raise HTTPException(503, "job preview needs the router catalog (APP_MODE=all)")
    from selector import preview_job as selector_preview
    metrics = await _run(_store(request).observed_metrics)
    result = await _run(selector_preview, runtime.catalog, runtime.ranks,
                        runtime.state, runtime.models, clean, metrics, body)
    return {"job": clean, **result}


@router.get("/jobs/export", dependencies=[Depends(Auth("read"))])
async def export_jobs(request: Request):
    return job_profiles.export(_job_profiles(request))


@router.post("/jobs/import", dependencies=[Depends(Auth("admin", require_configured=True))])
async def import_jobs(request: Request):
    payload = await _json(request)
    try:
        cleaned = job_profiles.import_profiles(payload, _preset_names(request))
        saved = [await _run(_store(request).upsert_job, item) for item in cleaned]
    except Exception as exc:
        raise _bad(exc) from exc
    return {"imported": len(saved), "jobs": saved}


# ---------------------------------------------------------------- refresh
@router.get("/refresh", dependencies=[Depends(Auth("read"))])
async def refresh_status(request: Request):
    store = _store(request)
    status = await _run(store.refresh_status)
    return {"runs": status.get("runs") or [],
            "last_success": status.get("last_success"),
            "last_error": status.get("last_error"),
            "benchmarks": await _run(benchmarks.load,
                                     getattr(request.app.state, "wt_state_dir", "state"))}


@router.post("/refresh", dependencies=[Depends(Auth("admin", require_configured=True))])
async def refresh_now(request: Request):
    from .refresh_scheduler import refresh_all

    store = _store(request)
    result = await _run(
        refresh_all, getattr(request.app.state, "wt_config_dir", pathlib.Path.cwd()),
        getattr(request.app.state, "wt_state_dir", pathlib.Path("state")), store)
    return result


@router.get("/rejected", dependencies=[Depends(Auth("read"))])
async def rejected(request: Request, limit: int = 100):
    return {"rejected": await _run(_store(request).rejected, _int(limit, 100, 1, 1000))}


@router.delete("/rejected", dependencies=[Depends(Auth("admin", require_configured=True))])
async def clear_rejected(request: Request):
    return {"deleted": await _run(_store(request).clear_rejected)}


# ------------------------------------------------- WakaTime backup/import
MAX_WAKATIME_BACKUP_BYTES = 20 * 1024 * 1024
MAX_WAKATIME_CHUNK_BYTES = 1024 * 1024
MAX_WAKATIME_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_WAKATIME_CHUNKS = 400
WAKATIME_CSV_FIELDS = ("id", "time", "project", "project_key", "branch", "entity",
                       "language", "category", "is_write", "machine_name",
                       "user_agent", "tool", "duration_s", "source")


_UPLOAD_ROOT: pathlib.Path | None = None


def _upload_root() -> pathlib.Path:
    """Return a private upload root that no other local user can pre-create.

    With ``ROUTER_STATE_DIR`` set the root lives in the app-owned volume; without
    it a fresh ``mkdtemp`` directory is used instead of a predictable shared
    ``/tmp`` name that another account could plant as a symlink.
    """
    global _UPLOAD_ROOT
    if _UPLOAD_ROOT is not None:
        return _UPLOAD_ROOT
    configured = os.environ.get("ROUTER_STATE_DIR")
    if configured:
        root = pathlib.Path(configured) / "niktrack-uploads"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    else:
        root = pathlib.Path(tempfile.mkdtemp(prefix="niktrack-uploads-"))
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError("upload root is not a private directory owned by this user")
    os.chmod(root, 0o700)
    _UPLOAD_ROOT = root
    return root


def _part_exists(path: pathlib.Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _upload_dir(upload_id: str) -> pathlib.Path:
    try:
        identifier = str(uuid.UUID(upload_id))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "upload_id must be a UUID") from exc
    return _upload_root() / identifier


def _cleanup_uploads(max_age_s: int = 2 * 3600) -> None:
    """Remove abandoned chunk directories so retries cannot fill the disk."""
    cutoff = time.time() - max_age_s
    with os.scandir(_upload_root()) as entries:
        for child in entries:
            try:
                info = child.stat(follow_symlinks=False)
                if (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                        and info.st_mtime < cutoff):
                    shutil.rmtree(child.path, ignore_errors=True)
            except OSError:
                continue


def _create_upload_dir(directory: pathlib.Path) -> None:
    """Create the chunk directory without ever following a planted symlink."""
    try:
        os.mkdir(directory, mode=0o700)
    except FileExistsError:
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise HTTPException(409, "upload directory is not owned by this user") from None


def _write_private(path: pathlib.Path, data: bytes) -> None:
    """Write a chunk file without following a symlink planted at that name."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


async def _upload_body(request: Request, limit: int) -> bytes:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        raise HTTPException(413, f"upload is larger than {limit // (1024 * 1024)} MB")
    try:
        raw = await request.body()
    except ClientDisconnect as exc:
        raise HTTPException(400, "upload connection closed before the body arrived; retry") from exc
    if len(raw) > limit:
        raise HTTPException(413, f"upload is larger than {limit // (1024 * 1024)} MB")
    return raw


def _wakatime_json_rows(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        # WakaTime's account export groups heartbeats by day.
        days = data.get("days")
        if isinstance(days, list):
            rows: list[Any] = []
            for day in days:
                if isinstance(day, Mapping) and isinstance(day.get("heartbeats"), list):
                    rows.extend(day["heartbeats"])
            return rows
        for key in ("heartbeats", "data", "items"):
            value = data.get(key)
            if isinstance(value, (list, Mapping)):
                return _wakatime_json_rows(value)
    raise ValueError("expected a heartbeat array, a NikTrack backup or a WakaTime data list")


def _wakatime_csv_rows(text: str) -> list[Any]:
    reader = csv.DictReader(io.StringIO(text))
    fields = {str(name or "").strip() for name in reader.fieldnames or []}
    if "time" not in fields and "ts" not in fields:
        raise ValueError("CSV needs a time or ts column")
    rows: list[dict[str, Any]] = []
    for raw in reader:
        row = {str(key or "").strip(): value for key, value in raw.items()
               if key and str(value or "").strip()}
        if not row:
            continue
        if "duration_s" not in row and "duration" in row:
            row["duration_s"] = row["duration"]
        if isinstance(row.get("is_write"), str):
            row["is_write"] = row["is_write"].strip().lower() in {
                "1", "true", "yes", "y", "t"}
        for key in ("duration_s", "duration"):
            if key in row:
                try:
                    row[key] = float(row[key])
                except (TypeError, ValueError):
                    pass
        rows.append(row)
    return rows


def _wakatime_entries(raw: bytes) -> list[tuple[int, Any]]:
    if not raw:
        raise ValueError("the uploaded backup is empty")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("the backup must be UTF-8 encoded") from exc
    stripped = text.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON: {exc.msg}") from exc
        return list(enumerate(_wakatime_json_rows(data), start=1))
    return list(enumerate(_wakatime_csv_rows(text), start=2))


def _import_wakatime(store: TrackerStore, entries: list[tuple[int, Any]],
                     dry_run: bool) -> dict:
    valid: list[tuple[int, dict[str, Any]]] = []
    errors: list[dict[str, Any]] = []
    for line, payload in entries:
        if not isinstance(payload, Mapping):
            if len(errors) < 20:
                errors.append({"row": line, "error": "heartbeat must be an object"})
            continue
        copied = dict(payload)
        if copied.get("duration_s") is None and copied.get("duration") is not None:
            copied["duration_s"] = copied["duration"]
        stamp = copied.get("time") if copied.get("time") is not None else copied.get("ts")
        if stamp is None or str(stamp).strip() == "":
            if len(errors) < 20:
                errors.append({"row": line, "error": "missing timestamp"})
            continue
        try:
            parse_ts(stamp)
        except (TypeError, ValueError, OverflowError):
            if len(errors) < 20:
                errors.append({"row": line, "error": "invalid timestamp"})
            continue
        try:
            if copied.get("duration_s") is not None:
                copied["duration_s"] = float(copied["duration_s"])
                if not math.isfinite(copied["duration_s"]) or copied["duration_s"] < 0:
                    raise ValueError
        except (TypeError, ValueError):
            if len(errors) < 20:
                errors.append({"row": line, "error": "duration_s must be a positive number"})
            continue
        valid.append((line, copied))

    imported = 0
    duplicates = 0
    write_failed = 0
    if not dry_run and valid:
        report = store.import_heartbeats(valid)
        imported = report["imported"]
        duplicates = report["duplicates"]
        write_failed = report["failed"]
        errors.extend(report["errors"])
    projects = sorted({str(item.get("project_key") or item.get("project") or "").strip()
                       for _, item in valid} - {""})
    invalid = len(entries) - len(valid)
    return {
        "dry_run": dry_run,
        "parsed": len(entries),
        "valid": len(valid),
        "imported": imported,
        "duplicates": duplicates,
        "would_import": len(valid) if dry_run else imported,
        "skipped": invalid + write_failed,
        "projects": projects,
        "errors": errors[:20],
    }


def _csv_safe(value: Any) -> Any:
    """Prevent spreadsheet formula execution from exported text cells."""
    if not isinstance(value, str):
        return value
    if value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _wakatime_csv(rows: list[dict]) -> str:
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=WAKATIME_CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: _csv_safe("" if row.get(key) is None else
                                        ("true" if row.get(key) is True else
                                         "false" if row.get(key) is False else row.get(key)))
                         for key in WAKATIME_CSV_FIELDS})
    return out.getvalue()


@router.get("/settings/backups/wakatime", dependencies=[Depends(Auth("admin", require_configured=True))])
async def export_wakatime_backup(request: Request, format: str = "json", days: int = 0,
                                 project_key: str | None = None):
    output = format.lower()
    if output not in {"json", "csv"}:
        raise HTTPException(400, "format must be json or csv")
    rows = await _run(_store(request).export_wakatime_heartbeats,
                      _int(days, 0, 0, 36500), project_key)
    stamp = dt.datetime.now(_settings(request).tz).date().isoformat()
    headers = {
        "Content-Disposition": f'attachment; filename="niktrack-wakatime-{stamp}.{output}"',
        "Cache-Control": "no-store",
    }
    if output == "csv":
        return Response(_wakatime_csv(rows), media_type="text/csv; charset=utf-8",
                        headers=headers)
    payload = {"format": "niktrack.wakatime-backup", "version": 1,
               "exported_at": utcnow().isoformat(), "count": len(rows),
               "heartbeats": rows}
    return Response(json.dumps(payload, ensure_ascii=False, indent=2,
                               default=str),
                    media_type="application/json", headers=headers)


@router.post("/settings/backups/wakatime", dependencies=[Depends(Auth("admin", require_configured=True))])
async def import_wakatime_backup(request: Request, dry_run: bool = False):
    raw = await _upload_body(request, MAX_WAKATIME_BACKUP_BYTES)
    try:
        entries = _wakatime_entries(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    result = await _run(_import_wakatime, _store(request), entries, bool(dry_run))
    return result


@router.post("/settings/backups/wakatime/chunk",
             dependencies=[Depends(Auth("admin", require_configured=True))])
async def import_wakatime_chunk(request: Request, upload_id: str, index: int,
                                total: int, dry_run: bool = False):
    """Receive one short slice of a large backup and import it on the last slice.

    Proxies commonly cap request bodies at 1 MB and browser uploads can outlive a
    single request timeout.  The UI therefore slices the file; each request stays
    small while the server assembles the slices outside the database.
    """
    if total < 1 or total > MAX_WAKATIME_CHUNKS:
        raise HTTPException(400, f"total must be between 1 and {MAX_WAKATIME_CHUNKS}")
    if index < 0 or index >= total:
        raise HTTPException(400, "index must be smaller than total")
    directory = _upload_dir(upload_id)
    raw = await _upload_body(request, MAX_WAKATIME_CHUNK_BYTES)
    if index == 0:
        _cleanup_uploads()
    _create_upload_dir(directory)
    target = directory / f"{index:05d}.part"
    temporary = directory / f".{index:05d}.{uuid.uuid4().hex}.tmp"
    _write_private(temporary, raw)
    os.replace(temporary, target)

    if index < total - 1:
        return {"upload_id": upload_id, "complete": False,
                "received": index + 1, "total": total, "bytes": len(raw)}

    missing = [slot for slot in range(total)
               if not _part_exists(directory / f"{slot:05d}.part")]
    if missing:
        raise HTTPException(409, f"missing chunks: {missing[:10]}")
    size = sum((directory / f"{slot:05d}.part").stat().st_size
               for slot in range(total))
    if size > MAX_WAKATIME_UPLOAD_BYTES:
        shutil.rmtree(directory, ignore_errors=True)
        raise HTTPException(413, "backup is larger than 100 MB")
    data = b"".join((directory / f"{slot:05d}.part").read_bytes()
                    for slot in range(total))
    try:
        entries = _wakatime_entries(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    result = await _run(_import_wakatime, _store(request), entries, bool(dry_run))
    return {**result, "upload_id": upload_id, "complete": True, "chunks": total}


@router.post("/settings/backups/wakatime/recompute",
             dependencies=[Depends(Auth("admin", require_configured=True))])
async def recompute_wakatime_durations(request: Request, project_key: str | None = None):
    """Replace imported per-heartbeat defaults with gap-based coding time."""
    result = await _run(_store(request).recompute_heartbeat_durations, project_key)
    return result


# ---------------------------------------------------------------- WakaTime API
def _format_duration(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} hr{'s' if hours != 1 else ''} {minutes} min{'s' if minutes != 1 else ''}"
    if minutes:
        return f"{minutes} min{'s' if minutes != 1 else ''} {secs} sec{'s' if secs != 1 else ''}"
    return f"{secs} sec{'s' if secs != 1 else ''}"


def _ingest_heartbeats(store: TrackerStore, payload: Any) -> list[list[Any]]:
    rows = payload if isinstance(payload, list) else [payload]
    out: list[list[Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("heartbeat must be an object")
        copied = dict(row)
        if "time" in copied and "ts" not in copied:
            copied["ts"] = copied["time"]
        copied.setdefault("source", "wakatime")
        copied.setdefault("tool", copied.get("user_agent") or "wakatime")
        copied.setdefault("session", f"{copied.get('machine_name') or 'machine'}:"
                                     f"{copied.get('project') or 'project'}")
        hb_id = store.record_heartbeat(copied)
        out.append([hb_id, 201])
    return out


@waka.get("/users/current", dependencies=[Depends(Auth("read", "hook"))])
async def waka_user(request: Request):
    now = utcnow().isoformat()
    return {"data": {
        "id": "worktracker", "username": "worktracker",
        "email": "worktracker@localhost", "display_name": "Worktracker",
        "timezone": _settings(request).timezone, "is_email_public": False,
        "plan": "self-hosted", "created_at": now, "modified_at": now,
        "last_heartbeat_at": now, "last_plugin_name": "worktracker",
        "last_project": None,
    }}


# The official wakatime-cli (used by the VS Code extension) posts to
# /users/current/heartbeats[.bulk]; keep both spellings on the same handlers.
@waka.post("/heartbeats", dependencies=[Depends(Auth("editor", "hook"))])
@waka.post("/users/current/heartbeats", dependencies=[Depends(Auth("editor", "hook"))])
async def waka_heartbeats(request: Request):
    payload = await _json(request)
    try:
        responses = await _run(_ingest_heartbeats, _store(request), payload)
    except Exception as exc:
        raise _bad(exc) from exc
    return {"responses": responses, "data": {"id": responses[0][0] if responses else None}}


@waka.post("/heartbeats.bulk", dependencies=[Depends(Auth("editor", "hook"))])
@waka.post("/users/current/heartbeats.bulk", dependencies=[Depends(Auth("editor", "hook"))])
async def waka_heartbeats_bulk(request: Request):
    payload = await _json(request)
    if not isinstance(payload, list):
        raise HTTPException(400, "bulk heartbeats must be a JSON array")
    try:
        responses = await _run(_ingest_heartbeats, _store(request), payload)
    except Exception as exc:
        raise _bad(exc) from exc
    return {"responses": responses}


@waka.get("/users/current/status_bar/today", dependencies=[Depends(Auth("read", "hook"))])
async def waka_status_bar(request: Request):
    store = _store(request)
    summary = await _run(store.today_summary)
    rows = await _run(store.heartbeats, 1, None, 5000)
    projects: dict[str, float] = {}
    for row in rows:
        projects[row.get("project_key") or "(unassigned)"] = (
            projects.get(row.get("project_key") or "(unassigned)", 0.0)
            + float(row.get("duration_s") or 0))
    seconds = summary["active_s"]
    return {"data": {
        "grand_total": {"text": _format_duration(seconds), "total_seconds": seconds,
                        "hours": int(seconds // 3600), "minutes": int(seconds % 3600 // 60),
                        "digital": f"{int(seconds // 3600)}:{int(seconds % 3600 // 60):02d}"},
        "categories": [{"name": "Coding", "text": _format_duration(seconds),
                        "total_seconds": seconds}],
        "projects": [{"name": name, "text": _format_duration(value),
                      "total_seconds": value} for name, value in
                     sorted(projects.items(), key=lambda item: -item[1])],
        "languages": [], "editors": [], "operating_systems": [], "machines": [],
    }}


@waka.get("/users/current/summaries", dependencies=[Depends(Auth("read"))])
async def waka_summaries(request: Request, start: str | None = None,
                         end: str | None = None):
    store = _store(request)
    try:
        start_date = dt.date.fromisoformat(start or "") if start else \
            dt.datetime.now(_settings(request).tz).date()
        end_date = dt.date.fromisoformat(end or "") if end else start_date
    except ValueError as exc:
        raise HTTPException(400, "start/end must be YYYY-MM-DD") from exc
    span = max(1, (end_date - start_date).days + 1)
    cells = (await _run(store.calendar, span))["cells"]
    wanted = {start_date.isoformat(), end_date.isoformat()}
    data = [{
        "date": cell["date"],
        "grand_total": {"text": _format_duration(cell["active_s"]),
                        "total_seconds": cell["active_s"]},
        "projects": [], "languages": [], "editors": [], "machines": [],
        "categories": [{"name": "Coding", "text": _format_duration(cell["active_s"]),
                        "total_seconds": cell["active_s"]}],
        "range": {"date": cell["date"]},
    } for cell in cells if cell["date"] in wanted or span <= 31]
    return {"data": data}


@waka.get("/users/current/durations", dependencies=[Depends(Auth("read"))])
async def waka_durations(request: Request, date: str | None = None):
    store = _store(request)
    day = dt.date.fromisoformat(date) if date else \
        dt.datetime.now(_settings(request).tz).date()
    start = dt.datetime.combine(day, dt.time.min, tzinfo=_settings(request).tz)
    rows = await _run(store.heartbeats_between, start,
                      start + dt.timedelta(days=1))
    return {"data": [{
        "time": row["ts"], "duration": row["duration_s"],
        "project": row.get("project_key"), "branch": row.get("branch"),
        "category": row.get("category"), "entity": row.get("entity"),
        "type": "file",
    } for row in rows], "start": start.isoformat(), "end": (start + dt.timedelta(days=1)).isoformat()}


@waka.get("/projects", dependencies=[Depends(Auth("read"))])
async def waka_projects(request: Request):
    projects = await _run(_store(request).list_projects, 0)
    return {"data": [{"id": p["key"], "name": p["display_name"]} for p in projects]}


# Router control-plane routes live in their own module; mount them last so the
# existing tracker endpoints keep their exact paths and dependencies.
from .router_routes import router as router_admin_routes  # noqa: E402

router.include_router(router_admin_routes)
