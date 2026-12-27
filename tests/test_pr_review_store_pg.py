"""PostgreSQL integration tests for the PR review config/job store layer.

Set ``TEST_ROUTER_DATABASE_URL`` to a disposable database to run these tests;
without it they skip. Every test truncates the tracker tables first.
"""
from __future__ import annotations

import datetime as dt
import os
import threading
import uuid

import pytest

from worktracker.config import Settings
from worktracker.store import TrackerStore

pytestmark = pytest.mark.postgres

PROJECT = "path:/repo/pr-demo"
REPO = "github.com/acme/demo"


def _settings(url: str) -> Settings:
    return Settings(
        database_url=url, timezone="Europe/Berlin", admin_token="admin",
        editor_key="editor", hook_token="hook", read_token="read",
        redact_paths=False, presence_ttl_s=300)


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


def _job(**overrides) -> dict:
    job = {
        "project_key": PROJECT,
        "repo_remote": REPO,
        "pr_number": 42,
        "head_sha": "a" * 40,
        "base_ref": "main",
        "head_ref": "feature",
        "trigger_action": "opened",
        "delivery_id": str(uuid.uuid4()),
        "max_attempts": 3,
        "model": None,
        "job_profile": "review",
    }
    job.update(overrides)
    return job


def _status(store: TrackerStore, job_id: str) -> dict:
    row = store._fetchone(
        "SELECT * FROM tracker_pr_review_jobs WHERE id = %s",
        (uuid.UUID(job_id),))
    assert row is not None
    return row


def _available_delta(store: TrackerStore, job_id: str) -> float:
    row = store._fetchone(
        """SELECT EXTRACT(EPOCH FROM (available_at - now())) AS s
           FROM tracker_pr_review_jobs WHERE id = %s""",
        (uuid.UUID(job_id),))
    assert row is not None
    return float(row["s"])


def test_pr_review_schema_is_idempotent(postgres_url):
    db = TrackerStore(postgres_url, _settings(postgres_url))
    db.clear()
    try:
        db._init_schema()
        db._init_schema()
        db.resolve_project(PROJECT)
        row = db.upsert_pr_review_config(PROJECT, {
            "repo_remote": REPO, "selection_kind": "job", "job_profile": "review"})
        assert row["project_key"] == PROJECT

        tables = {r["table_name"] for r in db._fetchall(
            """SELECT table_name FROM information_schema.tables
               WHERE table_schema = current_schema()
                 AND table_name IN ('tracker_pr_review_configs',
                                    'tracker_pr_review_jobs')""")}
        assert tables == {"tracker_pr_review_configs", "tracker_pr_review_jobs"}
        indexes = {r["indexname"] for r in db._fetchall(
            """SELECT indexname FROM pg_indexes
               WHERE schemaname = current_schema()
                 AND tablename = 'tracker_pr_review_jobs'""")}
        assert {
            "tracker_pr_review_jobs_queue_idx",
            "tracker_pr_review_jobs_stale_idx",
            "tracker_pr_review_jobs_pr_idx",
        } <= indexes

        second = TrackerStore(postgres_url, _settings(postgres_url))
        try:
            found = second.get_pr_review_config(PROJECT)
            assert found is not None and found["repo_remote"] == REPO
        finally:
            second.close()
    finally:
        db.clear()
        db.close()


def test_pr_review_config_crud_partial_update_and_conflicts(store):
    store.resolve_project(PROJECT)
    other = "path:/repo/other"
    store.resolve_project(other)
    assert store.get_pr_review_config(PROJECT) is None
    assert store.get_pr_review_config_by_repo(REPO) is None

    token_env = {"v": 1, "alg": "A256GCM", "iv": "abc", "ct": "def"}
    secret_env = {"v": 1, "alg": "A256GCM", "iv": "ghi", "ct": "jkl"}
    created = store.upsert_pr_review_config(PROJECT, {
        "enabled": True,
        "repo_remote": REPO,
        "selection_kind": "model",
        "model": "openai/gpt-4o-mini",
        "github_token_enc": token_env,
        "webhook_secret_enc": secret_env,
    })
    assert created["enabled"] is True
    assert created["repo_remote"] == REPO
    assert created["selection_kind"] == "model"
    assert created["model"] == "openai/gpt-4o-mini"
    assert created["job_profile"] is None
    assert created["trigger_actions"] == [
        "opened", "reopened", "synchronize", "ready_for_review"]
    assert created["base_branches"] == []
    assert created["github_token_enc"] == token_env
    assert created["webhook_secret_enc"] == secret_env
    assert created["created_at"] and created["updated_at"]

    assert store.get_pr_review_config(PROJECT) == created
    assert store.get_pr_review_config_by_repo(REPO) == created
    assert store.get_pr_review_config_by_repo("github.com/acme/other") is None

    # Partial updates leave omitted columns and encrypted envelopes untouched.
    updated = store.upsert_pr_review_config(PROJECT, {
        "enabled": False,
        "base_branches": ["main", "release"],
        "trigger_actions": ["opened"],
    })
    assert updated["enabled"] is False
    assert updated["base_branches"] == ["main", "release"]
    assert updated["trigger_actions"] == ["opened"]
    assert updated["repo_remote"] == REPO
    assert updated["selection_kind"] == "model"
    assert updated["model"] == "openai/gpt-4o-mini"
    assert updated["github_token_enc"] == token_env
    assert updated["webhook_secret_enc"] == secret_env
    assert updated["created_at"] == created["created_at"]

    switched = store.upsert_pr_review_config(PROJECT, {
        "selection_kind": "job",
        "job_profile": "review",
        "model": None,
        "github_token_enc": None,
    })
    assert switched["selection_kind"] == "job"
    assert switched["job_profile"] == "review"
    assert switched["model"] is None
    assert switched["github_token_enc"] is None
    assert switched["webhook_secret_enc"] == secret_env

    with pytest.raises(ValueError, match="unknown"):
        store.upsert_pr_review_config(PROJECT, {"prompt_template": "x"})
    with pytest.raises(ValueError, match="repo_remote"):
        store.upsert_pr_review_config(other, {
            "repo_remote": REPO,
            "selection_kind": "job",
            "job_profile": "review",
        })
    assert store.get_pr_review_config(PROJECT)["repo_remote"] == REPO
    assert store.get_pr_review_config(other) is None


