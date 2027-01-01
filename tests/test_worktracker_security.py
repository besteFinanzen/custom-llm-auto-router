"""Unit tests for the tracker's fail-closed security helpers.

These do not need PostgreSQL: they exercise the redaction, metadata, catalog,
CSRF and share-projection helpers directly so regressions are cheap to catch.
"""
from __future__ import annotations

import asyncio
import logging
import stat
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from worktracker.api import (
    Auth,
    _AccessLogRedactor,
    _allow_open,
    _allowed_origins,
    _client_ip,
    _harden,
    _import_wakatime,
    _json,
    _origin_ok,
    _origin_tuple,
    _public_base_url,
    _query_auth_allowed,
    _redact_url,
    _safe_providers,
    _session_token,
    _set_session_cookie,
    _setup_token_value,
    _share_commit,
    _share_feature,
    _share_project,
    _token,
    _wakatime_csv,
)
from worktracker.config import Settings
from worktracker.store import (
    REDACTED,
    _clean_metadata,
    _clean_project_key,
    normalize_remote,
    redact_paths,
)

PATHS = ("/repo/demo", "https://user:pass@example.com/org/repo.git?token=leak")


def _request(*, settings: Settings, state_dir=None, method: str = "POST",
             origin: str | None = None, site: str | None = None,
             scheme: str = "https", host: str = "tracker.example",
             path: str = "/worktracker/api/projects",
             query: str = "", extra: dict[str, str] | None = None,
             client: tuple[str, int] = ("127.0.0.1", 1234)) -> Request:
    headers = [(b"host", host.encode())]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    if site is not None:
        headers.append((b"sec-fetch-site", site.encode()))
    for key, value in (extra or {}).items():
        headers.append((key.lower().encode(), value.encode()))
    app = SimpleNamespace(state=SimpleNamespace(wt_settings=settings,
                                                wt_state_dir=state_dir))
    scope = {
        "type": "http", "method": method, "scheme": scheme,
        "server": (host, 443 if scheme == "https" else 80),
        "path": path, "query_string": query.encode(),
        "headers": headers, "client": client, "app": app,
    }
    return Request(scope)


# --------------------------------------------------------------- redaction
def test_redact_paths_replaces_path_fields_recursively():
    payload = {
        "project_root": "/repo/demo",
        "nested": [{"root_path": "/srv/app", "session_directory": "/tmp/s",
                    "worktree": "/repo/wt", "repo_root": "/repo/demo",
                    "repo_remote": "https://user:pass@example.com/o/r.git",
                    "project_key": "path:/repo/demo", "safe": "kept"}],
        "aliases": [{"kind": "root", "value": "/repo/demo"},
                    {"kind": "remote", "value": "example.com/o/r"},
                    {"kind": "key", "value": "kept-key"},
                    {"kind": "key", "value": "path:/repo/demo"},
                    {"kind": "merged", "value": "path:/repo/old"}],
    }
    redacted = redact_paths(payload)
    for field in ("project_root",):
        assert redacted[field] == REDACTED
    nested = redacted["nested"][0]
    for field in ("root_path", "session_directory", "worktree", "repo_root",
                  "repo_remote"):
        assert nested[field] == REDACTED
    assert nested["project_key"] == "path:/repo/demo"
    assert nested["safe"] == "kept"
    assert redacted["aliases"][0]["value"] == REDACTED
    assert redacted["aliases"][1]["value"] == REDACTED
    assert redacted["aliases"][2]["value"] == "kept-key"
    assert redacted["aliases"][3]["value"] == "path:/repo/demo"
    assert redacted["aliases"][4]["value"] == "path:/repo/old"
    # ``path:`` strings are project keys, not filesystem paths.
    assert redact_paths("path:/home/me/repo") == "path:/home/me/repo"
    assert redact_paths("/home/me/repo") == REDACTED
    assert redact_paths("C:\\Users\\me") == REDACTED
    assert redact_paths("github.com/org/repo") == "github.com/org/repo"
    assert redact_paths(payload, False) == payload


@pytest.mark.parametrize("raw, expected", [
    ("https://user:pass@github.com/org/repo.git", "github.com/org/repo"),
    ("https://token@github.com/org/repo.git?token=leak#frag", "github.com/org/repo"),
    ("git@github.com:org/repo.git", "github.com/org/repo"),
    ("ssh://git@host.example:22/org/repo.git", "host.example/org/repo"),
    ("host.example/org/repo", "host.example/org/repo"),
    ("", None),
    (None, None),
])
def test_normalize_remote_strips_credentials(raw, expected):
    assert normalize_remote(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("https://user:pass@github.com/org/repo.git", "github.com/org/repo"),
    ("git@github.com:org/repo.git", "github.com/org/repo"),
    ("path:/repo/demo", "path:/repo/demo"),
    ("host/org/repo", "host/org/repo"),
])
def test_clean_project_key_only_touches_remotes(raw, expected):
    assert _clean_project_key(raw) == expected


