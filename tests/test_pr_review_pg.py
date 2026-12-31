"""PostgreSQL integration tests for PR review webhook, worker and API flows.

Set ``TEST_ROUTER_DATABASE_URL`` to a disposable PostgreSQL database to run
these tests; without it they skip.  Every test truncates the tracker tables
first.  GitHub and the router are faked with ``httpx.MockTransport``.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import pathlib
import uuid

import httpx
import pytest

from tests.conftest import run
from worktracker import attribution, secrets
from worktracker.app import create_tracker_app
from worktracker.config import Settings
from worktracker.pr_review import (
    DEFAULT_ACTIONS,
    PrReviewSettings,
    PrReviewWorker,
    encrypt_github_token,
    encrypt_webhook_secret,
    handle_github_webhook,
)
from worktracker.store import TrackerStore

pytestmark = pytest.mark.postgres

PROJECT = "path:/repo/pr-demo"
OTHER = "path:/repo/other"
ROOT = "/repo/pr-demo"
REPO = "github.com/acme/demo"
TOKEN = "ghp_secret_token"
WEBHOOK_SECRET = "whsec_secret"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_E = "e" * 40


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setattr(secrets, "_DEFAULT_PATHS", ())
    for name in (
        "TRACKER_PUBLIC_URL",
        "TRACKER_PR_REVIEW_GITHUB_TOKEN",
        "TRACKER_PR_REVIEW_WEBHOOK_SECRET",
        "TRACKER_PR_REVIEW_ROUTER_URL",
        "TRACKER_PR_REVIEW_ROUTER_TOKEN",
        "ROUTER_API_KEY",
        "ROUTER_TOKEN",
        "ROUTER_URL",
        "GITHUB_API_URL",
        "TRACKER_PR_REVIEW_WORKER_ENABLED",
        "TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES",
        "TRACKER_PR_REVIEW_GITHUB_API_URL",
        "ROUTER_MASTER_KEY_FILE",
        "CREDENTIALS_DIRECTORY",
        "PORT",
        "APP_MODE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def postgres_url():
    url = os.environ.get("TEST_ROUTER_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_ROUTER_DATABASE_URL to a disposable PostgreSQL database")
    yield url


@pytest.fixture
def store(postgres_url):
    db = TrackerStore(postgres_url, _settings(postgres_url))
    db.clear()
    yield db
    db.clear()
    db.close()


@pytest.fixture
def master_key(tmp_path, monkeypatch):
    path = tmp_path / "master.key"
    path.write_text("a" * 32 + "\n")
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(path))
    return path


def _settings(url: str, *, public_url: str | None = None) -> Settings:
    return Settings(
        database_url=url, timezone="Europe/Berlin", admin_token="admin",
        editor_key="editor", hook_token="hook", read_token="read",
        redact_paths=False, presence_ttl_s=300,
        public_url=public_url or "")


def _write_jobs(root: pathlib.Path) -> None:
    (root / "jobs.yaml").write_text(
        "jobs:\n"
        "  review:\n"
        "    base_preset: high\n"
        "  disabled:\n"
        "    base_preset: low\n"
        "    enabled: false\n"
        "  no-base:\n"
        "    description: missing preset\n")


def _pr_settings(tmp_path: pathlib.Path, **overrides: object) -> PrReviewSettings:
    settings = PrReviewSettings(
        router_url="http://router", router_token="router-key",
        github_api_url="https://api.github.com", config_dir=str(tmp_path),
        poll_seconds=0.05, lease_seconds=60, backoff_seconds=30.0,
        max_backoff_seconds=3600.0)
    for name, value in overrides.items():
        setattr(settings, name, value)
    return settings


def _configure(store: TrackerStore, *, token: str | None = TOKEN,
               secret: str | None = WEBHOOK_SECRET, **overrides) -> dict:
    store.resolve_project(PROJECT, root=ROOT)
    values: dict = {
        "enabled": True,
        "repo_remote": REPO,
        "trigger_actions": list(DEFAULT_ACTIONS),
        "base_branches": [],
        "selection_kind": "job",
        "job_profile": "review",
        "model": None,
    }
    if token is not None:
        values["github_token_enc"] = encrypt_github_token(token)
    if secret is not None:
        values["webhook_secret_enc"] = encrypt_webhook_secret(secret)
    values.update(overrides)
    return store.upsert_pr_review_config(PROJECT, values)


def _job_row(store: TrackerStore, job_id: str) -> dict:
    row = store._fetchone(
        "SELECT * FROM tracker_pr_review_jobs WHERE id = %s",
        (uuid.UUID(job_id),))
    assert row is not None
    return row


def _seconds_until(store: TrackerStore, job_id: str) -> float:
    row = store._fetchone(
        """SELECT EXTRACT(EPOCH FROM (available_at - now())) AS s
           FROM tracker_pr_review_jobs WHERE id = %s""",
        (uuid.UUID(job_id),))
    assert row is not None
    return float(row["s"])


def _pr_payload(*, action: str = "opened", number: int = 42,
                head_sha: str = SHA_A, draft: bool = False,
                head_repo: str | None = REPO, base_ref: str = "main",
                repo_full_name: str = "acme/demo", body: str = "PR body text") -> dict:
    return {
        "action": action,
        "number": number,
        "repository": {"full_name": repo_full_name},
        "pull_request": {
            "draft": draft,
            "body": body,
            "head": {
                "sha": head_sha,
                "ref": "feature",
                "repo": {"full_name": head_repo} if head_repo else None,
            },
            "base": {"ref": base_ref},
        },
    }


def _webhook_body(payload: dict) -> bytes:
    return json.dumps(payload).encode()


def _signed_headers(secret: str, raw: bytes, *, event: str = "pull_request",
                    delivery: str = "delivery-1") -> dict[str, str]:
    digest = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return {
        "x-github-event": event,
        "x-github-delivery": delivery,
        "x-hub-signature-256": f"sha256={digest}",
    }


def _pull_response(*, state: str = "open", draft: bool = False,
                   head_sha: str = SHA_A) -> dict:
    return {
        "state": state,
        "draft": draft,
        "merged": False,
        "body": "PR body must never reach the model",
        "head": {"sha": head_sha, "ref": "feature"},
        "base": {"ref": "main"},
    }


class _Handler:
    """MockTransport handler for both GitHub API and the router."""

    def __init__(self, *, pulls: list[dict] | None = None,
                 reviews: list[dict] | None = None,
                 files: list[dict] | None = None,
                 router_payload: dict | None = None,
                 router_sequence: list[dict] | None = None,
                 router_status: int = 200,
                 github_status: int | None = None,
                 github_headers: dict[str, str] | None = None,
                 review_id: int = 900) -> None:
        self.pulls = list(pulls or [_pull_response()])
        self.reviews = [] if reviews is None else reviews
        self.files = files if files is not None else [
            {"filename": "a.py", "status": "modified", "additions": 1,
             "deletions": 0, "patch": "+print('diff-line')"}]
        self.router_payload = router_payload
        self.router_sequence = list(router_sequence or [])
        self.router_status = router_status
        self.github_status = github_status
        self.github_headers = github_headers
        self.review_id = review_id
        self.calls: list[httpx.Request] = []
        self.state = {"pull": 0, "router": 0, "review": 0, "github": 0}

    def _default_router_payload(self) -> dict:
        content = json.dumps({
            "summary": "Looks fine",
            "comments": [{"path": "a.py", "line": 2,
                          "severity": "issue", "body": "fix it"}],
        })
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.01},
            "model": "served/model",
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.host == "router":
            self.state["router"] += 1
            if self.router_status >= 400:
                return httpx.Response(self.router_status, json={"message": "router down"})
            if self.router_sequence:
                payload = self.router_sequence.pop(0)
            else:
                payload = self.router_payload or self._default_router_payload()
            return httpx.Response(
                200,
                headers={"x-router-model": "served/model",
                         "x-router-cost-usd": "0.01"},
                json=payload)
        self.state["github"] += 1
        if self.github_status is not None:
            return httpx.Response(
                self.github_status, headers=self.github_headers,
                json={"message": "github down"})
        path = request.url.path
        if path.endswith("/reviews") and request.method == "GET":
            return httpx.Response(200, json=self.reviews)
        if path.endswith("/files") and request.method == "GET":
            return httpx.Response(200, json=self.files)
        if path.endswith("/reviews") and request.method == "POST":
            self.state["review"] += 1
            return httpx.Response(200, json={"id": self.review_id})
        if "/pulls/" in path:
            idx = min(self.state["pull"], len(self.pulls) - 1)
            self.state["pull"] += 1
            return httpx.Response(200, json=self.pulls[idx])
        if path.startswith("/repos/"):
            return httpx.Response(200, json={"full_name": "acme/demo", "id": 1})
        return httpx.Response(404, json={"message": "not found"})


def _factory(handler: _Handler):
    def factory(timeout: float) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)

    return factory


def _run_worker(store: TrackerStore, settings: PrReviewSettings,
                handler: _Handler, *, worker_id: str = "worker-test") -> int:
    worker = PrReviewWorker(
        store, settings, client_factory=_factory(handler), worker_id=worker_id)

    async def go():
        claimed = await worker.run_once()
        await worker.wait_idle()
        return claimed

    return asyncio.run(go())


def _request(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def go():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://tracker") as client:
            return await client.request(method, path, **kwargs)

    return run(go())


def _admin() -> dict[str, str]:
    return {"authorization": "Bearer admin"}


def _read() -> dict[str, str]:
    return {"authorization": "Bearer read"}


def _enqueue_webhook(store: TrackerStore, settings: PrReviewSettings, *,
                     sha: str = SHA_A, delivery: str = "delivery-1",
                     action: str = "opened", number: int = 42) -> tuple[int, dict]:
    raw = _webhook_body(_pr_payload(action=action, head_sha=sha, number=number))
    headers = _signed_headers(WEBHOOK_SECRET, raw, delivery=delivery)
    return handle_github_webhook(store, settings, headers, raw)


# --------------------------------------------------------------- full pipeline


def test_pg_full_webhook_worker_flow_attribution_and_no_prompt_storage(
        store, master_key, tmp_path):
    _write_jobs(tmp_path)
    config = _configure(store)
    assert config["project_key"] == PROJECT
    settings = _pr_settings(tmp_path)

    code, body = _enqueue_webhook(store, settings, sha=SHA_A, delivery="del-full")
    assert code == 202 and body["status"] == "queued"
    job_id = body["job_id"]
    rows = store.list_pr_review_jobs(PROJECT, 10)
    assert len(rows) == 1
    assert rows[0]["id"] == job_id
    assert rows[0]["status"] == "queued"
    assert rows[0]["job_profile"] == "review" and rows[0]["model"] is None
    assert rows[0]["base_ref"] == "main" and rows[0]["head_ref"] == "feature"
    assert rows[0]["trigger_action"] == "opened" and rows[0]["delivery_id"] == "del-full"

    handler = _Handler()
    assert _run_worker(store, settings, handler) == 1

    row = _job_row(store, job_id)
    assert row["status"] == "succeeded"
    assert int(row["attempts"]) == 1
    assert row["worker_id"] == "worker-test"
    assert row["served_model"] == "served/model"
    assert int(row["tokens_in"]) == 10 and int(row["tokens_out"]) == 5
    assert float(row["cost_usd"]) == pytest.approx(0.01)
    assert int(row["github_review_id"]) == 900
    assert row["finished_at"] is not None and row["lease_expires_at"] is None
    # Two pull reads, two review-marker scans (initial + pre-post), files and POST.
    assert handler.state == {"pull": 2, "router": 1, "review": 1, "github": 6}

    review_post = next(
        request for request in handler.calls
        if request.method == "POST" and request.url.path.endswith("/reviews"))
    payload = json.loads(review_post.content)
    marker = f"<!-- worktracker-pr-review:{job_id} -->"
    assert payload["commit_id"] == SHA_A and payload["event"] == "COMMENT"
    assert marker in payload["body"]
    assert "Looks fine" in payload["body"] and "fix it" in payload["body"]
    assert "PR body must never reach the model" not in payload["body"]
    assert payload["body"].endswith(marker)
    assert payload["body"].index("Reviewed by served/model") < payload["body"].index(marker)

    router_req = next(
        request for request in handler.calls if request.url.host == "router")
    assert router_req.url == "http://router/v1/chat/completions"
    assert router_req.headers["authorization"] == "Bearer router-key"
    router_body = json.loads(router_req.content)
    assert router_body["model"] == "high"
    assert router_body["stream"] is False
    assert router_body["temperature"] == 0.1
    assert router_body["max_tokens"] == 8192
    assert router_body["reasoning_effort"] == "low"
    assert router_req.headers["x-oc-kind"] == "primary"
    assert router_req.headers["x-oc-session"] == f"pr-review-{job_id}"
    assert router_req.headers["x-oc-project"] == PROJECT
    assert router_req.headers["x-oc-project-root"] == ROOT
    assert router_req.headers["x-oc-session-directory"] == ROOT
    assert router_req.headers["x-oc-device"] == "worktracker"
    assert router_req.headers["x-oc-tool"] == "worktracker-pr-review"
    assert router_req.headers["x-oc-branch"] == "feature"
    assert router_req.headers["x-oc-git-head"] == SHA_A
    assert router_req.headers["x-oc-repo-remote"] == REPO
    assert router_req.headers["x-oc-agent"] == "pr-review"
    assert router_req.headers["x-oc-job"] == "review"
    meta = attribution.extract(router_req.headers, router_body)
    assert meta["kind"] == "primary"
    assert meta["session"] == f"pr-review-{job_id}"
    assert meta["project"] == PROJECT
    assert meta["project_root"] == ROOT
    assert meta["session_directory"] == ROOT
    assert meta["device"] == "worktracker"
    assert meta["tool"] == "worktracker-pr-review"
    assert meta["branch"] == "feature"
    assert meta["git_head"] == SHA_A
    assert meta["repo_remote"] == REPO
    assert meta["agent"] == "pr-review"
    assert meta["job"] == "review"
    assert attribution.missing(meta) == []
    assert router_body["x_oc"]["job"] == "review"
    assert router_body["x_oc"]["no_git"] is False
    sent = json.dumps(router_body)
    assert "PR body must never reach the model" not in sent
    assert "+print('diff-line')" in sent
    assert "untrusted data" in sent

    stored = str(row)
    assert "PR body must never reach the model" not in stored
    assert "+print('diff-line')" not in stored
    assert TOKEN not in stored and WEBHOOK_SECRET not in stored
    stored_config = json.dumps(store.get_pr_review_config(PROJECT), default=str)
    assert TOKEN not in stored_config and WEBHOOK_SECRET not in stored_config


def test_pg_router_length_truncation_escalates_and_posts(
        store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(tmp_path)

    truncated = {
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 8192, "cost": 0.0},
    }
    handler = _Handler(router_sequence=[truncated])
    code, body = _enqueue_webhook(store, settings, delivery="del-escalate")
    assert code == 202
    job_id = body["job_id"]
    assert _run_worker(store, settings, handler) == 1

    row = _job_row(store, job_id)
    assert row["status"] == "succeeded"
    assert int(handler.state["router"]) == 2

    router_calls = [r for r in handler.calls if r.url.host == "router"]
    budgets = [json.loads(r.content)["max_tokens"] for r in router_calls]
    assert budgets == [8192, 16384]

    review_post = next(r for r in handler.calls
                       if r.method == "POST" and r.url.path.endswith("/reviews"))
    payload = json.loads(review_post.content)
    assert "Looks fine" in payload["body"]
    assert "Reviewed by served/model" in payload["body"]
    assert payload["body"].endswith(f"<!-- worktracker-pr-review:{job_id} -->")


def test_pg_model_selection_payload_caps_and_review_body_limit(
        store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(
        store,
        selection_kind="model", model="fake/model", job_profile=None,
        base_branches=["main"],
    )
    settings = _pr_settings(
        tmp_path, max_files=2, max_patch_chars=60, max_review_chars=220)
    code, body = _enqueue_webhook(store, settings, sha=SHA_A, delivery="del-model")
    assert code == 202
    job_id = body["job_id"]
    job_row = store.list_pr_review_jobs(PROJECT, 5)[0]
    assert job_row["model"] == "fake/model" and job_row["job_profile"] is None

    huge_summary = "Review summary text " * 3 + "<!-- worktracker-pr-review:fake -->"
    comments = [
        {"path": f"f{idx}.py", "line": idx + 1, "severity": "warning",
         "body": f"<script>issue {idx}</script>"}
        for idx in range(30)
    ]
    handler = _Handler(
        files=[
            {"filename": "a.py", "patch": "x" * 40},
            {"filename": "b.py", "patch": "y" * 40},
            {"filename": "c.py", "patch": "z" * 40},
        ],
        router_payload={
            "choices": [{"message": {"content": json.dumps({
                "summary": huge_summary, "comments": comments})}}],
            "usage": {"prompt_tokens": 21, "completion_tokens": 13, "cost": 0.123},
            "model": "served/model",
        },
    )
    assert _run_worker(store, settings, handler, worker_id="worker-model") == 1
    row = _job_row(store, job_id)
    assert row["status"] == "succeeded"
    assert row["served_model"] == "served/model"
    assert int(row["tokens_in"]) == 21 and int(row["tokens_out"]) == 13
    assert float(row["cost_usd"]) == pytest.approx(0.123)
    assert int(row["github_review_id"]) == 900

    router_req = next(
        request for request in handler.calls if request.url.host == "router")
    router_body = json.loads(router_req.content)
    assert router_body["model"] == "fake/model"
    assert "x-oc-job" not in router_req.headers
    assert "job" not in router_body["x_oc"]
    meta = attribution.extract(router_req.headers, router_body)
    assert "job" not in meta and attribution.missing(meta) == []
    assert router_req.headers["x-oc-project-root"] == ROOT
    sent = json.dumps(router_body)
    assert "--- a.py" in sent
    assert "--- b.py" not in sent
    assert "Omitted files: b.py, c.py" in sent
    assert "x" * 40 in sent

    review_post = next(
        request for request in handler.calls
        if request.method == "POST" and request.url.path.endswith("/reviews"))
    review_body = json.loads(review_post.content)["body"]
    marker = f"<!-- worktracker-pr-review:{job_id} -->"
    assert len(review_body) <= 220
    assert review_body.endswith(marker)
    assert "<!-- worktracker-pr-review:fake -->" not in review_body
    assert "fake -->" not in review_body
    assert "&lt;script&gt;" in review_body
    assert review_body.count("- [warning]") <= 20
    stored = str(row)
    assert "x" * 40 not in stored
    assert "Review summary text" not in stored


def test_pg_existing_review_marker_finishes_without_llm(store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(tmp_path)
    code, body = _enqueue_webhook(store, settings, sha=SHA_A, delivery="del-marker")
    assert code == 202
    job_id = body["job_id"]
    reviews = [{"id": 77, "body": f"old\n<!-- worktracker-pr-review:{job_id} -->"}]
    handler = _Handler(reviews=reviews)
    assert _run_worker(store, settings, handler) == 1
    row = _job_row(store, job_id)
    assert row["status"] == "succeeded"
    assert int(row["github_review_id"]) == 77
    assert row["served_model"] is None
    assert row["tokens_in"] is None and row["cost_usd"] is None
    assert handler.state["router"] == 0 and handler.state["review"] == 0
    assert [request.method for request in handler.calls] == ["GET", "GET"]
    assert handler.state["pull"] == 1


# --------------------------------------------------------------- webhook filters


def test_pg_webhook_filters_dedupe_supersede_and_payload_cap(store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(store, base_branches=["main"])
    settings = _pr_settings(tmp_path, webhook_max_bytes=2048)

    def call(payload: dict, *, event: str = "pull_request",
             delivery: str = "delivery-1", headers_extra: dict[str, str] | None = None,
             secret: str = WEBHOOK_SECRET, use_settings: PrReviewSettings | None = None):
        raw = _webhook_body(payload)
        headers = _signed_headers(secret, raw, event=event, delivery=delivery)
        if headers_extra:
            headers.update(headers_extra)
        return handle_github_webhook(store, use_settings or settings, headers, raw)

    huge = _pr_payload(body="x" * 4000)
    assert call(huge)[0] == 413

    raw = _webhook_body(_pr_payload())
    no_delivery = _signed_headers(WEBHOOK_SECRET, raw)
    no_delivery.pop("x-github-delivery")
    assert handle_github_webhook(store, settings, no_delivery, raw)[0] == 400

    assert call({"zen": "ok", "repository": {"full_name": "acme/demo"}},
                event="ping") == (200, {"status": "pong"})
    assert call(_pr_payload(), event="issues", delivery="del-issues") == (
        202, {"status": "ignored", "reason": "unsupported_event"})

    bad_sig = call(_pr_payload(), delivery="del-bad",
                   headers_extra={"x-hub-signature-256": "sha256=deadbeef"})
    assert bad_sig[0] == 401
    unknown_repo = call(
        _pr_payload(repo_full_name="other/repo"), delivery="del-unknown")
    assert unknown_repo == (401, {"detail": "invalid webhook signature"})

    assert call(_pr_payload(draft=True), delivery="del-draft")[1]["reason"] == "draft"
    assert call(_pr_payload(head_repo=None), delivery="del-fork1")[1]["reason"] == "fork"
    assert call(_pr_payload(head_repo="github.com/other/fork"),
                delivery="del-fork2")[1]["reason"] == "fork"
    assert call(_pr_payload(base_ref="release"),
                delivery="del-branch")[1]["reason"] == "base_branch"
    assert call(_pr_payload(action="edited"),
                delivery="del-action")[1]["reason"] == "unsupported_action"
    assert call(_pr_payload(number=0), delivery="del-num")[0] == 400
    assert call(_pr_payload(head_sha="abc"), delivery="del-sha")[0] == 400

    code, first = call(_pr_payload(head_sha=SHA_A), delivery="del-a")
    assert code == 202 and first["status"] == "queued"
    job_a = first["job_id"]
    code, dup_delivery = call(_pr_payload(action="reopened", head_sha=SHA_B),
                              delivery="del-a")
    assert code == 200 and dup_delivery["status"] == "duplicate"
    assert dup_delivery["reason"] == "duplicate_delivery"
    assert dup_delivery["job_id"] == job_a
    code, dup_sha = call(_pr_payload(action="reopened", head_sha=SHA_A),
                         delivery="del-a2")
    assert code == 200 and dup_sha["reason"] == "duplicate_sha"
    assert dup_sha["job_id"] == job_a

    code, closed = call(_pr_payload(action="closed"), delivery="del-closed")
    assert code == 202 and closed["reason"] == "closed"
    assert _job_row(store, job_a)["status"] == "superseded"
    assert _job_row(store, job_a)["finished_at"] is not None

    code, second = call(_pr_payload(head_sha=SHA_B), delivery="del-b")
    assert code == 202 and second["status"] == "queued"
    job_b = second["job_id"]
    code, third = call(_pr_payload(action="synchronize", head_sha=SHA_C),
                       delivery="del-c")
    assert code == 202 and third["status"] == "queued"
    job_c = third["job_id"]
    assert _job_row(store, job_b)["status"] == "superseded"
    assert _job_row(store, job_c)["status"] == "queued"

    store.upsert_pr_review_config(PROJECT, {"enabled": False})
    code, disabled = call(_pr_payload(head_sha=SHA_D), delivery="del-disabled")
    assert code == 202 and disabled["reason"] == "disabled"
    store.set_project_archived(PROJECT, True)
    code, archived = call(_pr_payload(head_sha=SHA_E), delivery="del-archived")
    assert code == 202 and archived["reason"] == "archived_project"

    jobs = store.list_pr_review_jobs(PROJECT, 20)
    assert {job["id"] for job in jobs} == {job_a, job_b, job_c}
    assert {job["id"]: job["status"] for job in jobs} == {
        job_a: "superseded", job_b: "superseded", job_c: "queued"}


def test_pg_webhook_requeue_and_malformed_actions(store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(tmp_path)
    code, first = _enqueue_webhook(store, settings, sha=SHA_A, delivery="rq-1")
    assert code == 202 and first["status"] == "queued"
    job_id = first["job_id"]
    assert store.supersede_pr_review_jobs(REPO, 42) == 1
    assert _job_row(store, job_id)["status"] == "superseded"

    code, requeued = _enqueue_webhook(
        store, settings, sha=SHA_A, delivery="rq-2", action="synchronize")
    assert code == 202
    assert requeued == {"status": "queued", "job_id": job_id}
    row = _job_row(store, job_id)
    assert row["status"] == "queued"
    assert row["delivery_id"] == "rq-2"
    assert row["trigger_action"] == "synchronize"
    assert int(row["attempts"]) == 0 and row["finished_at"] is None

    # A malformed stored trigger_actions list is ignored, never a 500.
    store.upsert_pr_review_config(PROJECT, {"trigger_actions": ["bogus"]})
    code, ignored = _enqueue_webhook(
        store, settings, sha=SHA_B, delivery="rq-bad-action")
    assert code == 202
    assert ignored == {"status": "ignored", "reason": "unsupported_action"}


# --------------------------------------------------------------- failures/retry


def test_pg_secret_locked_failure_and_api_retry(store, master_key, tmp_path, monkeypatch):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(tmp_path)
    code, body = _enqueue_webhook(store, settings, sha=SHA_A, delivery="del-locked")
    assert code == 202
    job_id = body["job_id"]

    monkeypatch.delenv("ROUTER_MASTER_KEY_FILE", raising=False)
    handler = _Handler()
    assert _run_worker(store, settings, handler, worker_id="worker-locked") == 1
    row = _job_row(store, job_id)
    assert row["status"] == "failed"
    assert int(row["attempts"]) == 1
    assert row["error_code"] == "secret_locked"
    assert "master key" in row["error"]
    assert row["finished_at"] is not None
    assert row["github_review_id"] is None
    assert handler.calls == []

    app = create_tracker_app(
        _settings(os.environ["TEST_ROUTER_DATABASE_URL"],
                  public_url="https://tracker.example"),
        store, config_dir=tmp_path, state_dir=tmp_path)
    locked = _request(app, "GET", "/worktracker/api/pr-review",
                      params={"key": PROJECT}, headers=_read())
    assert locked.status_code == 200
    locked_body = locked.json()
    assert locked_body["has_github_token"] is True
    assert locked_body["github_token_stored"] is True
    assert locked_body["github_token_source"] == "db"
    assert locked_body["github_token_locked"] is True
    assert locked_body["has_webhook_secret"] is True
    assert locked_body["webhook_secret_stored"] is True
    assert locked_body["webhook_secret_source"] == "db"
    assert locked_body["webhook_secret_locked"] is True
    assert locked_body["webhook_url"] == (
        "https://tracker.example/worktracker/api/webhooks/github")
    assert len(locked_body["recent_jobs"]) == 1
    recent = locked_body["recent_jobs"][0]
    assert recent["id"] == job_id and recent["status"] == "failed"
    assert recent["error_code"] == "secret_locked"
    serialized = json.dumps(locked_body)
    assert TOKEN not in serialized and WEBHOOK_SECRET not in serialized
    assert "github_token_enc" not in serialized and "webhook_secret_enc" not in serialized

    app.state.wt_pr_review_client_factory = _factory(handler)
    test_result = _request(app, "POST", "/worktracker/api/pr-review/test",
                           params={"key": PROJECT}, headers=_admin())
    assert test_result.status_code == 200
    assert test_result.json()["ok"] is False
    assert test_result.json()["error_code"] == "secret_locked"
    assert handler.calls == []

    # Another project's failed job is not retryable through this project's key.
    store.resolve_project(OTHER, root="/repo/other")
    store.upsert_pr_review_config(OTHER, {
        "enabled": True,
        "repo_remote": "github.com/acme/other",
        "trigger_actions": list(DEFAULT_ACTIONS),
        "base_branches": [],
        "selection_kind": "model",
        "model": "fake/model",
        "job_profile": None,
    })
    other_job, outcome = store.enqueue_pr_review_job(job={
        "project_key": OTHER, "repo_remote": "github.com/acme/other",
        "pr_number": 7, "head_sha": "9" * 40, "trigger_action": "opened",
        "delivery_id": "del-other", "model": "fake/model", "job_profile": None,
    })
    assert outcome == "queued"
    claimed = store.claim_pr_review_job("other-worker", 30)
    assert claimed is not None and claimed["id"] == other_job["id"]
    store.fail_pr_review_job(
        other_job["id"], "other-worker", error_code="github_auth", error="bad token",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)
    foreign = _request(
        app, "POST", f"/worktracker/api/pr-review/jobs/{other_job['id']}/retry",
        params={"key": PROJECT}, headers=_admin())
    assert foreign.status_code == 404
    own_other = _request(
        app, "POST", f"/worktracker/api/pr-review/jobs/{other_job['id']}/retry",
        params={"key": OTHER}, headers=_admin())
    assert own_other.status_code == 200
    reclaimed = store.claim_pr_review_job("other-worker-2", 30)
    assert reclaimed is not None and reclaimed["id"] == other_job["id"]
    store.fail_pr_review_job(
        other_job["id"], "other-worker-2", error_code="github_auth", error="bad token",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)

    retried = _request(
        app, "POST", f"/worktracker/api/pr-review/jobs/{job_id}/retry",
        params={"key": PROJECT}, headers=_admin())
    assert retried.status_code == 200
    retried_job = retried.json()["job"]
    assert retried_job["status"] == "queued"
    assert retried_job["attempts"] == 0
    assert retried_job["error_code"] is None and retried_job["error"] is None
    assert retried_job["finished_at"] is None
    assert "worker_id" not in retried_job and "lease_expires_at" not in retried_job
    queued_row = _job_row(store, job_id)
    assert queued_row["status"] == "queued" and int(queued_row["attempts"]) == 0

    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(master_key))
    success_handler = _Handler()
    assert _run_worker(store, settings, success_handler, worker_id="worker-retry") == 1
    success_row = _job_row(store, job_id)
    assert success_row["status"] == "succeeded"
    assert int(success_row["attempts"]) == 1
    assert int(success_row["github_review_id"]) == 900
    assert success_handler.state["review"] == 1

    conflict = _request(
        app, "POST", f"/worktracker/api/pr-review/jobs/{job_id}/retry",
        params={"key": PROJECT}, headers=_admin())
    assert conflict.status_code == 409


def test_pg_retry_backoff_head_shift_and_invalid_job_profile(store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(tmp_path, max_attempts=3)
    code, body = _enqueue_webhook(store, settings, sha=SHA_A, delivery="del-retry")
    assert code == 202
    job_a = body["job_id"]

    failing = _Handler(github_status=500)
    assert _run_worker(store, settings, failing, worker_id="worker-fail") == 1
    row = _job_row(store, job_a)
    assert row["status"] == "queued"
    assert int(row["attempts"]) == 1
    assert row["error_code"] == "github_unavailable"
    assert row["worker_id"] is None and row["lease_expires_at"] is None
    assert "\n" not in row["error"]
    assert 20 <= _seconds_until(store, job_a) <= 40

    # Backoff keeps the job out of the next claim until available_at passes.
    idle = _Handler()
    assert _run_worker(store, settings, idle, worker_id="worker-early") == 0
    assert _job_row(store, job_a)["status"] == "queued"
    assert idle.calls == []

    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET available_at = now() - interval '1 second' WHERE id = %s""",
        (uuid.UUID(job_a),))
    recovering = _Handler()
    assert _run_worker(store, settings, recovering, worker_id="worker-ok") == 1
    row = _job_row(store, job_a)
    assert row["status"] == "succeeded"
    assert int(row["attempts"]) == 2
    assert int(row["github_review_id"]) == 900
    assert row["error_code"] is None and row["error"] is None

    # Head moves after the model answered: superseded, metrics kept, no review.
    code, body = _enqueue_webhook(store, settings, sha=SHA_B, delivery="del-shift")
    assert code == 202
    job_b = body["job_id"]
    moved = _Handler(pulls=[
        _pull_response(head_sha=SHA_B), _pull_response(head_sha=SHA_C)])
    assert _run_worker(store, settings, moved, worker_id="worker-shift") == 1
    row = _job_row(store, job_b)
    assert row["status"] == "superseded"
    assert row["served_model"] == "served/model"
    assert int(row["tokens_in"]) == 10 and int(row["tokens_out"]) == 5
    assert row["github_review_id"] is None
    assert moved.state["router"] == 1 and moved.state["review"] == 0

    # Head already moved before the model call: superseded without LLM use.
    code, body = _enqueue_webhook(store, settings, sha=SHA_C, delivery="del-moved")
    assert code == 202
    job_c = body["job_id"]
    already = _Handler(pulls=[_pull_response(head_sha=SHA_D)])
    assert _run_worker(store, settings, already, worker_id="worker-moved") == 1
    row = _job_row(store, job_c)
    assert row["status"] == "superseded"
    assert row["served_model"] is None
    assert already.state["router"] == 0 and already.state["review"] == 0

    # A stored job profile that no longer exists fails permanently without network.
    store.upsert_pr_review_config(
        PROJECT, {"selection_kind": "job", "job_profile": "ghost", "model": None})
    code, body = _enqueue_webhook(store, settings, sha=SHA_E, delivery="del-ghost")
    assert code == 202
    job_d = body["job_id"]
    ghost = _Handler()
    assert _run_worker(store, settings, ghost, worker_id="worker-ghost") == 1
    row = _job_row(store, job_d)
    assert row["status"] == "failed"
    assert row["error_code"] == "job_profile_invalid"
    assert "ghost" in row["error"]
    assert ghost.calls == []


