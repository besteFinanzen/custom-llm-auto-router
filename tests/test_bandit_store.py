"""Bandit persistence: file mode and the PostgreSQL learning tables.

The PostgreSQL tests need ``TEST_ROUTER_DATABASE_URL`` pointing at a disposable
database (the ``store`` fixture truncates the tracker tables) and are marked
``postgres`` so a JSON-only run can exclude them with ``-m "not postgres"``.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from psycopg.types.json import Jsonb

import bandit
from tests.test_worktracker_postgres import _settings
from worktracker import bandit_report, bandit_store
from worktracker.store import TrackerStore

pytestmark = pytest.mark.postgres

FEATURES = [1.0] + [0.05] * 11
NOW = dt.datetime.now(dt.timezone.utc)


@pytest.fixture
def postgres_url():
    import os

    url = os.environ.get("TEST_ROUTER_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_ROUTER_DATABASE_URL to a disposable PostgreSQL database")
    return url


@pytest.fixture
def store(postgres_url):
    db = TrackerStore(postgres_url, _settings(postgres_url))
    db.clear()
    yield db
    db.clear()
    db.close()


def _decision(conn, *, arm: str, served: str, propensity: float, p_hat: float,
              features: list[float] | None = FEATURES,
              decision_id: uuid.UUID | None = None) -> uuid.UUID:
    ident = decision_id or uuid.uuid4()
    metadata = {} if features is None else {"features": features}
    conn.execute(
        """INSERT INTO router_decisions
               (id, ts, served_model, shadow, shadow_chosen, p_hat, arm, propensity,
                metadata)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (ident, NOW, served, True, served, p_hat, arm, propensity, Jsonb(metadata)))
    return ident


