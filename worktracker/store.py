"""PostgreSQL storage for projects, heartbeats, commits, budgets and stats.

The store is synchronous on purpose (psycopg + a tiny RLock), matching the
existing router store.  FastAPI handlers call it through ``asyncio.to_thread``
so a slow query cannot block the event loop.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
import threading
import urllib.parse
import uuid
from collections.abc import Collection, Iterable, Mapping
from typing import Any

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import skills
from .config import Settings


class UsageConflict(Exception):
    """The usage event exists but is already attributed to a project."""


def require(row: dict | None) -> dict:
    """Narrow a lookup result for the type checker.

    Callers that index the result of a ``SELECT``/``RETURNING`` query have
    already established the row exists (typically by raising ``KeyError`` right
    before); this keeps both the SQL and the intent visible in the code.
    """
    assert row is not None
    return row

INITIAL_COMMIT_WINDOW = dt.timedelta(hours=24)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        parsed = value
    elif value is None:
        parsed = utcnow()
    elif isinstance(value, (int, float)) or (
            isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()):
        parsed = dt.datetime.fromtimestamp(float(value), dt.timezone.utc)
    else:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _iso(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    return value


#: Columns the per-request Usage/Requests tables render.  Kept in one place so
#: the assigned and unassigned lists return the exact same shape.
_USAGE_EVENT_COLUMNS = (
    "id, ts, session_id, project_id, branch, provider, model, kind, "
    "tokens_in, tokens_out, cost_usd, latency_ms, ttft_ms, outcome, device, tool, job")


def _usage_event_row(row: Mapping) -> dict:
    """Shape one raw usage row for the dashboard (id/timestamp/JSON types)."""
    tokens_in = int(row.get("tokens_in") or 0)
    tokens_out = int(row.get("tokens_out") or 0)
    cost = float(row.get("cost_usd") or 0)
    return {
        **row,
        "id": str(row.get("id")),
        "ts": _iso(row.get("ts")),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens": tokens_in + tokens_out,
        "cost_usd": cost,
        "cost": cost,
    }


def _clean_metadata(value: Any, depth: int = 0) -> Any:
    if depth > 3:
        return None
    if isinstance(value, Mapping):
        blocked = ("prompt", "response", "content", "message", "messages", "text",
                   "token", "secret", "password", "authorization", "api_key",
                   "apikey", "cookie", "credential", "private")
        # Token *counts* are operational data, not secrets: keep the known
        # usage keys even though their names contain "token".
        allowed = {"cached_tokens", "input_tokens", "output_tokens", "total_tokens",
                   "prompt_tokens", "completion_tokens", "reasoning_tokens"}
        out: dict[str, Any] = {}
        # Cap the number of keys as well as each value: metadata is operational
        # context, never a place to smuggle large or secret payloads.
        for key, item in list(value.items())[:50]:
            name = str(key)
            if name.lower() not in allowed and any(
                    word in name.lower() for word in blocked):
                continue
            out[name[:80]] = _clean_metadata(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_clean_metadata(v, depth + 1) for v in value[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value[:500] if isinstance(value, str) else value
    return str(value)[:500]


#: Fields that carry a local filesystem path or a git remote and must never be
#: exposed by the read APIs when ``TRACKER_REDACT_PATHS`` is enabled.
PATH_FIELDS = frozenset({
    "project_root", "root_path", "session_directory", "worktree",
    "repo_root", "repo_remote",
})
REDACTED = "[redacted]"
_ALIAS_PATH_KINDS = frozenset({"root", "remote"})


def redact_paths(value: Any, enabled: bool = True) -> Any:
    """Recursively replace local paths/remotes with a constant placeholder.

    ``path:/...`` values are stable project identifiers, so they are kept even
    though they encode a local path; otherwise every local project would appear
    under the same ``[redacted]`` key.  Share links use a strict allowlist
    instead, but the authenticated read APIs can return project and usage rows
    directly.  Keeping the redaction here (in the store) covers both the
    standalone tracker app and the embedded router.
    """
    if not enabled:
        return value
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name in PATH_FIELDS and item not in (None, ""):
                out[key] = REDACTED
            elif name == "aliases" and isinstance(item, list):
                out[key] = [_redact_alias(alias) for alias in item]
            else:
                out[key] = redact_paths(item, enabled)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_paths(item, enabled) for item in value]
    if isinstance(value, str) and enabled:
        # ``path:/...`` strings are project keys (stable identifiers), not
        # filesystem paths. Keeping them intact prevents every local project
        # from collapsing into the same redacted key.
        if value.startswith(("/", "~/")):
            return REDACTED
        if len(value) > 2 and value[1] == ":" and value[2] in ("\\", "/"):
            return REDACTED
    return value


def _redact_alias(alias: Any) -> Any:
    if (isinstance(alias, Mapping) and str(alias.get("kind")) in _ALIAS_PATH_KINDS
            and alias.get("value") not in (None, "")):
        return {**alias, "value": REDACTED}
    if isinstance(alias, str):
        # ``project_registry`` already redacts root/remote-kind aliases;
        # key/merged aliases remain identifiers (including ``path:/...`` keys).
        if alias.startswith(("/", "~/")):
            return REDACTED
        if len(alias) > 2 and alias[1] == ":" and alias[2] in ("\\", "/"):
            return REDACTED
        return alias
    return redact_paths(alias, True)


def normalize_remote(remote: str | None) -> str | None:
    """Normalise a git remote for stable project identity.

    Userinfo, query strings and fragments are discarded so a credential embedded
    in a remote can never reach storage, the API or a share link.
    """
    if not remote:
        return None
    raw = remote.strip().split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path
    else:
        # scp-like: git@github.com:org/repo.git
        host_path = raw.rsplit("@", 1)[-1]
        if ":" in host_path:
            host, path = host_path.split(":", 1)
        else:
            host, path = "", host_path
        host = host.lower()
    path = "/" + path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{host}{path}" if host else path.strip("/")


def _remote_shorthand(value: str) -> bool:
    """True for ``git@host:org/repo`` style remotes (not ``path:/...`` keys)."""
    head = value.split("/", 1)[0]
    return "@" in head and ":" in head


def _clean_project_key(value: str) -> str:
    """Strip credentials from a project key that is actually a git remote."""
    key = value.strip()
    if "://" in key or _remote_shorthand(key):
        return normalize_remote(key) or key
    return key


def _slug(value: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in value)
    return "-".join(part for part in cleaned.split("-") if part)[:80] or "project"


FEATURE_PREFIXES = ("feature/", "feat/", "bugfix/", "fix/", "chore/", "refactor/",
                    "perf/", "docs/", "test/", "ci/")


def feature_slug(branch: str) -> str:
    """Derive a stable feature slug from a branch name.

    ``feat/checkout-v2`` -> ``checkout-v2``; ``main`` -> ``main``.
    """
    name = branch.strip()
    for prefix in FEATURE_PREFIXES:
        if name.lower().startswith(prefix):
            name = name[len(prefix):]
            break
    # keep the first meaningful path segment, e.g. feat/checkout/v2 -> checkout
    name = name.split("/", 1)[0] if "/" in name and not name.startswith("path:") else name
    return _slug(name)


def feature_name(branch: str) -> str:
    """Human label for an auto-suggested feature."""
    name = branch.strip()
    for prefix in FEATURE_PREFIXES:
        if name.lower().startswith(prefix):
            name = name[len(prefix):]
            break
    name = name.split("/", 1)[0] if "/" in name else name
    words = name.replace("_", "-").split("-")
    return " ".join(word for word in words if word).title()[:80] or branch[:80]


def _merge_intervals(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    ordered = sorted((a, b) for a, b in intervals if b > a)
    out: list[tuple[float, float]] = []
    for start, end in ordered:
        if not out or start > out[-1][1]:
            out.append((start, end))
        else:
            out[-1] = (out[-1][0], max(out[-1][1], end))
    return out


def _union_length(intervals: Iterable[tuple[float, float]]) -> float:
    return sum(end - start for start, end in _merge_intervals(intervals))


def _intersection_length(left: list[tuple[float, float]],
                         right: list[tuple[float, float]]) -> float:
    total = 0.0
    i = j = 0
    while i < len(left) and j < len(right):
        start = max(left[i][0], right[j][0])
        end = min(left[i][1], right[j][1])
        if end > start:
            total += end - start
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return total


class TrackerStore:
    def __init__(self, url: str, settings: Settings | None = None):
        if not url:
            raise ValueError("TRACKER_DATABASE_URL / DATABASE_URL is empty")
        self.url = url
        self.settings = settings or Settings.from_env()
        self._lock = threading.RLock()
        self._conn = psycopg.connect(url, connect_timeout=8, autocommit=True,
                                     row_factory=dict_row)
        self._init_schema()
        self.sync_projects_from_usage()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _redact(self, value: Any) -> Any:
        """Apply ``TRACKER_REDACT_PATHS`` to a read result."""
        return redact_paths(value, self.settings.redact_paths)

    # ------------------------------------------------------------------ schema
    def _init_schema(self) -> None:
        statements = [
            """CREATE TABLE IF NOT EXISTS usage_events (
                   id uuid PRIMARY KEY,
                   ts timestamptz NOT NULL,
                   day date NOT NULL,
                   session_id text,
                   project_id text,
                   project_root text,
                   worktree text,
                   kind text NOT NULL DEFAULT 'primary',
                   requested_preset text,
                   preset text,
                   provider text NOT NULL,
                   model text,
                   tokens_in bigint NOT NULL DEFAULT 0,
                   tokens_out bigint NOT NULL DEFAULT 0,
                   cost_usd numeric(20,10) NOT NULL DEFAULT 0,
                   estimated boolean NOT NULL DEFAULT false,
                   latency_ms integer,
                   stream boolean NOT NULL DEFAULT false)""",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS branch text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS session_directory text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS device text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS tool text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS tool_version text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS job text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS agent text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS git_head text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS git_snapshot_id text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS repo_remote text",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS ttft_ms integer",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS outcome text NOT NULL DEFAULT 'success'",
            "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS metadata jsonb NOT NULL DEFAULT '{}'::jsonb",
            "CREATE INDEX IF NOT EXISTS usage_events_project_ts_idx ON usage_events (project_id, ts)",
            "CREATE INDEX IF NOT EXISTS usage_events_branch_ts_idx ON usage_events (branch, ts)",
            "CREATE INDEX IF NOT EXISTS usage_events_device_ts_idx ON usage_events (device, ts)",
            """CREATE TABLE IF NOT EXISTS tracker_projects (
                   key text PRIMARY KEY,
                   display_name text NOT NULL,
                   repo_remote text,
                   root_path text,
                   color text,
                   archived boolean NOT NULL DEFAULT false,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   updated_at timestamptz NOT NULL DEFAULT now())""",
            """CREATE TABLE IF NOT EXISTS tracker_project_aliases (
                   id bigserial PRIMARY KEY,
                   project_key text NOT NULL REFERENCES tracker_projects(key) ON DELETE CASCADE,
                   kind text NOT NULL,
                   value text NOT NULL,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   UNIQUE (kind, value))""",
            "CREATE INDEX IF NOT EXISTS tracker_alias_project_idx ON tracker_project_aliases (project_key)",
            """CREATE TABLE IF NOT EXISTS tracker_heartbeats (
                   id text PRIMARY KEY,
                   ts timestamptz NOT NULL,
                   day date NOT NULL,
                   session_id text,
                   project_key text,
                   branch text,
                   device text,
                   tool text,
                   editor text,
                   entity text,
                   language text,
                   category text,
                   is_write boolean NOT NULL DEFAULT false,
                   source text NOT NULL DEFAULT 'wakatime',
                   duration_s double precision NOT NULL DEFAULT 0,
                   metadata jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            "CREATE INDEX IF NOT EXISTS tracker_heartbeats_day_idx ON tracker_heartbeats (day)",
            "CREATE INDEX IF NOT EXISTS tracker_heartbeats_project_day_idx ON tracker_heartbeats (project_key, day)",
            "CREATE INDEX IF NOT EXISTS tracker_heartbeats_project_ts_idx ON tracker_heartbeats (project_key, ts)",
            """CREATE TABLE IF NOT EXISTS tracker_git_snapshots (
                   id text PRIMARY KEY,
                   ts timestamptz NOT NULL,
                   session_id text,
                   project_key text,
                   repo_root text,
                   branch text,
                   head text,
                   dirty boolean NOT NULL DEFAULT false,
                   status text,
                   files jsonb NOT NULL DEFAULT '[]'::jsonb,
                   diffstat jsonb NOT NULL DEFAULT '{}'::jsonb,
                   device text,
                   tool text,
                   metadata jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            "CREATE INDEX IF NOT EXISTS tracker_snapshots_project_ts_idx ON tracker_git_snapshots (project_key, ts)",
            """CREATE TABLE IF NOT EXISTS tracker_tool_events (
                   id text PRIMARY KEY,
                   ts timestamptz NOT NULL,
                   session_id text,
                   project_key text,
                   branch text,
                   device text,
                   tool text,
                   tool_name text,
                   files jsonb NOT NULL DEFAULT '[]'::jsonb,
                   metadata jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            "CREATE INDEX IF NOT EXISTS tracker_tool_events_project_ts_idx ON tracker_tool_events (project_key, ts)",
            """CREATE TABLE IF NOT EXISTS tracker_commits (
                   id bigserial PRIMARY KEY,
                   project_key text NOT NULL,
                   sha text NOT NULL,
                   branch text,
                   parents jsonb NOT NULL DEFAULT '[]'::jsonb,
                   author_name text,
                   author_email text,
                   committed_at timestamptz NOT NULL,
                   subject text,
                   body text,
                   files jsonb NOT NULL DEFAULT '[]'::jsonb,
                   additions integer NOT NULL DEFAULT 0,
                   deletions integer NOT NULL DEFAULT 0,
                   source text NOT NULL DEFAULT 'hook',
                   observed_at timestamptz NOT NULL DEFAULT now(),
                   UNIQUE (project_key, sha))""",
            "CREATE INDEX IF NOT EXISTS tracker_commits_project_time_idx ON tracker_commits (project_key, committed_at DESC)",
            """CREATE TABLE IF NOT EXISTS tracker_commit_files (
                   id bigserial PRIMARY KEY,
                   commit_id bigint NOT NULL REFERENCES tracker_commits(id) ON DELETE CASCADE,
                   path text NOT NULL,
                   status text,
                   additions integer NOT NULL DEFAULT 0,
                   deletions integer NOT NULL DEFAULT 0,
                   is_binary boolean NOT NULL DEFAULT false)""",
            """CREATE TABLE IF NOT EXISTS tracker_commit_usage (
                   id bigserial PRIMARY KEY,
                   commit_id bigint NOT NULL REFERENCES tracker_commits(id) ON DELETE CASCADE,
                   usage_event_id uuid NOT NULL REFERENCES usage_events(id) ON DELETE CASCADE,
                   kind text NOT NULL DEFAULT 'primary',
                   attribution text NOT NULL DEFAULT 'time_window',
                   weight double precision NOT NULL DEFAULT 1.0,
                   UNIQUE (commit_id, usage_event_id))""",
            "CREATE INDEX IF NOT EXISTS tracker_commit_usage_event_idx ON tracker_commit_usage (usage_event_id)",
            "ALTER TABLE tracker_commit_usage ADD COLUMN IF NOT EXISTS confidence double precision NOT NULL DEFAULT 1.0",
            "ALTER TABLE tracker_commit_usage ADD COLUMN IF NOT EXISTS evidence jsonb NOT NULL DEFAULT '{}'::jsonb",
            """CREATE TABLE IF NOT EXISTS tracker_budgets (
                   id text PRIMARY KEY,
                   project_key text NOT NULL,
                   branch text,
                   metric text NOT NULL DEFAULT 'cost_usd',
                   period text NOT NULL DEFAULT 'monthly',
                   limit_value numeric(20,10) NOT NULL,
                   warn_pct integer NOT NULL DEFAULT 80,
                   hard_block boolean NOT NULL DEFAULT true,
                   starts_at timestamptz,
                   ends_at timestamptz,
                   enabled boolean NOT NULL DEFAULT true,
                   created_at timestamptz NOT NULL DEFAULT now())""",
            "CREATE INDEX IF NOT EXISTS tracker_budgets_project_idx ON tracker_budgets (project_key, enabled)",
            """CREATE TABLE IF NOT EXISTS tracker_presence (
                   id text PRIMARY KEY,
                   session_id text,
                   project_key text,
                   branch text,
                   device text,
                   tool text,
                   editor text,
                   file text,
                   model text,
                   status text NOT NULL DEFAULT 'active',
                   last_seen timestamptz NOT NULL DEFAULT now(),
                   metadata jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            "CREATE INDEX IF NOT EXISTS tracker_presence_seen_idx ON tracker_presence (last_seen DESC)",
            """CREATE TABLE IF NOT EXISTS tracker_job_profiles (
                   name text PRIMARY KEY,
                   base_preset text NOT NULL,
                   min_scores jsonb NOT NULL DEFAULT '{}'::jsonb,
                   weights jsonb NOT NULL DEFAULT '{}'::jsonb,
                   min_context integer,
                   max_cost numeric(20,10),
                   require_tools boolean,
                   max_latency_p95_ms integer,
                   min_success_rate double precision,
                   on_no_match text NOT NULL DEFAULT 'error',
                   enabled boolean NOT NULL DEFAULT true,
                   updated_at timestamptz NOT NULL DEFAULT now())""",
            """CREATE TABLE IF NOT EXISTS tracker_rejected_requests (
                   id bigserial PRIMARY KEY,
                   ts timestamptz NOT NULL DEFAULT now(),
                   session_id text,
                   project_key text,
                   missing jsonb NOT NULL DEFAULT '[]'::jsonb,
                   path text,
                   user_agent text)""",
            """CREATE TABLE IF NOT EXISTS tracker_refresh_runs (
                   id bigserial PRIMARY KEY,
                   source text NOT NULL,
                   started_at timestamptz NOT NULL DEFAULT now(),
                   finished_at timestamptz,
                   status text NOT NULL DEFAULT 'running',
                   counts jsonb NOT NULL DEFAULT '{}'::jsonb,
                   error text)""",
            """CREATE TABLE IF NOT EXISTS tracker_settings (
                   key text PRIMARY KEY,
                   value jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            """CREATE TABLE IF NOT EXISTS router_settings_overrides (
                   id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                   sections jsonb NOT NULL DEFAULT '{}'::jsonb,
                   base_digest text NOT NULL DEFAULT '',
                   updated_at timestamptz NOT NULL DEFAULT now())""",
            """CREATE TABLE IF NOT EXISTS router_model_stats (
                   id bigserial PRIMARY KEY,
                   ts timestamptz NOT NULL DEFAULT now(),
                   provider text,
                   model text NOT NULL,
                   success boolean NOT NULL,
                   latency_ms integer,
                   ttft_ms integer,
                   error text)""",
            "ALTER TABLE router_model_stats ADD COLUMN IF NOT EXISTS status integer",
            "CREATE INDEX IF NOT EXISTS router_model_stats_model_ts_idx ON router_model_stats (model, ts DESC)",
            "CREATE INDEX IF NOT EXISTS router_model_stats_ts_idx ON router_model_stats (ts DESC)",
            """CREATE TABLE IF NOT EXISTS skills (
                   id text PRIMARY KEY,
                   display_name text NOT NULL DEFAULT '',
                   description text NOT NULL DEFAULT '',
                   status text NOT NULL DEFAULT 'draft',
                   active_version text,
                   bootstrap boolean NOT NULL DEFAULT false,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   updated_at timestamptz NOT NULL DEFAULT now(),
                   created_by text)""",
            """CREATE TABLE IF NOT EXISTS skill_versions (
                   skill_id text NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
                   version text NOT NULL,
                   status text NOT NULL DEFAULT 'pending',
                   scan_status text NOT NULL DEFAULT 'pending',
                   scan_report jsonb NOT NULL DEFAULT '{}'::jsonb,
                   scan_engine text,
                   scan_error text,
                   file_count integer NOT NULL DEFAULT 0,
                   size_bytes bigint NOT NULL DEFAULT 0,
                   meta jsonb NOT NULL DEFAULT '{}'::jsonb,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   created_by text,
                   PRIMARY KEY (skill_id, version))""",
            "CREATE INDEX IF NOT EXISTS skill_versions_skill_created_idx "
            "ON skill_versions (skill_id, created_at DESC)",
            """CREATE TABLE IF NOT EXISTS skill_files (
                   skill_id text NOT NULL,
                   version text NOT NULL,
                   path text NOT NULL,
                   content text NOT NULL,
                   sha256 text NOT NULL,
                   size_bytes integer NOT NULL DEFAULT 0,
                   PRIMARY KEY (skill_id, version, path),
                   FOREIGN KEY (skill_id, version)
                     REFERENCES skill_versions(skill_id, version) ON DELETE CASCADE)""",
            """CREATE TABLE IF NOT EXISTS skill_audit (
                   id bigserial PRIMARY KEY,
                   ts timestamptz NOT NULL DEFAULT now(),
                   actor text,
                   action text NOT NULL,
                   skill_id text,
                   version text,
                   detail jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            "CREATE INDEX IF NOT EXISTS skill_audit_skill_ts_idx "
            "ON skill_audit (skill_id, ts DESC)",
            """CREATE TABLE IF NOT EXISTS skill_catalog_tokens (
                   id uuid PRIMARY KEY,
                   label text NOT NULL DEFAULT '',
                   token_hash text NOT NULL UNIQUE,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   created_by text,
                   last_used_at timestamptz,
                   revoked_at timestamptz)""",
            "CREATE INDEX IF NOT EXISTS skill_catalog_tokens_revoked_idx "
            "ON skill_catalog_tokens (revoked_at)",
            """CREATE TABLE IF NOT EXISTS tracker_api_keys (
                   id uuid PRIMARY KEY,
                   name text NOT NULL,
                   prefix text NOT NULL UNIQUE,
                   key_hash text NOT NULL UNIQUE,
                   scope text NOT NULL,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   created_by text,
                   last_used_at timestamptz,
                   expires_at timestamptz,
                   revoked_at timestamptz)""",
            "CREATE INDEX IF NOT EXISTS tracker_api_keys_scope_idx ON tracker_api_keys (scope, revoked_at)",
            "CREATE INDEX IF NOT EXISTS usage_events_ts_idx ON usage_events (ts DESC)",
            "CREATE INDEX IF NOT EXISTS usage_events_model_ts_idx ON usage_events (model, ts)",
            "CREATE INDEX IF NOT EXISTS usage_events_session_idx ON usage_events (session_id)",
            """CREATE TABLE IF NOT EXISTS tracker_owner (
                   id integer PRIMARY KEY CHECK (id = 1),
                   password_hash text NOT NULL,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   updated_at timestamptz NOT NULL DEFAULT now())""",
            """CREATE TABLE IF NOT EXISTS tracker_web_sessions (
                   id uuid PRIMARY KEY,
                   token_hash text NOT NULL UNIQUE,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   last_seen_at timestamptz NOT NULL DEFAULT now(),
                   expires_at timestamptz NOT NULL,
                   user_agent text,
                   ip text)""",
            "CREATE INDEX IF NOT EXISTS tracker_web_sessions_expiry_idx ON tracker_web_sessions (expires_at)",
            """CREATE TABLE IF NOT EXISTS tracker_passkeys (
                   id uuid PRIMARY KEY,
                   credential_id text NOT NULL UNIQUE,
                   public_key text NOT NULL,
                   sign_count bigint NOT NULL DEFAULT 0,
                   aaguid text,
                   fmt text,
                   label text,
                   transports text,
                   device_type text,
                   backed_up boolean NOT NULL DEFAULT false,
                   user_verified boolean NOT NULL DEFAULT false,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   last_used_at timestamptz,
                   ip text,
                   user_agent text)""",
            "CREATE INDEX IF NOT EXISTS tracker_passkeys_created_idx "
            "ON tracker_passkeys (created_at)",
            """CREATE TABLE IF NOT EXISTS tracker_passkey_challenges (
                   id uuid PRIMARY KEY,
                   challenge text NOT NULL,
                   kind text NOT NULL,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   expires_at timestamptz NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS tracker_passkey_challenges_expiry_idx "
            "ON tracker_passkey_challenges (expires_at)",
            """CREATE TABLE IF NOT EXISTS tracker_features (
                   id uuid PRIMARY KEY,
                   project_key text NOT NULL,
                   name text NOT NULL,
                   slug text NOT NULL,
                   color text,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   archived_at timestamptz,
                   UNIQUE (project_key, slug))""",
            """CREATE TABLE IF NOT EXISTS tracker_feature_links (
                   id uuid PRIMARY KEY,
                   feature_id uuid NOT NULL REFERENCES tracker_features(id) ON DELETE CASCADE,
                   kind text NOT NULL,
                   value text NOT NULL,
                   source text NOT NULL DEFAULT 'manual',
                   created_at timestamptz NOT NULL DEFAULT now(),
                   UNIQUE (feature_id, kind, value))""",
            "CREATE INDEX IF NOT EXISTS tracker_feature_links_lookup_idx "
            "ON tracker_feature_links (kind, value)",
            """CREATE TABLE IF NOT EXISTS tracker_share_links (
                   id uuid PRIMARY KEY,
                   project_key text NOT NULL,
                   token_hash text NOT NULL UNIQUE,
                   prefix text NOT NULL,
                   label text,
                   created_at timestamptz NOT NULL DEFAULT now(),
                   expires_at timestamptz,
                   revoked_at timestamptz,
                   last_viewed_at timestamptz)""",
            "CREATE INDEX IF NOT EXISTS tracker_share_links_project_idx "
            "ON tracker_share_links (project_key, revoked_at)",
            """CREATE TABLE IF NOT EXISTS tracker_alert_log (
                   id bigserial PRIMARY KEY,
                   ts timestamptz NOT NULL DEFAULT now(),
                   kind text NOT NULL,
                   dedupe_key text NOT NULL,
                   channel text NOT NULL DEFAULT 'email',
                   status text NOT NULL DEFAULT 'sent',
                   detail jsonb NOT NULL DEFAULT '{}'::jsonb)""",
            "CREATE INDEX IF NOT EXISTS tracker_alert_log_dedupe_idx "
            "ON tracker_alert_log (dedupe_key, ts DESC)",
            "ALTER TABLE tracker_budgets ADD COLUMN IF NOT EXISTS feature_id uuid",
            """CREATE TABLE IF NOT EXISTS tracker_pr_review_configs (
                   project_key        text PRIMARY KEY
                                      REFERENCES tracker_projects(key) ON DELETE CASCADE,
                   enabled            boolean NOT NULL DEFAULT false,
                   repo_remote        text NOT NULL UNIQUE,
                   trigger_actions    jsonb NOT NULL DEFAULT
                                      '["opened","reopened","synchronize","ready_for_review"]'::jsonb,
                   base_branches      jsonb NOT NULL DEFAULT '[]'::jsonb,
                   selection_kind     text NOT NULL DEFAULT 'job'
                                      CHECK (selection_kind IN ('model', 'job')),
                   model              text,
                   job_profile        text,
                   github_token_enc   jsonb,
                   webhook_secret_enc jsonb,
                   created_at         timestamptz NOT NULL DEFAULT now(),
                   updated_at         timestamptz NOT NULL DEFAULT now(),
                   CHECK (
                       (selection_kind = 'model' AND model IS NOT NULL AND job_profile IS NULL)
                       OR
                       (selection_kind = 'job' AND job_profile IS NOT NULL AND model IS NULL)
                   ))""",
            """CREATE UNIQUE INDEX IF NOT EXISTS tracker_pr_review_configs_repo_lower_idx
                   ON tracker_pr_review_configs (lower(repo_remote))""",
            """CREATE TABLE IF NOT EXISTS tracker_pr_review_jobs (
                   id                uuid PRIMARY KEY,
                   project_key       text NOT NULL
                                     REFERENCES tracker_projects(key) ON DELETE CASCADE,
                   repo_remote       text NOT NULL,
                   pr_number         integer NOT NULL CHECK (pr_number > 0),
                   head_sha          text NOT NULL CHECK (char_length(head_sha) BETWEEN 7 AND 64),
                   base_ref          text,
                   head_ref          text,
                   trigger_action    text NOT NULL,
                   delivery_id       text NOT NULL,
                   status            text NOT NULL DEFAULT 'queued'
                                     CHECK (status IN ('queued','running','succeeded','failed','skipped','superseded')),
                   attempts          integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                   max_attempts      integer NOT NULL DEFAULT 3,
                   available_at      timestamptz NOT NULL DEFAULT now(),
                   lease_expires_at  timestamptz,
                   locked_at         timestamptz,
                   worker_id         text,
                   started_at        timestamptz,
                   finished_at       timestamptz,
                   model             text,
                   job_profile       text,
                   served_model      text,
                   tokens_in         bigint,
                   tokens_out        bigint,
                   cost_usd          numeric(20,10),
                   github_review_id  bigint,
                   error_code        text,
                   error             text,
                   created_at        timestamptz NOT NULL DEFAULT now(),
                   updated_at        timestamptz NOT NULL DEFAULT now(),
                   UNIQUE (delivery_id),
                   UNIQUE (repo_remote, pr_number, head_sha)
               )""",
            """CREATE INDEX IF NOT EXISTS tracker_pr_review_jobs_queue_idx
                   ON tracker_pr_review_jobs (available_at, created_at) WHERE status = 'queued'""",
            """CREATE INDEX IF NOT EXISTS tracker_pr_review_jobs_stale_idx
                   ON tracker_pr_review_jobs (lease_expires_at) WHERE status = 'running'""",
            """CREATE INDEX IF NOT EXISTS tracker_pr_review_jobs_pr_idx
                   ON tracker_pr_review_jobs (repo_remote, pr_number, created_at DESC)""",
        ]
        with self._lock:
            for statement in statements:
                self._conn.execute(statement)

    # ------------------------------------------------------------------ helpers
    def _fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    def _fetchone(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _execute(self, sql: str, params: Iterable[Any] = ()) -> None:
        with self._lock:
            self._conn.execute(sql, tuple(params))

    def _execute_count(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).rowcount

    def _scope(self, days: int, project_key: str | None = None,
               column: str = "day", project_column: str = "project_id") -> tuple[str, list[Any]]:
        where: list[str] = []
        params: list[Any] = []
        if days > 0:
            where.append(f"{column} >= %s")
            params.append(dt.datetime.now(self.settings.tz).date() - dt.timedelta(days=days - 1))
        if project_key:
            where.append(f"{project_column} = %s")
            params.append(project_key)
        return ((" WHERE " + " AND ".join(where)) if where else ""), params

    # ------------------------------------------------------------------ projects
    def sync_projects_from_usage(self) -> int:
        """Create a project row for every legacy usage project id."""
        rows = self._fetchall(
            "SELECT DISTINCT project_id, project_root FROM usage_events "
            "WHERE project_id IS NOT NULL")
        count = 0
        for row in rows:
            self.resolve_project(row["project_id"], root=row.get("project_root"))
            count += 1
        return count

    def resolve_project(self, key: str | None, root: str | None = None,
                        remote: str | None = None, display_name: str | None = None,
                        color: str | None = None) -> dict:
        remote_norm = normalize_remote(remote)
        if not key:
            key = remote_norm or (f"path:{root}" if root else "(unassigned)")
        key = _clean_project_key(key)[:512]
        with self._lock:
            alias = self._conn.execute(
                "SELECT project_key FROM tracker_project_aliases WHERE value = %s "
                "ORDER BY CASE kind WHEN 'key' THEN 0 WHEN 'remote' THEN 1 ELSE 2 END LIMIT 1",
                (key,)).fetchone()
            if alias:
                row = self._conn.execute("SELECT * FROM tracker_projects WHERE key = %s",
                                         (alias["project_key"],)).fetchone()
                if row:
                    return require(self._conn.execute(
                        "SELECT * FROM tracker_projects WHERE key = %s",
                        (alias["project_key"],)).fetchone())
            if root:
                # Same checkout reported under another key (e.g. a session
                # started from a subdirectory) adopts the existing project.
                alias = self._conn.execute(
                    "SELECT project_key FROM tracker_project_aliases "
                    "WHERE kind = 'root' AND value = %s LIMIT 1", (root,)).fetchone()
                if alias:
                    row = self._conn.execute(
                        "SELECT * FROM tracker_projects WHERE key = %s",
                        (alias["project_key"],)).fetchone()
                    if row:
                        self._conn.execute(
                            """INSERT INTO tracker_project_aliases (project_key, kind, value)
                               VALUES (%s, 'key', %s) ON CONFLICT (kind, value) DO NOTHING""",
                            (row["key"], key))
                        return require(row)
            if remote_norm:
                alias = self._conn.execute(
                    "SELECT project_key FROM tracker_project_aliases WHERE value = %s LIMIT 1",
                    (remote_norm,)).fetchone()
                if alias:
                    return require(self._conn.execute(
                        "SELECT * FROM tracker_projects WHERE key = %s",
                        (alias["project_key"],)).fetchone())
            if key == REDACTED:
                raise ValueError("project key '[redacted]' is reserved")
            if redact_paths(key, True) == REDACTED:
                raise ValueError(
                    "project key would be hidden by path redaction; "
                    "use a stable key such as path:/abs/path")
            name = display_name or (key.rsplit("/", 1)[-1] if "/" in key else key)
            if key.startswith("path:") or not name:
                name = (root or key).rstrip("/").rsplit("/", 1)[-1] or "project"
            row = self._conn.execute(
                """INSERT INTO tracker_projects (key, display_name, repo_remote, root_path, color)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (key) DO UPDATE SET
                     repo_remote = COALESCE(tracker_projects.repo_remote, EXCLUDED.repo_remote),
                     root_path = COALESCE(tracker_projects.root_path, EXCLUDED.root_path),
                     updated_at = now()
                   RETURNING *""",
                (key, name[:200], remote_norm, root, color)).fetchone()
            assert row is not None  # RETURNING always yields the upserted row
            for kind, value in (("key", key), ("root", root), ("remote", remote_norm)):
                if value:
                    self._conn.execute(
                        """INSERT INTO tracker_project_aliases (project_key, kind, value)
                           VALUES (%s, %s, %s) ON CONFLICT (kind, value) DO NOTHING""",
                        (row["key"], kind, value))
            return row

    def get_project(self, key: str) -> dict | None:
        return self._fetchone("SELECT * FROM tracker_projects WHERE key = %s", (key,))  # Optional

    def lookup_project(self, key: str) -> dict | None:
        """Read-only alias-aware project lookup (never inserts)."""
        row = self._fetchone("SELECT * FROM tracker_projects WHERE key = %s", (key,))
        if row:
            return row
        alias = self._fetchone(
            "SELECT project_key FROM tracker_project_aliases WHERE value = %s LIMIT 1", (key,))
        if not alias:
            return None
        return self._fetchone("SELECT * FROM tracker_projects WHERE key = %s",
                              (alias["project_key"],))

    def project_aliases(self, key: str) -> list[dict]:
        rows = self._fetchall(
            "SELECT id, kind, value, created_at FROM tracker_project_aliases "
            "WHERE project_key = %s ORDER BY kind, value", (key,))
        if not self.settings.redact_paths:
            return rows
        return [_redact_alias(row) for row in rows]

    def create_api_key(self, name: str, scope: str, created_by: str,
                       expires_at: dt.datetime | None = None) -> tuple[str, str]:
        """Create a new API key and return ``(full_key, key_id)``.

        The full key is only returned here; only its SHA-256 hash and a
        display prefix are stored.  The full key is shown to the UI once.
        """
        key_id = str(uuid.uuid4())
        prefix = secrets.token_hex(4)   # 8 hex chars
        secret = secrets.token_urlsafe(32)   # 32 bytes -> ~43 url-safe chars
        full = f"wt_{prefix}_{secret}"
        key_hash = hashlib.sha256(full.encode()).hexdigest()
        self._execute(
            """INSERT INTO tracker_api_keys
               (id, name, prefix, key_hash, scope, created_by, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (key_id, name, prefix, key_hash, scope, created_by, expires_at))
        return full, key_id

    def list_api_keys(self) -> list[dict]:
        """List keys without hashes or secrets."""
        return self._fetchall(
            """SELECT id, name, prefix, scope, created_at, created_by,
                      last_used_at, expires_at, revoked_at
               FROM tracker_api_keys ORDER BY created_at DESC""")

    def resolve_api_key(self, token: str) -> dict | None:
        """Resolve a full API key to ``{id, name, scope}`` if active and unexpired."""
        if not token.startswith("wt_"):
            return None
        parts = token.split("_", 2)
        if len(parts) != 3:
            return None
        prefix = parts[1]
        row = self._fetchone(
            "SELECT * FROM tracker_api_keys WHERE prefix = %s", (prefix,))
        if not row:
            return None
        if row["revoked_at"] is not None:
            return None
        if row["expires_at"] is not None:
            exp = row["expires_at"]
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=dt.timezone.utc)
            if dt.datetime.now(dt.timezone.utc) > exp:
                return None
        key_hash = hashlib.sha256(token.encode()).hexdigest()
        if not secrets.compare_digest(key_hash, row["key_hash"]):
            return None
        return {"id": row["id"], "name": row["name"], "scope": row["scope"]}

    def touch_api_key(self, key_id: str | uuid.UUID) -> None:
        """Throttled ``last_used_at`` bump (at most once per minute per key)."""
        kid = key_id if isinstance(key_id, uuid.UUID) else uuid.UUID(str(key_id))
        self._execute(
            """UPDATE tracker_api_keys SET last_used_at = now()
               WHERE id = %s
                 AND (last_used_at IS NULL OR last_used_at < now() - interval '60 seconds')""",
            (kid,))

    def revoke_api_key(self, key_id: str | uuid.UUID) -> bool:
        kid = key_id if isinstance(key_id, uuid.UUID) else uuid.UUID(str(key_id))
        row = self._fetchone(
            "SELECT id FROM tracker_api_keys WHERE id = %s AND revoked_at IS NULL", (kid,))
        if not row:
            return False
        self._execute("UPDATE tracker_api_keys SET revoked_at = now() WHERE id = %s", (kid,))
        return True

    def has_active_api_keys(self) -> bool:
        """True if at least one non-revoked, non-expired API key exists."""
        row = self._fetchone(
            """SELECT 1 FROM tracker_api_keys
               WHERE revoked_at IS NULL
                 AND (expires_at IS NULL OR expires_at > now())
               LIMIT 1""")
        return bool(row)

    def has_router_api_key(self) -> bool:
        """True if at least one active router-scoped API key exists."""
        row = self._fetchone(
            """SELECT 1 FROM tracker_api_keys
               WHERE scope = 'router' AND revoked_at IS NULL
                 AND (expires_at IS NULL OR expires_at > now())
               LIMIT 1""")
        return bool(row)

    def add_alias(self, key: str, kind: str, value: str) -> dict:
        self.resolve_project(key)
        self._execute(
            """INSERT INTO tracker_project_aliases (project_key, kind, value)
               VALUES (%s, %s, %s) ON CONFLICT (kind, value) DO UPDATE
               SET project_key = EXCLUDED.project_key""", (key, kind, value))
        return {"ok": True, "project_key": key, "kind": kind, "value": value}

    def rename_project(self, key: str, display_name: str, color: str | None = None) -> dict:
        row = require(self._fetchone(
            """UPDATE tracker_projects SET display_name = %s, color = COALESCE(%s, color),
                      updated_at = now() WHERE key = %s RETURNING *""",
            (display_name[:200], color, key)))
        if not row:
            raise KeyError(key)
        return row

    def archived_project_keys(self) -> set[str]:
        return {row["key"] for row in self._fetchall(
            "SELECT key FROM tracker_projects WHERE archived")}

    def set_project_archived(self, key: str, archived: bool = True) -> dict:
        """Hide or restore a project without touching its usage history."""
        project = self.lookup_project(key)
        if not project:
            raise KeyError(key)
        row = require(self._fetchone(
            """UPDATE tracker_projects SET archived = %s, updated_at = now()
               WHERE key = %s RETURNING *""",
            (bool(archived), project["key"])))
        if not row:
            raise KeyError(key)
        return row

    def merge_projects(self, sources: str | Iterable[str], target: str) -> dict:
        """Fold one or more projects into ``target`` and keep their aliases.

        Usage, heartbeats, commits, budgets, features, share links and audit
        rows move to the target. Source projects are deleted, but their project
        keys, roots and remotes keep resolving to the target so late requests
        cannot recreate them.
        """
        requested = [sources] if isinstance(sources, str) else [
            str(source) for source in sources]
        requested = [source.strip() for source in requested if source and source.strip()]
        target = (target or "").strip()
        if not target:
            raise ValueError("target is required")
        target_row = self.lookup_project(target)
        if not target_row:
            raise KeyError(f"unknown project {target}")
        target = target_row["key"]

        resolved: list[str] = []
        for source in requested:
            row = self.lookup_project(source)
            if not row:
                raise KeyError(f"unknown project {source}")
            key = row["key"]
            if key != target and key not in resolved:
                resolved.append(key)
        if not resolved:
            return {"ok": True, "source": requested[0] if requested else "",
                    "sources": [], "target": target, "moved": 0}

        moved = 0
        with self._lock, self._conn.transaction():
            for source in resolved:
                moved += self._merge_project_into(source, target)
        return {"ok": True, "source": resolved[0], "sources": resolved,
                "target": target, "moved": moved}

    def _merge_project_into(self, source: str, target: str) -> int:
        """Merge one canonical project key into another inside a transaction."""
        source_row = self._fetchone("SELECT * FROM tracker_projects WHERE key = %s", (source,))
        if not source_row:
            raise KeyError(f"unknown project {source}")
        moved = 0

        # Preserve key/root/remote lookups before the source row is deleted.
        self._conn.execute(
            """INSERT INTO tracker_project_aliases (project_key, kind, value)
               SELECT %s, kind, value FROM tracker_project_aliases
               WHERE project_key = %s
               ON CONFLICT (kind, value) DO UPDATE
                 SET project_key = EXCLUDED.project_key""",
            (target, source))

        # Features collide on (project_key, slug); merge their links instead of
        # failing the whole project merge.
        for feature in self._fetchall(
                "SELECT id, slug FROM tracker_features WHERE project_key = %s", (source,)):
            existing = self._fetchone(
                "SELECT id FROM tracker_features WHERE project_key = %s AND slug = %s",
                (target, feature["slug"]))
            if existing:
                self._conn.execute(
                    """INSERT INTO tracker_feature_links
                         (id, feature_id, kind, value, source)
                       SELECT gen_random_uuid(), %s, kind, value, source
                       FROM tracker_feature_links WHERE feature_id = %s
                       ON CONFLICT (feature_id, kind, value) DO NOTHING""",
                    (existing["id"], feature["id"]))
                self._conn.execute(
                    "DELETE FROM tracker_feature_links WHERE feature_id = %s",
                    (feature["id"],))
                self._conn.execute(
                    "UPDATE tracker_budgets SET feature_id = %s WHERE feature_id = %s",
                    (existing["id"], feature["id"]))
                self._conn.execute(
                    "DELETE FROM tracker_features WHERE id = %s", (feature["id"],))
            else:
                self._conn.execute(
                    "UPDATE tracker_features SET project_key = %s WHERE id = %s",
                    (target, feature["id"]))
            moved += 1

        # Commits conflict on (project_key, sha). Keep the target commit and
        # move attribution links and file rows onto it before deleting the
        # duplicate.
        for commit in self._fetchall(
                """SELECT s.id AS source_id, t.id AS target_id
                   FROM tracker_commits s
                   JOIN tracker_commits t ON t.sha = s.sha AND t.project_key = %s
                   WHERE s.project_key = %s""", (target, source)):
            self._conn.execute(
                """INSERT INTO tracker_commit_usage
                     (commit_id, usage_event_id, kind, attribution, weight,
                      confidence, evidence)
                   SELECT %s, usage_event_id, kind, attribution, weight,
                          confidence, evidence
                   FROM tracker_commit_usage WHERE commit_id = %s
                   ON CONFLICT (commit_id, usage_event_id) DO NOTHING""",
                (commit["target_id"], commit["source_id"]))
            self._conn.execute(
                """INSERT INTO tracker_commit_files
                     (commit_id, path, status, additions, deletions, is_binary)
                   SELECT %s, f.path, f.status, f.additions, f.deletions, f.is_binary
                   FROM tracker_commit_files f
                   WHERE f.commit_id = %s
                     AND NOT EXISTS (SELECT 1 FROM tracker_commit_files x
                                     WHERE x.commit_id = %s AND x.path = f.path)""",
                (commit["target_id"], commit["source_id"], commit["target_id"]))
            self._conn.execute(
                "DELETE FROM tracker_commits WHERE id = %s", (commit["source_id"],))
            moved += 1

        for table, column in (
            ("usage_events", "project_id"),
            ("tracker_heartbeats", "project_key"),
            ("tracker_git_snapshots", "project_key"),
            ("tracker_tool_events", "project_key"),
            ("tracker_commits", "project_key"),
            ("tracker_budgets", "project_key"),
            ("tracker_presence", "project_key"),
            ("tracker_share_links", "project_key"),
            ("tracker_rejected_requests", "project_key"),
        ):
            cur = self._conn.execute(
                f"UPDATE {table} SET {column} = %s WHERE {column} = %s",
                (target, source))
            moved += cur.rowcount

        # PR review jobs collide on (repo_remote, pr_number, head_sha): keep the
        # target's copy and drop duplicate source rows so the merge cannot fail.
        deleted_jobs = self._conn.execute(
            """DELETE FROM tracker_pr_review_jobs s
               USING tracker_pr_review_jobs t
               WHERE s.project_key = %s AND t.project_key = %s
                 AND s.repo_remote = t.repo_remote
                 AND s.pr_number = t.pr_number
                 AND s.head_sha = t.head_sha""",
            (source, target)).rowcount
        moved_jobs = self._conn.execute(
            "UPDATE tracker_pr_review_jobs SET project_key = %s WHERE project_key = %s",
            (target, source)).rowcount
        moved += max(0, deleted_jobs) + max(0, moved_jobs)
        # Keep the target's PR review config when both exist; otherwise move the
        # source config untouched (envelopes are bound to the deployment key).
        target_config = self._conn.execute(
            "SELECT 1 FROM tracker_pr_review_configs WHERE project_key = %s",
            (target,)).fetchone()
        if target_config:
            self._conn.execute(
                "DELETE FROM tracker_pr_review_configs WHERE project_key = %s",
                (source,))
        else:
            moved_config = self._conn.execute(
                """UPDATE tracker_pr_review_configs
                   SET project_key = %s, updated_at = now() WHERE project_key = %s""",
                (target, source)).rowcount
            moved += max(0, moved_config)

        self._conn.execute(
            """INSERT INTO tracker_project_aliases (project_key, kind, value)
               VALUES (%s, 'merged', %s) ON CONFLICT (kind, value) DO NOTHING""",
            (target, source))
        self._conn.execute(
            """UPDATE tracker_projects
               SET root_path = COALESCE(root_path, %s),
                   repo_remote = COALESCE(repo_remote, %s),
                   color = COALESCE(color, %s),
                   updated_at = now()
               WHERE key = %s""",
            (source_row.get("root_path"), source_row.get("repo_remote"),
             source_row.get("color"), target))
        self._conn.execute("DELETE FROM tracker_projects WHERE key = %s", (source,))
        return moved

    def project_registry(self) -> list[dict]:
        """Read-only canonical projects plus aliases for dashboard sync.

        Cheap on purpose: the history dashboard calls this on every refresh and
        only needs metadata, not the per-project usage rollups that
        :meth:`list_projects` computes.
        """
        projects = self._fetchall(
            "SELECT key, display_name, color, root_path, archived FROM tracker_projects "
            "ORDER BY display_name, key")
        if not projects:
            return []
        aliases: dict[str, list[str]] = {}
        for row in self._fetchall(
                "SELECT project_key, kind, value FROM tracker_project_aliases "
                "ORDER BY kind, value"):
            value = row["value"]
            if self.settings.redact_paths and row["kind"] in _ALIAS_PATH_KINDS:
                value = REDACTED
            aliases.setdefault(row["project_key"], []).append(value)
        return self._redact([{**project, "aliases": aliases.get(project["key"], [])}
                             for project in projects])

    def list_projects(self, days: int = 0, include_archived: bool = False) -> list[dict]:
        self.sync_projects_from_usage()
        start = (dt.datetime.now(self.settings.tz).date() - dt.timedelta(days=days - 1)
                 if days > 0 else None)
        projects = self._fetchall(
            "SELECT * FROM tracker_projects" +
            ("" if include_archived else " WHERE archived = false") +
            " ORDER BY display_name")
        totals = {
            row["project_key"]: float(row["active_s"] or 0)
            for row in self._fetchall(
                """SELECT project_key, COALESCE(sum(duration_s),0) AS active_s
                   FROM tracker_heartbeats WHERE project_key IS NOT NULL
                   GROUP BY project_key""")
        }
        out: list[dict] = []
        for p in projects:
            key = p["key"]
            u = require(self._fetchone(
                """SELECT COALESCE(sum(tokens_in),0) AS tokens_in,
                          COALESCE(sum(tokens_out),0) AS tokens_out,
                          count(*) AS requests, COALESCE(sum(cost_usd),0) AS cost,
                          max(ts) AS last_ts
                   FROM usage_events WHERE project_id = %s""" +
                (" AND day >= %s" if start else ""),
                (key, start) if start else (key,)))
            h = require(self._fetchone(
                """SELECT COALESCE(sum(duration_s),0) AS active_s, max(ts) AS last_ts
                   FROM tracker_heartbeats WHERE project_key = %s""" +
                (" AND day >= %s" if start else ""),
                (key, start) if start else (key,)))
            c = require(self._fetchone(
                """SELECT count(*) AS commits, max(committed_at) AS last_ts
                   FROM tracker_commits WHERE project_key = %s""" +
                (" AND committed_at >= %s" if start else ""),
                (key, dt.datetime.combine(start, dt.time.min, tzinfo=self.settings.tz))
                if start else (key,)))
            last = max((x for x in (u["last_ts"], h["last_ts"], c["last_ts"]) if x),
                       default=p["updated_at"])
            out.append({
                **p,
                "tokens_in": int(u["tokens_in"]),
                "tokens_out": int(u["tokens_out"]),
                "tokens": int(u["tokens_in"]) + int(u["tokens_out"]),
                "requests": int(u["requests"]),
                "cost": float(u["cost"]),
                "active_s": float(h["active_s"]),
                "active_s_total": totals.get(key, 0.0),
                "commits": int(c["commits"]),
                "last_activity": _iso(last),
            })
        for item in out:
            for field in ("created_at", "updated_at"):
                item[field] = _iso(item.get(field))
        return self._redact(out)

    # ------------------------------------------------------------------ heartbeats
    _HEARTBEAT_INSERT = """INSERT INTO tracker_heartbeats
               (id, ts, day, session_id, project_key, branch, device, tool, editor, entity,
                language, category, is_write, source, duration_s, metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO NOTHING"""

    def _heartbeat_values(self, payload: Mapping,
                          project_cache: dict[tuple, dict] | None = None) -> tuple:
        ts = parse_ts(payload.get("time") or payload.get("ts"))
        entity = str(payload.get("entity") or payload.get("file") or "")[:2000] or None
        project_name = payload.get("project") or payload.get("project_id")
        cache_key = (payload.get("project_key") or project_name,
                     payload.get("project_root"), payload.get("repo_remote"),
                     payload.get("project_display_name"))
        project = project_cache.get(cache_key) if project_cache is not None else None
        if project is None:
            project = self.resolve_project(
                payload.get("project_key") or project_name,
                root=payload.get("project_root"),
                remote=payload.get("repo_remote"),
                display_name=payload.get("project_display_name"))
            if project_cache is not None:
                project_cache[cache_key] = project
        branch = payload.get("branch")
        device = str(payload.get("machine_name") or payload.get("device") or "unknown")[:200]
        raw_id = "|".join(str(x) for x in (device, ts.isoformat(), entity or "",
                                           project["key"], branch or ""))
        hb_id = payload.get("id") or hashlib.sha1(raw_id.encode()).hexdigest()
        duration = float(payload.get("duration_s") or self.settings.heartbeat_interval_s)
        category = payload.get("category") or ("coding" if payload.get("is_write") else None)
        return (str(hb_id)[:200], ts, ts.astimezone(self.settings.tz).date(),
                payload.get("session") or payload.get("session_id"), project["key"], branch,
                device, payload.get("tool") or "wakatime",
                payload.get("editor") or payload.get("user_agent"),
                entity, payload.get("language"), category, bool(payload.get("is_write")),
                payload.get("source") or "wakatime", duration,
                Jsonb(_clean_metadata(payload.get("metadata") or {})))

    def record_heartbeat(self, payload: Mapping, return_inserted: bool = False,
                         touch_presence: bool = True) -> str | tuple[str, bool]:
        values = self._heartbeat_values(payload)
        inserted = self._execute_count(self._HEARTBEAT_INSERT, values)
        if touch_presence:
            self.upsert_presence({
                "session": payload.get("session") or payload.get("session_id") or values[0],
                "project_key": values[4], "branch": values[5], "device": values[6],
                "tool": payload.get("tool") or "wakatime",
                "editor": payload.get("editor") or "VS Code",
                "file": values[9], "status": "active",
                "metadata": {"source": payload.get("source") or "wakatime"},
            })
        result = str(values[0])
        return (result, inserted > 0) if return_inserted else result

    def import_heartbeats(self, entries: Iterable[tuple[int, Mapping]]) -> dict:
        """Insert many heartbeats with one round trip and report per-row problems."""
        prepared: list[tuple[int, tuple]] = []
        errors: list[dict] = []
        failed = 0
        cache: dict[tuple, dict] = {}
        for line, payload in entries:
            try:
                prepared.append((line, self._heartbeat_values(payload, cache)))
            except Exception as exc:
                failed += 1
                errors.append({"row": line, "error": str(exc)[:200]})

        inserted = 0
        insert_failed = 0
        if prepared:
            with self._lock:
                try:
                    with self._conn.transaction(), self._conn.cursor() as cur:
                        cur.executemany(self._HEARTBEAT_INSERT,
                                        [values for _, values in prepared])
                        inserted = cur.rowcount
                except Exception:
                    # One bad row must not discard the whole backup; retry singly
                    # and keep the per-row diagnostics.
                    inserted = 0
                    for line, values in prepared:
                        try:
                            inserted += self._execute_count(self._HEARTBEAT_INSERT, values)
                        except Exception as exc:
                            insert_failed += 1
                            failed += 1
                            errors.append({"row": line, "error": str(exc)[:200]})
        duplicates = max(0, len(prepared) - inserted - insert_failed)
        return {"imported": inserted, "duplicates": duplicates, "failed": failed,
                "errors": errors[:20]}

    def recompute_heartbeat_durations(self, project_key: str | None = None) -> dict:
        """Derive coding time from the gap to the next heartbeat in each project.

        WakaTime account exports contain timestamps but usually no duration. A
        fixed interval per heartbeat is wrong for long gaps; here each heartbeat
        gets the time until the next heartbeat in the same project, capped at
        the configured heartbeat interval. The final heartbeat of a project
        gets one interval so a lone heartbeat still represents coding time.
        """
        where = " WHERE project_key = %s" if project_key else ""
        params: list[Any] = [project_key] if project_key else []
        interval = float(self.settings.heartbeat_interval_s)
        with self._lock, self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """WITH ordered AS (
                       SELECT id, ts, project_key,
                              LEAD(ts) OVER (PARTITION BY project_key
                                             ORDER BY ts, id) AS next_ts
                       FROM tracker_heartbeats""" + where + """
                   ), calc AS (
                       SELECT id, project_key,
                              CASE WHEN next_ts IS NULL THEN %s
                                   WHEN next_ts <= ts THEN 0
                                   ELSE LEAST(EXTRACT(EPOCH FROM (next_ts - ts)), %s)
                              END AS duration_s
                       FROM ordered
                   )
                   UPDATE tracker_heartbeats h
                      SET duration_s = calc.duration_s
                     FROM calc
                    WHERE h.id = calc.id
                      AND h.duration_s IS DISTINCT FROM calc.duration_s
                  RETURNING h.project_key""",
                [*params, interval, interval])
            updated = len(cur.fetchall())
            cur.execute(
                "SELECT count(*) AS heartbeats, COALESCE(sum(duration_s),0) AS active_s, "
                "count(DISTINCT project_key) AS projects FROM tracker_heartbeats" + where,
                params)
            totals = require(cur.fetchone())
        return {
            "updated": updated,
            "heartbeats": int(totals["heartbeats"]),
            "projects": int(totals["projects"]),
            "active_s": float(totals["active_s"]),
        }

    def export_wakatime_heartbeats(self, days: int = 0,
                                   project_key: str | None = None) -> list[dict]:
        """Heartbeats in a WakaTime-compatible shape for backup/export."""
        where: list[str] = []
        params: list[Any] = []
        if days > 0:
            where.append("h.day >= %s")
            params.append(dt.datetime.now(self.settings.tz).date()
                          - dt.timedelta(days=days - 1))
        if project_key:
            where.append("h.project_key = %s")
            params.append(project_key)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self._fetchall(
            """SELECT h.id, h.ts, h.session_id, h.project_key, p.display_name,
                      h.branch, h.device, h.tool, h.editor, h.entity, h.language,
                      h.category, h.is_write, h.source, h.duration_s, h.metadata
               FROM tracker_heartbeats h
               LEFT JOIN tracker_projects p ON p.key = h.project_key""" + clause +
            " ORDER BY h.ts ASC", params)
        return [{
            "id": row["id"],
            "time": _iso(row["ts"]),
            "project": row["display_name"] or row["project_key"],
            "project_key": row["project_key"],
            "branch": row["branch"],
            "entity": row["entity"],
            "language": row["language"],
            "category": row["category"],
            "is_write": bool(row["is_write"]),
            "machine_name": row["device"],
            "user_agent": row["editor"] or row["tool"],
            "tool": row["tool"],
            "duration_s": float(row["duration_s"] or 0),
            "source": row["source"],
            "session": row["session_id"],
            "metadata": row["metadata"] or {},
        } for row in rows]

    def heartbeats(self, days: int = 7, project_key: str | None = None,
                   limit: int = 500) -> list[dict]:
        clause, params = self._scope(days, project_key, project_column="project_key")
        rows = self._fetchall(
            """SELECT * FROM tracker_heartbeats""" + clause +
            " ORDER BY ts DESC LIMIT %s", params + [min(limit, 5000)])
        for row in rows:
            row["ts"] = _iso(row["ts"])
            row["day"] = _iso(row["day"])
        return self._redact(rows)

    # ------------------------------------------------------------------ snapshots/tools
    def record_git_snapshot(self, payload: Mapping) -> str:
        ts = parse_ts(payload.get("ts"))
        project = self.resolve_project(
            payload.get("project") or payload.get("project_key"),
            root=payload.get("repo_root") or payload.get("project_root"),
            remote=payload.get("repo_remote"))
        raw = json.dumps({
            "project": project["key"], "branch": payload.get("branch"),
            "head": payload.get("head"), "status": payload.get("status"),
        }, sort_keys=True)
        sid = str(payload.get("id") or payload.get("snapshot") or
                  hashlib.sha1(raw.encode()).hexdigest())[:200]
        self._execute(
            """INSERT INTO tracker_git_snapshots
               (id, ts, session_id, project_key, repo_root, branch, head, dirty, status,
                files, diffstat, device, tool, metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO UPDATE SET ts = EXCLUDED.ts, files = EXCLUDED.files,
                 diffstat = EXCLUDED.diffstat, dirty = EXCLUDED.dirty""",
            (sid, ts, payload.get("session") or payload.get("session_id"), project["key"],
             payload.get("repo_root") or payload.get("project_root"), payload.get("branch"),
             payload.get("head"), bool(payload.get("dirty")), payload.get("status"),
             Jsonb(payload.get("files") or []), Jsonb(payload.get("diffstat") or {}),
             payload.get("device"), payload.get("tool") or "opencode",
             Jsonb(_clean_metadata(payload.get("metadata") or {}))))
        return sid

    def record_tool_event(self, payload: Mapping) -> str:
        ts = parse_ts(payload.get("ts"))
        project = self.resolve_project(
            payload.get("project") or payload.get("project_key"),
            root=payload.get("project_root"), remote=payload.get("repo_remote"))
        eid = str(payload.get("id") or uuid.uuid4())
        self._execute(
            """INSERT INTO tracker_tool_events
               (id, ts, session_id, project_key, branch, device, tool, tool_name, files, metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO NOTHING""",
            (eid, ts, payload.get("session") or payload.get("session_id"), project["key"],
             payload.get("branch"), payload.get("device"),
             payload.get("tool") or "opencode", payload.get("tool_name"),
             Jsonb(payload.get("files") or []),
             Jsonb(_clean_metadata(payload.get("metadata") or {}))))
        return eid

    # ------------------------------------------------------------------ commits
    def record_commit(self, payload: Mapping) -> dict:
        project = self.resolve_project(
            payload.get("project") or payload.get("project_key"),
            root=payload.get("repo_root") or payload.get("project_root"),
            remote=payload.get("repo_remote"))
        sha = str(payload.get("sha") or payload.get("commit") or "").strip()
        if not sha:
            raise ValueError("commit sha is required")
        committed_at = parse_ts(payload.get("committed_at") or payload.get("ts"))
        files = payload.get("files") or []
        additions = int(payload.get("additions") or sum(
            int(f.get("additions") or 0) for f in files if isinstance(f, dict)))
        deletions = int(payload.get("deletions") or sum(
            int(f.get("deletions") or 0) for f in files if isinstance(f, dict)))
        with self._lock, self._conn.transaction():
            row = self._conn.execute(
                """INSERT INTO tracker_commits
                   (project_key, sha, branch, parents, author_name, author_email,
                    committed_at, subject, body, files, additions, deletions, source)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (project_key, sha) DO UPDATE SET
                     branch = COALESCE(EXCLUDED.branch, tracker_commits.branch),
                     parents = EXCLUDED.parents, subject = EXCLUDED.subject,
                     body = EXCLUDED.body, files = EXCLUDED.files,
                     additions = EXCLUDED.additions, deletions = EXCLUDED.deletions,
                     author_name = COALESCE(EXCLUDED.author_name, tracker_commits.author_name),
                     author_email = COALESCE(EXCLUDED.author_email, tracker_commits.author_email),
                     committed_at = COALESCE(EXCLUDED.committed_at, tracker_commits.committed_at),
                     source = tracker_commits.source || '+' || EXCLUDED.source,
                     observed_at = now()
                   RETURNING *""",
                (project["key"], sha, payload.get("branch"),
                 Jsonb(payload.get("parents") or []), payload.get("author_name"),
                 payload.get("author_email"), committed_at, payload.get("subject"),
                 payload.get("body"), Jsonb(files), additions, deletions,
                 str(payload.get("source") or "hook")[:40])).fetchone()
            assert row is not None  # RETURNING always yields the upserted row
            self._conn.execute("DELETE FROM tracker_commit_files WHERE commit_id = %s",
                               (row["id"],))
            for f in files:
                if not isinstance(f, dict):
                    continue
                self._conn.execute(
                    """INSERT INTO tracker_commit_files
                       (commit_id, path, status, additions, deletions, is_binary)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (row["id"], str(f.get("path") or f.get("file") or "")[:2000],
                     f.get("status"), int(f.get("additions") or 0),
                     int(f.get("deletions") or 0), bool(f.get("binary"))))
        attributed = self.attribute_commit(int(row["id"]))
        return {**row, "files": files, "attributed_events": attributed}

    @staticmethod
    def _file_paths(files: Any) -> set[str]:
        paths: set[str] = set()
        for item in files or []:
            if isinstance(item, str):
                paths.add(item)
            elif isinstance(item, Mapping):
                path = item.get("path") or item.get("file") or item.get("name")
                if path:
                    paths.add(str(path))
        return paths

    def attribute_commit(self, commit_id: int) -> int:
        """Re-link one commit to requests using temporal and file evidence.

        Time windows are the baseline. A snapshot whose HEAD is the commit's
        parent and tool events/snapshots touching committed files increase the
        confidence and are retained as auditable evidence. Auxiliary requests
        remain linked (so spend is not lost) and are identified by ``kind``.
        """
        commit = self._fetchone("SELECT * FROM tracker_commits WHERE id = %s", (commit_id,))
        if not commit:
            return 0
        prev = self._fetchone(
            """SELECT committed_at FROM tracker_commits
               WHERE project_key = %s AND branch IS NOT DISTINCT FROM %s
                 AND committed_at < %s AND id <> %s
               ORDER BY committed_at DESC LIMIT 1""",
            (commit["project_key"], commit["branch"], commit["committed_at"], commit_id))
        start = prev["committed_at"] if prev else commit["committed_at"] - INITIAL_COMMIT_WINDOW
        branch_clause = " AND (branch = %s OR branch IS NULL)" if commit["branch"] else ""
        params: list[Any] = [commit["project_key"], start, commit["committed_at"]]
        if commit["branch"]:
            params.append(commit["branch"])
        events = self._fetchall(
            """SELECT id, ts, kind, branch, session_id, model, cost_usd
               FROM usage_events
               WHERE project_id = %s AND ts > %s AND ts <= %s""" + branch_clause +
            " ORDER BY ts", params)
        commit_files = self._file_paths(commit.get("files"))
        snapshots = self._fetchall(
            """SELECT id, ts, head, files FROM tracker_git_snapshots
               WHERE project_key = %s AND ts >= %s AND ts <= %s
               ORDER BY ts DESC LIMIT 100""",
            (commit["project_key"], start, commit["committed_at"]))
        tools = self._fetchall(
            """SELECT id, ts, files, tool_name FROM tracker_tool_events
               WHERE project_key = %s AND ts >= %s AND ts <= %s
               ORDER BY ts""",
            (commit["project_key"], start, commit["committed_at"]))
        parents = set(commit.get("parents") or [])
        parent_snapshot = next((s for s in snapshots if s.get("head") in parents), None)
        snapshot_paths = set().union(*(self._file_paths(s.get("files"))
                                       for s in snapshots)) if snapshots else set()
        snapshot_overlap = sorted(commit_files & snapshot_paths)
        tool_matches = [(t, sorted(commit_files & self._file_paths(t.get("files"))))
                        for t in tools]
        all_tool_paths = set().union(*(self._file_paths(t.get("files"))
                                      for t in tools)) if tools else set()
        with self._lock, self._conn.transaction():
            self._conn.execute("DELETE FROM tracker_commit_usage WHERE commit_id = %s",
                               (commit["id"],))
            for event in events:
                evidence: dict[str, Any] = {
                    "window_start": start.isoformat(),
                    "window_end": commit["committed_at"].isoformat(),
                    "commit_files": len(commit_files),
                }
                confidence = 0.55
                labels = ["time_window"]
                if parent_snapshot:
                    confidence += 0.15
                    labels.append("snapshot_parent")
                    evidence["snapshot_id"] = parent_snapshot["id"]
                    evidence["snapshot_head"] = parent_snapshot["head"]
                if snapshot_overlap:
                    confidence += 0.1
                    labels.append("snapshot_files")
                    evidence["snapshot_file_overlap"] = snapshot_overlap[:50]
                prior = next(((t, paths) for t, paths in reversed(tool_matches)
                              if paths and t["ts"] <= event["ts"]), None)
                if prior:
                    tool, overlap = prior
                    confidence += 0.2
                    labels.append("tool_files")
                    evidence["tool_event_id"] = tool["id"]
                    evidence["tool"] = tool.get("tool_name")
                    evidence["tool_file_overlap"] = overlap[:50]
                elif commit_files & all_tool_paths:
                    # Tool activity happened during this commit window, even if
                    # it was recorded after the individual request.
                    confidence += 0.08
                    labels.append("file_overlap")
                    evidence["file_overlap"] = sorted(commit_files)[:50]
                if commit["branch"] and event.get("branch") == commit["branch"]:
                    confidence += 0.05
                    labels.append("branch_match")
                    evidence["branch_match"] = True
                if event.get("kind") != "primary":
                    labels.append("auxiliary")
                self._conn.execute(
                    """INSERT INTO tracker_commit_usage
                       (commit_id, usage_event_id, kind, attribution, weight,
                        confidence, evidence)
                       VALUES (%s,%s,%s,%s,1.0,%s,%s)
                       ON CONFLICT (commit_id, usage_event_id) DO NOTHING""",
                    (commit["id"], event["id"], event.get("kind") or "primary",
                     "+".join(labels), min(1.0, confidence), Jsonb(evidence)))
        return len(events)

    def commits(self, project_key: str, days: int = 0, limit: int = 200) -> list[dict]:
        where = ["project_key = %s"]
        params: list[Any] = [project_key]
        if days > 0:
            where.append("committed_at >= %s")
            params.append(utcnow() - dt.timedelta(days=days))
        rows = self._fetchall(
            "SELECT * FROM tracker_commits WHERE " + " AND ".join(where) +
            " ORDER BY committed_at DESC LIMIT %s", params + [min(limit, 1000)])
        for row in rows:
            row["committed_at"] = _iso(row["committed_at"])
            row["observed_at"] = _iso(row["observed_at"])
            usage = require(self._fetchone(
                """SELECT count(*) AS requests, COALESCE(sum(u.tokens_in),0) AS tokens_in,
                          COALESCE(sum(u.tokens_out),0) AS tokens_out,
                          COALESCE(sum(u.cost_usd),0) AS cost
                   FROM tracker_commit_usage cu JOIN usage_events u ON u.id = cu.usage_event_id
                   WHERE cu.commit_id = %s""", (row["id"],)))
            row["ai"] = {
                "requests": int(usage["requests"]),
                "tokens": int(usage["tokens_in"]) + int(usage["tokens_out"]),
                "cost": float(usage["cost"]),
            }
        return self._redact(rows)

    def commit_detail(self, project_key: str, sha: str) -> dict | None:
        commit = self._fetchone(
            "SELECT * FROM tracker_commits WHERE project_key = %s AND sha = %s",
            (project_key, sha))
        if not commit:
            return None
        commit["committed_at"] = _iso(commit["committed_at"])
        commit["observed_at"] = _iso(commit["observed_at"])
        usage = self._fetchall(
            """SELECT u.*, cu.kind AS usage_kind, cu.attribution, cu.confidence,
                      cu.evidence
               FROM tracker_commit_usage cu JOIN usage_events u ON u.id = cu.usage_event_id
               WHERE cu.commit_id = %s ORDER BY u.ts""", (commit["id"],))
        for row in usage:
            row["ts"] = _iso(row["ts"])
            row["day"] = _iso(row["day"])
            row["cost_usd"] = float(row["cost_usd"])
        return self._redact({**commit, "usage": usage, "usage_count": len(usage)})

    def recompute_commit(self, project_key: str, sha: str) -> dict:
        commit = self._fetchone(
            "SELECT id FROM tracker_commits WHERE project_key = %s AND sha = %s",
            (project_key, sha))
        if not commit:
            raise KeyError(sha)
        return {"ok": True, "attributed_events": self.attribute_commit(commit["id"])}

    def uncommitted(self, project_key: str) -> dict:
        commits = self._fetchall(
            """SELECT branch, max(committed_at) AS last_commit FROM tracker_commits
               WHERE project_key = %s AND branch IS NOT NULL GROUP BY branch""",
            (project_key,))
        latest = {row["branch"]: row["last_commit"] for row in commits}
        branches = set(latest)
        branches.update(row["branch"] for row in self._fetchall(
            "SELECT DISTINCT branch FROM usage_events WHERE project_id = %s AND branch IS NOT NULL",
            (project_key,)))
        branches.update(row["branch"] for row in self._fetchall(
            "SELECT DISTINCT branch FROM tracker_git_snapshots WHERE project_key = %s AND branch IS NOT NULL",
            (project_key,)))
        out = []
        for branch in sorted(branches):
            start = latest.get(branch) or utcnow() - dt.timedelta(days=30)
            value = require(self._fetchone(
                """SELECT count(*) AS requests, COALESCE(sum(cost_usd),0) AS cost,
                          COALESCE(sum(tokens_in+tokens_out),0) AS tokens
                   FROM usage_events WHERE project_id = %s AND ts > %s AND branch = %s""",
                (project_key, start, branch)))
            out.append({"branch": branch, "since": _iso(start),
                        "requests": int(value["requests"]), "cost": float(value["cost"]),
                        "tokens": int(value["tokens"])})
        # Untagged legacy requests are shown once instead of being counted on
        # every branch. They start at the latest project commit observed.
        unknown_start = max((v for v in latest.values() if v),
                            default=utcnow() - dt.timedelta(days=30))
        value = require(self._fetchone(
            """SELECT count(*) AS requests, COALESCE(sum(cost_usd),0) AS cost,
                      COALESCE(sum(tokens_in+tokens_out),0) AS tokens
               FROM usage_events WHERE project_id = %s AND ts > %s AND branch IS NULL""",
            (project_key, unknown_start)))
        if int(value["requests"]):
            out.append({"branch": None, "since": _iso(unknown_start),
                        "requests": int(value["requests"]), "cost": float(value["cost"]),
                        "tokens": int(value["tokens"])})
        return self._redact({"project_key": project_key, "branches": out})

    # ------------------------------------------------------------------ budgets
    @staticmethod
    def _metric_column(metric: str) -> str:
        metric = {"cost_usd": "cost"}.get(metric, metric)
        column = {"cost": "COALESCE(sum(cost_usd),0)",
                  "tokens": "COALESCE(sum(tokens_in+tokens_out),0)",
                  "requests": "count(*)"}.get(metric)
        if not column:
            raise ValueError("budget metric must be cost, tokens or requests")
        return column

    def _usage_value(self, project_key: str, branch: str | None, metric: str,
                     start: dt.datetime, end: dt.datetime) -> float:
        column = self._metric_column(metric)
        branch_clause = " AND branch = %s" if branch else ""
        params: list[Any] = [project_key, start, end] + ([branch] if branch else [])
        row = require(self._fetchone(
            f"""SELECT {column} AS value FROM usage_events
                WHERE project_id = %s AND ts >= %s AND ts < %s{branch_clause}""", params))
        return float(row["value"] or 0)

    def _feature_usage_value(self, project_key: str, feature_id: str, metric: str,
                             start: dt.datetime, end: dt.datetime) -> float:
        """Usage a feature actually accounts for, using the same precedence as
        ``feature_totals``: a commit link wins over a session link, which wins
        over a branch link.  A feature budget must not see the whole project.
        """
        column = self._metric_column(metric)
        row = require(self._fetchone(
            f"""WITH resolved AS (
                  SELECT u.id, u.tokens_in + u.tokens_out AS tokens, u.cost_usd,
                    COALESCE(
                      (SELECT l.feature_id FROM tracker_feature_links l
                        WHERE l.kind = 'commit' AND l.value = u.git_head LIMIT 1),
                      (SELECT l.feature_id FROM tracker_feature_links l
                        WHERE l.kind = 'session' AND l.value = u.session_id LIMIT 1),
                      (SELECT l.feature_id FROM tracker_feature_links l
                        WHERE l.kind = 'branch' AND l.value = u.branch LIMIT 1)
                    ) AS feature_id
                  FROM usage_events u
                  WHERE u.project_id = %s AND u.ts >= %s AND u.ts < %s
                )
                SELECT {column} AS value FROM resolved WHERE feature_id = %s""",
            (project_key, start, end, feature_id)))
        return float(row["value"] or 0)

    def _feature_for_request(self, project_key: str, session: str | None,
                             branch: str | None) -> str | None:
        """Which feature a request belongs to before it is answered.

        A budget scoped to a feature may only block work that feature will
        account for, so the check needs the same session > branch lookup that
        feature attribution uses when it resolves a stored request.
        """
        if not session and not branch:
            return None
        row = self._fetchone(
            """SELECT l.feature_id FROM tracker_feature_links l
               JOIN tracker_features f ON f.id = l.feature_id
               WHERE f.project_key = %s
                 AND ((l.kind = 'session' AND l.value = %s)
                   OR (l.kind = 'branch' AND l.value = %s))
               ORDER BY CASE l.kind WHEN 'session' THEN 0 ELSE 1 END
               LIMIT 1""",
            (project_key, session or "", branch or ""))
        return str(row["feature_id"]) if row else None

    @staticmethod
    def _period_bounds(period: str, now: dt.datetime, tz) -> tuple[dt.datetime, dt.datetime]:
        local = now.astimezone(tz)
        if period == "daily":
            start = local.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + dt.timedelta(days=1)
        elif period == "weekly":
            start = (local - dt.timedelta(days=local.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0)
            end = start + dt.timedelta(days=7)
        elif period == "monthly":
            start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            if start.month == 12:
                end = start.replace(year=start.year + 1, month=1)
            else:
                end = start.replace(month=start.month + 1)
        elif period == "total":
            start = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
            end = now + dt.timedelta(seconds=1)
        else:
            raise ValueError("budget period must be daily, weekly, monthly or total")
        return start.astimezone(dt.timezone.utc), end.astimezone(dt.timezone.utc)

    def budget_check(self, project_key: str, branch: str | None = None,
                     now: dt.datetime | None = None,
                     include_branches: bool = False,
                     session: str | None = None) -> dict:
        now = now or utcnow()
        # Attribution can arrive with an old key, root path or remote while the
        # budget and UI use the project's canonical key. Resolve read-only so a
        # late client cannot bypass or duplicate a budget.
        project = self.lookup_project(project_key)
        if project:
            project_key = project["key"]
        budgets = self._fetchall(
            "SELECT * FROM tracker_budgets WHERE project_key = %s AND enabled = true",
            (project_key,))
        if not include_branches:
            if branch:
                budgets = [b for b in budgets if b["branch"] in (None, branch)]
            else:
                budgets = [b for b in budgets if b["branch"] is None]
        # A feature budget only describes requests the feature accounts for.
        # Resolve that once, and only when a feature cap is actually in play, so
        # ordinary project and branch budgets pay no extra query.
        if include_branches or not any(b.get("feature_id") for b in budgets):
            request_feature: str | None = None
        else:
            request_feature = self._feature_for_request(project_key, session, branch)
        warnings: list[dict] = []
        blocked: list[dict] = []
        evaluated: list[dict] = []
        for b in budgets:
            feature_id = str(b["feature_id"]) if b.get("feature_id") else None
            if feature_id and not include_branches and feature_id != request_feature:
                # This request belongs to another feature (or to none). Blocking
                # it would exceed the cap for work the budget does not cover.
                continue
            start, end = self._period_bounds(b["period"], now, self.settings.tz)
            if b.get("starts_at") and b["starts_at"] > start:
                start = b["starts_at"]
            if b.get("ends_at") and b["ends_at"] < end:
                end = b["ends_at"]
            if feature_id:
                used = self._feature_usage_value(project_key, feature_id,
                                                 b["metric"], start, end)
            else:
                used = self._usage_value(project_key, b["branch"], b["metric"], start, end)
            limit = float(b["limit_value"])
            # A zero-dollar cost budget is a policy, not an exhausted cap: the
            # project may keep using free models, but paid models are filtered
            # out by the gateway.  Other metric types keep the normal zero-cap
            # meaning (nothing may be used).
            free_only = b["metric"] == "cost" and limit <= 0
            pct = 0.0 if free_only else ((used / limit * 100) if limit > 0 else 100.0)
            span = (end - start).total_seconds()
            fraction = 1.0 if b["period"] == "total" or span <= 0 else min(
                1.0, max(0.01, (now - start).total_seconds() / span))
            projected = used if b["period"] == "total" else used / fraction
            item = {
                "id": b["id"], "project_key": b["project_key"], "branch": b["branch"],
                "feature_id": str(b["feature_id"]) if b.get("feature_id") else None,
                "metric": b["metric"], "period": b["period"], "limit": limit,
                "used": round(used, 10), "pct": round(pct, 2),
                "fraction": round(fraction, 4), "projected": round(projected, 10),
                "projected_pct": (0.0 if free_only else
                                  (round(projected / limit * 100, 2) if limit > 0 else 100.0)),
                "warn_pct": b["warn_pct"], "hard_block": b["hard_block"],
                "free_only": free_only,
                "period_start": _iso(start), "period_end": _iso(end),
            }
            evaluated.append(item)
            if not free_only and pct >= 100 and b["hard_block"]:
                blocked.append(item)
            elif not free_only and pct >= b["warn_pct"]:
                warnings.append(item)
        free_only = any(item.get("free_only") for item in evaluated)
        return {
            "project_key": project_key, "branch": branch,
            "blocked": bool(blocked), "blocked_by": blocked,
            "warnings": warnings, "budgets": evaluated,
            "free_only": free_only,
            "checked_at": _iso(now),
        }

    def list_budgets(self, project_key: str | None = None) -> list[dict]:
        if project_key:
            rows = self._fetchall(
                "SELECT * FROM tracker_budgets WHERE project_key = %s ORDER BY created_at DESC",
                (project_key,))
        else:
            rows = self._fetchall("SELECT * FROM tracker_budgets ORDER BY created_at DESC")
        for row in rows:
            row["limit_value"] = float(row["limit_value"])
            row["created_at"] = _iso(row["created_at"])
            row["starts_at"] = _iso(row.get("starts_at"))
            row["ends_at"] = _iso(row.get("ends_at"))
            row["feature_id"] = str(row["feature_id"]) if row.get("feature_id") else None
        return rows

    def upsert_budget(self, payload: Mapping) -> dict:
        bid = str(payload.get("id") or uuid.uuid4())
        metric = str(payload.get("metric") or "cost_usd")
        metric = {"cost": "cost", "cost_usd": "cost", "tokens": "tokens",
                  "requests": "requests"}.get(metric, metric)
        if metric not in {"cost", "tokens", "requests"}:
            raise ValueError("budget metric must be cost, tokens or requests")
        period = str(payload.get("period") or "monthly")
        limit = float(payload.get("limit") or payload.get("limit_value") or 0)
        if limit < 0:
            raise ValueError("budget limit must be >= 0")
        if period not in {"daily", "weekly", "monthly", "total"}:
            raise ValueError("period must be daily, weekly, monthly or total")
        project_key = str(payload.get("project_key") or payload.get("project") or "")
        if not project_key:
            raise ValueError("project_key is required")
        self.resolve_project(project_key)
        feature_id = payload.get("feature_id") or None
        if feature_id:
            feature = self._fetchone(
                "SELECT id FROM tracker_features WHERE id = %s AND project_key = %s",
                (feature_id, project_key))
            if not feature:
                raise ValueError("unknown feature for this project")
            feature_id = feature["id"]
        row = require(self._fetchone(
            """INSERT INTO tracker_budgets
               (id, project_key, branch, metric, period, limit_value, warn_pct, hard_block,
                starts_at, ends_at, enabled, feature_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO UPDATE SET
                 project_key = EXCLUDED.project_key, branch = EXCLUDED.branch,
                 metric = EXCLUDED.metric, period = EXCLUDED.period,
                 limit_value = EXCLUDED.limit_value, warn_pct = EXCLUDED.warn_pct,
                 hard_block = EXCLUDED.hard_block, starts_at = EXCLUDED.starts_at,
                 ends_at = EXCLUDED.ends_at, enabled = EXCLUDED.enabled,
                 feature_id = EXCLUDED.feature_id
               RETURNING *""",
            (bid, project_key, payload.get("branch") or None, metric, period, limit,
             int(payload.get("warn_pct") or 80), bool(payload.get("hard_block", True)),
             payload.get("starts_at"), payload.get("ends_at"),
             bool(payload.get("enabled", True)), feature_id)))
        row["limit_value"] = float(row["limit_value"])
        row["created_at"] = _iso(row["created_at"])
        row["starts_at"] = _iso(row.get("starts_at"))
        row["ends_at"] = _iso(row.get("ends_at"))
        row["feature_id"] = str(row["feature_id"]) if row.get("feature_id") else None
        return row

    def delete_budget(self, budget_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tracker_budgets WHERE id = %s", (budget_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------ jobs
    def list_jobs(self) -> list[dict]:
        rows = self._fetchall("SELECT * FROM tracker_job_profiles ORDER BY name")
        for row in rows:
            row["max_cost"] = float(row["max_cost"]) if row.get("max_cost") is not None else None
            row["updated_at"] = _iso(row["updated_at"])
        return rows

    def get_job(self, name: str) -> dict | None:
        row = self._fetchone("SELECT * FROM tracker_job_profiles WHERE name = %s", (name,))
        if row:
            row["max_cost"] = float(row["max_cost"]) if row.get("max_cost") is not None else None
            row["updated_at"] = _iso(row["updated_at"])
        return row

    def upsert_job(self, payload: Mapping) -> dict:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("job name is required")
        base = str(payload.get("base_preset") or "medium")
        min_scores = payload.get("min_scores") or {}
        weights = payload.get("weights") or {}
        if not isinstance(min_scores, Mapping) or not isinstance(weights, Mapping):
            raise ValueError("min_scores and weights must be objects")
        row = require(self._fetchone(
            """INSERT INTO tracker_job_profiles
               (name, base_preset, min_scores, weights, min_context, max_cost,
                require_tools, max_latency_p95_ms, min_success_rate, on_no_match, enabled)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (name) DO UPDATE SET
                 base_preset = EXCLUDED.base_preset, min_scores = EXCLUDED.min_scores,
                 weights = EXCLUDED.weights, min_context = EXCLUDED.min_context,
                 max_cost = EXCLUDED.max_cost, require_tools = EXCLUDED.require_tools,
                 max_latency_p95_ms = EXCLUDED.max_latency_p95_ms,
                 min_success_rate = EXCLUDED.min_success_rate,
                 on_no_match = EXCLUDED.on_no_match, enabled = EXCLUDED.enabled,
                 updated_at = now()
               RETURNING *""",
            (name, base, Jsonb(dict(min_scores)), Jsonb(dict(weights)),
             payload.get("min_context"), payload.get("max_cost"),
             payload.get("require_tools"), payload.get("max_latency_p95_ms"),
             payload.get("min_success_rate"),
             str(payload.get("on_no_match") or "error"), bool(payload.get("enabled", True))
              )))
        row["max_cost"] = float(row["max_cost"]) if row.get("max_cost") is not None else None
        row["updated_at"] = _iso(row["updated_at"])
        return row

    def delete_job(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tracker_job_profiles WHERE name = %s", (name,))
            return cur.rowcount > 0

    def rename_job_preset(self, old: str, new: str) -> int:
        """Repoint job profiles at a preset's new name after a rename.

        Only the profile's base preset changes; scores, weights and caps stay
        as they were. Returns how many profiles were updated.
        """
        old = str(old or "").strip()
        new = str(new or "").strip()
        if not old or not new or old == new:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tracker_job_profiles SET base_preset = %s, updated_at = now() "
                "WHERE base_preset = %s", (new, old))
            return cur.rowcount

    # ------------------------------------------------------------------ PR review
    _PR_REVIEW_CONFIG_COLUMNS = frozenset({
        "enabled", "repo_remote", "trigger_actions", "base_branches",
        "selection_kind", "model", "job_profile", "github_token_enc",
        "webhook_secret_enc",
    })
    _PR_REVIEW_CONFIG_JSONB = frozenset({
        "trigger_actions", "base_branches", "github_token_enc", "webhook_secret_enc",
    })
    _PR_REVIEW_CONFIG_NULLABLE_JSONB = frozenset({
        "github_token_enc", "webhook_secret_enc",
    })
    _PR_REVIEW_FINISH_FIELDS = frozenset({
        "status", "served_model", "tokens_in", "tokens_out", "cost_usd", "github_review_id",
    })
    _PR_REVIEW_JOB_TIMESTAMPS = (
        "available_at", "lease_expires_at", "locked_at", "started_at",
        "finished_at", "created_at", "updated_at",
    )

    @staticmethod
    def _pr_review_config_row(row: Mapping) -> dict:
        return {**row, "created_at": _iso(row.get("created_at")),
                "updated_at": _iso(row.get("updated_at"))}

    @staticmethod
    def _pr_review_job_row(row: Mapping) -> dict:
        out = {**row, "id": str(row.get("id"))}
        for field in TrackerStore._PR_REVIEW_JOB_TIMESTAMPS:
            if field in out:
                out[field] = _iso(out[field])
        if out.get("cost_usd") is not None:
            out["cost_usd"] = float(out["cost_usd"])
        return out

    @staticmethod
    def _pr_review_uuid(value: Any) -> uuid.UUID | None:
        try:
            return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except (TypeError, ValueError, AttributeError):
            return None

    @classmethod
    def _pr_review_config_value(cls, column: str, value: Any) -> Any:
        if column not in cls._PR_REVIEW_CONFIG_JSONB:
            return value
        if column in cls._PR_REVIEW_CONFIG_NULLABLE_JSONB and value is None:
            return None
        return Jsonb(value)

    @staticmethod
    def _sanitize_error(value: Any, limit: int) -> str:
        text = str(value or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        return text[:limit]

    def get_pr_review_config(self, project_key: str) -> dict | None:
        row = self._fetchone(
            "SELECT * FROM tracker_pr_review_configs WHERE project_key = %s",
            (project_key,))
        return self._pr_review_config_row(row) if row else None

    def get_pr_review_config_by_repo(self, repo_remote: str) -> dict | None:
        row = self._fetchone(
            "SELECT * FROM tracker_pr_review_configs "
            "WHERE lower(repo_remote) = lower(%s)",
            (repo_remote,))
        return self._pr_review_config_row(row) if row else None

    def get_pr_review_job(self, job_id: str) -> dict | None:
        uid = self._pr_review_uuid(job_id)
        if uid is None:
            return None
        row = self._fetchone(
            "SELECT * FROM tracker_pr_review_jobs WHERE id = %s",
            (uid,))
        return self._pr_review_job_row(row) if row else None

    def upsert_pr_review_config(self, project_key: str,
                                values: Mapping[str, Any]) -> dict:
        unknown = set(values) - self._PR_REVIEW_CONFIG_COLUMNS
        if unknown:
            raise ValueError("unknown PR review config field(s): "
                             + ", ".join(sorted(str(key) for key in unknown)))
        key = (project_key or "").strip()
        if not key:
            raise ValueError("project_key is required")
        project_key = self.resolve_project(key)["key"]
        normalized = {
            column: self._pr_review_config_value(column, values[column])
            for column in values
        }
        try:
            with self._lock, self._conn.transaction():
                existing = self._conn.execute(
                    """SELECT * FROM tracker_pr_review_configs
                       WHERE project_key = %s FOR UPDATE""",
                    (project_key,)).fetchone()
                columns = list(normalized.keys())
                if existing is None:
                    if "repo_remote" not in normalized:
                        raise ValueError("repo_remote is required")
                    placeholders = ", ".join(["%s"] * (len(columns) + 1))
                    params: list[Any] = [project_key] + [
                        normalized[column] for column in columns]
                    row = require(self._conn.execute(
                        "INSERT INTO tracker_pr_review_configs (project_key, "
                        + ", ".join(columns) + f") VALUES ({placeholders}) RETURNING *",
                        tuple(params)).fetchone())
                else:
                    assignments = [f"{column} = %s" for column in columns]
                    assignments.append("updated_at = now()")
                    params = [normalized[column] for column in columns] + [project_key]
                    row = require(self._conn.execute(
                        "UPDATE tracker_pr_review_configs SET "
                        + ", ".join(assignments)
                        + " WHERE project_key = %s RETURNING *",
                        tuple(params)).fetchone())
        except pg_errors.UniqueViolation as exc:
            raise ValueError(
                "repo_remote is already configured for another project") from exc
        return self._pr_review_config_row(row)

    def enqueue_pr_review_job(self, *, job: Mapping[str, Any]) -> tuple[dict, str]:
        project_key = str(job.get("project_key") or "").strip()
        repo_remote = str(job.get("repo_remote") or "").strip()
        if not project_key or not repo_remote:
            raise ValueError("project_key and repo_remote are required")
        raw_id = job.get("id")
        try:
            job_id = str(uuid.UUID(str(raw_id))) if raw_id else str(uuid.uuid4())
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("job id must be a UUID") from exc
        raw_available = job.get("available_at")
        available_at = parse_ts(raw_available) if raw_available is not None else None
        raw_max_attempts = job.get("max_attempts")
        max_attempts = int(raw_max_attempts) if raw_max_attempts is not None else 3
        pr_number = int(job["pr_number"])
        head_sha = str(job["head_sha"])
        delivery_id = str(job["delivery_id"])
        with self._lock, self._conn.transaction():
            inserted = self._conn.execute(
                """INSERT INTO tracker_pr_review_jobs
                   (id, project_key, repo_remote, pr_number, head_sha, base_ref,
                    head_ref, trigger_action, delivery_id, max_attempts, available_at,
                    model, job_profile)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s, now()),%s,%s)
                   ON CONFLICT DO NOTHING
                   RETURNING *""",
                (job_id, project_key, repo_remote, pr_number, head_sha,
                 job.get("base_ref"), job.get("head_ref"), str(job["trigger_action"]),
                 delivery_id, max_attempts, available_at, job.get("model"),
                 job.get("job_profile"))).fetchone()
            if inserted is None:
                existing = self._conn.execute(
                    "SELECT * FROM tracker_pr_review_jobs WHERE delivery_id = %s",
                    (delivery_id,)).fetchone()
                if existing is not None:
                    return self._pr_review_job_row(existing), "duplicate_delivery"
                existing = self._conn.execute(
                    """SELECT * FROM tracker_pr_review_jobs
                       WHERE repo_remote = %s AND pr_number = %s AND head_sha = %s
                       FOR UPDATE""",
                    (repo_remote, pr_number, head_sha)).fetchone()
                if existing is not None:
                    if existing["status"] not in ("superseded", "skipped"):
                        return self._pr_review_job_row(existing), "duplicate_sha"
                    requeued = self._conn.execute(
                        """UPDATE tracker_pr_review_jobs
                           SET status = 'queued', delivery_id = %s,
                               trigger_action = %s, base_ref = %s, head_ref = %s,
                               model = %s, job_profile = %s, max_attempts = %s,
                               attempts = 0, available_at = COALESCE(%s, now()),
                               worker_id = NULL, lease_expires_at = NULL,
                               locked_at = NULL, started_at = NULL,
                               finished_at = NULL, error_code = NULL, error = NULL,
                               served_model = NULL, tokens_in = NULL,
                               tokens_out = NULL, cost_usd = NULL,
                               github_review_id = NULL, updated_at = now()
                           WHERE id = %s RETURNING *""",
                        (delivery_id, str(job["trigger_action"]),
                         job.get("base_ref"), job.get("head_ref"),
                         job.get("model"), job.get("job_profile"), max_attempts,
                         available_at, existing["id"])).fetchone()
                    assert requeued is not None  # RETURNING always yields the row
                    self._conn.execute(
                        """UPDATE tracker_pr_review_jobs
                           SET status = 'superseded', finished_at = now(), updated_at = now()
                           WHERE repo_remote = %s AND pr_number = %s
                             AND status = 'queued' AND head_sha <> %s""",
                        (repo_remote, pr_number, head_sha))
                    return self._pr_review_job_row(requeued), "requeued"
                raise ValueError("could not enqueue PR review job")
            self._conn.execute(
                """UPDATE tracker_pr_review_jobs
                   SET status = 'superseded', finished_at = now(), updated_at = now()
                   WHERE repo_remote = %s AND pr_number = %s
                     AND status = 'queued' AND head_sha <> %s""",
                (repo_remote, pr_number, head_sha))
            return self._pr_review_job_row(inserted), "queued"

    def claim_pr_review_job(self, worker_id: str, lease_seconds: int) -> dict | None:
        lease = max(1, int(lease_seconds))
        row = self._fetchone(
            """UPDATE tracker_pr_review_jobs AS j
               SET status = 'running', attempts = j.attempts + 1,
                   worker_id = %s, started_at = COALESCE(j.started_at, now()),
                   locked_at = now(),
                   lease_expires_at = now() + (%s * interval '1 second'),
                   updated_at = now()
               WHERE j.id = (
                   SELECT id FROM tracker_pr_review_jobs
                   WHERE status = 'queued' AND available_at <= now()
                   ORDER BY available_at, created_at
                   FOR UPDATE SKIP LOCKED
                   LIMIT 1)
               RETURNING j.*""",
            (worker_id, lease))
        return self._pr_review_job_row(row) if row else None

    def renew_pr_review_lease(self, job_id: str, worker_id: str,
                              lease_seconds: int) -> bool:
        uid = self._pr_review_uuid(job_id)
        if uid is None:
            return False
        changed = self._execute_count(
            """UPDATE tracker_pr_review_jobs
               SET lease_expires_at = now() + (%s * interval '1 second'),
                   updated_at = now()
               WHERE id = %s AND worker_id = %s AND status = 'running'""",
            (max(1, int(lease_seconds)), uid, worker_id))
        return changed > 0

    def finish_pr_review_job(self, job_id: str, worker_id: str,
                             result: Mapping[str, Any]) -> bool:
        unknown = set(result) - self._PR_REVIEW_FINISH_FIELDS
        if unknown:
            raise ValueError("unknown PR review result field(s): "
                             + ", ".join(sorted(str(key) for key in unknown)))
        status = str(result.get("status") or "succeeded")
        if status not in {"succeeded", "skipped", "superseded"}:
            raise ValueError("status must be succeeded, skipped or superseded")
        uid = self._pr_review_uuid(job_id)
        if uid is None:
            return False
        assignments = ["status = %s", "finished_at = now()", "lease_expires_at = NULL",
                       "error_code = NULL", "error = NULL", "updated_at = now()"]
        params: list[Any] = [status]
        for field in ("served_model", "tokens_in", "tokens_out", "cost_usd",
                      "github_review_id"):
            if field in result:
                assignments.append(f"{field} = %s")
                params.append(result[field])
        params.extend([uid, worker_id])
        changed = self._execute_count(
            "UPDATE tracker_pr_review_jobs SET " + ", ".join(assignments) +
            " WHERE id = %s AND worker_id = %s AND status = 'running'", params)
        return changed > 0

    def fail_pr_review_job(self, job_id: str, worker_id: str, *, error_code: str,
                           error: str, retryable: bool, backoff_seconds: float,
                           max_backoff_seconds: float,
                           retry_after_seconds: float | None = None) -> dict:
        uid = self._pr_review_uuid(job_id)
        if uid is None:
            raise KeyError(str(job_id))
        code = self._sanitize_error(error_code, 80)
        message = self._sanitize_error(error, 500)
        with self._lock, self._conn.transaction():
            current = self._conn.execute(
                """SELECT * FROM tracker_pr_review_jobs
                   WHERE id = %s AND worker_id = %s AND status = 'running'
                   FOR UPDATE""",
                (uid, worker_id)).fetchone()
            if current is None:
                raise KeyError(str(job_id))
            attempts = int(current["attempts"])
            max_attempts = int(current["max_attempts"])
            if retryable and attempts < max_attempts:
                exponent = max(0, attempts - 1)
                backoff_delay = (max(float(backoff_seconds), 0.0)
                                 * (2 ** exponent))
                retry_after = (max(float(retry_after_seconds), 0.0)
                               if retry_after_seconds is not None else 0.0)
                delay = min(max(float(max_backoff_seconds), 0.0),
                            max(backoff_delay, retry_after))
                row = self._conn.execute(
                    """UPDATE tracker_pr_review_jobs
                       SET status = 'queued', worker_id = NULL, lease_expires_at = NULL,
                           locked_at = NULL,
                           available_at = now() + (%s::double precision * interval '1 second'),
                           error_code = %s, error = %s, updated_at = now()
                       WHERE id = %s RETURNING *""",
                    (delay, code, message, uid)).fetchone()
            else:
                row = self._conn.execute(
                    """UPDATE tracker_pr_review_jobs
                       SET status = 'failed', finished_at = now(),
                           lease_expires_at = NULL, error_code = %s, error = %s,
                           updated_at = now()
                       WHERE id = %s RETURNING *""",
                    (code, message, uid)).fetchone()
            assert row is not None  # RETURNING always yields the updated row
            return self._pr_review_job_row(row)

    def release_pr_review_job(self, job_id: str, worker_id: str) -> bool:
        uid = self._pr_review_uuid(job_id)
        if uid is None:
            return False
        changed = self._execute_count(
            """UPDATE tracker_pr_review_jobs
               SET status = 'queued', worker_id = NULL, lease_expires_at = NULL,
                   locked_at = NULL, available_at = now(),
                   attempts = GREATEST(attempts - 1, 0), updated_at = now()
               WHERE id = %s AND worker_id = %s AND status = 'running'""",
            (uid, worker_id))
        return changed > 0

    def recover_stale_pr_review_jobs(self, backoff_seconds: float = 30.0,
                                     max_backoff_seconds: float = 3600.0) -> int:
        cap = max(float(max_backoff_seconds), 0.0)
        base = max(float(backoff_seconds), 0.0)
        return self._execute_count(
            """UPDATE tracker_pr_review_jobs
               SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'queued' END,
                   finished_at = CASE WHEN attempts >= max_attempts
                                      THEN now() ELSE finished_at END,
                   available_at = CASE WHEN attempts >= max_attempts
                                       THEN available_at
                                       ELSE now() + (LEAST(%s::double precision,
                                                           %s::double precision
                                                           * power(2::double precision,
                                                                   GREATEST(attempts - 1, 0)))
                                                     * interval '1 second') END,
                   lease_expires_at = NULL, worker_id = NULL, locked_at = NULL,
                   error_code = 'lease_expired', error = 'worker lease expired',
                   updated_at = now()
               WHERE status = 'running' AND lease_expires_at IS NOT NULL
                 AND lease_expires_at < now()""",
            (cap, base))

    def supersede_pr_review_jobs(self, repo_remote: str, pr_number: int,
                                 keep_head_sha: str | None = None) -> int:
        sql = ("UPDATE tracker_pr_review_jobs SET status = 'superseded', "
               "finished_at = now(), updated_at = now() "
               "WHERE status = 'queued' AND repo_remote = %s AND pr_number = %s")
        params: list[Any] = [repo_remote, int(pr_number)]
        if keep_head_sha is not None:
            sql += " AND head_sha <> %s"
            params.append(keep_head_sha)
        return self._execute_count(sql, params)

    def supersede_pr_review_jobs_for_project(self, project_key: str) -> int:
        return self._execute_count(
            """UPDATE tracker_pr_review_jobs
               SET status = 'superseded', finished_at = now(), updated_at = now()
               WHERE project_key = %s AND status = 'queued'""",
            (project_key,))

    def list_pr_review_jobs(self, project_key: str, limit: int = 50) -> list[dict]:
        clamped = max(1, min(int(limit), 200))
        rows = self._fetchall(
            """SELECT * FROM tracker_pr_review_jobs WHERE project_key = %s
               ORDER BY created_at DESC LIMIT %s""",
            (project_key, clamped))
        return [self._pr_review_job_row(row) for row in rows]

    def retry_pr_review_job(self, job_id: str) -> dict | None:
        """Requeue a failed job with a fresh attempt budget.

        Returns ``None`` when the job does not exist or is not in ``failed``
        state, so a retry request cannot disturb queued or running work.
        """
        uid = self._pr_review_uuid(job_id)
        if uid is None:
            return None
        row = self._fetchone(
            """UPDATE tracker_pr_review_jobs
               SET status = 'queued', attempts = 0, available_at = now(),
                   worker_id = NULL, lease_expires_at = NULL, locked_at = NULL,
                   started_at = NULL, finished_at = NULL,
                   error_code = NULL, error = NULL,
                   served_model = NULL, tokens_in = NULL, tokens_out = NULL,
                   cost_usd = NULL, github_review_id = NULL, updated_at = now()
               WHERE id = %s AND status = 'failed' RETURNING *""",
            (uid,))
        return self._pr_review_job_row(row) if row else None

    # ------------------------------------------------------------------ presence
    def upsert_presence(self, payload: Mapping) -> dict:
        session = str(payload.get("session") or payload.get("session_id") or "unknown")
        device = str(payload.get("device") or "unknown")
        tool = str(payload.get("tool") or "unknown")
        pid = hashlib.sha1(f"{session}|{device}|{tool}".encode()).hexdigest()
        project = None
        if payload.get("project_key"):
            project = self.resolve_project(payload["project_key"])["key"]
        row = require(self._fetchone(
            """INSERT INTO tracker_presence
               (id, session_id, project_key, branch, device, tool, editor, file, model,
                status, last_seen, metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now(),%s)
               ON CONFLICT (id) DO UPDATE SET
                 project_key = COALESCE(EXCLUDED.project_key, tracker_presence.project_key),
                 branch = COALESCE(EXCLUDED.branch, tracker_presence.branch),
                 editor = COALESCE(EXCLUDED.editor, tracker_presence.editor),
                 file = COALESCE(EXCLUDED.file, tracker_presence.file),
                 model = COALESCE(EXCLUDED.model, tracker_presence.model),
                 status = EXCLUDED.status, last_seen = now(),
                 metadata = tracker_presence.metadata || EXCLUDED.metadata
               RETURNING *""",
            (pid, session, project, payload.get("branch"), device, tool,
             payload.get("editor"), payload.get("file"), payload.get("model"),
             payload.get("status") or "active",
             Jsonb(_clean_metadata(payload.get("metadata") or {})))))
        row["last_seen"] = _iso(row["last_seen"])
        return row

    def presence(self) -> list[dict]:
        cutoff = utcnow() - dt.timedelta(seconds=self.settings.presence_ttl_s)
        rows = self._fetchall(
            "SELECT * FROM tracker_presence WHERE last_seen >= %s ORDER BY last_seen DESC",
            (cutoff,))
        today = dt.datetime.now(self.settings.tz).date()
        stats = {row["session_id"]: row for row in self._fetchall(
            """SELECT session_id, count(*) requests,
                      COALESCE(sum(tokens_in+tokens_out),0) tokens,
                      COALESCE(sum(cost_usd),0) cost
               FROM usage_events WHERE day = %s AND session_id IS NOT NULL
               GROUP BY session_id""", (today,))}
        for row in rows:
            row["last_seen"] = _iso(row["last_seen"])
            spend = stats.get(row["session_id"])
            row["today"] = {
                "requests": int(spend["requests"]) if spend else 0,
                "tokens": int(spend["tokens"]) if spend else 0,
                "cost": float(spend["cost"]) if spend else 0.0,
            }
        return self._redact(rows)

    # ------------------------------------------------------------------ rejected / refresh / stats
    def record_rejected(self, payload: Mapping) -> int:
        row = require(self._fetchone(
            """INSERT INTO tracker_rejected_requests
               (session_id, project_key, missing, path, user_agent)
               VALUES (%s,%s,%s,%s,%s) RETURNING id""",
            (payload.get("session"), payload.get("project_key"),
             Jsonb(payload.get("missing") or []), payload.get("path"),
             payload.get("user_agent"))))
        return int(row["id"])

    def rejected(self, limit: int = 100) -> list[dict]:
        rows = self._fetchall(
            "SELECT * FROM tracker_rejected_requests ORDER BY ts DESC LIMIT %s",
            (min(limit, 1000),))
        for row in rows:
            row["ts"] = _iso(row["ts"])
        return rows

    def clear_rejected(self) -> int:
        """Clear the operational missing-attribution log, not usage history."""
        row = require(self._fetchone(
            "WITH deleted AS (DELETE FROM tracker_rejected_requests RETURNING 1) "
            "SELECT count(*) AS n FROM deleted"))
        return int(row["n"])

    def start_refresh(self, source: str) -> int:
        return int(require(self._fetchone(
            "INSERT INTO tracker_refresh_runs (source) VALUES (%s) RETURNING id",
            (source,)))["id"])

    def finish_refresh(self, run_id: int, status: str, counts: Mapping | None = None,
                       error: str | None = None) -> None:
        self._execute(
            """UPDATE tracker_refresh_runs SET finished_at = now(), status = %s,
                      counts = %s, error = %s WHERE id = %s""",
            (status, Jsonb(dict(counts or {})), error, run_id))

    def refresh_status(self) -> dict:
        rows = self._fetchall(
            "SELECT * FROM tracker_refresh_runs ORDER BY started_at DESC LIMIT 20")
        for row in rows:
            row["started_at"] = _iso(row["started_at"])
            row["finished_at"] = _iso(row["finished_at"])
        return {"runs": rows,
                "last_success": next((r for r in rows if r["status"] == "ok"), None),
                "last_error": next((r for r in rows if r["status"] == "error"), None)}

    def record_model_stat(self, provider: str | None, model: str, success: bool,
                          latency_ms: int | None = None, ttft_ms: int | None = None,
                          error: str | None = None, status: int = 0) -> None:
        self._execute(
            """INSERT INTO router_model_stats
               (provider, model, success, latency_ms, ttft_ms, error, status)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (provider, model, success, latency_ms, ttft_ms,
             (error or "")[:500] or None, int(status or 0)))

    def observed_metrics(self, minutes: int = 1440,
                         providers: Collection[str] | None = None) -> dict[str, dict]:
        """Router-observed latency/success per model over the last ``minutes``.

        ``providers`` narrows the aggregate to models of those providers so the
        per-provider panel does not show numbers from unrelated deployments.
        """
        cutoff = utcnow() - dt.timedelta(minutes=minutes)
        sql = ("""SELECT model, count(*) AS requests,
                      avg(CASE WHEN success THEN 100.0 ELSE 0.0 END) AS success_rate,
                      percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50,
                      percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95,
                      percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms) AS ttft50,
                      avg(CASE WHEN success THEN 0.0 ELSE 100.0 END) AS failure_rate
               FROM router_model_stats WHERE ts >= %s""")
        params: list[Any] = [cutoff]
        if providers:
            sql += " AND provider = ANY(%s)"
            params.append(list(providers))
        rows = self._fetchall(sql + " GROUP BY model", params)
        out: dict[str, dict] = {}
        for row in rows:
            out[row["model"]] = {
                "rt_latency_p50_ms": float(row["p50"]) if row["p50"] is not None else None,
                "rt_latency_p95_ms": float(row["p95"]) if row["p95"] is not None else None,
                "rt_ttft_p50_ms": float(row["ttft50"]) if row["ttft50"] is not None else None,
                "rt_success_rate": float(row["success_rate"] or 0),
                "rt_failure_rate": float(row["failure_rate"] or 0),
                "rt_requests": int(row["requests"]),
            }
        return out

    def recent_failures(self, minutes: int = 60, limit: int = 50) -> list[dict]:
        """Recent failed upstream attempts with their reason and observed latency."""
        minutes = max(1, min(minutes, 60 * 24 * 7))
        cutoff = utcnow() - dt.timedelta(minutes=minutes)
        rows = self._fetchall(
            """SELECT ts, provider, model, status, latency_ms, ttft_ms, error
               FROM router_model_stats
               WHERE ts >= %s AND NOT success
               ORDER BY ts DESC LIMIT %s""",
            (cutoff, min(max(int(limit), 1), 200)))
        return self._redact([{**row, "ts": _iso(row["ts"])} for row in rows])

    def latency_summary(self, minutes: int = 1440) -> dict:
        """Average and p95 call latency plus failure counts, by model and provider.

        Sourced from router-observed attempts (``router_model_stats``) so failed
        calls are included: a failed attempt still has a real observed latency.
        """
        minutes = max(1, min(minutes, 60 * 24 * 30))
        cutoff = utcnow() - dt.timedelta(minutes=minutes)

        def shape(rows: list[dict]) -> list[dict]:
            out = []
            for row in rows:
                out.append({
                    **row,
                    "calls": int(row["calls"]),
                    "failures": int(row["failures"]),
                    "avg_latency_ms": (round(float(row["avg_latency_ms"]), 1)
                                       if row["avg_latency_ms"] is not None else None),
                    "p95_latency_ms": (round(float(row["p95"]), 1)
                                       if row["p95"] is not None else None),
                })
                out[-1].pop("p95", None)
            return out

        models = self._fetchall(
            """SELECT model AS name, provider, count(*) AS calls,
                      count(*) FILTER (WHERE NOT success) AS failures,
                      avg(latency_ms) AS avg_latency_ms,
                      percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95
               FROM router_model_stats
               WHERE ts >= %s AND latency_ms IS NOT NULL
               GROUP BY model, provider ORDER BY calls DESC""", (cutoff,))
        providers = self._fetchall(
            """SELECT provider AS name, count(*) AS calls,
                      count(*) FILTER (WHERE NOT success) AS failures,
                      avg(latency_ms) AS avg_latency_ms,
                      percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95
               FROM router_model_stats
               WHERE ts >= %s AND latency_ms IS NOT NULL
               GROUP BY provider ORDER BY calls DESC""", (cutoff,))
        return {"minutes": minutes, "models": shape(models), "providers": shape(providers)}

    # ------------------------------------------------------------------ feeds
    def record_usage_event(self, payload: Mapping) -> str:
        """Insert one LLM usage record (router mirror / external feed)."""
        parsed_ts = parse_ts(payload.get("ts"))
        raw_id = payload.get("id")
        if raw_id is None or raw_id == "":
            event_id = str(uuid.uuid4())
        elif isinstance(raw_id, str):
            try:
                event_id = str(uuid.UUID(raw_id))
            except ValueError:
                event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, raw_id))
        else:
            raise ValueError("usage event id must be a UUID string")
        project = payload.get("project_id") or payload.get("project")
        repo_remote = normalize_remote(payload.get("repo_remote"))
        project_key = None
        if project:
            project_key = self.resolve_project(
                project, root=payload.get("project_root"),
                remote=repo_remote)["key"]
        tokens_in = int(payload.get("tokens_in") or payload.get("in") or 0)
        tokens_out = int(payload.get("tokens_out") or payload.get("out") or 0)
        self._execute(
            """INSERT INTO usage_events
               (id, ts, day, session_id, project_id, project_root, worktree, kind,
                requested_preset, preset, provider, model, tokens_in, tokens_out,
                cost_usd, estimated, latency_ms, stream, branch, session_directory,
                device, tool, tool_version, job, agent, git_head, git_snapshot_id,
                repo_remote, ttft_ms, outcome, metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                       %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (id) DO NOTHING""",
            (event_id, parsed_ts, parsed_ts.astimezone(self.settings.tz).date(),
             payload.get("session") or payload.get("session_id") or None, project_key,
             payload.get("project_root"), payload.get("worktree") or payload.get("worktree_path"),
             str(payload.get("kind") or "primary"), payload.get("requested_preset"),
             payload.get("preset"), str(payload.get("provider") or "unknown")[:80],
             payload.get("model"), tokens_in, tokens_out,
             float(payload.get("cost_usd") if payload.get("cost_usd") is not None
                   else payload.get("cost") or 0),  # type: ignore[arg-type]
             bool(payload.get("estimated", False)), payload.get("latency_ms"),
             bool(payload.get("stream", False)), payload.get("branch"),
             payload.get("session_directory"), payload.get("device"), payload.get("tool"),
             payload.get("tool_version"), payload.get("job"), payload.get("agent"),
             payload.get("git_head"), payload.get("git_snapshot_id"),
             repo_remote, payload.get("ttft_ms"),
             str(payload.get("outcome") or "success"),
             Jsonb(_clean_metadata(payload.get("metadata") or {}))))
        if project_key:
            self.upsert_presence({
                "session": payload.get("session") or payload.get("session_id") or "router",
                "project_key": project_key, "branch": payload.get("branch"),
                "device": payload.get("device"), "tool": payload.get("tool") or "opencode",
                "model": payload.get("model"), "status": "active",
                "metadata": {"source": "usage"},
            })
        return event_id

    # ------------------------------------------------------------------ stats
    def overview(self, days: int = 30) -> dict:
        clause, params = self._scope(days)
        usage = require(self._fetchone(
            """SELECT COALESCE(sum(tokens_in),0) AS tokens_in,
                      COALESCE(sum(tokens_out),0) AS tokens_out,
                      count(*) AS requests, COALESCE(sum(cost_usd),0) AS cost
               FROM usage_events""" + clause, params))
        hb = require(self._fetchone(
            """SELECT COALESCE(sum(duration_s),0) AS active_s, count(*) AS heartbeats
               FROM tracker_heartbeats""" + clause, params))
        cutoff = utcnow() - dt.timedelta(days=days) if days > 0 else None
        commits = require(self._fetchone(
            "SELECT count(*) AS commits FROM tracker_commits" +
            (" WHERE committed_at >= %s" if cutoff else ""),
            (cutoff,) if cutoff else ()))
        project_count = require(self._fetchone("SELECT count(*) AS n FROM tracker_projects"))["n"]
        active = len(self.presence())
        daily: dict[str, dict] = {}
        for row in self._fetchall(
                """SELECT day, sum(tokens_in) tokens_in, sum(tokens_out) tokens_out,
                          count(*) requests, sum(cost_usd) cost FROM usage_events""" +
                clause + " GROUP BY day", params):
            key = row["day"].isoformat()
            daily.setdefault(key, {"date": key, "tokens": 0, "requests": 0, "cost": 0.0,
                                   "active_s": 0.0})
            daily[key].update(tokens=int(row["tokens_in"]) + int(row["tokens_out"]),
                              requests=int(row["requests"]), cost=float(row["cost"]))
        for row in self._fetchall(
                """SELECT day, sum(duration_s) active_s FROM tracker_heartbeats""" +
                clause + " GROUP BY day", params):
            key = row["day"].isoformat()
            daily.setdefault(key, {"date": key, "tokens": 0, "requests": 0, "cost": 0.0,
                                   "active_s": 0.0})
            daily[key]["active_s"] = float(row["active_s"])
        models = self._fetchall(
            """SELECT model, count(*) requests, sum(tokens_in+tokens_out) tokens,
                      sum(cost_usd) cost FROM usage_events""" + clause +
            " GROUP BY model ORDER BY cost DESC NULLS LAST, requests DESC LIMIT 20", params)
        return {
            "days": days,
            "totals": {
                "requests": int(usage["requests"]),
                "tokens": int(usage["tokens_in"]) + int(usage["tokens_out"]),
                "tokens_in": int(usage["tokens_in"]),
                "tokens_out": int(usage["tokens_out"]),
                "cost": float(usage["cost"]),
                "active_s": float(hb["active_s"]),
                "heartbeats": int(hb["heartbeats"]),
                "commits": int(commits["commits"]),
                "projects": int(project_count),
                "active_sessions": active,
            },
            "daily": sorted(daily.values(), key=lambda x: x["date"]),
            "calendar": self.calendar(min(days, 365) if days > 0 else 365),
            "models": [{**m, "tokens": int(m["tokens"] or 0), "cost": float(m["cost"] or 0),
                        "requests": int(m["requests"])} for m in models],
            "presence": self.presence(),
        }

    def heatmap(self, days: int = 28, project_key: str | None = None) -> dict:
        horizon = days if days > 0 else 365
        cutoff = utcnow() - dt.timedelta(days=horizon)
        hb_params: list[Any] = [cutoff]
        usage_params: list[Any] = [cutoff]
        hb_extra = usage_extra = ""
        if project_key:
            hb_extra = " AND project_key = %s"
            usage_extra = " AND project_id = %s"
            hb_params.append(project_key)
            usage_params.append(project_key)
        heartbeats = self._fetchall(
            "SELECT ts, duration_s, project_key FROM tracker_heartbeats WHERE ts >= %s" +
            hb_extra, hb_params)
        usage = self._fetchall(
            """SELECT ts, latency_ms, cost_usd, project_id FROM usage_events
               WHERE ts >= %s""" + usage_extra, usage_params)
        human: dict[tuple[int, int], list[tuple[float, float]]] = {}
        ai: dict[tuple[int, int], list[tuple[float, float]]] = {}
        cost: dict[tuple[int, int], float] = {}
        requests: dict[tuple[int, int], int] = {}
        tz = self.settings.tz

        def add_bucket(target, start: dt.datetime, end: dt.datetime, tzinfo):
            local = start.astimezone(tzinfo)
            hour_start = local.replace(minute=0, second=0, microsecond=0)
            while hour_start < end.astimezone(tzinfo):
                bucket_end = hour_start + dt.timedelta(hours=1)
                s = max(start, hour_start)
                e = min(end, bucket_end)
                if e > s:
                    # Bucket by the hour actually being accumulated: an
                    # interval crossing local midnight belongs to two weekdays.
                    target.setdefault((hour_start.weekday(), hour_start.hour), []).append(
                        (s.timestamp(), e.timestamp()))
                hour_start = bucket_end

        for row in heartbeats:
            start = row["ts"]
            duration = float(row["duration_s"] or self.settings.heartbeat_interval_s)
            add_bucket(human, start, start + dt.timedelta(seconds=duration), tz)
        for row in usage:
            start = row["ts"]
            duration = max(1, int(row["latency_ms"] or 0)) / 1000.0
            add_bucket(ai, start, start + dt.timedelta(seconds=duration), tz)
            local = start.astimezone(tz)
            key = (local.weekday(), local.hour)
            cost[key] = cost.get(key, 0.0) + float(row["cost_usd"] or 0)
            requests[key] = requests.get(key, 0) + 1
        cells = []
        for weekday in range(7):
            for hour in range(24):
                h = _merge_intervals(human.get((weekday, hour), []))
                a = _merge_intervals(ai.get((weekday, hour), []))
                human_s = _union_length(h)
                ai_s = _union_length(a)
                mixed_s = _intersection_length(h, a)
                cells.append({
                    "weekday": weekday, "hour": hour,
                    "human_s": round(human_s, 2), "ai_s": round(ai_s, 2),
                    "mixed_s": round(mixed_s, 2),
                    "active_s": round(human_s + ai_s - mixed_s, 2),
                    "cost": round(cost.get((weekday, hour), 0.0), 10),
                    "requests": requests.get((weekday, hour), 0),
                })
        max_active = max((c["active_s"] for c in cells), default=0)
        return {"days": horizon, "project_key": project_key, "cells": cells,
                "max_active_s": max_active}

    def project_detail(self, key: str, days: int = 30) -> dict | None:
        # Read-only: a GET must not create a project row. Unknown keys return
        # None so the API can answer 404.
        project = self.get_project(key) or self.lookup_project(key)
        if not project:
            return None
        canonical = project["key"]
        clause, params = self._scope(days, canonical)
        hb_clause, hb_params = self._scope(days, canonical, project_column="project_key")
        usage = require(self._fetchone(
            """SELECT COALESCE(sum(tokens_in),0) tokens_in, COALESCE(sum(tokens_out),0) tokens_out,
                      count(*) requests, COALESCE(sum(cost_usd),0) cost
               FROM usage_events""" + clause, params))
        hb = require(self._fetchone(
            """SELECT COALESCE(sum(duration_s),0) active_s FROM tracker_heartbeats""" +
            hb_clause, hb_params))
        hb_total = require(self._fetchone(
            """SELECT COALESCE(sum(duration_s),0) active_s
               FROM tracker_heartbeats WHERE project_key = %s""", (canonical,)))
        branches = self._fetchall(
            """SELECT COALESCE(branch,'(unknown)') branch, count(*) requests,
                      sum(tokens_in+tokens_out) tokens, sum(cost_usd) cost,
                      max(ts) last_seen FROM usage_events""" + clause +
            " GROUP BY 1 ORDER BY cost DESC", params)
        models = self._fetchall(
            """SELECT COALESCE(model,'(unknown)') model, count(*) requests,
                      sum(tokens_in+tokens_out) tokens, sum(cost_usd) cost
               FROM usage_events""" + clause + " GROUP BY 1 ORDER BY cost DESC LIMIT 20", params)
        devices = self._fetchall(
            """SELECT COALESCE(device,'(unknown)') device, count(*) requests,
                      sum(cost_usd) cost FROM usage_events""" + clause +
            " GROUP BY 1 ORDER BY cost DESC", params)
        tools = self._fetchall(
            """SELECT COALESCE(tool,'(unknown)') tool, count(*) requests,
                      sum(cost_usd) cost FROM usage_events""" + clause +
            " GROUP BY 1 ORDER BY cost DESC", params)
        sessions = self._fetchall(
            """SELECT session_id, max(ts) last_seen, count(*) requests,
                      sum(cost_usd) cost, max(model) model
               FROM usage_events""" + clause +
            " GROUP BY session_id ORDER BY last_seen DESC LIMIT 50", params)
        return self._redact({
            "project": {**project, "created_at": _iso(project.get("created_at")),
                        "updated_at": _iso(project.get("updated_at"))},
            "range": {"days": days},
            "totals": {
                "requests": int(usage["requests"]),
                "tokens": int(usage["tokens_in"]) + int(usage["tokens_out"]),
                "cost": float(usage["cost"]),
                "active_s": float(hb["active_s"]),
                "active_s_total": float(hb_total["active_s"]),
                "commits": len(self.commits(canonical, days, 1000)),
            },
            "branches": branches, "models": models, "devices": devices,
            "tools": tools, "sessions": sessions,
            "commits": self.commits(canonical, days),
            "uncommitted": self.uncommitted(canonical),
            "budgets": self.list_budgets(canonical),
            "heatmap": self.heatmap(days, canonical),
        })

    def time_breakdown(self, days: int = 30, project_key: str | None = None) -> dict:
        """Human-only, AI-only and mixed active time from interval unions."""
        cutoff = utcnow() - dt.timedelta(days=days) if days > 0 else dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        hb_sql = "SELECT ts, duration_s FROM tracker_heartbeats WHERE ts >= %s"
        usage_sql = "SELECT ts, latency_ms FROM usage_events WHERE ts >= %s"
        hb_params: list[Any] = [cutoff]
        usage_params: list[Any] = [cutoff]
        if project_key:
            hb_sql += " AND project_key = %s"
            usage_sql += " AND project_id = %s"
            hb_params.append(project_key)
            usage_params.append(project_key)
        human = _merge_intervals(
            (row["ts"].timestamp(),
             (row["ts"] + dt.timedelta(seconds=float(row["duration_s"] or 0))).timestamp())
            for row in self._fetchall(hb_sql, hb_params))
        ai = _merge_intervals(
            (row["ts"].timestamp(),
             (row["ts"] + dt.timedelta(seconds=max(1, int(row["latency_ms"] or 0)) / 1000)).timestamp())
            for row in self._fetchall(usage_sql, usage_params))
        mixed = _intersection_length(human, ai)
        human_total = _union_length(human)
        ai_total = _union_length(ai)
        return {
            "human_s": round(human_total - mixed, 2),
            "ai_s": round(ai_total - mixed, 2),
            "mixed_s": round(mixed, 2),
            "human_total_s": round(human_total, 2),
            "ai_total_s": round(ai_total, 2),
            "active_s": round(human_total + ai_total - mixed, 2),
        }

    def day_cells(self, date: str, project_key: str | None = None) -> dict:
        """One local day in 10-minute cells (144 cells) for the day heatmap."""
        try:
            day = dt.date.fromisoformat(str(date)[:10])
        except ValueError as exc:
            raise ValueError("date must be YYYY-MM-DD") from exc
        start = dt.datetime.combine(day, dt.time.min, tzinfo=self.settings.tz)
        end = start + dt.timedelta(days=1)
        hb_sql = ("SELECT ts, duration_s FROM tracker_heartbeats "
                  "WHERE ts >= %s AND ts < %s")
        usage_sql = ("SELECT ts, latency_ms, cost_usd FROM usage_events "
                     "WHERE ts >= %s AND ts < %s")
        hb_params: list[Any] = [start, end]
        usage_params: list[Any] = [start, end]
        if project_key:
            hb_sql += " AND project_key = %s"
            usage_sql += " AND project_id = %s"
            hb_params.append(project_key)
            usage_params.append(project_key)
        human: dict[int, list[tuple[float, float]]] = {}
        ai: dict[int, list[tuple[float, float]]] = {}
        cost: dict[int, float] = {}
        requests: dict[int, int] = {}
        def split(target: dict[int, list[tuple[float, float]]],
                  item_start: dt.datetime, item_end: dt.datetime) -> None:
            # Clamp to the day and split across every 10-minute cell the
            # interval overlaps, so a long heartbeat never lands in a single
            # cell.
            s0 = max(item_start, start)
            e0 = min(item_end, end)
            if e0 <= s0:
                return
            index = int((s0 - start).total_seconds() // 600)
            while index < 144:
                c_start = start + dt.timedelta(minutes=index * 10)
                c_end = c_start + dt.timedelta(minutes=10)
                if c_start >= e0:
                    break
                cs = max(s0, c_start)
                ce = min(e0, c_end)
                if ce > cs:
                    target.setdefault(index, []).append((cs.timestamp(), ce.timestamp()))
                index += 1

        for row in self._fetchall(hb_sql, hb_params):
            item_start = row["ts"]
            item_end = item_start + dt.timedelta(seconds=float(row["duration_s"] or 0))
            split(human, item_start, item_end)
        for row in self._fetchall(usage_sql, usage_params):
            item_start = row["ts"]
            item_end = item_start + dt.timedelta(
                seconds=max(1, int(row["latency_ms"] or 0)) / 1000)
            split(ai, item_start, item_end)
            index = min(max(int((item_start - start).total_seconds() // 600), 0), 143)
            cost[index] = cost.get(index, 0.0) + float(row["cost_usd"] or 0)
            requests[index] = requests.get(index, 0) + 1
        cells = []
        for index in range(144):
            h = _merge_intervals(human.get(index, []))
            a = _merge_intervals(ai.get(index, []))
            mixed = _intersection_length(h, a)
            cells.append({
                "start": (start + dt.timedelta(minutes=index * 10)).isoformat(),
                # Same semantics as heatmap(): human_s includes time that was
                # also spent with AI, mixed_s reports the overlap.
                "human_s": round(_union_length(h), 2),
                "ai_s": round(_union_length(a), 2),
                "mixed_s": round(mixed, 2),
                "cost": round(cost.get(index, 0.0), 10),
                "requests": requests.get(index, 0),
            })
        return {"date": day.isoformat(), "project_key": project_key, "cells": cells,
                "granularity_s": 600}

    def calendar(self, days: int = 365, project_key: str | None = None) -> dict:
        """Per-day totals for the day/week heatmap and a rolling year view."""
        days = max(1, min(days, 730))
        end = dt.datetime.now(self.settings.tz).date()
        start = end - dt.timedelta(days=days - 1)
        usage_sql = ("""SELECT day, sum(tokens_in+tokens_out) AS tokens, count(*) AS requests,
                               sum(cost_usd) AS cost FROM usage_events WHERE day >= %s""")
        hb_sql = ("SELECT day, sum(duration_s) AS active_s FROM tracker_heartbeats "
                  "WHERE day >= %s")
        usage_params: list[Any] = [start]
        hb_params: list[Any] = [start]
        if project_key:
            usage_sql += " AND project_id = %s"
            hb_sql += " AND project_key = %s"
            usage_params.append(project_key)
            hb_params.append(project_key)
        buckets: dict[str, dict] = {
            (start + dt.timedelta(days=i)).isoformat(): {
                "date": (start + dt.timedelta(days=i)).isoformat(), "tokens": 0,
                "requests": 0, "cost": 0.0, "active_s": 0.0, "commits": 0}
            for i in range(days)}
        for row in self._fetchall(usage_sql + " GROUP BY day", usage_params):
            key = row["day"].isoformat()
            if key in buckets:
                buckets[key].update(tokens=int(row["tokens"] or 0),
                                    requests=int(row["requests"] or 0),
                                    cost=float(row["cost"] or 0))
        for row in self._fetchall(hb_sql + " GROUP BY day", hb_params):
            key = row["day"].isoformat()
            if key in buckets:
                buckets[key]["active_s"] = float(row["active_s"] or 0)
        commit_sql = "SELECT committed_at FROM tracker_commits WHERE committed_at >= %s"
        commit_params: list[Any] = [dt.datetime.combine(start, dt.time.min,
                                                        tzinfo=self.settings.tz)]
        if project_key:
            commit_sql += " AND project_key = %s"
            commit_params.append(project_key)
        for row in self._fetchall(commit_sql, commit_params):
            key = row["committed_at"].astimezone(self.settings.tz).date().isoformat()
            if key in buckets:
                buckets[key]["commits"] += 1
        return {"days": days, "project_key": project_key,
                "cells": list(buckets.values())}

    # ------------------------------------------------------------------ stats
    def timeline(self, days: int = 30, project_key: str | None = None,
                 limit: int = 100) -> list[dict]:
        where = ["1=1"]
        params: list[Any] = []
        if days > 0:
            where.append("c.committed_at >= %s")
            params.append(utcnow() - dt.timedelta(days=days))
        if project_key:
            where.append("c.project_key = %s")
            params.append(project_key)
        rows = self._fetchall(
            f"""SELECT c.*, COALESCE(a.requests,0) ai_requests,
                       COALESCE(a.tokens,0) ai_tokens, COALESCE(a.cost,0) ai_cost
                FROM tracker_commits c
                LEFT JOIN (SELECT cu.commit_id, count(*) requests,
                                  sum(u.tokens_in+u.tokens_out) tokens,
                                  sum(u.cost_usd) cost
                           FROM tracker_commit_usage cu
                           JOIN usage_events u ON u.id = cu.usage_event_id
                           GROUP BY cu.commit_id) a ON a.commit_id = c.id
                WHERE {' AND '.join(where)}
                ORDER BY c.committed_at DESC LIMIT %s""",
            params + [min(limit, 1000)])
        for row in rows:
            row["committed_at"] = _iso(row["committed_at"])
            row["observed_at"] = _iso(row["observed_at"])
            row["ai"] = {"requests": int(row.pop("ai_requests")),
                         "tokens": int(row.pop("ai_tokens")),
                         "cost": float(row.pop("ai_cost"))}
        return self._redact(rows)

    def sessions(self, days: int = 30, project_key: str | None = None,
                 limit: int = 100) -> list[dict]:
        clause, params = self._scope(days, project_key)
        rows = self._fetchall(
            """SELECT session_id, max(ts) AS last_seen, min(ts) AS first_seen,
                      count(*) AS requests, sum(tokens_in+tokens_out) AS tokens,
                      sum(cost_usd) AS cost, max(project_id) AS project,
                      max(branch) AS branch, max(device) AS device,
                      max(tool) AS tool, max(model) AS model, max(job) AS job
               FROM usage_events""" + clause +
            " GROUP BY session_id ORDER BY last_seen DESC LIMIT %s",
            params + [min(limit, 1000)])
        for row in rows:
            row["first_seen"] = _iso(row["first_seen"])
            row["last_seen"] = _iso(row["last_seen"])
            row["tokens"] = int(row["tokens"] or 0)
            row["cost"] = float(row["cost"] or 0)
            row["requests"] = int(row["requests"])
        return self._redact(rows)

    def breakdown(self, dimension: str, days: int = 30,
                  project_key: str | None = None) -> list[dict]:
        columns = {
            "model": "COALESCE(model, '(unknown)')",
            "provider": "COALESCE(provider, '(unknown)')",
            "device": "COALESCE(device, '(unknown)')",
            "tool": "COALESCE(tool, '(unknown)')",
            "job": "COALESCE(job, '(none)')",
            "branch": "COALESCE(branch, '(unknown)')",
            "kind": "COALESCE(kind, 'primary')",
            "project": "COALESCE(project_id, '(unassigned)')",
            "session": "COALESCE(session_id, '(unknown)')",
        }
        column = columns.get(dimension)
        if not column:
            raise ValueError("unknown breakdown dimension")
        clause, params = self._scope(days, project_key)
        rows = self._fetchall(
            f"""SELECT {column} AS name, count(*) AS requests,
                       sum(tokens_in+tokens_out) AS tokens, sum(cost_usd) AS cost
                FROM usage_events""" + clause +
            " GROUP BY 1 ORDER BY cost DESC NULLS LAST, requests DESC", params)
        return [{**row, "requests": int(row["requests"]),
                 "tokens": int(row["tokens"] or 0), "cost": float(row["cost"] or 0)}
                for row in rows]

    def spend_between(self, start: dt.datetime, end: dt.datetime) -> dict:
        usage = require(self._fetchone(
            """SELECT count(*) requests, COALESCE(sum(tokens_in),0) tokens_in,
                      COALESCE(sum(tokens_out),0) tokens_out,
                      COALESCE(sum(cost_usd),0) cost
               FROM usage_events WHERE ts >= %s AND ts < %s""", (start, end)))
        return {"requests": int(usage["requests"]),
                "tokens": int(usage["tokens_in"]) + int(usage["tokens_out"]),
                "tokens_in": int(usage["tokens_in"]),
                "tokens_out": int(usage["tokens_out"]),
                "cost": float(usage["cost"]), "start": _iso(start), "end": _iso(end)}

    def cost_percentile(self, days: int = 7, quantile: float = 0.99) -> float:
        row = require(self._fetchone(
            """SELECT percentile_cont(%s) WITHIN GROUP (ORDER BY cost_usd) AS q
               FROM usage_events
               WHERE ts >= now() - (%s || ' days')::interval AND cost_usd > 0""",
            (quantile, days)))
        return float(row["q"]) if row["q"] is not None else 0.0

    def outlier_requests(self, threshold: float, hours: int = 24,
                         limit: int = 20) -> list[dict]:
        rows = self._fetchall(
            """SELECT id, ts, session_id, project_id, branch, model, provider, kind,
                      tokens_in, tokens_out, cost_usd, latency_ms, device, tool
               FROM usage_events
               WHERE ts >= now() - (%s || ' hours')::interval AND cost_usd >= %s
               ORDER BY cost_usd DESC LIMIT %s""",
            (hours, max(threshold, 0.0), min(limit, 200)))
        return [{**row, "id": str(row["id"]), "ts": _iso(row["ts"]),
                 "cost": float(row["cost_usd"])} for row in rows]

    def recent_window(self, minutes: int = 60, bucket_minutes: int = 1,
                      project_key: str | None = None, limit: int = 60) -> dict:
        """Totals, minute buckets and the newest events for the live screens."""
        minutes = max(1, min(minutes, 60 * 24 * 7))
        since = utcnow() - dt.timedelta(minutes=minutes)
        clause = "ts >= %s"
        params: list[Any] = [since]
        if project_key:
            clause += " AND project_id = %s"
            params.append(project_key)
        rows = self._fetchall(
            """SELECT id, ts, session_id, project_id, branch, provider, model, kind,
                      tokens_in, tokens_out, cost_usd, latency_ms, ttft_ms, device, tool,
                      outcome, job
               FROM usage_events WHERE """ + clause + " ORDER BY ts DESC", params)
        bucket_minutes = max(1, min(bucket_minutes, 60))
        buckets: dict[str, dict] = {}
        totals = {"requests": 0, "tokens": 0, "cost": 0.0, "errors": 0}
        for row in rows:
            ts = row["ts"].astimezone(dt.timezone.utc)
            slot = ts.replace(second=0, microsecond=0)
            slot -= dt.timedelta(minutes=slot.minute % bucket_minutes)
            key = slot.isoformat()
            item = buckets.setdefault(key, {"t": key, "requests": 0, "tokens": 0,
                                            "cost": 0.0, "errors": 0})
            tokens = int(row["tokens_in"] or 0) + int(row["tokens_out"] or 0)
            cost = float(row["cost_usd"] or 0)
            item["requests"] += 1
            item["tokens"] += tokens
            item["cost"] += cost
            totals["requests"] += 1
            totals["tokens"] += tokens
            totals["cost"] += cost
            if row["outcome"] and row["outcome"] != "success":
                item["errors"] += 1
                totals["errors"] += 1
        for item in buckets.values():
            item["cost"] = round(item["cost"], 10)
        recent = [{**row, "id": str(row["id"]), "ts": _iso(row["ts"]),
                   "cost": float(row["cost_usd"] or 0),
                   "tokens": int(row["tokens_in"] or 0) + int(row["tokens_out"] or 0)}
                  for row in rows[:min(limit, 200)]]
        latency = self.latency_summary(minutes)
        failures = self.recent_failures(minutes, limit=20)
        totals["failures"] = sum(item["failures"] for item in latency["providers"])
        totals["cost"] = round(totals["cost"], 10)
        return self._redact({"minutes": minutes, "bucket_minutes": bucket_minutes,
                             "totals": totals,
                             "buckets": [buckets[k] for k in sorted(buckets)],
                             "recent": recent,
                             "failures": failures,
                             "latency": latency})

    # ------------------------------------------------------------------ usage rows
    def usage_events(self, project_key: str, days: int = 30, limit: int = 200,
                     offset: int = 0) -> list[dict]:
        """Raw per-request usage rows for one project, newest first.

        Read-only: aliases resolve to their canonical project but an unknown key
        simply returns no rows instead of creating a project.  Only the
        operational metadata needed by the Requests table is selected.
        """
        key = (project_key or "").strip()
        if not key:
            raise ValueError("project_key is required")
        project = self.lookup_project(key)
        clause, params = self._scope(days, project["key"] if project else key)
        rows = self._fetchall(
            f"SELECT {_USAGE_EVENT_COLUMNS} FROM usage_events" + clause +
            " ORDER BY ts DESC LIMIT %s OFFSET %s",
            params + [min(max(int(limit), 1), 500), max(int(offset), 0)])
        return self._redact([_usage_event_row(row) for row in rows])

    def unassigned_usage(self, days: int = 30, limit: int = 200) -> list[dict]:
        """Usage rows with no project attribution, newest first."""
        clause, params = self._scope(days)
        clause = (clause + " AND " if clause else " WHERE ") + "project_id IS NULL"
        rows = self._fetchall(
            f"SELECT {_USAGE_EVENT_COLUMNS} FROM usage_events" + clause +
            " ORDER BY ts DESC LIMIT %s",
            params + [min(max(int(limit), 1), 500)])
        return self._redact([_usage_event_row(row) for row in rows])

    def assign_usage_project(self, event_id: str, project_key: str) -> dict:
        """Attach one stored usage event to a project.

        Only ``project_id`` changes; tokens, cost, latency and every other
        measured field stay immutable.  ``resolve_project`` follows the same
        precedent as ``merge_projects`` for attribution edits, and an unknown
        event raises ``KeyError`` so the API can answer 404.
        """
        key = (project_key or "").strip()
        if not key:
            raise ValueError("project_key is required")
        try:
            eid = uuid.UUID(str(event_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise KeyError(str(event_id)) from exc
        project = self.resolve_project(key)
        row = self._fetchone(
            """UPDATE usage_events SET project_id = %s
               WHERE id = %s AND project_id IS NULL
               RETURNING id, project_id""",
            (project["key"], eid))
        if not row:
            existing = self._fetchone(
                "SELECT project_id FROM usage_events WHERE id = %s", (eid,))
            if existing is None:
                raise KeyError(str(event_id))
            raise UsageConflict("usage event is already assigned to a project")
        return {
            "ok": True,
            "event": {"id": str(row["id"]), "project_id": row["project_id"]},
            "project": {"key": project["key"],
                        "display_name": project.get("display_name")},
        }

    def assign_usage_projects(self, event_ids: list[str], project_key: str) -> dict:
        """Attach many stored, still-unassigned usage events to one project.

        The bulk form of :meth:`assign_usage_project`: a single statement moves
        every selected event, and only ``project_id`` changes so tokens, cost,
        latency and the rest of each record stay immutable.  Ids that are unknown
        or already carry a project are reported as ``skipped`` rather than
        failing the batch, so a stale list in the UI cannot undo a good assign.
        """
        key = (project_key or "").strip()
        if not key:
            raise ValueError("project_key is required")
        if not isinstance(event_ids, (list, tuple)):
            raise ValueError("event_ids must be a list of usage event ids")
        wanted: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for raw in event_ids:
            try:
                eid = uuid.UUID(str(raw))
            except (TypeError, ValueError, AttributeError) as exc:
                raise ValueError(f"invalid usage event id: {raw}") from exc
            if eid not in seen:
                seen.add(eid)
                wanted.append(eid)
        if not wanted:
            raise ValueError("select at least one usage event")
        if len(wanted) > 500:
            raise ValueError("at most 500 usage events can be assigned at once")
        project = self.resolve_project(key)
        rows = self._fetchall(
            """UPDATE usage_events SET project_id = %s
               WHERE id = ANY(%s) AND project_id IS NULL
               RETURNING id""",
            (project["key"], wanted))
        assigned = [str(row["id"]) for row in rows]
        return {
            "ok": True,
            "assigned": len(assigned),
            "skipped": len(wanted) - len(assigned),
            "event_ids": assigned,
            "project": {"key": project["key"],
                        "display_name": project.get("display_name")},
        }

    def project_model_matrix(self, days: int = 30) -> list[dict]:
        clause, params = self._scope(days)
        rows = self._fetchall(
            """SELECT COALESCE(project_id, '(unassigned)') AS project,
                      COALESCE(model, '(unknown)') AS model,
                      count(*) AS requests, COALESCE(sum(cost_usd), 0) AS cost
               FROM usage_events""" + clause +
            " GROUP BY 1, 2 ORDER BY cost DESC NULLS LAST LIMIT 500", params)
        return [{"project": row["project"], "model": row["model"],
                 "requests": int(row["requests"]), "cost": float(row["cost"])}
                for row in rows]

    def today_summary(self) -> dict:
        today = dt.datetime.now(self.settings.tz).date()
        usage = require(self._fetchone(
            """SELECT count(*) requests, COALESCE(sum(tokens_in+tokens_out),0) tokens,
                      COALESCE(sum(cost_usd),0) cost FROM usage_events WHERE day = %s""",
            (today,)))
        hb = require(self._fetchone(
            "SELECT COALESCE(sum(duration_s),0) active_s FROM tracker_heartbeats WHERE day = %s",
            (today,)))
        return {"date": today.isoformat(), "requests": int(usage["requests"]),
                "tokens": int(usage["tokens"]), "cost": float(usage["cost"]),
                "active_s": float(hb["active_s"])}

    def heartbeats_between(self, start: dt.datetime, end: dt.datetime,
                           project_key: str | None = None,
                           limit: int = 5000) -> list[dict]:
        sql = ("SELECT * FROM tracker_heartbeats WHERE ts >= %s AND ts < %s")
        params: list[Any] = [start, end]
        if project_key:
            sql += " AND project_key = %s"
            params.append(project_key)
        rows = self._fetchall(sql + " ORDER BY ts LIMIT %s", params + [min(limit, 20000)])
        for row in rows:
            row["ts"] = _iso(row["ts"])
            row["day"] = _iso(row["day"])
        return self._redact(rows)

    def project_files(self, project_key: str, days: int = 30,
                      limit: int = 50) -> list[dict]:
        where = ["c.project_key = %s"]
        params: list[Any] = [project_key]
        if days > 0:
            where.append("c.committed_at >= %s")
            params.append(utcnow() - dt.timedelta(days=days))
        rows = self._fetchall(
            """SELECT f.path, count(*) AS touches, sum(f.additions) AS additions,
                      sum(f.deletions) AS deletions, max(c.committed_at) AS last_touched
               FROM tracker_commit_files f JOIN tracker_commits c ON c.id = f.commit_id
               WHERE """ + " AND ".join(where) +
            " GROUP BY f.path ORDER BY touches DESC, additions DESC LIMIT %s",
            params + [min(limit, 500)])
        for row in rows:
            row["last_touched"] = _iso(row["last_touched"])
            row["touches"] = int(row["touches"])
            row["additions"] = int(row["additions"] or 0)
            row["deletions"] = int(row["deletions"] or 0)
        return rows

    # ------------------------------------------------------------------ model stats
    def provider_models(self, days: int = 30,
                        project_key: str | None = None) -> dict:
        """Usage/cost per model, grouped by provider, with each model's share."""
        clause, params = self._scope(days, project_key)
        rows = self._fetchall(
            """SELECT COALESCE(provider, '(unknown)') AS provider,
                      COALESCE(model, '(unknown)') AS model,
                      count(*) AS requests,
                      COALESCE(sum(tokens_in), 0) AS tokens_in,
                      COALESCE(sum(tokens_out), 0) AS tokens_out,
                      COALESCE(sum(cost_usd), 0) AS cost
               FROM usage_events""" + clause +
            " GROUP BY 1, 2 ORDER BY 1, cost DESC, requests DESC", params)
        observed = self.observed_metrics(providers={row["provider"] for row in rows})
        providers: dict[str, dict] = {}
        total_cost = 0.0
        for row in rows:
            entry = providers.setdefault(row["provider"], {
                "provider": row["provider"], "requests": 0, "tokens": 0,
                "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "models": []})
            item = {
                "model": row["model"],
                "requests": int(row["requests"]),
                "tokens_in": int(row["tokens_in"]),
                "tokens_out": int(row["tokens_out"]),
                "tokens": int(row["tokens_in"]) + int(row["tokens_out"]),
                "cost": float(row["cost"]),
                "observed": observed.get(row["model"]),
            }
            entry["models"].append(item)
            entry["requests"] += item["requests"]
            entry["tokens_in"] += item["tokens_in"]
            entry["tokens_out"] += item["tokens_out"]
            entry["tokens"] += item["tokens"]
            entry["cost"] += item["cost"]
            total_cost += item["cost"]
        out = sorted(providers.values(), key=lambda p: p["cost"], reverse=True)
        for provider in out:
            provider["cost"] = round(provider["cost"], 10)
            for item in provider["models"]:
                item["cost"] = round(item["cost"], 10)
                item["share"] = round(item["cost"] / total_cost * 100, 2) if total_cost else 0.0
        return {"days": days, "project_key": project_key,
                "total_cost": round(total_cost, 10), "providers": out}

    def model_detail(self, model: str, days: int = 90,
                     project_key: str | None = None) -> dict:
        """Everything the UI needs for one model: totals, cost history, breakdowns."""
        where = ["model = %s"]
        params: list[Any] = [model]
        if days > 0:
            where.append("day >= %s")
            params.append(dt.datetime.now(self.settings.tz).date()
                          - dt.timedelta(days=days - 1))
        if project_key:
            where.append("project_id = %s")
            params.append(project_key)
        clause = " WHERE " + " AND ".join(where)
        totals = require(self._fetchone(
            """SELECT count(*) AS requests,
                      COALESCE(sum(tokens_in), 0) AS tokens_in,
                      COALESCE(sum(tokens_out), 0) AS tokens_out,
                      COALESCE(sum(cost_usd), 0) AS cost,
                      percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50,
                      percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95,
                      percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms) AS ttft_p50,
                      avg(CASE WHEN outcome = 'success' THEN 100.0 ELSE 0.0 END) AS success_rate
               FROM usage_events""" + clause, params))
        daily = self._fetchall(
            """SELECT day, count(*) AS requests, COALESCE(sum(tokens_in), 0) AS tokens_in,
                      COALESCE(sum(tokens_out), 0) AS tokens_out,
                      COALESCE(sum(cost_usd), 0) AS cost
               FROM usage_events""" + clause + " GROUP BY day ORDER BY day", params)

        def group(column: str, limit: int = 20) -> list[dict]:
            rows = self._fetchall(
                f"""SELECT COALESCE({column}, '(unknown)') AS name, count(*) AS requests,
                           COALESCE(sum(tokens_in + tokens_out), 0) AS tokens,
                           COALESCE(sum(cost_usd), 0) AS cost
                    FROM usage_events""" + clause +
                " GROUP BY 1 ORDER BY cost DESC NULLS LAST, requests DESC LIMIT %s",
                params + [limit])
            return [{"name": r["name"], "requests": int(r["requests"]),
                     "tokens": int(r["tokens"]), "cost": float(r["cost"])} for r in rows]

        sessions = self._fetchall(
            """SELECT session_id, count(*) AS requests, max(ts) AS last_seen,
                      COALESCE(sum(cost_usd), 0) AS cost
               FROM usage_events""" + clause +
            " GROUP BY session_id ORDER BY last_seen DESC LIMIT 25", params)
        return {
            "model": model,
            "range": {"days": days, "project_key": project_key},
            "totals": {
                "requests": int(totals["requests"]),
                "tokens_in": int(totals["tokens_in"]),
                "tokens_out": int(totals["tokens_out"]),
                "tokens": int(totals["tokens_in"]) + int(totals["tokens_out"]),
                "cost": float(totals["cost"]),
                "latency_p50_ms": float(totals["p50"]) if totals["p50"] is not None else None,
                "latency_p95_ms": float(totals["p95"]) if totals["p95"] is not None else None,
                "ttft_p50_ms": float(totals["ttft_p50"]) if totals["ttft_p50"] is not None else None,
                "success_rate": float(totals["success_rate"] or 0),
            },
            "daily": [{"date": r["day"].isoformat(), "requests": int(r["requests"]),
                       "tokens_in": int(r["tokens_in"]), "tokens_out": int(r["tokens_out"]),
                       "tokens": int(r["tokens_in"]) + int(r["tokens_out"]),
                       "cost": float(r["cost"])} for r in daily],
            "providers": group("provider"),
            "projects": group("project_id"),
            "devices": group("device"),
            "tools": group("tool"),
            "jobs": group("job"),
            "kinds": group("kind"),
            "sessions": [{"session_id": r["session_id"], "requests": int(r["requests"]),
                          "cost": float(r["cost"]), "last_seen": _iso(r["last_seen"])}
                         for r in sessions],
            "observed": self.observed_metrics().get(model),
        }

    # ------------------------------------------------------------------ web auth
    def owner_hash(self) -> str | None:
        row = self._fetchone("SELECT password_hash FROM tracker_owner WHERE id = 1")
        return str(row["password_hash"]) if row else None

    def has_owner(self) -> bool:
        return self.owner_hash() is not None

    def set_owner_password(self, password_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO tracker_owner (id, password_hash) VALUES (1, %s)
                   ON CONFLICT (id) DO UPDATE SET password_hash = EXCLUDED.password_hash,
                     updated_at = now()""",
                (password_hash,))

    def create_web_session(self, token_hash: str, expires_at: dt.datetime,
                           user_agent: str | None = None, ip: str | None = None) -> dict:
        session_id = uuid.uuid4()
        row = require(self._fetchone(
            """INSERT INTO tracker_web_sessions
               (id, token_hash, expires_at, user_agent, ip)
               VALUES (%s,%s,%s,%s,%s) RETURNING *""",
            (session_id, token_hash, expires_at, (user_agent or "")[:400] or None, ip)))
        session_id_ = row["id"]
        self._execute("DELETE FROM tracker_web_sessions WHERE expires_at < now()")
        return {**row, "id": str(session_id_)}

    def resolve_web_session(self, token_hash: str) -> dict | None:
        return self._fetchone(
            """SELECT * FROM tracker_web_sessions
               WHERE token_hash = %s AND expires_at > now()""", (token_hash,))

    def touch_web_session(self, session_id: str) -> None:
        self._execute(
            """UPDATE tracker_web_sessions SET last_seen_at = now()
               WHERE id = %s AND last_seen_at < now() - interval '1 minute'""",
            (session_id,))

    def list_web_sessions(self) -> list[dict]:
        rows = self._fetchall(
            """SELECT id, created_at, last_seen_at, expires_at, user_agent, ip
               FROM tracker_web_sessions WHERE expires_at > now()
               ORDER BY last_seen_at DESC""")
        return [{**row, "id": str(row["id"]), "created_at": _iso(row["created_at"]),
                 "last_seen_at": _iso(row["last_seen_at"]),
                 "expires_at": _iso(row["expires_at"])} for row in rows]

    def revoke_web_session(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tracker_web_sessions WHERE id = %s", (session_id,))
            return cur.rowcount > 0

    def revoke_other_web_sessions(self, keep_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tracker_web_sessions WHERE id <> %s", (keep_id,))
            return cur.rowcount

    # ------------------------------------------------------------------ passkeys
    def create_passkey_challenge(self, challenge: str, kind: str,
                                 ttl_s: int = 300) -> str:
        challenge_id = uuid.uuid4()
        self._execute(
            """INSERT INTO tracker_passkey_challenges (id, challenge, kind, expires_at)
               VALUES (%s,%s,%s, now() + (%s * interval '1 second'))""",
            (challenge_id, challenge, kind, max(1, int(ttl_s))))
        self._execute(
            "DELETE FROM tracker_passkey_challenges WHERE expires_at < now()")
        return str(challenge_id)

    def consume_passkey_challenge(self, challenge_id: str, kind: str) -> str | None:
        """Delete and return a challenge, so every challenge is used at most once."""
        try:
            uid = uuid.UUID(str(challenge_id))
        except (ValueError, TypeError, AttributeError):
            return None
        row = self._fetchone(
            """DELETE FROM tracker_passkey_challenges
               WHERE id = %s AND kind = %s AND expires_at > now()
               RETURNING challenge""", (uid, kind))
        return str(row["challenge"]) if row else None

    def list_passkeys(self) -> list[dict]:
        rows = self._fetchall(
            """SELECT id, credential_id, label, transports, aaguid, fmt, device_type,
                      backed_up, user_verified, sign_count, created_at, last_used_at
               FROM tracker_passkeys ORDER BY created_at""")
        return [{**row, "id": str(row["id"]),
                 "created_at": _iso(row["created_at"]),
                 "last_used_at": _iso(row["last_used_at"])}
                for row in rows]

    def add_passkey(self, record: dict, label: str, ip: str | None = None,
                    user_agent: str | None = None) -> dict:
        passkey_id = uuid.uuid4()
        row = require(self._fetchone(
            """INSERT INTO tracker_passkeys
               (id, credential_id, public_key, sign_count, aaguid, fmt, label,
                transports, device_type, backed_up, user_verified, ip, user_agent)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (passkey_id, record["credential_id"], record["public_key"],
             int(record.get("sign_count") or 0), record.get("aaguid"),
             record.get("fmt"), (label or "Passkey")[:80], record.get("transports"),
             record.get("device_type"), bool(record.get("backed_up")),
             bool(record.get("user_verified")), ip,
             (user_agent or "")[:400] or None)))
        return {**row, "id": str(row["id"]),
                "created_at": _iso(row["created_at"]),
                "last_used_at": _iso(row["last_used_at"])}

    def passkey_by_credential_id(self, credential_id: str) -> dict | None:
        row = self._fetchone(
            "SELECT * FROM tracker_passkeys WHERE credential_id = %s",
            (credential_id,))
        return {**row, "id": str(row["id"])} if row else None

    def update_passkey_use(self, passkey_id: str, sign_count: int,
                           ip: str | None = None,
                           user_agent: str | None = None) -> None:
        self._execute(
            """UPDATE tracker_passkeys
               SET sign_count = %s, last_used_at = now(), ip = %s, user_agent = %s
               WHERE id = %s""",
            (int(sign_count), ip, (user_agent or "")[:400] or None, passkey_id))

    def delete_passkey(self, passkey_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tracker_passkeys WHERE id = %s", (passkey_id,))
            return cur.rowcount > 0

    def has_passkey(self) -> bool:
        row = self._fetchone("SELECT 1 FROM tracker_passkeys LIMIT 1")
        return row is not None

    # ------------------------------------------------------------------ settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._fetchone("SELECT value FROM tracker_settings WHERE key = %s", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO tracker_settings (key, value) VALUES (%s, %s)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                (key, Jsonb(value)))

    def delete_setting(self, key: str) -> None:
        self._execute("DELETE FROM tracker_settings WHERE key = %s", (key,))

    # ------------------------------------------------- router settings overrides
    def router_overrides(self) -> dict | None:
        """The persisted catalog sections edited through the UI, or ``None``.

        Returns ``{"sections": {...}, "base_digest": "..."}``; ``base_digest``
        fingerprints the shipped ``catalog.yaml`` the edits were based on.
        """
        row = self._fetchone(
            "SELECT sections, base_digest FROM router_settings_overrides WHERE id = 1")
        if not row:
            return None
        return {"sections": row["sections"] or {}, "base_digest": row["base_digest"] or ""}

    def save_router_overrides(self, sections: dict, base_digest: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO router_settings_overrides (id, sections, base_digest, updated_at)
                   VALUES (1, %s, %s, now())
                   ON CONFLICT (id) DO UPDATE
                   SET sections = EXCLUDED.sections, base_digest = EXCLUDED.base_digest,
                       updated_at = now()""",
                (Jsonb(sections), base_digest))

    # ------------------------------------------------------------------ features
    def list_features(self, project_key: str | None = None) -> list[dict]:
        if project_key:
            rows = self._fetchall(
                """SELECT * FROM tracker_features WHERE project_key = %s
                   ORDER BY archived_at NULLS FIRST, name""", (project_key,))
        else:
            rows = self._fetchall(
                "SELECT * FROM tracker_features ORDER BY project_key, name")
        return [self._feature(row, self._feature_links(feature_id=row["id"])) for row in rows]

    def _feature(self, row: Mapping, links: list[dict] | None = None) -> dict:
        return {
            "id": str(row["id"]), "project_key": row["project_key"],
            "name": row["name"], "slug": row["slug"], "color": row.get("color"),
            "created_at": _iso(row.get("created_at")),
            "archived_at": _iso(row.get("archived_at")),
            "links": links or [],
        }

    def _feature_links(self, feature_id: Any = None,
                       project_key: str | None = None) -> list[dict]:
        if feature_id is not None:
            rows = self._fetchall(
                """SELECT * FROM tracker_feature_links WHERE feature_id = %s
                   ORDER BY kind, value""", (feature_id,))
        elif project_key:
            rows = self._fetchall(
                """SELECT l.* FROM tracker_feature_links l
                   JOIN tracker_features f ON f.id = l.feature_id
                   WHERE f.project_key = %s ORDER BY l.kind, l.value""", (project_key,))
        else:
            rows = self._fetchall(
                "SELECT * FROM tracker_feature_links ORDER BY kind, value")
        return [{"id": str(r["id"]), "feature_id": str(r["feature_id"]),
                 "kind": r["kind"], "value": r["value"], "source": r["source"],
                 "created_at": _iso(r["created_at"])} for r in rows]

    def create_feature(self, project_key: str, name: str,
                       color: str | None = None, slug: str | None = None) -> dict:
        project_key = project_key.strip()
        name = name.strip()
        if not project_key or not name:
            raise ValueError("project_key and name are required")
        self.resolve_project(project_key)
        candidate = _slug(slug or name) or "feature"
        existing = {r["slug"] for r in self._fetchall(
            "SELECT slug FROM tracker_features WHERE project_key = %s", (project_key,))}
        base, index = candidate, 2
        while candidate in existing:
            candidate = f"{base}-{index}"
            index += 1
        created = require(self._fetchone(
            """INSERT INTO tracker_features (id, project_key, name, slug, color)
               VALUES (%s,%s,%s,%s,%s) RETURNING *""",
            (uuid.uuid4(), project_key, name, candidate, color)))
        return self._feature(created)

    def update_feature(self, feature_id: str, payload: Mapping) -> dict:
        row = require(self._fetchone(
            "SELECT * FROM tracker_features WHERE id = %s", (feature_id,)))
        name = str(payload.get("name") or row["name"]).strip()
        color = payload.get("color", row.get("color"))
        archived = bool(payload.get("archived"))
        updated = require(self._fetchone(
            """UPDATE tracker_features SET name = %s, color = %s,
                 archived_at = CASE WHEN %s THEN now() ELSE NULL END
               WHERE id = %s RETURNING *""",
            (name, color, archived, feature_id)))
        return self._feature(updated, self._feature_links(feature_id=feature_id))

    def delete_feature(self, feature_id: str) -> bool:
        """Drop a feature and the grouping it created.

        Branch, commit and session links cascade with the row.  Budgets scoped
        to the feature are removed with it: a scope that no longer exists must
        not linger as an enforcement rule nobody can see.  Stored usage is
        untouched -- requests lose their feature grouping, never their history.
        """
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tracker_features WHERE id = %s", (feature_id,))
            deleted = cur.rowcount > 0
            if deleted:
                self._conn.execute(
                    "DELETE FROM tracker_budgets WHERE feature_id = %s", (feature_id,))
            return deleted

    def link_feature(self, feature_id: str, kind: str, value: str,
                     source: str = "manual") -> dict:
        if kind not in {"branch", "commit", "session"}:
            raise ValueError("link kind must be branch, commit or session")
        value = value.strip()
        if not value:
            raise ValueError("link value is required")
        require(self._fetchone(
            "SELECT id FROM tracker_features WHERE id = %s", (feature_id,)))
        row = require(self._fetchone(
            """INSERT INTO tracker_feature_links (id, feature_id, kind, value, source)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (feature_id, kind, value) DO UPDATE SET source = EXCLUDED.source
               RETURNING *""",
            (uuid.uuid4(), feature_id, kind, value, source)))
        return {"id": str(row["id"]), "feature_id": str(row["feature_id"]),
                "kind": row["kind"], "value": row["value"], "source": row["source"],
                "created_at": _iso(row["created_at"])}

    def unlink_feature(self, feature_id: str, link_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tracker_feature_links WHERE feature_id = %s AND id = %s",
                (feature_id, link_id))
            return cur.rowcount > 0

    def feature_usage(self, feature_id: str, days: int = 30) -> dict | None:
        feature = self._fetchone(
            "SELECT * FROM tracker_features WHERE id = %s", (feature_id,))
        if not feature:
            return None
        links = self._feature_links(feature_id=feature_id)
        project_key = feature["project_key"]
        groups: dict[str, list[str]] = {"branch": [], "git_head": [], "session_id": []}
        for link in links:
            column = {"branch": "branch", "commit": "git_head",
                      "session": "session_id"}.get(link["kind"])
            if column:
                groups[column].append(link["value"])
        selects = [f"{column} = ANY(%s)" for column, values in groups.items() if values]
        if not selects:
            return {"feature": self._feature(feature, links), "range": {"days": days},
                    "totals": {"requests": 0, "tokens": 0, "cost": 0.0, "active_s": 0.0},
                    "daily": [], "weekly": [], "monthly": [],
                    "branches": [], "commits": [], "sessions": []}
        params: list[Any] = [project_key]
        params.extend(values for values in groups.values() if values)
        where = "project_id = %s AND (" + " OR ".join(selects) + ")"
        if days > 0:
            where += " AND ts >= %s"
            params.append(utcnow() - dt.timedelta(days=days))
        totals = require(self._fetchone(
            """SELECT count(*) requests, COALESCE(sum(tokens_in+tokens_out),0) tokens,
                      COALESCE(sum(cost_usd),0) cost, COALESCE(sum(latency_ms),0) latency_ms
               FROM usage_events WHERE """ + where, params))

        def buckets(expr: str) -> list[dict]:
            rows = self._fetchall(
                f"""SELECT {expr} AS bucket, count(*) requests,
                          COALESCE(sum(tokens_in+tokens_out),0) tokens,
                          COALESCE(sum(cost_usd),0) cost
                    FROM usage_events WHERE {where}
                    GROUP BY 1 ORDER BY 1""", params)
            return [{"bucket": row["bucket"].isoformat() if hasattr(row["bucket"], "isoformat")
                     else str(row["bucket"]), "requests": int(row["requests"]),
                     "tokens": int(row["tokens"]), "cost": float(row["cost"])}
                    for row in rows]

        branches = self._fetchall(
            """SELECT COALESCE(branch,'(unknown)') name, count(*) requests,
                      COALESCE(sum(cost_usd),0) cost, max(ts) last_seen
               FROM usage_events WHERE """ + where +
            " GROUP BY 1 ORDER BY cost DESC", params)
        sessions = self._fetchall(
            """SELECT session_id, count(*) requests, COALESCE(sum(cost_usd),0) cost,
                      max(ts) last_seen FROM usage_events WHERE """ + where +
            " GROUP BY 1 ORDER BY last_seen DESC LIMIT 50", params)
        commits: list[dict] = []
        if groups["git_head"]:
            commits = self._fetchall(
                """SELECT sha, subject, branch, committed_at, additions, deletions
                   FROM tracker_commits WHERE project_key = %s AND sha = ANY(%s)
                   ORDER BY committed_at DESC""",
                (project_key, groups["git_head"]))
        return {
            "feature": self._feature(feature, links), "range": {"days": days},
            "totals": {"requests": int(totals["requests"]), "tokens": int(totals["tokens"]),
                       "cost": float(totals["cost"])},
            "daily": buckets("date_trunc('day', ts)"),
            "weekly": buckets("date_trunc('week', ts)"),
            "monthly": buckets("date_trunc('month', ts)"),
            "branches": [{"name": row["name"], "requests": int(row["requests"]),
                          "cost": float(row["cost"]), "last_seen": _iso(row["last_seen"])}
                         for row in branches],
            "commits": [{**row, "committed_at": _iso(row["committed_at"])}
                        for row in commits],
            "sessions": [{"session_id": row["session_id"],
                          "requests": int(row["requests"]), "cost": float(row["cost"]),
                          "last_seen": _iso(row["last_seen"])} for row in sessions],
        }

    def feature_totals(self, project_key: str, days: int = 30) -> dict[str, dict]:
        """Spend per feature in one scan, using commit > session > branch precedence."""
        cutoff = utcnow() - dt.timedelta(days=days) if days > 0 else None
        params: list[Any] = [project_key, project_key, project_key, project_key]
        time_clause = ""
        if cutoff:
            time_clause = " AND u.ts >= %s"
            params.append(cutoff)
        rows = self._fetchall(
            """WITH resolved AS (
                 SELECT u.id, u.tokens_in + u.tokens_out AS tokens, u.cost_usd,
                   COALESCE(
                     (SELECT l.feature_id FROM tracker_feature_links l
                        JOIN tracker_features f ON f.id = l.feature_id
                       WHERE f.project_key = %s AND l.kind = 'commit' AND l.value = u.git_head
                       LIMIT 1),
                     (SELECT l.feature_id FROM tracker_feature_links l
                        JOIN tracker_features f ON f.id = l.feature_id
                       WHERE f.project_key = %s AND l.kind = 'session' AND l.value = u.session_id
                       LIMIT 1),
                     (SELECT l.feature_id FROM tracker_feature_links l
                        JOIN tracker_features f ON f.id = l.feature_id
                       WHERE f.project_key = %s AND l.kind = 'branch' AND l.value = u.branch
                       LIMIT 1)
                   ) AS feature_id
                 FROM usage_events u WHERE u.project_id = %s""" + time_clause + """
               )
               SELECT feature_id, count(*) requests, COALESCE(sum(tokens),0) tokens,
                      COALESCE(sum(cost_usd),0) cost
               FROM resolved WHERE feature_id IS NOT NULL GROUP BY 1""",
            params)
        return {str(row["feature_id"]): {
            "requests": int(row["requests"]), "tokens": int(row["tokens"]),
            "cost": float(row["cost"])} for row in rows}

    def suggest_features(self, project_key: str, days: int = 90) -> list[dict]:
        """Unlinked branches grouped into candidate features by name prefix."""
        cutoff = utcnow() - dt.timedelta(days=days) if days > 0 else None
        sql = ("""SELECT branch, count(*) requests, COALESCE(sum(cost_usd),0) cost,
                         max(ts) last_seen
                  FROM usage_events
                  WHERE project_id = %s AND branch IS NOT NULL AND branch <> ''""")
        params: list[Any] = [project_key]
        if cutoff:
            sql += " AND ts >= %s"
            params.append(cutoff)
        sql += " GROUP BY branch ORDER BY cost DESC LIMIT 200"
        existing = {f["slug"] for f in self.list_features(project_key)}
        linked = {link["value"] for link in self._feature_links(project_key=project_key)
                  if link["kind"] == "branch"}
        groups: dict[str, dict] = {}
        for row in self._fetchall(sql, params):
            branch = str(row["branch"])
            if branch in linked:
                continue
            slug = _slug(feature_slug(branch))
            if not slug or slug in existing:
                continue
            item = groups.setdefault(slug, {
                "slug": slug, "name": feature_name(branch), "branches": [],
                "requests": 0, "cost": 0.0, "last_seen": row["last_seen"]})
            item["branches"].append(branch)
            item["requests"] += int(row["requests"])
            item["cost"] += float(row["cost"])
            if row["last_seen"] and (not item["last_seen"] or row["last_seen"] > item["last_seen"]):
                item["last_seen"] = row["last_seen"]
        out = sorted(groups.values(), key=lambda x: x["cost"], reverse=True)
        for item in out:
            item["cost"] = round(item["cost"], 10)
            item["last_seen"] = _iso(item["last_seen"])
        return out

    # ------------------------------------------------------------------ share links
    def create_share_link(self, project_key: str, label: str | None = None,
                          expires_at: str | None = None) -> dict:
        project = self.get_project(project_key) or self.lookup_project(project_key)
        if not project:
            raise ValueError(f"unknown project {project_key}")
        token = "shr_" + secrets.token_urlsafe(24)
        row = require(self._fetchone(
            """INSERT INTO tracker_share_links
               (id, project_key, token_hash, prefix, label, expires_at)
               VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
            (uuid.uuid4(), project["key"], hashlib.sha256(token.encode()).hexdigest(),
             token[:12] + "…", label, expires_at)))
        return {**self._share(row), "token": token, "url": f"/share/{token}"}

    def _share(self, row: Mapping) -> dict:
        return {"id": str(row["id"]), "project_key": row["project_key"],
                "prefix": row["prefix"], "label": row.get("label"),
                "created_at": _iso(row.get("created_at")),
                "expires_at": _iso(row.get("expires_at")),
                "revoked_at": _iso(row.get("revoked_at")),
                "last_viewed_at": _iso(row.get("last_viewed_at"))}

    def list_share_links(self, project_key: str | None = None) -> list[dict]:
        if project_key:
            rows = self._fetchall(
                "SELECT * FROM tracker_share_links WHERE project_key = %s "
                "ORDER BY created_at DESC", (project_key,))
        else:
            rows = self._fetchall(
                "SELECT * FROM tracker_share_links ORDER BY created_at DESC")
        return [self._share(row) for row in rows]

    def resolve_share_link(self, token: str) -> dict | None:
        row = self._fetchone(
            """UPDATE tracker_share_links SET last_viewed_at = now()
               WHERE token_hash = %s AND revoked_at IS NULL
                 AND (expires_at IS NULL OR expires_at > now())
               RETURNING *""",
            (hashlib.sha256(token.encode()).hexdigest(),))
        return self._share(row) if row else None

    def revoke_share_link(self, link_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tracker_share_links SET revoked_at = now() "
                "WHERE id = %s AND revoked_at IS NULL", (link_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------ alert log
    def record_alert(self, kind: str, dedupe_key: str, channel: str,
                     status: str, detail: Mapping | None = None) -> None:
        self._execute(
            """INSERT INTO tracker_alert_log (kind, dedupe_key, channel, status, detail)
               VALUES (%s,%s,%s,%s,%s)""",
            (kind, dedupe_key, channel, status, Jsonb(dict(detail or {}))))

    def alert_sent_since(self, dedupe_key: str, hours: int) -> bool:
        row = self._fetchone(
            """SELECT 1 AS hit FROM tracker_alert_log
               WHERE dedupe_key = %s AND status = 'sent'
                 AND ts > now() - (%s || ' hours')::interval LIMIT 1""",
            (dedupe_key, hours))
        return bool(row)

    def recent_alerts(self, limit: int = 50) -> list[dict]:
        rows = self._fetchall(
            "SELECT * FROM tracker_alert_log ORDER BY ts DESC LIMIT %s", (limit,))
        return [{**row, "ts": _iso(row["ts"])} for row in rows]

    def status(self) -> dict:
        counts = require(self._fetchone(
            """SELECT (SELECT count(*) FROM usage_events) usage_events,
                      (SELECT count(*) FROM tracker_projects) projects,
                      (SELECT count(*) FROM tracker_heartbeats) heartbeats,
                      (SELECT count(*) FROM tracker_commits) commits,
                      (SELECT count(*) FROM tracker_budgets) budgets,
                      (SELECT count(*) FROM tracker_job_profiles) jobs"""))
        return {"enabled": True, **{k: int(v) for k, v in counts.items()}}

    # ------------------------------------------------------------------ skills
    @staticmethod
    def _skill_iso(row: dict[str, Any]) -> dict[str, Any]:
        for key in ("created_at", "updated_at", "last_used_at", "revoked_at"):
            if key in row:
                row[key] = _iso(row[key])
        return row

    def _skill_audit(self, actor: str, action: str, skill_id: str | None,
                     version: str | None = None, detail: Mapping | None = None) -> None:
        self._execute(
            """INSERT INTO skill_audit (actor, action, skill_id, version, detail)
               VALUES (%s, %s, %s, %s, %s)""",
            (actor or "", action, skill_id, version, Jsonb(dict(detail or {}))))

    def skill_audit_list(self, limit: int = 100, skill_id: str = "") -> list[dict[str, Any]]:
        limit = max(1, min(500, limit))
        if skill_id:
            rows = self._fetchall(
                """SELECT * FROM skill_audit WHERE skill_id = %s
                    ORDER BY ts DESC LIMIT %s""", (skill_id, limit))
        else:
            rows = self._fetchall(
                "SELECT * FROM skill_audit ORDER BY ts DESC LIMIT %s", (limit,))
        for row in rows:
            row["ts"] = _iso(row["ts"])
        return rows

    def skill_list(self, include_archived: bool = False) -> list[dict[str, Any]]:
        where = "" if include_archived else "WHERE s.status <> 'archived'"
        rows = self._fetchall(
            f"""SELECT s.*,
                       (SELECT count(*) FROM skill_versions v
                         WHERE v.skill_id = s.id) AS version_count,
                       av.status AS active_status,
                       av.scan_status AS active_scan_status,
                       av.created_at AS active_created_at
                  FROM skills s
                  LEFT JOIN skill_versions av
                    ON av.skill_id = s.id AND av.version = s.active_version
                 {where}
                 ORDER BY s.created_at DESC""")
        for row in rows:
            self._skill_iso(row)
            row["active_created_at"] = _iso(row.get("active_created_at"))
        return rows

    def skill_get(self, skill_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM skills WHERE id = %s", (skill_id,))
        if not row:
            return None
        self._skill_iso(row)
        row["versions"] = self.skill_versions(skill_id)
        return row

    def skill_versions(self, skill_id: str) -> list[dict[str, Any]]:
        rows = self._fetchall(
            """SELECT skill_id, version, status, scan_status, scan_engine, scan_error,
                      scan_report, file_count, size_bytes, meta, created_at, created_by
                 FROM skill_versions WHERE skill_id = %s
                ORDER BY created_at DESC""", (skill_id,))
        for row in rows:
            row["created_at"] = _iso(row["created_at"])
        return rows

    def skill_version(self, skill_id: str, version: str) -> dict[str, Any] | None:
        row = self._fetchone(
            "SELECT * FROM skill_versions WHERE skill_id = %s AND version = %s",
            (skill_id, version))
        if row:
            row["created_at"] = _iso(row["created_at"])
        return row

    def skill_files(self, skill_id: str, version: str) -> list[dict[str, Any]]:
        return self._fetchall(
            """SELECT path, sha256, size_bytes FROM skill_files
                WHERE skill_id = %s AND version = %s ORDER BY path""",
            (skill_id, version))

    def skill_file(self, skill_id: str, version: str, path: str) -> dict[str, Any] | None:
        return self._fetchone(
            """SELECT path, content, sha256, size_bytes FROM skill_files
                WHERE skill_id = %s AND version = %s AND path = %s""",
            (skill_id, version, path))

    def skill_file_contents(self, skill_id: str, version: str) -> dict[str, str]:
        rows = self._fetchall(
            """SELECT path, content FROM skill_files
                WHERE skill_id = %s AND version = %s ORDER BY path""",
            (skill_id, version))
        return {str(row["path"]): str(row["content"]) for row in rows}

    def skill_create_version(self, skill_id: str, files: dict[str, str],
                             display_name: str = "", actor: str = "") -> dict[str, Any]:
        meta = skills.entry_meta(files, skill_id)
        version = skills.content_hash(files)
        size_bytes = sum(len(text.encode("utf-8")) for text in files.values())
        with self._lock, self._conn.transaction():
            existing = self._fetchone(
                "SELECT * FROM skill_versions WHERE skill_id = %s AND version = %s",
                (skill_id, version))
            if existing:
                return self.skill_version(skill_id, version) or existing
            self._execute(
                """INSERT INTO skills (id, display_name, description, status, created_by)
                   VALUES (%s, %s, %s, 'draft', %s)
                   ON CONFLICT (id) DO UPDATE
                     SET updated_at = now(),
                         display_name = CASE WHEN %s <> '' THEN %s
                                             ELSE skills.display_name END,
                         description = EXCLUDED.description,
                         status = CASE WHEN skills.status = 'archived' THEN 'draft'
                                       ELSE skills.status END""",
                (skill_id, display_name or meta["name"], meta["description"], actor,
                 display_name, display_name))
            self._execute(
                """INSERT INTO skill_versions
                   (skill_id, version, status, scan_status, file_count, size_bytes,
                    meta, created_by)
                   VALUES (%s, %s, 'pending', 'pending', %s, %s, %s, %s)""",
                (skill_id, version, len(files), size_bytes, Jsonb(meta), actor))
            for path in sorted(files):
                text = files[path]
                self._execute(
                    """INSERT INTO skill_files
                       (skill_id, version, path, content, sha256, size_bytes)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (skill_id, version, path, text,
                     hashlib.sha256(text.encode("utf-8")).hexdigest(),
                     len(text.encode("utf-8"))))
            self._skill_audit(actor, "version.create", skill_id, version,
                              {"files": len(files), "bytes": size_bytes})
        return self.skill_version(skill_id, version) or {}

    def skill_set_scan(self, skill_id: str, version: str, report: dict[str, Any],
                       *, error: str = "", actor: str = "") -> dict[str, Any]:
        normalized = skills.normalize_scan(report) if report else {
            "engine": "", "scanner_version": "", "complete": False,
            "risk_score": 0, "severity": "none", "safe_to_install": False,
            "issues": [],
        }
        status = skills.verdict(normalized)
        self._execute(
            """UPDATE skill_versions
                  SET status = %s, scan_status = %s, scan_report = %s,
                      scan_engine = %s, scan_error = %s
                WHERE skill_id = %s AND version = %s""",
            (status, status, Jsonb(normalized), normalized.get("engine"),
             (error or "")[:1000] or None, skill_id, version))
        self._skill_audit(actor, "version.scan", skill_id, version,
                          {"status": status, "engine": normalized.get("engine"),
                           "score": normalized.get("risk_score"),
                           "error": (error or "")[:200]})
        return self.skill_version(skill_id, version) or {}

    def skill_activate(self, skill_id: str, version: str, *, actor: str = "",
                       reason: str = "", force: bool = False) -> dict[str, Any]:
        row = self.skill_version(skill_id, version)
        if row is None:
            raise KeyError(f"version {version!r} not found for skill {skill_id!r}")
        status = str(row.get("status") or "pending")
        has_reason = bool(reason.strip())
        report = row.get("scan_report") or {}
        partial = status in skills.PARTIAL and skills.partial_coverage(report)
        allowed = (
            status in skills.ACTIVATABLE
            or (status in skills.OVERRIDABLE and has_reason)
            or (status in skills.FORCEABLE and force and has_reason)
            or (partial and force and has_reason)
        )
        if not allowed:
            raise skills.SkillError(
                f"version {version[:12]} is {status}; clean versions activate directly, "
                "quarantined versions need an override reason, blocked versions need "
                "force plus a reason, and failed versions need force plus a reason only "
                "when the scan ran but could not inspect every file")
        self._execute(
            """UPDATE skills SET active_version = %s, status = 'active', updated_at = now()
                WHERE id = %s""", (version, skill_id))
        self._skill_audit(actor, "skill.activate", skill_id, version,
                          {"override": status != "clean",
                           "forced": status in skills.FORCEABLE or partial,
                           "incomplete": partial,
                           "reason": reason[:500]})
        return self.skill_get(skill_id) or {}

    def skill_seed_builtin(self, skill_id: str, files: dict[str, str],
                           *, display_name: str = "",
                           actor: str = "builtin") -> dict[str, Any]:
        """Install a skill that ships with the image and activate it once.

        Idempotent: the version is content-addressed, so a rebuilt image with
        unchanged files is a no-op.  A skill with the same id that a user
        uploaded is never touched.  The stored scan is the real deterministic
        report, and activation is audited as a forced override of the
        application's own code.
        """
        existing = self.skill_get(skill_id)
        if existing is not None and str(existing.get("created_by") or "") != actor:
            return {"id": skill_id, "skipped": "owned by a user"}
        if existing is not None and str(existing.get("status") or "") == "archived":
            # Creating a version would revive it; an explicit archive wins.
            return {"id": skill_id, "skipped": "archived"}
        row = self.skill_create_version(skill_id, files, display_name=display_name,
                                        actor=actor)
        version = str(row["version"])
        if str(row.get("scan_status") or "pending") in {"", "pending"}:
            self.skill_set_scan(skill_id, version, skills.builtin_scan(files),
                                actor=actor)
            row = self.skill_version(skill_id, version) or row
        current = self.skill_get(skill_id) or {}
        if not current.get("active_version"):
            self.skill_activate(
                skill_id, version, actor=actor, force=True,
                reason="builtin skill shipped with the application image")
            current = self.skill_get(skill_id) or current
        return {"id": skill_id, "version": version,
                "active_version": current.get("active_version"),
                "status": current.get("status")}

    def skill_archive(self, skill_id: str, *, actor: str = "") -> bool:
        changed = self._execute_count(
            """UPDATE skills SET status = 'archived', active_version = NULL,
                      bootstrap = false, updated_at = now()
                WHERE id = %s AND status <> 'archived'""", (skill_id,))
        if changed:
            self._skill_audit(actor, "skill.archive", skill_id)
        return bool(changed)

    def skill_set_bootstrap(self, skill_id: str, enabled: bool, *, actor: str = "") -> bool:
        if enabled:
            row = self.skill_get(skill_id)
            if row is None:
                raise KeyError(skill_id)
            if not row.get("active_version"):
                raise skills.SkillError("activate a version before making it the bootstrap")
            self._execute("UPDATE skills SET bootstrap = false WHERE bootstrap")
        changed = self._execute_count(
            "UPDATE skills SET bootstrap = %s, updated_at = now() WHERE id = %s",
            (bool(enabled), skill_id))
        if changed:
            self._skill_audit(actor, "skill.bootstrap", skill_id,
                              detail={"enabled": bool(enabled)})
        return bool(changed)

    def skill_public_index(self) -> list[dict[str, Any]]:
        rows = self._fetchall(
            """SELECT id, description, active_version AS version
                 FROM skills
                WHERE status = 'active' AND active_version IS NOT NULL
                ORDER BY id""")
        for row in rows:
            row["files"] = [item["path"] for item in
                            self.skill_files(str(row["id"]), str(row["version"]))]
        return rows

    def skill_public_file(self, skill_id: str, path: str) -> dict[str, Any] | None:
        return self._fetchone(
            """SELECT f.content, f.sha256, f.size_bytes, v.version
                 FROM skills s
                 JOIN skill_files f
                   ON f.skill_id = s.id AND f.version = s.active_version
                 JOIN skill_versions v
                   ON v.skill_id = f.skill_id AND v.version = f.version
                WHERE s.id = %s AND s.status = 'active'
                  AND s.active_version IS NOT NULL AND f.path = %s""",
            (skill_id, path))

    def skill_bootstrap_active(self) -> dict[str, Any] | None:
        row = self._fetchone(
            """SELECT s.id, s.active_version AS version, f.content
                 FROM skills s
                 JOIN skill_files f
                   ON f.skill_id = s.id AND f.version = s.active_version
                WHERE s.bootstrap AND s.status = 'active'
                  AND s.active_version IS NOT NULL AND f.path = %s
                LIMIT 1""", (skills.ENTRY,))
        return row

    def create_catalog_token(self, label: str, created_by: str) -> tuple[str, str]:
        """Return ``(raw_token, token_id)``; only the hash is stored."""
        raw = "skc_" + secrets.token_urlsafe(32)
        token_id = str(uuid.uuid4())
        self._execute(
            """INSERT INTO skill_catalog_tokens (id, label, token_hash, created_by)
               VALUES (%s, %s, %s, %s)""",
            (token_id, label[:120], hashlib.sha256(raw.encode()).hexdigest(), created_by))
        self._skill_audit(created_by, "catalog_token.create", None,
                          detail={"id": token_id, "label": label[:120]})
        return raw, token_id

    def list_catalog_tokens(self) -> list[dict[str, Any]]:
        rows = self._fetchall(
            """SELECT id, label, created_at, created_by, last_used_at, revoked_at
                 FROM skill_catalog_tokens ORDER BY created_at DESC""")
        for row in rows:
            self._skill_iso(row)
        return rows

    def revoke_catalog_token(self, token_id: str) -> bool:
        try:
            uuid.UUID(str(token_id))
        except (TypeError, ValueError):
            return False
        changed = self._execute_count(
            """UPDATE skill_catalog_tokens SET revoked_at = now()
                WHERE id = %s AND revoked_at IS NULL""", (token_id,))
        if changed:
            self._skill_audit("", "catalog_token.revoke", None, detail={"id": token_id})
        return bool(changed)

    def resolve_catalog_token(self, raw: str) -> dict[str, Any] | None:
        if not raw:
            return None
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        row = self._fetchone(
            """SELECT id, label, last_used_at FROM skill_catalog_tokens
                WHERE token_hash = %s AND revoked_at IS NULL""", (token_hash,))
        if not row:
            return None
        stale = (row.get("last_used_at") is None or
                 (utcnow() - parse_ts(row["last_used_at"])).total_seconds() > 60)
        if stale:
            self._execute("UPDATE skill_catalog_tokens SET last_used_at = now() WHERE id = %s",
                          (row["id"],))
        return row

    def clear(self) -> None:
        with self._lock, self._conn.transaction():
            self._conn.execute(
                "TRUNCATE usage_events, tracker_projects, tracker_project_aliases, "
                "tracker_heartbeats, tracker_git_snapshots, tracker_tool_events, "
                "tracker_commits, tracker_commit_files, tracker_commit_usage, "
                "tracker_budgets, tracker_presence, tracker_job_profiles, "
                "tracker_rejected_requests, tracker_refresh_runs, tracker_api_keys, "
                "tracker_owner, tracker_web_sessions, tracker_passkeys, "
                "tracker_passkey_challenges, tracker_features, "
                "tracker_feature_links, tracker_share_links, tracker_alert_log, "
                "tracker_pr_review_configs, tracker_pr_review_jobs, "
                "skills, skill_versions, skill_files, skill_audit, skill_catalog_tokens, "
                "router_model_stats "
                "RESTART IDENTITY CASCADE")