def test_enqueue_delivery_and_sha_dedupe_and_supersede(store):
    store.resolve_project(PROJECT)
    first, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="del-1", head_sha="a" * 40))
    assert outcome == "queued"
    assert first["status"] == "queued"
    assert first["attempts"] == 0
    assert first["id"]
    assert first["head_sha"] == "a" * 40
    assert first["lease_expires_at"] is None

    dup_delivery, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="del-1", head_sha="b" * 40))
    assert outcome == "duplicate_delivery"
    assert dup_delivery["id"] == first["id"]

    dup_sha, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="del-2", head_sha="a" * 40))
    assert outcome == "duplicate_sha"
    assert dup_sha["id"] == first["id"]

    second, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="del-3", head_sha="c" * 40))
    assert outcome == "queued"
    assert second["id"] != first["id"]
    old = _status(store, first["id"])
    assert old["status"] == "superseded"
    assert old["finished_at"] is not None

    newest, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="del-4", head_sha="d" * 40))
    assert outcome == "queued"
    assert newest["status"] == "queued"
    assert _status(store, second["id"])["status"] == "superseded"


def test_supersede_pr_review_jobs_keep_sha_and_all(store):
    store.resolve_project(PROJECT)
    first, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="sup-a", head_sha="a" * 40))
    second, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="sup-b", head_sha="b" * 40))
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET status = 'queued', finished_at = NULL WHERE id = %s""",
        (uuid.UUID(first["id"]),))
    assert store.supersede_pr_review_jobs(REPO, 42, keep_head_sha="b" * 40) == 1
    assert _status(store, first["id"])["status"] == "superseded"
    assert _status(store, second["id"])["status"] == "queued"

    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET status = 'queued', finished_at = NULL WHERE id = %s""",
        (uuid.UUID(first["id"]),))
    assert store.supersede_pr_review_jobs(REPO, 42) == 2
    assert _status(store, first["id"])["status"] == "superseded"
    assert _status(store, second["id"])["status"] == "superseded"