def test_pg_retry_after_backoff_and_archived_pipeline_skip(
        store, master_key, tmp_path):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(
        tmp_path, max_attempts=3, backoff_seconds=30.0, max_backoff_seconds=3600.0)
    code, body = _enqueue_webhook(store, settings, sha=SHA_A, delivery="ra-1")
    assert code == 202
    job_a = body["job_id"]

    limited = _Handler(github_status=429, github_headers={"retry-after": "300"})
    assert _run_worker(store, settings, limited, worker_id="worker-ra") == 1
    row = _job_row(store, job_a)
    assert row["status"] == "queued"
    assert int(row["attempts"]) == 1
    assert row["error_code"] == "github_rate_limited"
    assert 250 <= _seconds_until(store, job_a) <= 310
    early = _Handler()
    assert _run_worker(store, settings, early, worker_id="worker-ra-early") == 0
    assert early.calls == []

    # A job claimed after an out-of-band archive is skipped without network calls.
    code, body = _enqueue_webhook(
        store, settings, sha=SHA_B, delivery="arch-1", number=43)
    assert code == 202
    job_b = body["job_id"]
    store.set_project_archived(PROJECT, True)
    skipped = _Handler()
    assert _run_worker(store, settings, skipped, worker_id="worker-arch") == 1
    row = _job_row(store, job_b)
    assert row["status"] == "skipped"
    assert row["finished_at"] is not None
    assert row["served_model"] is None and row["github_review_id"] is None
    assert skipped.calls == []
    assert _job_row(store, job_a)["status"] == "queued"