def _outcome(conn, task_id: str, primary: str, decision_ids: list[uuid.UUID],
             clean: float | None) -> None:
    components = {"clean": clean, "reward_version": 1}
    conn.execute(
        """INSERT INTO router_task_outcomes
               (task_id, started_at, ended_at, primary_model, decision_ids, reward,
                reward_components)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (task_id, NOW, NOW, primary, Jsonb([str(item) for item in decision_ids]),
         clean, Jsonb(components)))


# --------------------------------------------------------------------------- #
# file mode (APP_MODE=router without a database)
# --------------------------------------------------------------------------- #
def test_file_mode_round_trip(tmp_path):
    state = bandit.new_state()
    bandit.ensure_arm(state, "fake|a", prior_mean=0.6, prior_n=8)
    bandit.observe(state, "fake|a", FEATURES, 1.0, task_id="t1")
    result = bandit_store.save_bandit_state(None, tmp_path, state)
    assert result["path"].endswith("bandit.json")
    assert not (tmp_path / "state.json").exists()  # never touches gateway state
    loaded = bandit_store.load_bandit_state(None, tmp_path)
    assert set(loaded.arms) == {"fake|a"}
    assert loaded.arms["fake|a"].n == 1
    # The observation is folded into the arms, so the staging queue is not
    # written: a second tick cannot replay it.
    assert loaded.pending == []
    assert state.pending == []


def test_file_mode_failed_write_keeps_the_pending_queue(tmp_path, monkeypatch):
    state = bandit.new_state()
    bandit.ensure_arm(state, "fake|a", prior_mean=0.6, prior_n=8)
    bandit.observe(state, "fake|a", FEATURES, 1.0, task_id="t1")

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(bandit_store, "_write_file", boom)
    with pytest.raises(OSError):
        bandit_store.save_bandit_state(None, tmp_path, state)
    assert [item["task_id"] for item in state.pending] == ["t1"]


def test_file_mode_second_tick_does_not_replay_observations(tmp_path):
    state = bandit.new_state()
    bandit.ensure_arm(state, "fake|a", prior_mean=0.6, prior_n=8)
    bandit.observe(state, "fake|a", FEATURES, 1.0, task_id="t1")
    bandit_store.save_bandit_state(None, tmp_path, state)
    reloaded = bandit_store.load_bandit_state(None, tmp_path)
    assert reloaded.pending == []
    assert reloaded.arms["fake|a"].n == 1
    bandit_store.save_bandit_state(None, tmp_path, reloaded)
    assert bandit_store.load_bandit_state(None, tmp_path).arms["fake|a"].n == 1


def test_file_mode_tolerates_missing_and_corrupt_json(tmp_path):
    assert bandit_store.load_bandit_state(None, tmp_path).arms == {}
    (tmp_path / "bandit.json").write_text("{not json")
    assert bandit_store.load_bandit_state(None, tmp_path).arms == {}


# --------------------------------------------------------------------------- #
# PostgreSQL
# --------------------------------------------------------------------------- #
def test_save_load_round_trip(store):
    state = bandit.new_state()
    bandit.ensure_arm(state, "fake|a", prior_mean=0.62, prior_n=8, free=True)
    bandit.ensure_arm(state, "paid|b", prior_mean=0.31, prior_n=8, free=False)
    bandit.observe(state, "fake|a", FEATURES, 1.0, task_id="t1", propensity=0.5)
    result = bandit_store.save_bandit_state(store._conn, "", state)
    assert result["updates"] == 1
    assert state.pending == []
    loaded = bandit_store.load_bandit_state(store._conn, "")
    assert set(loaded.arms) == {"fake|a", "paid|b"}
    saved = loaded.arms["fake|a"]
    assert saved.n == 1
    assert saved.prior_mean == pytest.approx(0.62)
    assert saved.free is True
    assert loaded.arms["paid|b"].free is False
    for row in range(12):
        for col in range(12):
            assert saved.a_inv[row][col] == pytest.approx(
                state.arms["fake|a"].a_inv[row][col], abs=1e-12)


def test_save_is_idempotent_and_never_duplicates_updates(store):
    state = bandit.new_state()
    bandit.ensure_arm(state, "fake|a", prior_mean=0.5, prior_n=8)
    bandit.observe(state, "fake|a", FEATURES, 1.0, task_id="t1")
    pending = dict(state.pending[0])
    bandit_store.save_bandit_state(store._conn, "", state)
    assert store._fetchone("SELECT count(*) AS n FROM router_bandit_updates")["n"] == 1
    bandit_store.save_bandit_state(store._conn, "", state)
    assert store._fetchone("SELECT count(*) AS n FROM router_bandit_updates")["n"] == 1
    # Crash between COMMIT and clearing the queue: the retry is a no-op.
    state.pending.append(pending)
    result = bandit_store.save_bandit_state(store._conn, "", state)
    assert result["duplicates"] == 1
    assert store._fetchone("SELECT count(*) AS n FROM router_bandit_updates")["n"] == 1
    assert store._fetchone(
        "SELECT count(*) AS n FROM router_bandit_arms")["n"] == 1


def test_load_reads_week_counts_and_canonical_atoms(store):
    _decision(store._conn, arm="fake/a", served="fake/a", propensity=0.5, p_hat=0.8)
    _decision(store._conn, arm="e-infra/kimi", served="e-infra/kimi",
              propensity=0.5, p_hat=0.8)
    _decision(store._conn, arm="fake|a", served="fake|a", propensity=0.5, p_hat=0.8)
    loaded = bandit_store.load_bandit_state(store._conn, "")
    # Both display forms collapse onto the canonical atom and are counted once.
    assert loaded.week_counts["fake|a"] == 2
    assert loaded.week_counts["e_infra|kimi"] == 1
    assert loaded.priors_at == 0.0  # no prior-refresh marker is read any more


def test_observe_outcomes_credits_one_observation_per_task(store):
    first = _decision(store._conn, arm="fake/a", served="fake/a",
                      propensity=0.4, p_hat=0.8)
    second = _decision(store._conn, arm="fake/a", served="fake/a",
                       propensity=0.6, p_hat=0.7)
    _outcome(store._conn, "task-1", "fake/a", [first], 1.0)
    _outcome(store._conn, "task-2", "fake/a", [second], 0.0)
    state = bandit_store.load_bandit_state(store._conn, "")
    summary = bandit_store.observe_outcomes(store._conn, state)
    assert summary["tasks"] == 2
    assert summary["updated"] == 2
    assert state.arms["fake|a"].n == 2
    bandit_store.save_bandit_state(store._conn, "", state)
    rows = store._conn.execute(
        "SELECT x, reward, propensity, task_id, decision_id FROM router_bandit_updates "
        "ORDER BY id").fetchall()
    assert len(rows) == 2
    assert rows[0]["task_id"] == "task-1"
    assert rows[0]["decision_id"] == first
    assert rows[0]["x"] == pytest.approx(FEATURES)
    assert rows[0]["propensity"] == pytest.approx(0.4)

    replay = bandit_store.load_bandit_state(store._conn, "")
    again = bandit_store.observe_outcomes(store._conn, replay)
    assert again["updated"] == 0
    assert again["duplicates"] == 2
    assert replay.arms["fake|a"].n == 2
    bandit_store.save_bandit_state(store._conn, "", replay)
    assert store._fetchone("SELECT count(*) AS n FROM router_bandit_updates")["n"] == 2


def test_observe_outcomes_skips_unusable_rows(store):
    decision = _decision(store._conn, arm="fake/a", served="fake/a",
                         propensity=0.5, p_hat=0.8, features=None)
    _outcome(store._conn, "null-clean", "fake/a", [decision], None)
    _outcome(store._conn, "orphan", "fake/a", [uuid.uuid4()], 1.0)
    _outcome(store._conn, "no-model", None, [decision], 1.0)  # type: ignore[arg-type]
    state = bandit_store.load_bandit_state(store._conn, "")
    summary = bandit_store.observe_outcomes(store._conn, state)
    assert summary["skipped"] == 3
    assert summary["updated"] == 0


def test_observe_outcomes_skips_a_task_without_features(store):
    decision = _decision(store._conn, arm="fake/a", served="fake/a",
                         propensity=0.5, p_hat=0.8, features=None)
    _outcome(store._conn, "task-1", "fake/a", [decision], 0.9)
    state = bandit_store.load_bandit_state(store._conn, "")
    summary = bandit_store.observe_outcomes(store._conn, state)
    assert summary["updated"] == 0
    assert summary["skipped"] == 1
    assert summary["missing_features"] == 1
    # No synthetic vector is ever observed: nothing is queued for the arm.
    assert state.pending == []


def test_observe_outcomes_ignores_an_older_reward_version(store):
    decision = _decision(store._conn, arm="fake/a", served="fake/a",
                         propensity=0.5, p_hat=0.8)
    _outcome(store._conn, "task-old", "fake/a", [decision], 1.0)
    store._conn.execute(
        "UPDATE router_task_outcomes SET reward_version = 0 WHERE task_id = %s",
        ("task-old",))
    state = bandit_store.load_bandit_state(store._conn, "")
    summary = bandit_store.observe_outcomes(store._conn, state)
    assert summary["tasks"] == 0
    assert summary["updated"] == 0


def test_save_ignores_a_racing_duplicate_task_id(store):
    # Simulate a second writer that committed the same task first: the partial
    # unique index turns our insert into DO NOTHING instead of an error.
    state = bandit.new_state()
    bandit.ensure_arm(state, "fake|a", prior_mean=0.5, prior_n=8)
    bandit.observe(state, "fake|a", FEATURES, 1.0, task_id="t1")
    store._conn.execute(
        """INSERT INTO router_bandit_updates (ts, model_id, x, reward, weight, source,
                                              task_id)
           VALUES (now(), 'fake|a', '[]'::jsonb, 1, 1, 'task', 't1')""")
    result = bandit_store.save_bandit_state(store._conn, "", state)
    assert result["updates"] == 0
    assert result["duplicates"] == 1
    assert store._fetchone(
        "SELECT count(*) AS n FROM router_bandit_updates WHERE task_id = %s",
        ("t1",))["n"] == 1


def test_report_joins_decisions_and_task_outcomes(store):
    ids = []
    for index, (arm, propensity, p_hat, clean) in enumerate((
            ("fake/a", 0.6, 0.8, 1.0),
            ("fake/b", 0.5, 0.6, 0.0),
            ("fake/c", 0.1, 0.9, 1.0))):
        decision = _decision(store._conn, arm=arm, served=arm,
                             propensity=propensity, p_hat=p_hat)
        ids.append(decision)
        _outcome(store._conn, f"task-{index}", arm, [decision], clean)
    samples = bandit_report.load_samples(store._conn, NOW - dt.timedelta(days=1))
    assert [item.task_id for item in samples] == ["task-0", "task-1", "task-2"]
    report = bandit_report.report_from_db(
        store._conn, NOW - dt.timedelta(days=1),
        config=bandit_report.ReportConfig(resamples=50))
    assert report["n_tasks"] == 3
    assert report["snips"] == pytest.approx(35 / 41, abs=1e-6)
    assert report["dm"] == pytest.approx(2.3 / 3, abs=1e-6)
    assert report["promote"] is False


def test_report_excludes_tasks_from_an_older_reward_version(store):
    decision = _decision(store._conn, arm="fake/a", served="fake/a",
                         propensity=0.5, p_hat=0.8)
    _outcome(store._conn, "task-current", "fake/a", [decision], 1.0)
    _outcome(store._conn, "task-old", "fake/a", [decision], 0.0)
    store._conn.execute(
        "UPDATE router_task_outcomes SET reward_version = 0 WHERE task_id = %s",
        ("task-old",))
    samples = bandit_report.load_samples(store._conn, NOW - dt.timedelta(days=1))
    assert [item.task_id for item in samples] == ["task-current"]


def test_run_bandit_is_idempotent_across_ticks(store):
    from worktracker import jobs

    decision = _decision(store._conn, arm="fake/a", served="fake/a",
                         propensity=0.5, p_hat=0.8)
    _outcome(store._conn, "task-1", "fake/a", [decision], 1.0)
    first = jobs.run_bandit(store, "")
    assert first["updated"] == 1
    assert first["persisted"] == 1
    before = store._fetchone("SELECT count(*) AS n FROM router_bandit_updates")["n"]
    second = jobs.run_bandit(store, "")
    assert second["updated"] == 0
    assert second["duplicates"] == 1
    assert second["persisted"] == 0
    after = store._fetchone("SELECT count(*) AS n FROM router_bandit_updates")["n"]
    assert before == after == 1
    loaded = bandit_store.load_bandit_state(store._conn, "")
    assert loaded.arms["fake|a"].n == 1