def test_claim_fifo_availability_and_attempts(store):
    store.resolve_project(PROJECT)
    now = dt.datetime.now(dt.timezone.utc)
    later = store.enqueue_pr_review_job(job=_job(
        delivery_id="claim-later", pr_number=1, head_sha="1" * 40,
        available_at=(now + dt.timedelta(hours=1)).isoformat()))[0]
    first = store.enqueue_pr_review_job(job=_job(
        delivery_id="claim-first", pr_number=2, head_sha="2" * 40,
        available_at=(now - dt.timedelta(minutes=2)).isoformat()))[0]
    second = store.enqueue_pr_review_job(job=_job(
        delivery_id="claim-second", pr_number=3, head_sha="3" * 40,
        available_at=(now - dt.timedelta(minutes=1)).isoformat()))[0]

    claimed_first = store.claim_pr_review_job("worker-a", 30)
    assert claimed_first is not None
    assert claimed_first["id"] == first["id"]
    assert claimed_first["status"] == "running"
    assert claimed_first["attempts"] == 1
    assert claimed_first["worker_id"] == "worker-a"
    assert claimed_first["started_at"] is not None
    assert claimed_first["locked_at"] is not None
    assert claimed_first["lease_expires_at"] is not None

    claimed_second = store.claim_pr_review_job("worker-b", 30)
    assert claimed_second is not None
    assert claimed_second["id"] == second["id"]
    assert claimed_second["worker_id"] == "worker-b"
    assert claimed_second["attempts"] == 1

    assert store.claim_pr_review_job("worker-c", 30) is None
    # A future-available job becomes claimable once its time arrives.
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET available_at = now() - interval '1 second' WHERE id = %s""",
        (uuid.UUID(later["id"]),))
    claimed_later = store.claim_pr_review_job("worker-d", 30)
    assert claimed_later is not None
    assert claimed_later["id"] == later["id"]
    assert claimed_later["attempts"] == 1
    assert store.claim_pr_review_job("worker-e", 30) is None


def test_concurrent_claims_never_return_same_job(postgres_url, store):
    store.resolve_project(PROJECT)
    ids = []
    for idx in range(6):
        row, outcome = store.enqueue_pr_review_job(job=_job(
            delivery_id=f"concurrent-{idx}",
            pr_number=100 + idx,
            head_sha=f"{idx + 1:040x}"))
        assert outcome == "queued"
        ids.append(row["id"])

    other = TrackerStore(postgres_url, _settings(postgres_url))
    try:
        results: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def run_claims(db: TrackerStore):
            try:
                for _ in range(3):
                    barrier.wait(timeout=10)
                    claimed = db.claim_pr_review_job("worker", 30)
                    if claimed is not None:
                        with lock:
                            results.append(claimed["id"])
                while True:
                    claimed = db.claim_pr_review_job("worker", 30)
                    if claimed is None:
                        break
                    with lock:
                        results.append(claimed["id"])
            except BaseException as exc:  # pragma: no cover - failure path
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=run_claims, args=(db,))
            for db in (store, other)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert not errors
        assert len(results) == len(ids)
        assert len(set(results)) == len(ids)
        assert set(results) == set(ids)
    finally:
        other.close()


def test_renew_lease_and_recover_stale_jobs(store):
    store.resolve_project(PROJECT)
    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="lease-1", pr_number=5, head_sha="a" * 40, max_attempts=2))
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["id"] == row["id"]

    before = _status(store, row["id"])["lease_expires_at"]
    assert store.renew_pr_review_lease(row["id"], "worker-1", 120) is True
    after = _status(store, row["id"])["lease_expires_at"]
    assert after > before
    assert store.renew_pr_review_lease(row["id"], "worker-other", 120) is False
    assert store.renew_pr_review_lease("not-a-uuid", "worker-1", 120) is False

    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET lease_expires_at = now() - interval '1 minute' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    assert store.recover_stale_pr_review_jobs(backoff_seconds=0) == 1
    recovered = _status(store, row["id"])
    assert recovered["status"] == "queued"
    assert recovered["worker_id"] is None
    assert recovered["locked_at"] is None
    assert recovered["lease_expires_at"] is None
    assert recovered["error_code"] == "lease_expired"
    assert recovered["error"] == "worker lease expired"
    assert recovered["attempts"] == 1

    again = store.claim_pr_review_job("worker-2", 30)
    assert again is not None
    assert again["id"] == row["id"]
    assert again["attempts"] == 2
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET lease_expires_at = now() - interval '1 minute' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    assert store.recover_stale_pr_review_jobs(backoff_seconds=0) == 1
    failed = _status(store, row["id"])
    assert failed["status"] == "failed"
    assert failed["finished_at"] is not None
    assert failed["worker_id"] is None
    assert failed["lease_expires_at"] is None

    # A healthy running job is left alone.
    healthy, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="lease-healthy", pr_number=6, head_sha="6" * 40))
    claimed_healthy = store.claim_pr_review_job("worker-3", 300)
    assert claimed_healthy is not None and claimed_healthy["id"] == healthy["id"]
    assert store.recover_stale_pr_review_jobs(backoff_seconds=0) == 0
    assert _status(store, healthy["id"])["status"] == "running"


def test_fail_backoff_permanent_cap_and_sanitization(store):
    store.resolve_project(PROJECT)
    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="fail-1", pr_number=7, head_sha="a" * 40, max_attempts=3))
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["attempts"] == 1

    long_code = "code\n" + "x" * 100
    long_error = "line1\nline2\r\nline3 " + "y" * 700
    failed = store.fail_pr_review_job(
        row["id"], "worker-1", error_code=long_code, error=long_error,
        retryable=True, backoff_seconds=10, max_backoff_seconds=60)
    assert failed["status"] == "queued"
    assert failed["worker_id"] is None
    assert failed["lease_expires_at"] is None
    assert failed["locked_at"] is None
    assert "\n" not in failed["error_code"] and "\r" not in failed["error_code"]
    assert "\n" not in failed["error"] and "\r" not in failed["error"]
    assert len(failed["error_code"]) <= 80
    assert len(failed["error"]) <= 500
    assert failed["error"].startswith("line1 line2 line3 ")
    delta = store._fetchone(
        """SELECT EXTRACT(EPOCH FROM (available_at - now())) AS s
           FROM tracker_pr_review_jobs WHERE id = %s""",
        (uuid.UUID(row["id"]),))["s"]
    assert 5 <= float(delta) <= 15

    # Second attempt doubles the delay, capped by max_backoff_seconds.
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET available_at = now() - interval '1 second' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    claimed2 = store.claim_pr_review_job("worker-2", 30)
    assert claimed2 is not None and claimed2["attempts"] == 2
    requeued2 = store.fail_pr_review_job(
        row["id"], "worker-2", error_code="e", error="retry",
        retryable=True, backoff_seconds=10, max_backoff_seconds=15)
    assert requeued2["status"] == "queued"
    delta2 = store._fetchone(
        """SELECT EXTRACT(EPOCH FROM (available_at - now())) AS s
           FROM tracker_pr_review_jobs WHERE id = %s""",
        (uuid.UUID(row["id"]),))["s"]
    assert 10 <= float(delta2) <= 20

    with pytest.raises(KeyError):
        store.fail_pr_review_job(
            row["id"], "worker-wrong", error_code="e", error="x",
            retryable=False, backoff_seconds=1, max_backoff_seconds=1)

    # Third attempt reaches max_attempts, so even a retryable error fails.
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET available_at = now() - interval '1 second' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    claimed3 = store.claim_pr_review_job("worker-3", 30)
    assert claimed3 is not None and claimed3["attempts"] == 3
    final = store.fail_pr_review_job(
        row["id"], "worker-3", error_code="cap", error="cap reached",
        retryable=True, backoff_seconds=1, max_backoff_seconds=5)
    assert final["status"] == "failed"
    assert final["finished_at"] is not None
    assert final["lease_expires_at"] is None
    assert final["error_code"] == "cap"
    assert final["error"] == "cap reached"

    other, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="fail-2", pr_number=8, head_sha="8" * 40))
    claimed_other = store.claim_pr_review_job("worker-4", 30)
    assert claimed_other is not None and claimed_other["id"] == other["id"]
    permanent = store.fail_pr_review_job(
        other["id"], "worker-4", error_code="bad_request", error="no retry",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)
    assert permanent["status"] == "failed"
    assert permanent["finished_at"] is not None
    assert permanent["error_code"] == "bad_request"

    with pytest.raises(KeyError):
        store.fail_pr_review_job(
            "00000000-0000-0000-0000-000000000000", "worker",
            error_code="e", error="e", retryable=False,
            backoff_seconds=1, max_backoff_seconds=1)


def test_finish_transitions_and_wrong_worker(store):
    store.resolve_project(PROJECT)
    now = dt.datetime.now(dt.timezone.utc)
    ids: dict[int, str] = {}
    for idx, pr in enumerate((10, 11, 12)):
        row, _ = store.enqueue_pr_review_job(job=_job(
            delivery_id=f"finish-{pr}", pr_number=pr, head_sha=f"{idx + 1:040x}",
            available_at=(now - dt.timedelta(minutes=10 - idx)).isoformat()))
        ids[pr] = row["id"]

    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["id"] == ids[10]
    assert store.finish_pr_review_job(
        ids[10], "worker-wrong", {"status": "succeeded"}) is False
    assert store.finish_pr_review_job(ids[10], "worker-1", {
        "status": "succeeded",
        "served_model": "fake/model",
        "tokens_in": 120,
        "tokens_out": 45,
        "cost_usd": 0.0123,
        "github_review_id": 987654321,
    }) is True
    done = _status(store, ids[10])
    assert done["status"] == "succeeded"
    assert done["served_model"] == "fake/model"
    assert int(done["tokens_in"]) == 120
    assert int(done["tokens_out"]) == 45
    assert float(done["cost_usd"]) == pytest.approx(0.0123)
    assert int(done["github_review_id"]) == 987654321
    assert done["finished_at"] is not None
    assert done["lease_expires_at"] is None
    assert store.finish_pr_review_job(
        ids[10], "worker-1", {"status": "succeeded"}) is False

    c2 = store.claim_pr_review_job("worker-2", 30)
    assert c2 is not None and c2["id"] == ids[11]
    assert store.finish_pr_review_job(
        ids[11], "worker-2", {"status": "skipped"}) is True
    assert _status(store, ids[11])["status"] == "skipped"

    c3 = store.claim_pr_review_job("worker-2", 30)
    assert c3 is not None and c3["id"] == ids[12]
    assert store.finish_pr_review_job(
        ids[12], "worker-2", {"status": "superseded"}) is True
    assert _status(store, ids[12])["status"] == "superseded"

    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="finish-bad", pr_number=13, head_sha="d" * 40))
    claimed_bad = store.claim_pr_review_job("worker-3", 30)
    assert claimed_bad is not None and claimed_bad["id"] == row["id"]
    with pytest.raises(ValueError):
        store.finish_pr_review_job(row["id"], "worker-3", {"status": "failed"})
    with pytest.raises(ValueError):
        store.finish_pr_review_job(row["id"], "worker-3", {"review_body": "nope"})
    assert store.finish_pr_review_job(
        "not-a-uuid", "worker-3", {"status": "succeeded"}) is False


def test_list_limit_order_and_retry_only_failed(store):
    store.resolve_project(PROJECT)
    other_project = "path:/repo/other-project"
    store.resolve_project(other_project)
    now = dt.datetime.now(dt.timezone.utc)
    future = (now + dt.timedelta(hours=1)).isoformat()
    ids: list[str] = []
    for idx in range(3):
        row, _ = store.enqueue_pr_review_job(job=_job(
            delivery_id=f"list-{idx}", pr_number=20 + idx,
            head_sha=f"{idx + 10:040x}", available_at=future))
        ids.append(row["id"])
    base = now
    for idx, job_id in enumerate(ids):
        store._execute(
            "UPDATE tracker_pr_review_jobs SET created_at = %s WHERE id = %s",
            (base + dt.timedelta(seconds=idx), uuid.UUID(job_id)))

    listed = store.list_pr_review_jobs(PROJECT)
    assert [row["id"] for row in listed] == list(reversed(ids))
    assert store.list_pr_review_jobs(PROJECT, limit=2)[0]["id"] == ids[2]
    assert len(store.list_pr_review_jobs(PROJECT, limit=0)) == 1
    assert len(store.list_pr_review_jobs(PROJECT, limit=1000)) == 3
    assert store.list_pr_review_jobs(other_project) == []

    assert store.retry_pr_review_job(ids[0]) is None  # still queued

    failed_row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="retry-1", pr_number=30, head_sha="f" * 40))
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["id"] == failed_row["id"]
    assert store.retry_pr_review_job(failed_row["id"]) is None  # running
    failed = store.fail_pr_review_job(
        failed_row["id"], "worker-1", error_code="boom", error="failed",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)
    assert failed["status"] == "failed"

    retried = store.retry_pr_review_job(failed_row["id"])
    assert retried is not None
    assert retried["id"] == failed_row["id"]
    assert retried["status"] == "queued"
    assert retried["attempts"] == 0
    assert retried["worker_id"] is None
    assert retried["lease_expires_at"] is None
    assert retried["locked_at"] is None
    assert retried["started_at"] is None
    assert retried["finished_at"] is None
    assert retried["error_code"] is None
    assert retried["error"] is None

    assert store.retry_pr_review_job(failed_row["id"]) is None  # now queued
    assert store.retry_pr_review_job(
        "00000000-0000-0000-0000-000000000000") is None
    assert store.retry_pr_review_job("not-a-uuid") is None

    reclaimed = store.claim_pr_review_job("worker-2", 30)
    assert reclaimed is not None and reclaimed["id"] == failed_row["id"]
    assert reclaimed["attempts"] == 1
    assert store.finish_pr_review_job(
        failed_row["id"], "worker-2", {"status": "succeeded"}) is True
    assert store.retry_pr_review_job(failed_row["id"]) is None  # succeeded


def test_merge_projects_moves_jobs_and_config(store):
    source = "path:/repo/source"
    target = "path:/repo/target"
    store.resolve_project(source)
    store.resolve_project(target)
    token_env = {"v": 1, "alg": "A256GCM", "iv": "s", "ct": "token"}
    secret_env = {"v": 1, "alg": "A256GCM", "iv": "s", "ct": "secret"}
    store.upsert_pr_review_config(source, {
        "enabled": True,
        "repo_remote": "github.com/acme/source",
        "selection_kind": "job",
        "job_profile": "review",
        "github_token_enc": token_env,
        "webhook_secret_enc": secret_env,
    })
    job_row, _ = store.enqueue_pr_review_job(job=_job(
        project_key=source, repo_remote="github.com/acme/source",
        delivery_id="merge-1", head_sha="e" * 40))

    result = store.merge_projects(source, target)
    assert result["ok"] is True
    config = store.get_pr_review_config(target)
    assert config is not None
    assert config["repo_remote"] == "github.com/acme/source"
    assert config["github_token_enc"] == token_env
    assert config["webhook_secret_enc"] == secret_env
    assert store.get_pr_review_config(source) is None
    assert store.get_pr_review_config_by_repo(
        "github.com/acme/source")["project_key"] == target
    assert _status(store, job_row["id"])["project_key"] == target

    # When both projects have a config, the target's config wins.
    source2 = "path:/repo/source2"
    target2 = "path:/repo/target2"
    store.resolve_project(source2)
    store.resolve_project(target2)
    store.upsert_pr_review_config(source2, {
        "repo_remote": "github.com/acme/source2",
        "selection_kind": "model",
        "model": "fake/source2",
    })
    store.upsert_pr_review_config(target2, {
        "repo_remote": "github.com/acme/target2",
        "selection_kind": "job",
        "job_profile": "target-profile",
    })
    source_job, _ = store.enqueue_pr_review_job(job=_job(
        project_key=source2, repo_remote="github.com/acme/source2",
        delivery_id="merge-2", pr_number=7, head_sha="7" * 40))
    target_job, _ = store.enqueue_pr_review_job(job=_job(
        project_key=target2, repo_remote="github.com/acme/target2",
        delivery_id="merge-3", pr_number=8, head_sha="8" * 40))
    store.merge_projects(source2, target2)
    target_config = store.get_pr_review_config(target2)
    assert target_config is not None
    assert target_config["repo_remote"] == "github.com/acme/target2"
    assert target_config["job_profile"] == "target-profile"
    assert store.get_pr_review_config(source2) is None
    assert store.get_pr_review_config_by_repo("github.com/acme/source2") is None
    rows = store._fetchall(
        "SELECT id, project_key FROM tracker_pr_review_jobs WHERE id = ANY(%s)",
        ([uuid.UUID(source_job["id"]), uuid.UUID(target_job["id"])],))
    assert {str(row["id"]) for row in rows} == {source_job["id"], target_job["id"]}
    assert {row["project_key"] for row in rows} == {target2}


def test_pr_review_config_lookup_is_case_insensitive_and_unique(store):
    store.resolve_project(PROJECT)
    other = "path:/repo/other"
    store.resolve_project(other)
    mixed = "GitHub.com/Acme/MixedCase"
    created = store.upsert_pr_review_config(PROJECT, {
        "repo_remote": mixed, "selection_kind": "job", "job_profile": "review"})
    assert created["repo_remote"] == mixed
    assert store.get_pr_review_config_by_repo(mixed.lower()) == created
    assert store.get_pr_review_config_by_repo(
        "GITHUB.COM/ACME/MIXEDCASE") == created

    with pytest.raises(ValueError, match="already configured"):
        store.upsert_pr_review_config(other, {
            "repo_remote": mixed.lower(),
            "selection_kind": "job",
            "job_profile": "review",
        })
    assert store.get_pr_review_config(other) is None

    indexes = {r["indexname"] for r in store._fetchall(
        """SELECT indexname FROM pg_indexes
           WHERE schemaname = current_schema()
             AND tablename = 'tracker_pr_review_configs'""")}
    assert "tracker_pr_review_configs_repo_lower_idx" in indexes


def test_get_pr_review_job(store):
    store.resolve_project(PROJECT)
    row, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="get-job", head_sha="1" * 40))
    assert outcome == "queued"
    found = store.get_pr_review_job(row["id"])
    assert found == row
    assert found is not None and found["status"] == "queued"
    assert store.get_pr_review_job("not-a-uuid") is None
    assert store.get_pr_review_job(
        "00000000-0000-0000-0000-000000000000") is None


def test_requeue_same_sha_after_superseded_and_skipped(store):
    store.resolve_project(PROJECT)
    first, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-a", head_sha="a" * 40))
    assert outcome == "queued"
    second, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-b", head_sha="b" * 40))
    assert outcome == "queued"
    assert _status(store, first["id"])["status"] == "superseded"

    # Duplicate delivery still wins over requeue for a superseded same-SHA row.
    dup, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-a", head_sha="a" * 40))
    assert outcome == "duplicate_delivery"
    assert dup["id"] == first["id"]

    now = dt.datetime.now(dt.timezone.utc)
    requeued, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-a2", head_sha="a" * 40,
        trigger_action="synchronize", base_ref="release", head_ref="feature-2",
        model="fake/model", job_profile="custom-profile", max_attempts=5,
        available_at=(now + dt.timedelta(hours=1)).isoformat()))
    assert outcome == "requeued"
    assert requeued["id"] == first["id"]
    assert requeued["status"] == "queued"
    assert requeued["delivery_id"] == "rq-a2"
    assert requeued["trigger_action"] == "synchronize"
    assert requeued["base_ref"] == "release"
    assert requeued["head_ref"] == "feature-2"
    assert requeued["model"] == "fake/model"
    assert requeued["job_profile"] == "custom-profile"
    assert requeued["max_attempts"] == 5
    assert requeued["attempts"] == 0
    assert requeued["worker_id"] is None
    assert requeued["lease_expires_at"] is None
    assert requeued["locked_at"] is None
    assert requeued["started_at"] is None
    assert requeued["finished_at"] is None
    assert requeued["error_code"] is None
    assert requeued["error"] is None
    assert _available_delta(store, first["id"]) > 3000
    # Requeue supersedes older queued jobs for the PR with a different SHA.
    assert _status(store, second["id"])["status"] == "superseded"

    # Queued same-SHA jobs remain duplicate_sha.
    dup_sha, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-a3", head_sha="a" * 40))
    assert outcome == "duplicate_sha"
    assert dup_sha["id"] == first["id"]
    assert store.supersede_pr_review_jobs(REPO, 42) == 1

    # Skipped same-SHA jobs can be reopened with a fresh attempt budget.
    skipped_job, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-skip", pr_number=43, head_sha="d" * 40))
    assert outcome == "queued"
    claimed = store.claim_pr_review_job("worker-skip", 30)
    assert claimed is not None and claimed["id"] == skipped_job["id"]
    assert store.finish_pr_review_job(
        skipped_job["id"], "worker-skip", {"status": "skipped"}) is True
    reopened, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-skip-2", pr_number=43, head_sha="d" * 40,
        max_attempts=4))
    assert outcome == "requeued"
    assert reopened["id"] == skipped_job["id"]
    assert reopened["status"] == "queued"
    assert reopened["delivery_id"] == "rq-skip-2"
    assert reopened["attempts"] == 0
    assert reopened["max_attempts"] == 4
    assert reopened["finished_at"] is None
    assert reopened["error_code"] is None
    assert reopened["error"] is None
    assert store.supersede_pr_review_jobs(REPO, 43) == 1

    # Running, succeeded and failed same-SHA jobs stay duplicate_sha.
    running_job, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-run", pr_number=44, head_sha="4" * 40))
    claimed_running = store.claim_pr_review_job("worker-run", 30)
    assert claimed_running is not None
    assert claimed_running["id"] == running_job["id"]
    dup_running, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-run-2", pr_number=44, head_sha="4" * 40))
    assert outcome == "duplicate_sha"
    assert dup_running["id"] == running_job["id"]
    assert store.finish_pr_review_job(
        running_job["id"], "worker-run", {"status": "succeeded"}) is True
    dup_succeeded, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-run-3", pr_number=44, head_sha="4" * 40))
    assert outcome == "duplicate_sha"
    assert dup_succeeded["id"] == running_job["id"]

    failed_job, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-fail", pr_number=45, head_sha="5" * 40))
    claimed_failed = store.claim_pr_review_job("worker-fail", 30)
    assert claimed_failed is not None and claimed_failed["id"] == failed_job["id"]
    assert store.fail_pr_review_job(
        failed_job["id"], "worker-fail", error_code="e", error="boom",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)["status"] == "failed"
    dup_failed, outcome = store.enqueue_pr_review_job(job=_job(
        delivery_id="rq-fail-2", pr_number=45, head_sha="5" * 40))
    assert outcome == "duplicate_sha"
    assert dup_failed["id"] == failed_job["id"]


def test_fail_retry_after_minimum_delay(store):
    store.resolve_project(PROJECT)
    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="ra-1", pr_number=70, head_sha="a" * 40, max_attempts=3))
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["attempts"] == 1
    requeued = store.fail_pr_review_job(
        row["id"], "worker-1", error_code="rate_limit", error="slow down",
        retryable=True, backoff_seconds=5, max_backoff_seconds=60,
        retry_after_seconds=20)
    assert requeued["status"] == "queued"
    delta = _available_delta(store, row["id"])
    assert 15 <= delta <= 25

    # Backoff (5 * 2) wins when it is larger than Retry-After.
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET available_at = now() - interval '1 second' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    claimed2 = store.claim_pr_review_job("worker-2", 30)
    assert claimed2 is not None and claimed2["attempts"] == 2
    store.fail_pr_review_job(
        row["id"], "worker-2", error_code="rate_limit", error="slow down",
        retryable=True, backoff_seconds=5, max_backoff_seconds=60,
        retry_after_seconds=4)
    delta2 = _available_delta(store, row["id"])
    assert 5 <= delta2 <= 15

    # Retry-After is still capped by max_backoff_seconds.
    capped_job, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="ra-2", pr_number=71, head_sha="b" * 40))
    claimed3 = store.claim_pr_review_job("worker-3", 30)
    assert claimed3 is not None and claimed3["id"] == capped_job["id"]
    store.fail_pr_review_job(
        capped_job["id"], "worker-3", error_code="rate_limit", error="wait",
        retryable=True, backoff_seconds=1, max_backoff_seconds=12,
        retry_after_seconds=999)
    delta3 = _available_delta(store, capped_job["id"])
    assert 7 <= delta3 <= 17


def test_recover_stale_jobs_backoff(store):
    store.resolve_project(PROJECT)
    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="stale-backoff", pr_number=80, head_sha="8" * 40,
        max_attempts=3))
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["attempts"] == 1
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET lease_expires_at = now() - interval '1 minute' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    assert store.recover_stale_pr_review_jobs(
        backoff_seconds=10, max_backoff_seconds=60) == 1
    recovered = _status(store, row["id"])
    assert recovered["status"] == "queued"
    assert recovered["attempts"] == 1
    assert recovered["error_code"] == "lease_expired"
    delta = _available_delta(store, row["id"])
    assert 5 <= delta <= 15

    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET available_at = now() - interval '1 second' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    claimed2 = store.claim_pr_review_job("worker-2", 30)
    assert claimed2 is not None and claimed2["attempts"] == 2
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET lease_expires_at = now() - interval '1 minute' WHERE id = %s""",
        (uuid.UUID(row["id"]),))
    assert store.recover_stale_pr_review_jobs(
        backoff_seconds=10, max_backoff_seconds=15) == 1
    assert _status(store, row["id"])["status"] == "queued"
    delta2 = _available_delta(store, row["id"])
    assert 10 <= delta2 <= 20