# --------------------------------------------------------------- API over HTTP


def test_pg_disable_and_archive_supersede_queued_jobs(
        store, master_key, tmp_path, postgres_url):
    _write_jobs(tmp_path)
    _configure(store)
    settings = _pr_settings(tmp_path)
    app = create_tracker_app(
        _settings(postgres_url, public_url="https://tracker.example"),
        store, config_dir=tmp_path, state_dir=tmp_path)
    base = "/worktracker/api/pr-review"

    code, first = _enqueue_webhook(store, settings, sha=SHA_A, delivery="d-1")
    assert code == 202
    job_a = first["job_id"]
    code, second = _enqueue_webhook(
        store, settings, sha=SHA_B, delivery="d-2", number=43)
    assert code == 202
    job_b = second["job_id"]

    disabled = _request(app, "PUT", base, params={"key": PROJECT},
                        json={"enabled": False}, headers=_admin())
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    for job_id in (job_a, job_b):
        row = _job_row(store, job_id)
        assert row["status"] == "superseded"
        assert row["finished_at"] is not None

    ignored = _enqueue_webhook(store, settings, sha=SHA_C, delivery="d-3")
    assert ignored == (202, {"status": "ignored", "reason": "disabled"})

    reenabled = _request(app, "PUT", base, params={"key": PROJECT},
                         json={"enabled": True}, headers=_admin())
    assert reenabled.status_code == 200
    code, third = _enqueue_webhook(
        store, settings, sha=SHA_D, delivery="d-4", number=44)
    assert code == 202
    job_c = third["job_id"]

    editor = {"authorization": "Bearer editor"}
    archived = _request(app, "DELETE", "/worktracker/api/project",
                        params={"key": PROJECT}, headers=editor)
    assert archived.status_code == 200
    assert archived.json()["project"]["archived"] is True
    row = _job_row(store, job_c)
    assert row["status"] == "superseded"
    assert row["finished_at"] is not None

    blocked = _request(app, "PUT", base, params={"key": PROJECT},
                       json={"enabled": True}, headers=_admin())
    assert blocked.status_code == 409
    assert "archived" in blocked.json()["detail"]