def test_wakatime_csv_escapes_formula_cells():
    text = _wakatime_csv([{
        "id": "x", "project": "=HYPERLINK(\"https://evil\")",
        "branch": "+cmd", "entity": "@SUM(1)", "time": "2025-01-01T00:00:00Z",
    }])
    assert "'=HYPERLINK" in text
    assert "'+cmd" in text
    assert "'@SUM" in text


def test_clean_metadata_drops_secrets_and_caps_depth_and_size():
    cleaned = _clean_metadata({
        "authorization": "Bearer secret",
        "api_key": "sk-leak",
        "private_key": "-----BEGIN",
        "prompt": "do not store",
        "safe": "x" * 1000,
        "deep": {"a": {"b": {"c": {"d": "too deep"}}}},
    })
    rendered = repr(cleaned)
    for forbidden in ("secret", "sk-leak", "BEGIN", "do not store"):
        assert forbidden not in rendered
    assert len(cleaned["safe"]) == 500
    assert cleaned["deep"]["a"]["b"]["c"] is None


def test_upload_root_is_private_and_never_follows_planted_symlinks(tmp_path, monkeypatch):
    from fastapi import HTTPException

    import worktracker.api as api

    monkeypatch.setenv("ROUTER_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(api, "_UPLOAD_ROOT", None)
    root = api._upload_root()
    assert root == tmp_path / "niktrack-uploads"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700

    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    link = root / "00000.part"
    link.symlink_to(victim)
    with pytest.raises(OSError):
        api._write_private(link, b"overwrite")
    assert victim.read_text() == "keep"

    fake_dir = root / "pretend-dir"
    fake_dir.symlink_to(tmp_path)
    with pytest.raises(HTTPException) as excinfo:
        api._create_upload_dir(fake_dir)
    assert excinfo.value.status_code == 409


def test_require_https_forces_a_secure_host_cookie_behind_plain_http():
    settings = Settings(database_url="postgres://test", require_https=True)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(wt_settings=settings)),
        url=SimpleNamespace(scheme="http"), headers={})
    response = Response()
    _set_session_cookie(response, request, "tok", 60)  # type: ignore[arg-type]
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-niktrack_session=tok")
    assert "Secure" in cookie and "HttpOnly" in cookie


def test_json_body_streams_with_a_hard_byte_ceiling():
    from fastapi import HTTPException

    class Streamed:
        def __init__(self):
            self.headers: dict[str, str] = {}

        async def stream(self):
            yield b"a" * (3 * 1024 * 1024)
            yield b"b" * (2 * 1024 * 1024)

    async def consume():
        await _json(Streamed())  # type: ignore[arg-type]

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(consume())
    assert excinfo.value.status_code == 413


def test_wakatime_import_rejects_non_finite_duration_and_caps_errors():
    base = {"time": "2025-01-01T00:00:00Z", "project": "demo", "entity": "a.py"}
    for bad in (float("nan"), float("inf"), float("-inf")):
        result = _import_wakatime(None, [(1, {**base, "duration_s": bad})], True)
        assert result["valid"] == 0
        assert result["errors"][0]["error"].startswith("duration_s")

    rows = [(line, {**base, "duration_s": -1}) for line in range(1, 31)]
    result = _import_wakatime(None, rows, True)
    assert len(result["errors"]) == 20


def test_router_work_event_rejects_non_finite_duration():
    import tracker as router_tracker

    event = {"actor": "human", "ts": "2025-01-01T00:00:00Z"}
    # Validation runs before the store is touched, so a shell instance is enough.
    shell = object.__new__(router_tracker.PostgresUsage)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            shell.record_work_event({**event, "duration_s": bad})


def test_router_metadata_cleanup_matches_secret_policy():
    import tracker as router_tracker
    from worktracker.store import _clean_metadata as store_clean_metadata

    payload = {
        "authorization": "Bearer x", "api_key": "sk", "apikey": "sk2",
        "token": "t", "secret": "s", "password": "p", "cookie": "c",
        "credential": "cred", "private_key": "k", "prompt": "no", "safe": "ok",
        "cached_tokens": 12, "input_tokens": 3, "output_tokens": 4,
    }
    expected = {"safe": "ok", "cached_tokens": 12, "input_tokens": 3, "output_tokens": 4}
    assert router_tracker._clean_metadata(payload) == expected
    # The tracker store must apply the same policy so work events sent through
    # the gateway keep the operational token counts too.
    assert store_clean_metadata(payload) == expected