def test_release_pr_review_job_on_worker_cancellation(store):
    store.resolve_project(PROJECT)
    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="release-1", pr_number=90, head_sha="9" * 40,
        max_attempts=3))
    assert store.release_pr_review_job("not-a-uuid", "worker-1") is False
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["attempts"] == 1
    assert store.release_pr_review_job(row["id"], "worker-other") is False
    assert _status(store, row["id"])["status"] == "running"
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET error_code = 'prior_code', error = 'prior error' WHERE id = %s""",
        (uuid.UUID(row["id"]),))

    assert store.release_pr_review_job(row["id"], "worker-1") is True
    released = _status(store, row["id"])
    assert released["status"] == "queued"
    assert released["worker_id"] is None
    assert released["lease_expires_at"] is None
    assert released["locked_at"] is None
    assert released["attempts"] == 0
    assert released["finished_at"] is None
    # Release preserves prior error fields rather than clearing them.
    assert released["error_code"] == "prior_code"
    assert released["error"] == "prior error"
    assert -5 <= _available_delta(store, row["id"]) <= 5
    assert store.release_pr_review_job(row["id"], "worker-1") is False

    reclaimed = store.claim_pr_review_job("worker-2", 30)
    assert reclaimed is not None and reclaimed["id"] == row["id"]
    assert reclaimed["attempts"] == 1
    assert store.finish_pr_review_job(
        row["id"], "worker-2", {"status": "succeeded"}) is True
    finished = _status(store, row["id"])
    assert finished["status"] == "succeeded"
    assert finished["error_code"] is None
    assert finished["error"] is None
    assert store.release_pr_review_job(row["id"], "worker-2") is False
    assert _status(store, row["id"])["status"] == "succeeded"

    failed_job, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="release-failed", pr_number=91, head_sha="a" * 40))
    claimed_failed = store.claim_pr_review_job("worker-3", 30)
    assert claimed_failed is not None and claimed_failed["id"] == failed_job["id"]
    store.fail_pr_review_job(
        failed_job["id"], "worker-3", error_code="e", error="failed",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1)
    assert store.release_pr_review_job(failed_job["id"], "worker-3") is False
    assert _status(store, failed_job["id"])["status"] == "failed"


def test_supersede_pr_review_jobs_for_project(store):
    store.resolve_project(PROJECT)
    other = "path:/repo/other-project"
    store.resolve_project(other)
    now = dt.datetime.now(dt.timezone.utc)
    running_job, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="proj-running", pr_number=60, head_sha="6" * 40,
        available_at=(now - dt.timedelta(minutes=5)).isoformat()))
    claimed = store.claim_pr_review_job("worker-1", 300)
    assert claimed is not None and claimed["id"] == running_job["id"]

    queued_ids = []
    for pr in (61, 62):
        row, _ = store.enqueue_pr_review_job(job=_job(
            delivery_id=f"proj-queued-{pr}", pr_number=pr,
            head_sha=f"{pr:040x}",
            available_at=(now + dt.timedelta(hours=1)).isoformat()))
        queued_ids.append(row["id"])
    other_job, _ = store.enqueue_pr_review_job(job=_job(
        project_key=other, repo_remote="github.com/acme/other-project",
        delivery_id="proj-other", pr_number=63, head_sha="7" * 40,
        available_at=(now + dt.timedelta(hours=1)).isoformat()))

    assert store.supersede_pr_review_jobs_for_project(PROJECT) == 2
    for job_id in queued_ids:
        row = _status(store, job_id)
        assert row["status"] == "superseded"
        assert row["finished_at"] is not None
    assert _status(store, running_job["id"])["status"] == "running"
    assert _status(store, other_job["id"])["status"] == "queued"


def test_finish_clears_stale_error_fields(store):
    store.resolve_project(PROJECT)
    row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="finish-err-1", pr_number=110, head_sha="a" * 40,
        max_attempts=3))
    claimed = store.claim_pr_review_job("worker-1", 30)
    assert claimed is not None and claimed["id"] == row["id"]
    requeued = store.fail_pr_review_job(
        row["id"], "worker-1", error_code="rate_limit", error="slow down",
        retryable=True, backoff_seconds=0, max_backoff_seconds=60)
    assert requeued["status"] == "queued"
    assert requeued["error_code"] == "rate_limit"
    assert requeued["error"] == "slow down"
    claimed2 = store.claim_pr_review_job("worker-2", 30)
    assert claimed2 is not None and claimed2["id"] == row["id"]
    assert claimed2["error_code"] == "rate_limit"
    assert store.finish_pr_review_job(
        row["id"], "worker-2", {"status": "succeeded"}) is True
    done = _status(store, row["id"])
    assert done["status"] == "succeeded"
    assert done["error_code"] is None
    assert done["error"] is None

    # Lease-expiry recovery leaves lease_expired, which finish must clear too.
    recovered_job, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="finish-err-2", pr_number=111, head_sha="b" * 40,
        max_attempts=3))
    claimed3 = store.claim_pr_review_job("worker-3", 30)
    assert claimed3 is not None and claimed3["id"] == recovered_job["id"]
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET lease_expires_at = now() - interval '1 minute' WHERE id = %s""",
        (uuid.UUID(recovered_job["id"]),))
    assert store.recover_stale_pr_review_jobs(backoff_seconds=0) == 1
    recovered = _status(store, recovered_job["id"])
    assert recovered["status"] == "queued"
    assert recovered["error_code"] == "lease_expired"
    claimed4 = store.claim_pr_review_job("worker-4", 30)
    assert claimed4 is not None and claimed4["id"] == recovered_job["id"]
    assert store.finish_pr_review_job(
        recovered_job["id"], "worker-4", {"status": "skipped"}) is True
    done2 = _status(store, recovered_job["id"])
    assert done2["status"] == "skipped"
    assert done2["error_code"] is None
    assert done2["error"] is None