def test_pg_api_config_secrets_locked_and_connection_test(
        store, master_key, tmp_path, monkeypatch, postgres_url):
    _write_jobs(tmp_path)
    store.resolve_project(PROJECT, root=ROOT)
    app = create_tracker_app(
        _settings(postgres_url, public_url="https://tracker.example"),
        store, config_dir=tmp_path, state_dir=tmp_path)
    base = "/worktracker/api/pr-review"

    initial = _request(app, "GET", base, params={"key": PROJECT}, headers=_read())
    assert initial.status_code == 200
    initial_body = initial.json()
    assert initial_body["project_key"] == PROJECT
    assert initial_body["enabled"] is False
    assert initial_body["repo_remote"] == ""
    assert initial_body["trigger_actions"] == list(DEFAULT_ACTIONS)
    assert initial_body["base_branches"] == []
    assert initial_body["selection_kind"] == "job"
    assert initial_body["model"] is None and initial_body["job_profile"] is None
    assert initial_body["has_github_token"] is False
    assert initial_body["github_token_stored"] is False
    assert initial_body["github_token_source"] == "none"
    assert initial_body["github_token_locked"] is False
    assert initial_body["has_webhook_secret"] is False
    assert initial_body["webhook_secret_stored"] is False
    assert initial_body["webhook_secret_source"] == "none"
    assert initial_body["webhook_url"] == (
        "https://tracker.example/worktracker/api/webhooks/github")
    assert "high" in initial_body["presets"] and "low" in initial_body["presets"]
    assert "review" in initial_body["jobs"] and "disabled" not in initial_body["jobs"]
    assert initial_body["recent_jobs"] == []
    assert initial_body["router_configured"] is False
    assert initial_body["worker_enabled"] is True

    monkeypatch.setenv("TRACKER_PR_REVIEW_ROUTER_URL", "http://127.0.0.1:4141")
    monkeypatch.setenv("TRACKER_PR_REVIEW_ROUTER_TOKEN", "router-token")
    configured = _request(app, "GET", base, params={"key": PROJECT},
                          headers=_read()).json()
    assert configured["router_configured"] is True
    monkeypatch.delenv("TRACKER_PR_REVIEW_ROUTER_URL")
    monkeypatch.delenv("TRACKER_PR_REVIEW_ROUTER_TOKEN")

    saved = _request(app, "PUT", base, params={"key": PROJECT}, json={
        "enabled": True,
        "repo_remote": "https://github.com/acme/demo.git",
        "trigger_actions": list(DEFAULT_ACTIONS),
        "base_branches": ["main"],
        "selection_kind": "job",
        "job_profile": "review",
        "github_token": TOKEN,
        "webhook_secret": WEBHOOK_SECRET,
    }, headers=_admin())
    assert saved.status_code == 200
    saved_body = saved.json()
    assert saved_body["enabled"] is True
    assert saved_body["repo_remote"] == REPO
    assert saved_body["base_branches"] == ["main"]
    assert saved_body["selection_kind"] == "job"
    assert saved_body["job_profile"] == "review"
    assert saved_body["model"] is None
    assert saved_body["has_github_token"] is True
    assert saved_body["github_token_stored"] is True
    assert saved_body["github_token_source"] == "db"
    assert saved_body["github_token_locked"] is False
    assert saved_body["has_webhook_secret"] is True
    assert saved_body["webhook_secret_stored"] is True
    assert saved_body["webhook_secret_source"] == "db"
    assert saved_body["webhook_secret_locked"] is False
    serialized = json.dumps(saved_body)
    assert TOKEN not in serialized and WEBHOOK_SECRET not in serialized
    assert "github_token_enc" not in serialized and "webhook_secret_enc" not in serialized

    stored_config = store.get_pr_review_config(PROJECT)
    assert stored_config["github_token_enc"]["provider"] == "pr-review-token"
    assert stored_config["github_token_enc"]["origin"] == "https://api.github.com"
    assert stored_config["webhook_secret_enc"]["provider"] == "pr-review-webhook"
    assert stored_config["webhook_secret_enc"]["origin"] == "https://github.com"
    assert stored_config["github_token_enc"]["ct"] != TOKEN
    assert stored_config["webhook_secret_enc"]["ct"] != WEBHOOK_SECRET
    original_token_envelope = stored_config["github_token_enc"]

    handler = _Handler()
    factory = _factory(handler)
    app.state.wt_pr_review_client_factory = factory
    tested = _request(app, "POST", f"{base}/test", params={"key": PROJECT},
                      headers=_admin())
    assert tested.status_code == 200
    assert tested.json()["ok"] is True and tested.json()["repo"] == REPO
    assert len(handler.calls) == 1
    call = handler.calls[0]
    assert call.method == "GET" and call.url == "https://api.github.com/repos/acme/demo"
    assert call.headers["authorization"] == f"Bearer {TOKEN}"
    assert call.headers["accept"] == "application/vnd.github+json"
    assert call.headers["x-github-api-version"] == "2022-11-28"
    assert call.headers["user-agent"] == "llm-auto-router-worktracker"
    assert handler.state["review"] == 0

    monkeypatch.setenv("TRACKER_PR_REVIEW_GITHUB_TOKEN", "env-token")
    env_config = _request(app, "GET", base, params={"key": PROJECT},
                          headers=_read()).json()
    assert env_config["github_token_source"] == "env"
    assert env_config["github_token_stored"] is True
    assert env_config["github_token_locked"] is False
    env_test = _request(app, "POST", f"{base}/test", params={"key": PROJECT},
                        headers=_admin())
    assert env_test.status_code == 200 and env_test.json()["ok"] is True
    assert handler.calls[-1].headers["authorization"] == "Bearer env-token"
    monkeypatch.delenv("TRACKER_PR_REVIEW_GITHUB_TOKEN")

    store.resolve_project(OTHER, root="/repo/other")
    duplicate = _request(app, "PUT", base, params={"key": OTHER}, json={
        "enabled": True,
        "repo_remote": REPO,
        "trigger_actions": list(DEFAULT_ACTIONS),
        "selection_kind": "job",
        "job_profile": "review",
    }, headers=_admin())
    assert duplicate.status_code == 409
    assert "already configured" in duplicate.json()["detail"]
    assert store.get_pr_review_config(OTHER) is None

    monkeypatch.delenv("ROUTER_MASTER_KEY_FILE")
    locked = _request(app, "GET", base, params={"key": PROJECT},
                      headers=_read()).json()
    assert locked["has_github_token"] is True
    assert locked["github_token_stored"] is True
    assert locked["github_token_locked"] is True
    assert locked["has_webhook_secret"] is True
    assert locked["webhook_secret_stored"] is True
    assert locked["webhook_secret_locked"] is True

    calls_before = len(handler.calls)
    locked_test = _request(app, "POST", f"{base}/test", params={"key": PROJECT},
                           headers=_admin())
    assert locked_test.status_code == 200
    assert locked_test.json()["ok"] is False
    assert locked_test.json()["error_code"] == "secret_locked"
    assert len(handler.calls) == calls_before

    failed_save = _request(app, "PUT", base, params={"key": PROJECT}, json={
        "github_token": "new-token",
    }, headers=_admin())
    assert failed_save.status_code == 409
    assert "master key" in failed_save.json()["detail"].lower()
    assert store.get_pr_review_config(PROJECT)["github_token_enc"] == original_token_envelope

    cleared = _request(app, "PUT", base, params={"key": PROJECT}, json={
        "clear_github_token": True,
        "clear_webhook_secret": True,
    }, headers=_admin())
    assert cleared.status_code == 200
    cleared_body = cleared.json()
    assert cleared_body["has_github_token"] is False
    assert cleared_body["github_token_stored"] is False
    assert cleared_body["github_token_source"] == "none"
    assert cleared_body["github_token_locked"] is False
    assert cleared_body["has_webhook_secret"] is False
    assert cleared_body["webhook_secret_stored"] is False
    assert cleared_body["webhook_secret_source"] == "none"
    assert cleared_body["webhook_secret_locked"] is False
    cleared_config = store.get_pr_review_config(PROJECT)
    assert cleared_config["github_token_enc"] is None
    assert cleared_config["webhook_secret_enc"] is None

    missing_token = _request(app, "POST", f"{base}/test", params={"key": PROJECT},
                             headers=_admin())
    assert missing_token.status_code == 200
    assert missing_token.json()["ok"] is False
    assert missing_token.json()["error_code"] == "github_token_missing"
    assert len(handler.calls) == calls_before

    switched = _request(app, "PUT", base, params={"key": PROJECT}, json={
        "selection_kind": "model",
        "model": "fake/model",
    }, headers=_admin())
    assert switched.status_code == 200
    switched_body = switched.json()
    assert switched_body["selection_kind"] == "model"
    assert switched_body["model"] == "fake/model"
    assert switched_body["job_profile"] is None
    assert switched_body["repo_remote"] == REPO
    assert switched_body["enabled"] is True
    assert store.get_pr_review_config(PROJECT)["selection_kind"] == "model"

    job, outcome = store.enqueue_pr_review_job(job={
        "project_key": PROJECT, "repo_remote": REPO, "pr_number": 42,
        "head_sha": "1" * 40, "base_ref": "main", "head_ref": "feature",
        "trigger_action": "opened", "delivery_id": "api-job-1",
        "model": "fake/model", "job_profile": None, "max_attempts": 3,
    })
    assert outcome == "queued"
    claimed = store.claim_pr_review_job("api-worker", 30)
    assert claimed is not None and claimed["id"] == job["id"]
    store.fail_pr_review_job(
        job["id"], "api-worker", error_code="github_auth", error="bad token",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)

    listed = _request(app, "GET", f"{base}/jobs",
                      params={"key": PROJECT, "limit": 5}, headers=_read())
    assert listed.status_code == 200
    jobs = listed.json()["jobs"]
    assert len(jobs) == 1 and jobs[0]["id"] == job["id"]
    assert jobs[0]["status"] == "failed" and jobs[0]["error_code"] == "github_auth"
    assert "worker_id" not in jobs[0] and "lease_expires_at" not in jobs[0]
    recent = _request(app, "GET", base, params={"key": PROJECT},
                      headers=_read()).json()["recent_jobs"]
    assert len(recent) == 1 and recent[0]["id"] == job["id"]

    retried = _request(app, "POST", f"{base}/jobs/{job['id']}/retry",
                       params={"key": PROJECT}, headers=_admin())
    assert retried.status_code == 200
    retried_job = retried.json()["job"]
    assert retried_job["status"] == "queued" and retried_job["attempts"] == 0
    assert retried_job["error_code"] is None and retried_job["error"] is None
    assert _job_row(store, job["id"])["status"] == "queued"
    assert _request(app, "POST", f"{base}/jobs/{job['id']}/retry",
                    params={"key": PROJECT}, headers=_admin()).status_code == 409
    assert _request(app, "POST", f"{base}/jobs/not-a-uuid/retry",
                    params={"key": PROJECT}, headers=_admin()).status_code == 404