def test_redact_url_masks_only_secret_query_values():
    url = "https://tracker.example/share?token=abc&project_key=host/o/r&api_key=k"
    assert _redact_url(url) == (
        "https://tracker.example/share?token=redacted&project_key=host/o/r&api_key=redacted")
    assert _redact_url("https://tracker.example/plain") == "https://tracker.example/plain"


def test_access_log_filter_removes_query_secrets():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, "%s",
        ("GET /api/v1/x?api_key=leak HTTP/1.1",), None)
    assert _AccessLogRedactor().filter(record) is True
    assert "leak" not in str(record.args)


# ------------------------------------------------------------------ catalog
def test_safe_providers_returns_only_allowlisted_fields():
    raw = {
        "alpha": {
            "base_url": "https://api.alpha.example/v1",
            "api_key": "literal-secret",
            "api_key_env": "ALPHA_KEY",
            "headers": {"Authorization": "secret"},
            "balance": {"type": "none"},
            "unknown": "hidden",
        },
    }
    providers = _safe_providers(raw)
    assert len(providers) == 1
    provider = providers[0]
    assert set(provider) == {
        "id", "name", "base_url", "api_key_env", "has_key", "key_source",
        "enabled", "balance", "discovery", "models_url", "priority",
    }
    assert provider["id"] == "alpha"
    assert provider["key_source"] == "inline"
    assert "literal-secret" not in repr(provider)
    assert "secret" not in repr(provider["balance"])


# --------------------------------------------------------------------- auth
def test_hook_scope_does_not_imply_read():
    assert Auth("read")._allowed("hook") is False
    assert Auth("hook")._allowed("hook") is True
    assert Auth("read", "hook", "editor", "router")._allowed("hook") is True
    assert Auth("router")._allowed("admin") is True  # admin always wins
    assert Auth("editor")._allowed("read") is False


def test_csrf_requires_origin_or_fetch_metadata():
    settings = Settings(database_url="", public_url="https://tracker.example")
    same = _request(settings=settings, origin="https://tracker.example")
    assert _origin_ok(same) is True
    assert _origin_ok(_request(settings=settings, origin="https://evil.example")) is False
    assert _origin_ok(_request(settings=settings, site="same-origin")) is True
    assert _origin_ok(_request(settings=settings, site="cross-site")) is False
    assert _origin_ok(_request(settings=settings)) is False
    assert _origin_ok(_request(settings=settings, method="GET")) is True


def test_setup_token_file_must_not_be_group_or_world_readable(tmp_path):
    settings = Settings(database_url="")
    path = tmp_path / "setup_token"
    path.write_text("one-time", encoding="utf-8")
    path.chmod(0o600)
    request = _request(settings=settings, state_dir=tmp_path)
    assert _setup_token_value(request) == "one-time"
    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    assert _setup_token_value(request) == ""


def test_public_base_url_requires_public_url_or_allowed_host():
    unrestricted = Settings(database_url="")
    request = _request(settings=unrestricted, host="tracker.example")
    assert _public_base_url(request) is None

    allowed = Settings(database_url="", allowed_hosts="tracker.example")
    assert _public_base_url(_request(settings=allowed, host="tracker.example")) == (
        "https://tracker.example")
    assert _public_base_url(_request(settings=allowed, host="evil.example")) is None

    pinned = Settings(database_url="", public_url="https://public.example")
    assert _public_base_url(_request(settings=pinned, host="evil.example")) == (
        "https://public.example")


# -------------------------------------------------------------------- share
def test_share_project_projection_hides_paths_keys_and_aliases():
    project = {
        "project": {
            "key": "path:/repo/secret", "display_name": "Demo", "color": "#fff",
            "root_path": "/repo/secret", "repo_remote": "user:pass@example.com/o/r",
            "aliases": [{"kind": "root", "value": "/repo/secret"}],
        },
        "totals": {"requests": 1, "cost": 2.0},
        "commits": [{"sha": "c" * 40, "message": "hello", "branch": "main",
                     "committed_at": "2026-01-01T00:00:00Z", "ai": True,
                     "project_root": "/repo/secret", "repo_remote": "secret"}],
    }
    link = {"label": "demo", "created_at": "now", "expires_at": None}
    payload = _share_project(project, link)
    rendered = repr(payload)
    for forbidden in ("/repo/secret", "user:pass", "aliases", "project_root",
                      "repo_remote"):
        assert forbidden not in rendered
    assert payload["project"]["project"]["key"] == "shared"
    assert payload["project"]["totals"]["requests"] == 1
    assert payload["project"]["commits"][0]["sha"] == "c" * 40


def test_share_commit_allowlist_drops_unknown_columns():
    commit = {"sha": "a" * 40, "message": "m", "branch": "main",
              "committed_at": "t", "ai": False, "author_email": "a@example.com"}
    assert set(_share_commit(commit)) == {"sha", "message", "branch", "committed_at", "ai"}


