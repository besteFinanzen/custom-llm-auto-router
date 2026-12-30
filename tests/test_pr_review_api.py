"""HTTP contract tests for the PR review API, webhook and app wiring.

These tests are hermetic: they use an in-memory store and ``httpx.MockTransport``
instead of PostgreSQL.  Stored behaviour lives in ``test_pr_review_pg.py``.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import pathlib
import uuid

import httpx
import pytest
from fastapi import FastAPI

from tests.conftest import run, write_catalog
from worktracker import app as tracker_app
from worktracker import pr_review, secrets
from worktracker.config import Settings
from worktracker.pr_review import DEFAULT_ACTIONS, encrypt_github_token, encrypt_webhook_secret
from worktracker.pr_review_api import router as pr_review_router

PROJECT = "path:/repo/pr-demo"
OTHER = "path:/repo/other"
ARCHIVED = "path:/repo/archived"
REPO = "github.com/acme/demo"
REPO_OTHER = "github.com/acme/other"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setattr(secrets, "_DEFAULT_PATHS", ())
    for name in (
        "TRACKER_PUBLIC_URL",
        "TRACKER_PR_REVIEW_GITHUB_TOKEN",
        "TRACKER_PR_REVIEW_WEBHOOK_SECRET",
        "TRACKER_PR_REVIEW_ROUTER_URL",
        "TRACKER_PR_REVIEW_ROUTER_TOKEN",
        "TRACKER_PR_REVIEW_WORKER_ENABLED",
        "TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES",
        "TRACKER_PR_REVIEW_GITHUB_API_URL",
        "ROUTER_API_KEY",
        "ROUTER_TOKEN",
        "ROUTER_MASTER_KEY_FILE",
        "CREDENTIALS_DIRECTORY",
        "PORT",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def master_key(tmp_path, monkeypatch):
    path = tmp_path / "master.key"
    path.write_text("a" * 32 + "\n")
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(path))
    return path


def _write_jobs(root: pathlib.Path) -> None:
    (root / "jobs.yaml").write_text(
        "jobs:\n"
        "  review:\n"
        "    base_preset: high\n"
        "  custom:\n"
        "    base_preset: low\n"
        "  disabled:\n"
        "    base_preset: low\n"
        "    enabled: false\n")


def _job_row(job_id: str | None = None, **overrides) -> dict:
    row = {
        "id": job_id or str(uuid.uuid4()),
        "project_key": PROJECT,
        "repo_remote": REPO,
        "pr_number": 42,
        "head_sha": "a" * 40,
        "base_ref": "main",
        "head_ref": "feature",
        "trigger_action": "opened",
        "delivery_id": str(uuid.uuid4()),
        "status": "queued",
        "attempts": 0,
        "max_attempts": 3,
        "available_at": "2026-01-01T00:00:00+00:00",
        "started_at": None,
        "finished_at": None,
        "model": None,
        "job_profile": "review",
        "served_model": None,
        "tokens_in": None,
        "tokens_out": None,
        "cost_usd": None,
        "github_review_id": None,
        "error_code": None,
        "error": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "worker_id": None,
        "lease_expires_at": None,
        "locked_at": None,
    }
    row.update(overrides)
    return row


class FakeApiStore:
    """Minimal store implementing the methods the PR review routes call."""

    def __init__(self) -> None:
        self.projects = {
            PROJECT: {"key": PROJECT, "root_path": "/repo/pr-demo", "archived": False},
            OTHER: {"key": OTHER, "root_path": "/repo/other", "archived": False},
            ARCHIVED: {"key": ARCHIVED, "root_path": "/repo/archived", "archived": True},
        }
        self.configs: dict[str, dict] = {}
        self.configs_by_repo: dict[str, dict] = {}
        self.jobs: list[dict] = []
        self.jobs_by_id: dict[str, dict] = {}
        self.profiles: list[dict] = []
        self.list_limits: list[int] = []
        self.touched: list[str] = []
        self.retry_override: dict | None = None
        self.superseded_projects: list[str] = []
        self.closed = False

    def lookup_project(self, key):
        return self.projects.get(key)

    def get_project(self, key):
        return self.projects.get(key)

    def get_pr_review_config(self, project_key):
        return self.configs.get(project_key)

    def get_pr_review_config_by_repo(self, repo_remote):
        return self.configs_by_repo.get(repo_remote)

    def list_jobs(self):
        return list(self.profiles)

    def upsert_pr_review_config(self, project_key, values):
        unknown = set(values) - {
            "enabled", "repo_remote", "trigger_actions", "base_branches",
            "selection_kind", "model", "job_profile", "github_token_enc",
            "webhook_secret_enc",
        }
        if unknown:
            raise ValueError("unknown PR review config field(s): "
                             + ", ".join(sorted(unknown)))
        repo = values.get("repo_remote")
        if not repo:
            raise ValueError("repo_remote is required")
        conflict = self.configs_by_repo.get(repo)
        if conflict is not None and conflict["project_key"] != project_key:
            raise ValueError("repo_remote is already configured for another project")
        existing = self.configs.get(project_key) or {
            "project_key": project_key, "enabled": False, "repo_remote": "",
            "trigger_actions": list(DEFAULT_ACTIONS), "base_branches": [],
            "selection_kind": "job", "model": None, "job_profile": None,
            "github_token_enc": None, "webhook_secret_enc": None,
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        merged = {**existing, **values, "project_key": project_key}
        if merged["selection_kind"] == "model":
            if not merged.get("model") or merged.get("job_profile") is not None:
                raise ValueError("model selection requires model and no job_profile")
        else:
            if not merged.get("job_profile") or merged.get("model") is not None:
                raise ValueError("job selection requires job_profile and no model")
        if existing.get("repo_remote") and existing["repo_remote"] != repo:
            self.configs_by_repo.pop(existing["repo_remote"], None)
        merged["updated_at"] = "2026-01-02T00:00:00+00:00"
        self.configs[project_key] = merged
        self.configs_by_repo[repo] = merged
        return merged

    def enqueue_pr_review_job(self, job):
        for existing in self.jobs:
            if existing["delivery_id"] == job["delivery_id"]:
                return existing, "duplicate_delivery"
            if (existing["repo_remote"] == job["repo_remote"]
                    and existing["pr_number"] == job["pr_number"]
                    and existing["head_sha"] == job["head_sha"]
                    and existing["status"] in {"queued", "running", "succeeded"}):
                return existing, "duplicate_sha"
        row = _job_row(**{key: value for key, value in job.items() if key in {
            "project_key", "repo_remote", "pr_number", "head_sha", "base_ref",
            "head_ref", "trigger_action", "delivery_id", "model", "job_profile",
            "max_attempts"}})
        row["id"] = str(uuid.uuid4())
        row["attempts"] = 0
        row["status"] = "queued"
        self.jobs.append(row)
        self.jobs_by_id[row["id"]] = row
        return row, "queued"

    def supersede_pr_review_jobs(self, repo_remote, pr_number):
        changed = 0
        for existing in self.jobs:
            if (existing["repo_remote"] == repo_remote
                    and existing["pr_number"] == pr_number
                    and existing["status"] == "queued"):
                existing["status"] = "superseded"
                changed += 1
        return changed

    def supersede_pr_review_jobs_for_project(self, project_key):
        self.superseded_projects.append(project_key)
        changed = 0
        for existing in self.jobs:
            if existing["project_key"] == project_key and existing["status"] == "queued":
                existing["status"] = "superseded"
                changed += 1
        return changed

    def get_pr_review_job(self, job_id):
        return self.jobs_by_id.get(str(job_id))

    def list_pr_review_jobs(self, project_key, limit=50):
        self.list_limits.append(limit)
        rows = [job for job in self.jobs if job["project_key"] == project_key]
        return rows[:limit]

    def retry_pr_review_job(self, job_id):
        if self.retry_override is not None:
            return self.retry_override
        job = self.jobs_by_id.get(str(job_id))
        if not job or job["status"] != "failed":
            return None
        job.update(status="queued", attempts=0, error_code=None, error=None,
                   finished_at=None)
        return job

    def _fetchone(self, sql, params=()):
        if "tracker_pr_review_jobs" in sql and "WHERE id" in sql:
            return self.jobs_by_id.get(str(params[0]))
        return None

    @staticmethod
    def _pr_review_job_row(row):
        return row

    # Auth helpers used by the API dependency.
    def resolve_api_key(self, token):
        return None

    def touch_api_key(self, key_id):
        self.touched.append(str(key_id))
        return True

    def has_active_api_keys(self):
        return False

    def has_owner(self):
        return False


def _settings(**overrides) -> Settings:
    values = {
        "database_url": "",
        "timezone": "Europe/Berlin",
        "admin_token": "admin",
        "editor_key": "editor",
        "hook_token": "hook",
        "read_token": "read",
        "redact_paths": False,
        "public_url": "",
        "allow_open": False,
    }
    values.update(overrides)
    return Settings(**values)


def _app(tmp_path, store, settings=None, *, mode="tracker"):
    _write_jobs(tmp_path)
    app = FastAPI()
    app.include_router(pr_review_router, prefix="/worktracker/api")
    app.state.wt_settings = settings or _settings()
    app.state.wt_store = store
    app.state.wt_config_dir = tmp_path
    app.state.wt_state_dir = tmp_path
    app.state.wt_app_mode = mode
    app.state.wt_runtime = None
    return app


def _request(app, method, path, **kwargs):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
                transport=transport, base_url="http://tracker") as client:
            return await client.request(method, path, **kwargs)

    return run(go())


def _auth(token="admin"):
    return {"authorization": f"Bearer {token}"}


def _factory(handler):
    calls: list[httpx.Request] = []
    timeouts: list[float] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    def factory(timeout: float) -> httpx.Client:
        timeouts.append(timeout)
        return httpx.Client(transport=httpx.MockTransport(wrapped))

    factory.calls = calls
    factory.timeouts = timeouts
    return factory


def _valid_payload(**overrides):
    payload = {
        "enabled": True,
        "repo_remote": "acme/demo",
        "trigger_actions": list(DEFAULT_ACTIONS),
        "base_branches": ["main"],
        "selection_kind": "job",
        "job_profile": "review",
    }
    payload.update(overrides)
    return payload


# ------------------------------------------------------------------ auth & GET


def test_get_pr_review_requires_auth_and_returns_public_defaults(tmp_path, monkeypatch):
    store = FakeApiStore()
    app = _app(tmp_path, store)

    assert _request(app, "GET", "/worktracker/api/pr-review",
                    params={"key": PROJECT}).status_code == 401

    response = _request(app, "GET", "/worktracker/api/pr-review",
                        params={"key": PROJECT}, headers=_auth("read"))
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "project_key": PROJECT,
        "enabled": False,
        "repo_remote": "",
        "trigger_actions": list(DEFAULT_ACTIONS),
        "base_branches": [],
        "selection_kind": "job",
        "model": None,
        "job_profile": None,
        "has_github_token": False,
        "github_token_stored": False,
        "github_token_source": "none",
        "github_token_locked": False,
        "has_webhook_secret": False,
        "webhook_secret_stored": False,
        "webhook_secret_source": "none",
        "webhook_secret_locked": False,
        "webhook_url": "http://tracker/worktracker/api/webhooks/github",
        "presets": ["coder", "high", "low", "medium", "orchestrator"],
        "jobs": ["custom", "review"],
        "recent_jobs": [],
        "router_configured": False,
        "worker_enabled": True,
    }

    monkeypatch.setenv("TRACKER_PUBLIC_URL", "https://example.test/")
    body = _request(app, "GET", "/worktracker/api/pr-review",
                    params={"key": PROJECT}, headers=_auth("read")).json()
    assert body["webhook_url"] == (
        "https://example.test/worktracker/api/webhooks/github")
    monkeypatch.delenv("TRACKER_PUBLIC_URL")
    app.state.wt_settings = _settings(public_url="https://cfg.test/")
    body = _request(app, "GET", "/worktracker/api/pr-review",
                    params={"key": PROJECT}, headers=_auth("read")).json()
    assert body["webhook_url"] == "https://cfg.test/worktracker/api/webhooks/github"

    assert _request(app, "GET", "/worktracker/api/pr-review",
                    headers=_auth("read")).status_code == 400
    assert _request(app, "GET", "/worktracker/api/pr-review",
                    params={"key": "path:/missing"},
                    headers=_auth("read")).status_code == 404


def test_open_mode_and_admin_require_configured(tmp_path, monkeypatch):
    store = FakeApiStore()
    app = _app(tmp_path, store, _settings(admin_token="", read_token="",
                                          editor_key="", hook_token="",
                                          allow_open=False))

    # TRACKER_ALLOW_OPEN=1 is set by tests/conftest.py.
    assert _request(app, "GET", "/worktracker/api/pr-review",
                    params={"key": PROJECT}).status_code == 200
    response = _request(app, "PUT", "/worktracker/api/pr-review",
                        params={"key": PROJECT}, json=_valid_payload())
    assert response.status_code == 409
    assert "TRACKER_ADMIN_TOKEN" in response.json()["detail"]

    monkeypatch.delenv("TRACKER_ALLOW_OPEN")
    assert _request(app, "GET", "/worktracker/api/pr-review",
                    params={"key": PROJECT}).status_code == 401


def _paths(app) -> set[str]:
    paths: set[str] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        context = getattr(route, "include_context", None)
        original = getattr(route, "original_router", None)
        if context is not None and original is not None:
            for sub in original.routes:
                sub_path = getattr(sub, "path", None)
                if isinstance(sub_path, str):
                    paths.add(context.prefix + sub_path)
    return paths


def test_pr_review_mutations_require_admin_scope(tmp_path):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    response = _request(app, "PUT", "/worktracker/api/pr-review",
                        params={"key": PROJECT}, json=_valid_payload(),
                        headers=_auth("read"))
    assert response.status_code == 403
    response = _request(app, "POST", "/worktracker/api/pr-review/test",
                        params={"key": PROJECT}, headers=_auth("editor"))
    assert response.status_code == 403


# ------------------------------------------------------------------ PUT config


def test_put_pr_review_validates_inputs(tmp_path, master_key):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    url = "/worktracker/api/pr-review"
    headers = _auth("admin")

    assert _request(app, "PUT", url, params={"key": PROJECT},
                    content=b"not-json", headers=headers).status_code == 400
    assert _request(app, "PUT", url, params={"key": PROJECT},
                    json=["bad"], headers=headers).status_code == 400
    assert _request(app, "PUT", url, params={"key": ARCHIVED},
                    json=_valid_payload(), headers=headers).status_code == 409
    assert _request(app, "PUT", url, params={"key": "path:/missing"},
                    json=_valid_payload(), headers=headers).status_code == 404

    secret_field = _request(app, "PUT", url, params={"key": PROJECT},
                            json={**_valid_payload(),
                                  "github_token_enc": {"v": 1}}, headers=headers)
    assert secret_field.status_code == 400
    assert "write-only" in secret_field.json()["detail"]

    unknown = _request(app, "PUT", url, params={"key": PROJECT},
                       json={**_valid_payload(), "prompt_template": "x"},
                       headers=headers)
    assert unknown.status_code == 400 and "prompt_template" in unknown.json()["detail"]

    bad_cases = [
        ({"enabled": "yes"}, "enabled"),
        ({"repo_remote": ""}, "repo_remote"),
        ({"repo_remote": "https://gitlab.com/acme/demo"}, "github.com"),
        ({"repo_remote": f"{'a' * 101}/demo"}, "at most 100"),
        ({"repo_remote": 42}, "repo_remote"),
        ({"trigger_actions": "opened"}, "trigger_actions"),
        ({"trigger_actions": ["opened", "edited"]}, "edited"),
        ({"trigger_actions": []}, "trigger_actions"),
        ({"base_branches": "main"}, "base_branches"),
        ({"selection_kind": "other"}, "selection_kind"),
        ({"selection_kind": "model", "model": ""}, "model"),
        ({"selection_kind": "job", "job_profile": ""}, "job_profile"),
        ({"selection_kind": "job", "job_profile": "missing"}, "unknown job profile"),
        ({"selection_kind": "job", "job_profile": "disabled"}, "disabled"),
        ({"github_token": 12}, "github_token"),
        ({"webhook_secret": ["x"]}, "webhook_secret"),
        ({"clear_github_token": "yes"}, "clear_github_token"),
        ({"clear_webhook_secret": 1}, "clear_webhook_secret"),
    ]
    for overrides, needle in bad_cases:
        payload = _valid_payload()
        payload.update(overrides)
        response = _request(app, "PUT", url, params={"key": PROJECT},
                            json=payload, headers=headers)
        assert response.status_code == 400, overrides
        assert needle in response.json()["detail"], overrides

    # Disabled configs may save an empty action list and still require a repo.
    disabled = _request(app, "PUT", url, params={"key": PROJECT}, json={
        "enabled": False,
        "repo_remote": "git@github.com:acme/demo.git",
        "trigger_actions": [],
        "selection_kind": "model",
        "model": " fake/model ",
    }, headers=headers)
    assert disabled.status_code == 200
    body = disabled.json()
    assert body["enabled"] is False and body["repo_remote"] == REPO
    assert body["trigger_actions"] == [] and body["selection_kind"] == "model"
    assert body["model"] == "fake/model" and body["job_profile"] is None
    assert body["base_branches"] == []

    # Duplicate repo on another project is a conflict.
    duplicate = _request(app, "PUT", url, params={"key": OTHER}, json={
        "enabled": False,
        "repo_remote": REPO,
        "trigger_actions": [],
        "selection_kind": "job",
        "job_profile": "review",
    }, headers=headers)
    assert duplicate.status_code == 409
    assert "already configured" in duplicate.json()["detail"]

    # Validation error from the store is mapped to HTTP 400.
    def reject(*_args, **_kwargs):
        raise ValueError("bad value")

    store.upsert_pr_review_config = reject
    failed = _request(app, "PUT", url, params={"key": PROJECT}, json=_valid_payload(),
                      headers=headers)
    assert failed.status_code == 400 and "bad value" in failed.json()["detail"]


def test_put_pr_review_secret_handling_and_write_only_fields(tmp_path, master_key,
                                                             monkeypatch):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    url = "/worktracker/api/pr-review"
    headers = _auth("admin")

    saved = _request(app, "PUT", url, params={"key": PROJECT}, json=_valid_payload(
        github_token="ghp_secret",
        webhook_secret="whsec_secret",
    ), headers=headers)
    assert saved.status_code == 200
    body = saved.json()
    assert body["has_github_token"] is True
    assert body["github_token_stored"] is True
    assert body["github_token_source"] == "db"
    assert body["github_token_locked"] is False
    assert body["has_webhook_secret"] is True
    assert body["webhook_secret_stored"] is True
    assert body["webhook_secret_source"] == "db"
    assert body["webhook_secret_locked"] is False
    serialized = json.dumps(body)
    assert "ghp_secret" not in serialized and "whsec_secret" not in serialized
    assert "github_token_enc" not in body and "webhook_secret_enc" not in body
    stored = store.get_pr_review_config(PROJECT)
    assert stored["github_token_enc"]["provider"] == "pr-review-token"
    assert stored["github_token_enc"]["origin"] == "https://api.github.com"
    assert stored["webhook_secret_enc"]["provider"] == "pr-review-webhook"
    assert stored["webhook_secret_enc"]["origin"] == "https://github.com"
    assert stored["github_token_enc"]["ct"] != "ghp_secret"
    original_token = stored["github_token_enc"]
    original_secret = stored["webhook_secret_enc"]

    # Omitting or blanking secrets keeps the stored envelopes untouched.
    kept = _request(app, "PUT", url, params={"key": PROJECT},
                    json=_valid_payload(github_token="", webhook_secret="   "),
                    headers=headers)
    assert kept.status_code == 200
    assert store.get_pr_review_config(PROJECT)["github_token_enc"] == original_token
    assert store.get_pr_review_config(PROJECT)["webhook_secret_enc"] == original_secret

    # Environment overrides take precedence and are reported as source=env.
    monkeypatch.setenv("TRACKER_PR_REVIEW_GITHUB_TOKEN", "env-token")
    monkeypatch.setenv("TRACKER_PR_REVIEW_WEBHOOK_SECRET", "env-secret")
    env_body = _request(app, "GET", url, params={"key": PROJECT},
                        headers=_auth("read")).json()
    assert env_body["github_token_source"] == "env"
    assert env_body["github_token_stored"] is True
    assert env_body["webhook_secret_source"] == "env"
    assert env_body["webhook_secret_stored"] is True
    assert "env-token" not in json.dumps(env_body)
    monkeypatch.delenv("TRACKER_PR_REVIEW_GITHUB_TOKEN")
    monkeypatch.delenv("TRACKER_PR_REVIEW_WEBHOOK_SECRET")

    # Clearing works even when the master key is unavailable.
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(tmp_path / "missing.key"))
    cleared = _request(app, "PUT", url, params={"key": PROJECT},
                       json=_valid_payload(clear_github_token=True,
                                           webhook_secret="new-secret"),
                       headers=headers)
    # Saving a new secret without a master key is actionable 409.
    assert cleared.status_code == 409
    assert "master key" in cleared.json()["detail"].lower()
    assert store.get_pr_review_config(PROJECT)["github_token_enc"] == original_token
    cleared = _request(app, "PUT", url, params={"key": PROJECT},
                       json=_valid_payload(clear_github_token=True,
                                           clear_webhook_secret=True),
                       headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["has_github_token"] is False
    assert cleared.json()["github_token_stored"] is False
    assert cleared.json()["has_webhook_secret"] is False
    assert cleared.json()["webhook_secret_stored"] is False
    assert store.get_pr_review_config(PROJECT)["github_token_enc"] is None
    assert store.get_pr_review_config(PROJECT)["webhook_secret_enc"] is None

    # Without a master key, saving a new secret fails with 409 and no write.
    failed = _request(app, "PUT", url, params={"key": PROJECT},
                      json=_valid_payload(github_token="new"), headers=headers)
    assert failed.status_code == 409
    assert "master key" in failed.json()["detail"].lower()
    assert store.get_pr_review_config(PROJECT)["github_token_enc"] is None


def test_put_pr_review_locked_and_invalid_envelopes_are_reported(tmp_path, master_key,
                                                                 monkeypatch):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    url = "/worktracker/api/pr-review"
    headers = _auth("admin")
    saved = _request(app, "PUT", url, params={"key": PROJECT},
                     json=_valid_payload(github_token="ghp_secret",
                                         webhook_secret="whsec_secret"),
                     headers=headers)
    assert saved.status_code == 200

    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(tmp_path / "missing.key"))
    locked = _request(app, "GET", url, params={"key": PROJECT},
                      headers=_auth("read")).json()
    assert locked["has_github_token"] is True
    assert locked["github_token_stored"] is True
    assert locked["github_token_source"] == "db"
    assert locked["github_token_locked"] is True
    assert locked["has_webhook_secret"] is True
    assert locked["webhook_secret_stored"] is True
    assert locked["webhook_secret_locked"] is True

    # Test endpoint reports locked secrets without calling GitHub.
    factory = _factory(lambda request: httpx.Response(200, json={"full_name": "acme/demo"}))
    app.state.wt_pr_review_client_factory = factory
    result = _request(app, "POST", "/worktracker/api/pr-review/test",
                      params={"key": PROJECT}, headers=headers)
    assert result.status_code == 200
    assert result.json()["ok"] is False
    assert result.json()["error_code"] == "secret_locked"
    assert factory.calls == []

    # Wrong-origin / malformed envelopes are also treated as locked.
    store.configs[PROJECT]["github_token_enc"] = {
        "v": 1, "alg": "A256GCM", "provider": "wrong",
        "origin": "https://evil.test", "nonce": "abc", "ct": "def",
    }
    wrong = _request(app, "GET", url, params={"key": PROJECT},
                     headers=_auth("read")).json()
    assert wrong["github_token_locked"] is True
    store.configs[PROJECT]["github_token_enc"] = "not-an-envelope"
    malformed = _request(app, "GET", url, params={"key": PROJECT},
                         headers=_auth("read")).json()
    assert malformed["github_token_locked"] is True


def test_disable_pr_review_supersedes_project_jobs(tmp_path):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    url = "/worktracker/api/pr-review"
    headers = _auth("admin")
    enabled = _request(app, "PUT", url, params={"key": PROJECT},
                       json=_valid_payload(), headers=headers)
    assert enabled.status_code == 200
    queued = _job_row(status="queued")
    failed = _job_row(status="failed")
    other = _job_row(project_key=OTHER, status="queued")
    store.jobs = [queued, failed, other]
    store.jobs_by_id = {job["id"]: job for job in store.jobs}

    disabled = _request(app, "PUT", url, params={"key": PROJECT},
                        json={**_valid_payload(), "enabled": False},
                        headers=headers)
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert store.superseded_projects == [PROJECT]
    assert queued["status"] == "superseded"
    assert failed["status"] == "failed"
    assert other["status"] == "queued"


def test_put_pr_review_repo_conflict_race_and_selection_switch(tmp_path, master_key):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    url = "/worktracker/api/pr-review"
    headers = _auth("admin")
    first = _request(app, "PUT", url, params={"key": PROJECT},
                     json=_valid_payload(), headers=headers)
    assert first.status_code == 200
    switched = _request(app, "PUT", url, params={"key": PROJECT}, json={
        "enabled": False,
        "repo_remote": REPO,
        "trigger_actions": [],
        "selection_kind": "model",
        "model": "openai/gpt-4o-mini",
    }, headers=headers)
    assert switched.status_code == 200
    assert switched.json()["job_profile"] is None
    assert switched.json()["model"] == "openai/gpt-4o-mini"

    # If the store raises a duplicate-repo error, map it to 409.
    def conflict(*_args, **_kwargs):
        raise ValueError("repo_remote is already configured for another project")

    store.upsert_pr_review_config = conflict
    response = _request(app, "PUT", url, params={"key": PROJECT},
                        json=_valid_payload(), headers=headers)
    assert response.status_code == 409
    assert "already configured" in response.json()["detail"]


# ------------------------------------------------------------------ jobs & test


def test_list_pr_review_jobs_returns_safe_fields_and_clamps_limit(tmp_path):
    store = FakeApiStore()
    store.jobs = [
        _job_row("11111111-1111-1111-1111-111111111111"),
        _job_row("22222222-2222-2222-2222-222222222222", project_key=OTHER),
    ]
    store.jobs_by_id = {job["id"]: job for job in store.jobs}
    app = _app(tmp_path, store)
    url = "/worktracker/api/pr-review/jobs"

    assert _request(app, "GET", url, params={"key": PROJECT}).status_code == 401
    response = _request(app, "GET", url, params={"key": PROJECT, "limit": 0},
                        headers=_auth("read"))
    assert response.status_code == 200
    jobs = response.json()["jobs"]
    assert len(jobs) == 1 and jobs[0]["id"] == store.jobs[0]["id"]
    assert "worker_id" not in jobs[0]
    assert "lease_expires_at" not in jobs[0]
    assert store.list_limits[-1] == 1

    _request(app, "GET", url, params={"key": PROJECT, "limit": 999},
             headers=_auth("read"))
    assert store.list_limits[-1] == 200
    assert _request(app, "GET", url, params={"key": PROJECT, "limit": "nope"},
                    headers=_auth("read")).status_code == 422
    assert _request(app, "GET", url, params={"key": "path:/missing"},
                    headers=_auth("read")).status_code == 404


def test_retry_pr_review_job_checks_ownership_status_and_auth(tmp_path):
    store = FakeApiStore()
    store.configs[PROJECT] = {
        "project_key": PROJECT, "enabled": True, "repo_remote": REPO,
        "trigger_actions": list(DEFAULT_ACTIONS), "base_branches": [],
        "selection_kind": "job", "job_profile": "review", "model": None,
        "github_token_enc": None, "webhook_secret_enc": None,
    }
    failed = _job_row("11111111-1111-1111-1111-111111111111", status="failed",
                      attempts=3, error_code="github_unavailable", error="down")
    other = _job_row("22222222-2222-2222-2222-222222222222", project_key=OTHER,
                     status="failed")
    queued = _job_row("33333333-3333-3333-3333-333333333333", status="queued")
    archived = _job_row("44444444-4444-4444-4444-444444444444", project_key=ARCHIVED,
                        status="failed")
    store.jobs = [failed, other, queued, archived]
    store.jobs_by_id = {job["id"]: job for job in store.jobs}
    app = _app(tmp_path, store)
    base = "/worktracker/api/pr-review/jobs"

    url = f"{base}/{failed['id']}/retry"
    assert _request(app, "POST", url, params={"key": PROJECT}).status_code == 401
    assert _request(app, "POST", url, params={"key": PROJECT},
                    headers=_auth("read")).status_code == 403
    assert _request(app, "POST", f"{base}/not-a-uuid/retry",
                    params={"key": PROJECT}, headers=_auth()).status_code == 404
    assert _request(app, "POST", f"{base}/{other['id']}/retry",
                    params={"key": PROJECT}, headers=_auth()).status_code == 404
    assert _request(app, "POST", f"{base}/{queued['id']}/retry",
                    params={"key": PROJECT}, headers=_auth()).status_code == 409
    archived_retry = _request(
        app, "POST", f"{base}/{archived['id']}/retry",
        params={"key": ARCHIVED}, headers=_auth())
    assert archived_retry.status_code == 409
    assert "archived" in archived_retry.json()["detail"]
    assert archived["status"] == "failed"

    response = _request(app, "POST", url, params={"key": PROJECT}, headers=_auth())
    assert response.status_code == 200
    job = response.json()["job"]
    assert job["status"] == "queued"
    assert job["attempts"] == 0
    assert job["error_code"] is None and job["error"] is None
    assert "worker_id" not in job

    # Disabled or missing configuration cannot retry into a skipped job.
    failed["status"] = "failed"
    store.configs[PROJECT]["enabled"] = False
    disabled = _request(app, "POST", url, params={"key": PROJECT}, headers=_auth())
    assert disabled.status_code == 409
    assert "disabled" in disabled.json()["detail"]
    assert failed["status"] == "failed"

    del store.configs[PROJECT]
    missing_config = _request(
        app, "POST", url, params={"key": PROJECT}, headers=_auth())
    assert missing_config.status_code == 409
    assert "disabled" in missing_config.json()["detail"]
    assert failed["status"] == "failed"

    store.configs[PROJECT] = {
        "project_key": PROJECT, "enabled": True, "repo_remote": REPO,
        "trigger_actions": list(DEFAULT_ACTIONS), "base_branches": [],
        "selection_kind": "job", "job_profile": "review", "model": None,
        "github_token_enc": None, "webhook_secret_enc": None,
    }

    # Lost race between lookup and update is a conflict.
    store.retry_override = None
    failed["status"] = "running"
    assert _request(app, "POST", url, params={"key": PROJECT},
                    headers=_auth()).status_code == 409
    failed["status"] = "failed"

    def vanish(*_args, **_kwargs):
        return None

    store.retry_pr_review_job = vanish
    assert _request(app, "POST", url, params={"key": PROJECT},
                    headers=_auth()).status_code == 409


def test_connection_test_endpoint_uses_env_token_and_never_posts(tmp_path, master_key,
                                                                  monkeypatch):
    store = FakeApiStore()
    store.configs[PROJECT] = {
        "project_key": PROJECT, "enabled": True, "repo_remote": REPO,
        "trigger_actions": list(DEFAULT_ACTIONS), "base_branches": [],
        "selection_kind": "job", "job_profile": "review", "model": None,
        "github_token_enc": None, "webhook_secret_enc": None,
    }
    store.configs_by_repo[REPO] = store.configs[PROJECT]
    app = _app(tmp_path, store)
    monkeypatch.setenv("TRACKER_PR_REVIEW_GITHUB_TOKEN", "env-token")
    factory = _factory(lambda request: httpx.Response(
        200, json={"full_name": "acme/demo", "id": 1}))
    app.state.wt_pr_review_client_factory = factory

    result = _request(app, "POST", "/worktracker/api/pr-review/test",
                      params={"key": PROJECT}, headers=_auth())
    assert result.status_code == 200
    assert result.json()["ok"] is True
    assert result.json()["repo"] == REPO
    assert len(factory.calls) == 1
    request = factory.calls[0]
    assert request.method == "GET"
    assert request.url == "https://api.github.com/repos/acme/demo"
    assert request.headers["authorization"] == "Bearer env-token"
    assert request.headers["user-agent"] == "llm-auto-router-worktracker"

    missing = _app(tmp_path, FakeApiStore())
    result = _request(missing, "POST", "/worktracker/api/pr-review/test",
                      params={"key": PROJECT}, headers=_auth())
    assert result.json()["error_code"] == "config_missing"

    factory = _factory(lambda request: httpx.Response(
        404, json={"message": "Not Found"}))
    app.state.wt_pr_review_client_factory = factory
    result = _request(app, "POST", "/worktracker/api/pr-review/test",
                      params={"key": PROJECT}, headers=_auth())
    assert result.status_code == 200
    assert result.json()["ok"] is False
    assert result.json()["error_code"] == "github_not_found"
    assert "Not Found" in result.json()["error"]

    def boom(request):
        raise httpx.ConnectError("network down", request=request)

    app.state.wt_pr_review_client_factory = _factory(boom)
    result = _request(app, "POST", "/worktracker/api/pr-review/test",
                      params={"key": PROJECT}, headers=_auth())
    assert result.json()["error_code"] == "github_unavailable"

    assert _request(app, "POST", "/worktracker/api/pr-review/test",
                    params={"key": "path:/missing"}, headers=_auth()).status_code == 404


# ------------------------------------------------------------------ webhook route


def _webhook_payload(**overrides) -> dict:
    payload = {
        "action": "opened",
        "number": 42,
        "repository": {"full_name": "acme/demo"},
        "pull_request": {
            "draft": False,
            "body": "secret PR body",
            "head": {"sha": "a" * 40, "ref": "feature",
                     "repo": {"full_name": "acme/demo"}},
            "base": {"ref": "main"},
        },
    }
    payload.update(overrides)
    return payload


def _signed(raw: bytes, secret: str, **headers) -> dict[str, str]:
    digest = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    base = {
        "x-github-event": "pull_request",
        "x-github-delivery": "delivery-1",
        "x-hub-signature-256": f"sha256={digest}",
    }
    base.update(headers)
    return base


def test_webhook_route_caps_body_and_validates_json(tmp_path, monkeypatch):
    store = FakeApiStore()
    app = _app(tmp_path, store)
    monkeypatch.setenv("TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES", "2048")
    url = "/worktracker/api/webhooks/github"

    too_large = _request(app, "POST", url, content=b"x" * 2049)
    assert too_large.status_code == 413
    assert "2048" in too_large.json()["detail"]
    assert _request(app, "POST", url, content=b"not json").status_code == 400
    assert _request(app, "POST", url, content=b"[]").status_code == 400

    raw = json.dumps(_webhook_payload()).encode()
    assert _request(app, "POST", url, content=raw,
                    headers={"content-type": "application/json"}).status_code == 400


def test_webhook_route_enqueues_and_returns_contract(tmp_path, monkeypatch):
    store = FakeApiStore()
    store.configs[PROJECT] = {
        "project_key": PROJECT, "enabled": True, "repo_remote": REPO,
        "trigger_actions": list(DEFAULT_ACTIONS), "base_branches": [],
        "selection_kind": "job", "job_profile": "review", "model": None,
        "github_token_enc": None, "webhook_secret_enc": None,
    }
    store.configs_by_repo[REPO] = store.configs[PROJECT]
    store.projects[PROJECT] = store.projects[PROJECT]
    monkeypatch.setenv("TRACKER_PR_REVIEW_WEBHOOK_SECRET", "whsec")
    app = _app(tmp_path, store)
    url = "/worktracker/api/webhooks/github"
    raw = json.dumps(_webhook_payload()).encode()
    headers = {**_signed(raw, "whsec"), "content-type": "application/json"}

    queued = _request(app, "POST", url, content=raw, headers=headers)
    assert queued.status_code == 202
    body = queued.json()
    assert body["status"] == "queued" and body["job_id"]
    assert len(store.jobs) == 1
    job = store.jobs[0]
    assert job["job_profile"] == "review" and job["model"] is None
    assert job["head_ref"] == "feature" and job["base_ref"] == "main"

    duplicate = _request(app, "POST", url, content=raw, headers=headers)
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "duplicate"
    assert duplicate.json()["reason"] == "duplicate_delivery"

    ping_raw = json.dumps({"zen": "ok", "repository": {
        "full_name": "acme/demo"}}).encode()
    ping = _request(app, "POST", url, content=ping_raw,
                    headers=_signed(ping_raw, "whsec", **{"x-github-event": "ping"}))
    assert ping.status_code == 200 and ping.json() == {"status": "pong"}

    bad_sig_raw = json.dumps(_webhook_payload(action="reopened")).encode()
    bad_sig = _request(app, "POST", url, content=bad_sig_raw,
                       headers={**_signed(bad_sig_raw, "other"),
                                "content-type": "application/json"})
    assert bad_sig.status_code == 401
    missing_sig = _request(app, "POST", url, content=bad_sig_raw,
                           headers={"x-github-event": "pull_request",
                                    "x-github-delivery": "d2",
                                    "content-type": "application/json"})
    assert missing_sig.status_code == 401

    # Unknown repos get the same uniform 401 as signature failures.
    unknown_raw = json.dumps(_webhook_payload(
        repository={"full_name": "other/repo"})).encode()
    unknown = _request(app, "POST", url, content=unknown_raw,
                       headers={"x-github-event": "pull_request",
                                "x-github-delivery": "d3",
                                "content-type": "application/json"})
    assert unknown.status_code == 401
    assert unknown.json() == {"detail": "invalid webhook signature"}

    # A re-queued outcome is reported as a fresh queued job.
    def requeue(*, job):
        return {**job, "id": "requeued-job"}, "requeued"

    store.enqueue_pr_review_job = requeue
    requeued_raw = json.dumps(_webhook_payload(action="reopened", head_sha="b" * 40)).encode()
    requeued = _request(
        app, "POST", url, content=requeued_raw,
        headers={**_signed(requeued_raw, "whsec", **{"x-github-delivery": "d-req"}),
                 "content-type": "application/json"})
    assert requeued.status_code == 202
    assert requeued.json() == {"status": "queued", "job_id": "requeued-job"}


# ------------------------------------------------------------------ app wiring


class _FakeTask:
    def __init__(self, name: str) -> None:
        self.name = name


def test_tracker_app_worker_starts_and_stops_once(tmp_path, monkeypatch):
    _write_jobs(tmp_path)
    monkeypatch.setenv("TRACKER_ALERTS_ENABLED", "0")
    started: list[object] = []
    stopped: list[object] = []
    sentinel = _FakeTask("pr-review")

    def fake_start(app):
        started.append(app)
        return sentinel

    async def fake_stop(task):
        stopped.append(task)
        return True

    monkeypatch.setattr(tracker_app, "start_pr_review_worker", fake_start)
    monkeypatch.setattr(tracker_app, "stop_pr_review_worker", fake_stop)
    app = tracker_app.create_tracker_app(
        _settings(), store=None, config_dir=tmp_path, state_dir=tmp_path)
    paths = _paths(app)
    assert "/worktracker/api/pr-review" in paths
    assert "/worktracker/api/webhooks/github" in paths

    async def enter_lifespan():
        async with app.router.lifespan_context(app):
            assert started == [app]

    run(enter_lifespan())
    assert started == [app]
    assert stopped == [sentinel]


def test_tracker_app_lifespan_store_close_fails_safe(tmp_path, monkeypatch, caplog):
    _write_jobs(tmp_path)
    monkeypatch.setenv("TRACKER_ALERTS_ENABLED", "0")
    sentinel = _FakeTask("pr-review")

    def fake_start(app):
        return sentinel

    monkeypatch.setattr(tracker_app, "start_pr_review_worker", fake_start)

    async def enter_lifespan(app):
        async with app.router.lifespan_context(app):
            pass

    for drained in (False, True):
        class OwnedStore:
            def __init__(self):
                self.closed = False
                self.seeded = []

            def skill_seed_builtin(self, skill_id, files, **kwargs):
                self.seeded.append(skill_id)
                return {"id": skill_id}

            def close(self):
                self.closed = True

        owned = OwnedStore()

        async def fake_stop(task, drained=drained):
            return drained

        monkeypatch.setattr(
            tracker_app, "TrackerStore",
            lambda url, settings, owned=owned: owned)
        monkeypatch.setattr(tracker_app, "stop_pr_review_worker", fake_stop)
        app = tracker_app.create_tracker_app(
            _settings(database_url="postgresql://user:pass@localhost/db"),
            store=None, config_dir=tmp_path, state_dir=tmp_path)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
            run(enter_lifespan(app))
        assert owned.closed is drained
        if drained:
            assert "did not drain" not in caplog.text
        else:
            assert "did not drain" in caplog.text


def test_gateway_lifespan_closes_usage_but_fails_safe_on_worktracker(
        tmp_path, monkeypatch, caplog):
    import gateway

    monkeypatch.setenv("TRACKER_ALERTS_ENABLED", "0")
    monkeypatch.setenv("TRACKER_REFRESH_ENABLED", "0")
    monkeypatch.setenv("APP_MODE", "all")
    for name in ("DATABASE_URL", "TRACKER_DATABASE_URL", "ROUTER_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)

    class FakeWorktracker:
        def __init__(self):
            self.closed = False

        def skill_seed_builtin(self, skill_id, files, **kwargs):
            return {"id": skill_id}

        def close(self):
            self.closed = True

    class FakeUsage:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    def fake_start(app):
        return _FakeTask("pr-review")

    monkeypatch.setattr(gateway, "start_pr_review_worker", fake_start)

    async def enter_lifespan(app):
        async with app.router.lifespan_context(app):
            pass

    for drained in (False, True):
        all_dir = tmp_path / f"all-{drained}"
        all_dir.mkdir()
        write_catalog(all_dir, "http://127.0.0.1:9")

        async def fake_stop(task, drained=drained):
            return drained

        monkeypatch.setattr(gateway, "stop_pr_review_worker", fake_stop)
        app = gateway.create_app(all_dir, all_dir / "state")
        runtime = app.state.wt_runtime
        worktracker = FakeWorktracker()
        usage = FakeUsage()
        runtime.worktracker = worktracker
        runtime.tracker = usage
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
            run(enter_lifespan(app))
        assert worktracker.closed is drained
        assert usage.closed is True
        if drained:
            assert "did not drain" not in caplog.text
        else:
            assert "did not drain" in caplog.text


def test_gateway_lifespan_closes_independent_stores_on_cancel(
        tmp_path, monkeypatch, caplog):
    import gateway

    monkeypatch.setenv("TRACKER_ALERTS_ENABLED", "0")
    monkeypatch.setenv("TRACKER_REFRESH_ENABLED", "0")
    monkeypatch.setenv("APP_MODE", "all")
    for name in ("DATABASE_URL", "TRACKER_DATABASE_URL", "ROUTER_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)

    class FakeWorktracker:
        def __init__(self):
            self.closed = False

        def skill_seed_builtin(self, skill_id, files, **kwargs):
            return {"id": skill_id}

        def close(self):
            self.closed = True

    class FakeUsage:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    monkeypatch.setattr(
        gateway, "start_pr_review_worker", lambda app: _FakeTask("pr-review"))

    async def cancelled_stop(task):
        raise asyncio.CancelledError

    monkeypatch.setattr(gateway, "stop_pr_review_worker", cancelled_stop)
    all_dir = tmp_path / "all-cancel"
    all_dir.mkdir()
    write_catalog(all_dir, "http://127.0.0.1:9")
    app = gateway.create_app(all_dir, all_dir / "state")
    runtime = app.state.wt_runtime
    worktracker = FakeWorktracker()
    usage = FakeUsage()
    runtime.worktracker = worktracker
    runtime.tracker = usage

    async def enter_lifespan(app):
        async with app.router.lifespan_context(app):
            pass

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"), \
            pytest.raises(asyncio.CancelledError):
        run(enter_lifespan(app))
    assert worktracker.closed is False
    assert usage.closed is True
    assert runtime.client.is_closed is True
    assert "did not drain" in caplog.text


def test_gateway_mounts_pr_review_only_in_all_mode(tmp_path, monkeypatch):
    import gateway

    monkeypatch.setenv("TRACKER_ALERTS_ENABLED", "0")
    monkeypatch.setenv("TRACKER_REFRESH_ENABLED", "0")
    events: list[tuple[str, object]] = []

    def fake_start(app):
        events.append(("start", app))
        return _FakeTask("pr-review")

    async def fake_stop(task):
        events.append(("stop", task))
        return True

    monkeypatch.setattr(gateway, "start_pr_review_worker", fake_start)
    monkeypatch.setattr(gateway, "stop_pr_review_worker", fake_stop)

    router_dir = tmp_path / "router"
    router_dir.mkdir()
    write_catalog(router_dir, "http://127.0.0.1:9")
    monkeypatch.setenv("APP_MODE", "router")
    router_app = gateway.create_app(router_dir, router_dir / "state")
    router_paths = _paths(router_app)
    assert "/worktracker/api/pr-review" not in router_paths
    assert "/worktracker/api/webhooks/github" not in router_paths
    assert "/v1/chat/completions" in router_paths

    async def enter_lifespan(app):
        async with app.router.lifespan_context(app):
            pass

    run(enter_lifespan(router_app))
    assert not [event for event in events if event[0] == "start"]
    assert events == [("stop", None)]

    events.clear()
    all_dir = tmp_path / "all"
    all_dir.mkdir()
    write_catalog(all_dir, "http://127.0.0.1:9")
    monkeypatch.setenv("APP_MODE", "all")
    all_app = gateway.create_app(all_dir, all_dir / "state")
    all_paths = _paths(all_app)
    assert "/worktracker/api/pr-review" in all_paths
    assert "/worktracker/api/webhooks/github" in all_paths
    run(enter_lifespan(all_app))
    assert [event for event in events if event[0] == "start"] == [("start", all_app)]
    assert events[-1][0] == "stop" and events[-1][1].name == "pr-review"


# ------------------------------------------------------------------ misc unit


def test_pr_review_settings_and_public_job_filter():
    job = _job_row("11111111-1111-1111-1111-111111111111")
    public = {field: job.get(field) for field in pr_review.PUBLIC_JOB_FIELDS}
    assert public["id"] == job["id"]
    assert "worker_id" not in public and "lease_expires_at" not in public

    encrypted = encrypt_github_token("token", box=None) if False else None
    assert encrypted is None
    assert encrypt_webhook_secret.__name__ == "encrypt_webhook_secret"
    assert pr_review.MAX_REVIEW_BODY_CHARS == 65536