def test_requeue_and_retry_reset_attempt_usage_metrics(store):
    store.resolve_project(PROJECT)
    metrics = {
        "served_model": "fake/previous",
        "tokens_in": 120,
        "tokens_out": 45,
        "cost_usd": 0.0123,
        "github_review_id": 987654321,
    }
    for idx, status in enumerate(("superseded", "skipped"), start=1):
        pr_number = 120 + idx
        sha = f"{idx + 1:040x}"
        row, _ = store.enqueue_pr_review_job(job=_job(
            delivery_id=f"metric-requeue-{idx}", pr_number=pr_number,
            head_sha=sha))
        claimed = store.claim_pr_review_job(f"worker-m{idx}", 30)
        assert claimed is not None and claimed["id"] == row["id"]
        assert store.finish_pr_review_job(
            row["id"], f"worker-m{idx}", {"status": status, **metrics}) is True
        prior = _status(store, row["id"])
        assert prior["served_model"] == metrics["served_model"]
        assert int(prior["tokens_in"]) == metrics["tokens_in"]
        assert int(prior["tokens_out"]) == metrics["tokens_out"]
        assert float(prior["cost_usd"]) == pytest.approx(metrics["cost_usd"])
        assert int(prior["github_review_id"]) == metrics["github_review_id"]

        reopened, outcome = store.enqueue_pr_review_job(job=_job(
            delivery_id=f"metric-requeue-{idx}-again", pr_number=pr_number,
            head_sha=sha))
        assert outcome == "requeued"
        assert reopened["id"] == row["id"]
        assert reopened["status"] == "queued"
        for field in metrics:
            assert reopened[field] is None
        assert store.supersede_pr_review_jobs(REPO, pr_number) == 1

    failed_row, _ = store.enqueue_pr_review_job(job=_job(
        delivery_id="metric-retry", pr_number=130, head_sha="e" * 40))
    claimed = store.claim_pr_review_job("worker-r", 30)
    assert claimed is not None and claimed["id"] == failed_row["id"]
    assert store.fail_pr_review_job(
        failed_row["id"], "worker-r", error_code="e", error="boom",
        retryable=False, backoff_seconds=1, max_backoff_seconds=1
    )["status"] == "failed"
    store._execute(
        """UPDATE tracker_pr_review_jobs
           SET served_model = %s, tokens_in = %s, tokens_out = %s,
               cost_usd = %s, github_review_id = %s
           WHERE id = %s""",
        (metrics["served_model"], metrics["tokens_in"], metrics["tokens_out"],
         metrics["cost_usd"], metrics["github_review_id"],
         uuid.UUID(failed_row["id"])))
    retried = store.retry_pr_review_job(failed_row["id"])
    assert retried is not None
    assert retried["id"] == failed_row["id"]
    assert retried["status"] == "queued"
    for field in metrics:
        assert retried[field] is None


def test_pr_review_tables_have_no_forbidden_content_columns(store):
    expected = {
        "tracker_pr_review_configs": {
            "project_key", "enabled", "repo_remote", "trigger_actions",
            "base_branches", "selection_kind", "model", "job_profile",
            "github_token_enc", "webhook_secret_enc", "created_at", "updated_at",
        },
        "tracker_pr_review_jobs": {
            "id", "project_key", "repo_remote", "pr_number", "head_sha",
            "base_ref", "head_ref", "trigger_action", "delivery_id", "status",
            "attempts", "max_attempts", "available_at", "lease_expires_at",
            "locked_at", "worker_id", "started_at", "finished_at", "model",
            "job_profile", "served_model", "tokens_in", "tokens_out", "cost_usd",
            "github_review_id", "error_code", "error", "created_at", "updated_at",
        },
    }
    forbidden = (
        "diff", "patch", "prompt", "response", "review_body", "body",
        "content", "files", "comment", "title",
    )
    for table, columns_expected in expected.items():
        rows = store._fetchall(
            """SELECT column_name FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = %s""",
            (table,))
        columns = {row["column_name"] for row in rows}
        assert columns == columns_expected
        assert not any(
            any(word in column.lower() for word in forbidden) for column in columns)