# ---------------------------------------------------- credential extraction
def test_query_credentials_only_on_wakatime_prefix():
    settings = Settings(database_url="")
    assert _query_auth_allowed(_request(settings=settings, path="/api/v1/x")) is True
    assert _query_auth_allowed(_request(settings=settings, path="/wakatime")) is True
    assert _query_auth_allowed(
        _request(settings=settings, path="/worktracker/api/x")) is False


def test_token_prefers_headers_and_only_reads_query_on_wakatime():
    settings = Settings(database_url="")
    bearer = _request(settings=settings, extra={"authorization": "Bearer abc"})
    assert _token(bearer) == "abc"
    basic = _request(settings=settings, extra={"authorization": "Basic dXNlcjpwYXNz"})
    assert _token(basic) == "user"
    broken = _request(settings=settings, extra={"authorization": "Basic !!!"})
    assert _token(broken) == ""
    header = _request(settings=settings, extra={"x-api-key": "xyz"})
    assert _token(header) == "xyz"
    # Query credentials are ignored outside the WakaTime-compatible prefix.
    ignored = _request(settings=settings, query="api_key=leak",
                       path="/worktracker/api/x")
    assert _token(ignored) == ""
    allowed = _request(settings=settings, query="token=waka", path="/wakatime/x")
    assert _token(allowed) == "waka"


def test_session_token_reads_host_prefixed_cookie_first():
    settings = Settings(database_url="")
    both = _request(settings=settings, extra={
        "cookie": "__Host-niktrack_session=host; niktrack_session=plain"})
    assert _session_token(both) == "host"
    plain = _request(settings=settings, extra={"cookie": "niktrack_session=plain"})
    assert _session_token(plain) == "plain"
    assert _session_token(_request(settings=settings)) == ""


# --------------------------------------------------------------- CSRF edges
def test_origin_tuple_normalises_default_ports_and_rejects_junk():
    assert _origin_tuple("https://tracker.example") == ("https", "tracker.example", 443)
    assert _origin_tuple("http://tracker.example:8080") == ("http", "tracker.example", 8080)
    assert _origin_tuple("tracker.example") is None
    assert _origin_tuple("https://tracker.example:bad") is None


def test_allowed_origins_honours_forwarded_proto_and_public_url():
    settings = Settings(database_url="", public_url="https://public.example",
                        trusted_proxies="127.0.0.1/32")
    request = _request(settings=settings, host="tracker.example",
                       extra={"x-forwarded-proto": "https"})
    origins = _allowed_origins(request)
    assert ("https", "tracker.example", 443) in origins
    assert ("https", "public.example", 443) in origins


def test_client_ip_trusts_forwarded_header_only_from_trusted_proxy():
    settings = Settings(database_url="", trusted_proxies="127.0.0.1/32,10.0.0.0/8")
    assert _client_ip(_request(settings=settings, extra={
        "x-forwarded-for": "203.0.113.9, 10.0.0.1"})) == "203.0.113.9"
    assert _client_ip(_request(settings=settings, client=("198.51.100.2", 9))) == (
        "198.51.100.2")

    spoofed = Settings(database_url="")
    assert _client_ip(_request(settings=spoofed, extra={
        "x-forwarded-for": "203.0.113.9"})) == "127.0.0.1"
    proxy_only = Settings(database_url="", trusted_proxies="10.0.0.0/8")
    assert _client_ip(_request(settings=proxy_only, extra={
        "x-forwarded-for": "203.0.113.9"})) == "127.0.0.1"


def test_allow_open_requires_explicit_opt_in(monkeypatch):
    settings = Settings(database_url="")
    monkeypatch.delenv("TRACKER_ALLOW_OPEN", raising=False)
    assert _allow_open(settings) is False
    monkeypatch.setenv("TRACKER_ALLOW_OPEN", "1")
    assert _allow_open(settings) is True
    monkeypatch.setenv("TRACKER_ALLOW_OPEN", "0")
    assert _allow_open(Settings(database_url="", allow_open=True)) is True


def test_harden_sets_baseline_headers_without_overwriting():
    response = _harden(Response())
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"


# ------------------------------------------------------------------- sharing
def test_share_feature_is_an_allowlist():
    feature = {"name": "f", "color": "#fff", "totals": {"cost": 1.0},
               "weekly": [1], "monthly": [2], "branches": ["main"],
               "project_root": "/secret", "raw": "drop"}
    assert set(_share_feature(feature)) == {
        "name", "color", "totals", "weekly", "monthly", "branches"}


def test_access_log_filter_handles_mapping_args():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, "%(request)s",
        ({"request": "/x?token=leak"},), None)
    assert _AccessLogRedactor().filter(record) is True
    assert "leak" not in str(record.args)
