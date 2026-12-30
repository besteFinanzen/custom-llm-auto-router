"""Coverage for the spend-health, feature, share, alert and owner-auth paths.

These are PostgreSQL integration tests: set ``TEST_ROUTER_DATABASE_URL`` to a
disposable database.  Every test truncates the tracker tables first.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import ClassVar

import httpx
import pytest
import yaml

from tests.conftest import run
from worktracker import attention, notify
from worktracker import auth as web_auth
from worktracker.app import create_tracker_app
from worktracker.config import Settings
from worktracker.secrets import generate_master_key, write_master_key
from worktracker.store import TrackerStore

PROJECT = "path:/repo/demo"
OTHER = "path:/repo/other"


@pytest.fixture
def postgres_url():
    import os

    url = os.environ.get("TEST_ROUTER_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_ROUTER_DATABASE_URL to a disposable PostgreSQL database")
    yield url


def _settings(url: str) -> Settings:
    return Settings(
        database_url=url, timezone="Europe/Berlin", admin_token="admin",
        editor_key="editor", hook_token="hook", read_token="read",
        redact_paths=False, presence_ttl_s=300)


@pytest.fixture
def master_key(tmp_path, monkeypatch):
    path = tmp_path / "master.key"
    write_master_key(path, generate_master_key())
    monkeypatch.setenv("ROUTER_MASTER_KEY_FILE", str(path))
    return path


@pytest.fixture
def store(postgres_url, master_key):
    db = TrackerStore(postgres_url, _settings(postgres_url))
    db.clear()
    for key in ("alerts.smtp", "alerts.thresholds"):
        db.delete_setting(key)
    yield db
    db.clear()
    db.close()


def _usage(event_id: str, **fields) -> dict:
    base = {
        "id": event_id, "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "session": "sess-1", "project_id": PROJECT, "project_root": "/repo/demo",
        "branch": "main", "device": "laptop", "tool": "opencode", "kind": "primary",
        "provider": "fake", "model": "fake/model", "tokens_in": 100, "tokens_out": 50,
        "cost": 1.0, "latency_ms": 1000, "ttft_ms": 200, "outcome": "success",
    }
    base.update(fields)
    return base


# ------------------------------------------------------------------ auth helpers
def test_password_hashing_and_session_helpers():
    assert web_auth.password_problem("short") == "use at least 10 characters"
    assert web_auth.password_problem("password12") == "that password is too common"
    assert web_auth.password_problem("correct horse battery") is None

    with pytest.raises(ValueError):
        web_auth.hash_password("")
    encoded = web_auth.hash_password("correct horse battery")
    assert encoded.startswith("scrypt$")
    assert web_auth.verify_password("correct horse battery", encoded) is True
    assert web_auth.verify_password("wrong password", encoded) is False
    assert web_auth.verify_password("", encoded) is False
    assert web_auth.verify_password("anything", "bcrypt$1$2$3$4$5") is False
    assert web_auth.verify_password("anything", "scrypt$bad") is False
    assert web_auth.verify_password("anything", None) is False

    token = web_auth.new_session_token()
    assert len(token) > 30
    assert len(web_auth.session_hash(token)) == 64
    assert web_auth.mask_token(token).endswith("…")
    assert web_auth.mask_token("tiny") == "…"
    assert web_auth.is_secure_request("https", None) is True
    assert web_auth.is_secure_request("http", "https, http") is True
    assert web_auth.is_secure_request("http", None) is False
    payload = web_auth.session_payload({"id": 1, "user_agent": "ua", "ip": "1.2.3.4"})
    assert payload["id"] == "1" and payload["current"] is False


def test_owner_sessions_and_settings(store):
    assert store.has_owner() is False
    assert store.owner_hash() is None
    store.set_owner_password("hash-one")
    assert store.has_owner() is True
    assert store.owner_hash() == "hash-one"
    store.set_owner_password("hash-two")
    assert store.owner_hash() == "hash-two"

    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    first = store.create_web_session(web_auth.session_hash("token-one"), expires,
                                     "Mozilla", "127.0.0.1")
    second = store.create_web_session(web_auth.session_hash("token-two"), expires)
    assert str(store.resolve_web_session(
        web_auth.session_hash("token-one"))["id"]) == first["id"]
    assert store.resolve_web_session(web_auth.session_hash("nope")) is None
    store.touch_web_session(first["id"])
    listed = {row["id"] for row in store.list_web_sessions()}
    assert listed == {first["id"], second["id"]}
    assert store.revoke_other_web_sessions(second["id"]) == 1
    assert store.revoke_web_session(first["id"]) is False
    assert store.revoke_web_session(second["id"]) is True
    assert store.list_web_sessions() == []

    # An already expired session cannot be resolved and is pruned on insert.
    expired = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    store.create_web_session(web_auth.session_hash("stale"), expired)
    assert store.resolve_web_session(web_auth.session_hash("stale")) is None
    fresh = store.create_web_session(web_auth.session_hash("fresh"), expires)
    assert fresh["id"]

    assert store.get_setting("missing", "fallback") == "fallback"
    store.set_setting("alerts.thresholds", {"warn_pct": 75, "nested": {"a": 1}})
    assert store.get_setting("alerts.thresholds")["warn_pct"] == 75
    store.set_setting("alerts.thresholds", {"warn_pct": 90})
    assert store.get_setting("alerts.thresholds") == {"warn_pct": 90}
    store.delete_setting("alerts.thresholds")
    assert store.get_setting("alerts.thresholds") is None


# ------------------------------------------------------------------ spend health
def test_attention_flags_blocked_over_projected_warn_outlier_and_attribution(store):
    now = dt.datetime.now(store.settings.tz)
    # Evaluate an hour into the local day so events recorded "now" are safely
    # inside both the today and month windows (which are end-exclusive).
    eval_now = now.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
    ts = (eval_now - dt.timedelta(minutes=1)).isoformat()
    store.resolve_project(PROJECT)
    store.resolve_project(OTHER)

    # blocked: hard cap already exceeded
    store.record_usage_event(_usage("10000000-0000-0000-0000-000000000001",
                                    ts=ts, cost=60.0))
    store.upsert_budget({"project_key": PROJECT, "metric": "cost", "period": "monthly",
                         "limit": 50, "warn_pct": 80, "hard_block": True})
    # over: soft budget exceeded
    store.record_usage_event(_usage("10000000-0000-0000-0000-000000000002",
                                    ts=ts, project_id=OTHER, cost=30.0))
    store.upsert_budget({"project_key": OTHER, "metric": "cost", "period": "monthly",
                         "limit": 20, "warn_pct": 80, "hard_block": False})
    # projected: still low but burning fast (limit is large relative to elapsed time)
    third = "path:/repo/third"
    store.resolve_project(third)
    store.record_usage_event(_usage("10000000-0000-0000-0000-000000000003",
                                    ts=ts, project_id=third, cost=1.0))
    store.upsert_budget({"project_key": third, "metric": "cost", "period": "monthly",
                         "limit": 2, "warn_pct": 90, "hard_block": False})

    store.set_setting("alerts.thresholds", {"warn_pct": 80})
    limits = attention.thresholds(store)
    assert limits["warn_pct"] == 80
    store.set_setting("alerts.thresholds", {"warn_pct": "ignored", "bogus": 1})
    assert attention.thresholds(store)["warn_pct"] == 80
    store.delete_setting("alerts.thresholds")

    store.record_rejected({"session": "sess-1", "project_key": PROJECT,
                           "missing": ["device"], "path": "/v1/chat/completions"})
    report = attention.evaluate(store, now=eval_now.astimezone(dt.timezone.utc))
    assert report["warning"] is True
    kinds = {item["kind"] for item in report["items"]}
    assert {"budget", "outlier", "attribution"} <= kinds
    assert any(item["severity"] == "critical" for item in report["items"])
    assert report["attribution_gaps"] == 1
    assert report["month"]["cost"] >= 91.0
    assert report["month"]["projected"] >= report["month"]["cost"]
    assert 0 < report["month"]["fraction"] <= 1
    assert report["today"]["burn_per_hour"] > 0
    assert report["outlier_threshold"] <= report["outlier_cap"]
    assert report["projects"][0]["cost"] >= 30.0
    assert report["percentile_p99"] >= 1.0

    # Ranking puts critical first, and hrefs are deep links into the app.
    assert report["items"][0]["severity"] == "critical"
    assert all(item["href"].startswith("/") for item in report["items"])


def test_attention_is_quiet_when_nothing_is_wrong(store):
    store.resolve_project(PROJECT)
    store.record_usage_event(_usage("20000000-0000-0000-0000-000000000001",
                                    ts=dt.datetime.now(store.settings.tz).isoformat(),
                                    cost=0.01))
    report = attention.evaluate(store)
    assert report["warning"] is False
    assert report["items"] == []
    assert report["outliers"] == []
    assert report["attribution_gaps"] == 0


# ------------------------------------------------------------------ features
def test_feature_lifecycle_links_and_rollups(store):
    store.resolve_project(PROJECT)
    feature = store.create_feature(PROJECT, "Sharing links", "#7c8cff")
    assert feature["slug"] == "sharing-links"
    duplicate = store.create_feature(PROJECT, "Sharing links")
    assert duplicate["slug"] == "sharing-links-2"
    with pytest.raises(ValueError):
        store.create_feature(PROJECT, "   ")
    with pytest.raises(ValueError):
        store.link_feature(feature["id"], "wat", "x")

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    store.record_usage_event(_usage("30000000-0000-0000-0000-000000000001",
                                    ts=now, branch="feature/sharing", cost=2.0,
                                    git_head="a" * 40))
    store.record_usage_event(_usage("30000000-0000-0000-0000-000000000002",
                                    ts=now, branch="other", session="sess-feature",
                                    cost=3.0, project_id=PROJECT))
    store.link_feature(feature["id"], "branch", "feature/sharing")
    store.link_feature(feature["id"], "branch", "other")
    store.link_feature(feature["id"], "session", "sess-feature")
    store.link_feature(feature["id"], "commit", "a" * 40)
    links = store.list_features(PROJECT)[0]["links"]
    assert {link["kind"] for link in links} == {"branch", "session", "commit"}

    usage = store.feature_usage(feature["id"], 30)
    assert usage["totals"]["requests"] == 2
    assert usage["totals"]["cost"] == pytest.approx(5.0)
    assert usage["daily"] and usage["weekly"] and usage["monthly"]
    assert {row["name"] for row in usage["branches"]} == {"feature/sharing", "other"}
    assert {row["session_id"] for row in usage["sessions"]} == {"sess-1", "sess-feature"}

    totals = store.feature_totals(PROJECT, 30)
    assert totals[feature["id"]]["cost"] == pytest.approx(5.0)
    assert store.feature_totals(PROJECT, 0)[feature["id"]]["requests"] == 2

    # Live branch suggestions ignore anything already linked or created.
    store.record_usage_event(_usage("30000000-0000-0000-0000-000000000003",
                                    ts=now, branch="feat/billing-page", cost=4.0))
    suggestions = store.suggest_features(PROJECT)
    assert [item["slug"] for item in suggestions] == ["billing-page"]
    assert suggestions[0]["branches"] == ["feat/billing-page"]
    created = store.create_feature(PROJECT, suggestions[0]["name"],
                                   slug=suggestions[0]["slug"])
    store.link_feature(created["id"], "branch", "feat/billing-page", "suggested")
    assert store.suggest_features(PROJECT) == []

    updated = store.update_feature(feature["id"], {"name": "Sharing", "archived": True})
    assert updated["name"] == "Sharing"
    assert updated["archived_at"] is not None
    updated = store.update_feature(feature["id"], {"archived": False, "color": "#fff"})
    assert updated["archived_at"] is None and updated["color"] == "#fff"

    link_id = links[0]["id"]
    assert store.unlink_feature(feature["id"], link_id) is True
    assert store.unlink_feature(feature["id"], link_id) is False
    assert store.delete_feature(created["id"]) is True
    assert store.delete_feature(created["id"]) is False
    assert store.feature_usage("00000000-0000-0000-0000-000000000000", 30) is None


def test_delete_feature_removes_grouping_and_scoped_budgets_but_keeps_usage(store):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    store.resolve_project(PROJECT)
    feature = store.create_feature(PROJECT, "Sharper search")
    store.link_feature(feature["id"], "branch", "feat/search")
    store.upsert_budget({"project_key": PROJECT, "feature_id": feature["id"],
                         "metric": "cost", "period": "monthly", "limit": 5})
    project_wide = store.upsert_budget({"project_key": PROJECT, "metric": "tokens",
                                        "period": "monthly", "limit": 10})
    assert [budget["feature_id"] for budget in store.list_budgets(PROJECT)
            if budget["feature_id"]] == [feature["id"]]
    with pytest.raises(ValueError, match="unknown feature"):
        store.upsert_budget({"project_key": PROJECT, "metric": "cost", "period": "monthly",
                             "limit": 1, "feature_id": "00000000-0000-0000-0000-000000000000"})
    store.record_usage_event(_usage("40000000-0000-0000-0000-000000000001",
                                    ts=now, branch="feat/search", cost=1.25))
    assert store.feature_usage(feature["id"], 30)["totals"]["requests"] == 1

    assert store.delete_feature(feature["id"]) is True
    assert store.delete_feature(feature["id"]) is False

    # The feature, its links and its budget scope are gone.
    assert store.list_features(PROJECT) == []
    assert store._feature_links(feature_id=feature["id"]) == []
    assert [budget["id"] for budget in store.list_budgets(PROJECT)] == [project_wide["id"]]
    assert store.feature_usage(feature["id"], 30) is None

    # Usage history is untouched; only the grouping disappeared.
    rows = store.usage_events(PROJECT, days=30)
    assert [row["id"] for row in rows] == ["40000000-0000-0000-0000-000000000001"]
    assert rows[0]["cost"] == pytest.approx(1.25)


def test_feature_budget_caps_only_its_feature(store):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    store.resolve_project(PROJECT)
    checkout = store.create_feature(PROJECT, "Checkout")
    store.link_feature(checkout["id"], "branch", "feat/checkout")
    search = store.create_feature(PROJECT, "Search")
    store.link_feature(search["id"], "branch", "feat/search")
    budget = store.upsert_budget({"project_key": PROJECT, "feature_id": checkout["id"],
                                  "metric": "cost", "period": "total", "limit": 5,
                                  "hard_block": True})
    store.record_usage_event(_usage("50000000-0000-0000-0000-000000000001",
                                    ts=now, branch="feat/checkout", cost=6.0))
    store.record_usage_event(_usage("50000000-0000-0000-0000-000000000002",
                                    ts=now, branch="feat/search", cost=1.0))

    # The budget counts only its own feature and blocks only that feature.
    blocked = store.budget_check(PROJECT, "feat/checkout")
    assert blocked["blocked"] is True
    assert blocked["blocked_by"][0]["id"] == budget["id"]
    assert blocked["blocked_by"][0]["used"] == pytest.approx(6.0)
    assert blocked["blocked_by"][0]["feature_id"] == checkout["id"]

    # Work outside the feature is neither charged against it nor blocked by it.
    for kwargs in ({"branch": "feat/search"}, {"branch": "main"}, {}):
        result = store.budget_check(PROJECT, **kwargs)
        assert result["blocked"] is False, kwargs
        assert result["budgets"] == [], kwargs

    # A session link outranks the branch, matching stored attribution.
    store.link_feature(search["id"], "session", "sess-search")
    assert store.budget_check(
        PROJECT, "feat/checkout", session="sess-search")["budgets"] == []

    # Budget reports still see every cap with its feature-only usage.
    listed = store.budget_check(PROJECT, include_branches=True)
    assert [item["id"] for item in listed["budgets"]] == [budget["id"]]
    assert listed["budgets"][0]["used"] == pytest.approx(6.0)


def test_feature_usage_without_links_is_empty(store):
    store.resolve_project(PROJECT)
    feature = store.create_feature(PROJECT, "Empty")
    usage = store.feature_usage(feature["id"], 30)
    assert usage["totals"] == {"requests": 0, "tokens": 0, "cost": 0.0, "active_s": 0.0}
    assert usage["daily"] == [] and usage["commits"] == []


# ------------------------------------------------------------------ shares
def test_share_links_lifecycle_and_expiry(store):
    store.resolve_project(PROJECT)
    with pytest.raises(ValueError):
        store.create_share_link("path:/does/not/exist")

    share = store.create_share_link(PROJECT, "For a friend")
    assert share["token"].startswith("shr_")
    assert share["url"] == "/share/" + share["token"]
    assert share["prefix"].endswith("…")
    assert store.list_share_links(PROJECT)[0]["id"] == share["id"]
    resolved = store.resolve_share_link(share["token"])
    assert resolved["project_key"] == PROJECT
    assert resolved["last_viewed_at"] is not None
    assert store.resolve_share_link("shr_missing") is None

    assert store.revoke_share_link(share["id"]) is True
    assert store.revoke_share_link(share["id"]) is False
    assert store.resolve_share_link(share["token"]) is None

    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat()
    expired = store.create_share_link(PROJECT, expires_at=past)
    assert store.resolve_share_link(expired["token"]) is None
    assert store.list_share_links() != []


# ------------------------------------------------------------------ windows/alerts
def test_spend_windows_outliers_matrix_and_alert_log(store):
    now = dt.datetime.now(dt.timezone.utc)
    start = now - dt.timedelta(hours=1)
    store.record_usage_event(_usage("40000000-0000-0000-0000-000000000001",
                                    ts=(now - dt.timedelta(minutes=5)).isoformat(),
                                    cost=5.0))
    store.record_usage_event(_usage("40000000-0000-0000-0000-000000000002",
                                    ts=(now - dt.timedelta(minutes=2)).isoformat(),
                                    cost=0.5, outcome="error", model="fake/other"))
    store.record_usage_event(_usage("40000000-0000-0000-0000-000000000003",
                                    ts=(now - dt.timedelta(hours=3)).isoformat(),
                                    cost=0.1))

    spent = store.spend_between(start, now + dt.timedelta(minutes=1))
    assert spent["requests"] == 2
    assert spent["cost"] == pytest.approx(5.5)
    assert spent["tokens"] == 300
    assert store.spend_between(now, now)["cost"] == 0.0

    assert store.cost_percentile(7, 0.5) >= 0.5
    assert store.cost_percentile(7, 0.99) > 4.0
    outliers = store.outlier_requests(1.0, hours=24)
    assert [item["cost"] for item in outliers] == [5.0]
    assert store.outlier_requests(100.0, hours=24) == []

    window = store.recent_window(minutes=60, bucket_minutes=5)
    assert window["minutes"] == 60 and window["bucket_minutes"] == 5
    assert window["totals"]["requests"] == 2
    assert window["totals"]["cost"] == pytest.approx(5.5)
    assert window["totals"]["errors"] == 1
    assert window["buckets"] and window["recent"][0]["cost"] == 0.5
    assert store.recent_window(60, 1, project_key=PROJECT)["totals"]["requests"] == 2
    assert store.recent_window(60, 1, project_key=OTHER)["totals"]["requests"] == 0
    assert store.recent_window(0, 0)["minutes"] == 1

    matrix = store.project_model_matrix(30)
    assert {(row["project"], row["model"]) for row in matrix} == {
        (PROJECT, "fake/model"), (PROJECT, "fake/other")}
    assert matrix[0]["cost"] >= matrix[-1]["cost"]

    store.record_alert("budget", "budget:1:today", "email", "sent", {"title": "x"})
    store.record_alert("budget", "budget:1:today", "email", "error", {"error": "smtp"})
    assert store.alert_sent_since("budget:1:today", 24) is True
    assert store.alert_sent_since("budget:2:today", 24) is False
    log = store.recent_alerts(10)
    assert len(log) == 2
    assert log[0]["status"] in {"sent", "error"}
    assert isinstance(log[0]["detail"], dict)


# ------------------------------------------------------------------ notify
class _FakeSMTP:
    instances: ClassVar[list[_FakeSMTP]] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.started_tls = False
        self.logged_in = None
        self.messages = []
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        self.messages.append(message)


def test_notify_config_save_compose_send_and_deliver(store, monkeypatch):
    assert notify.config(store)["port"] == 587
    public = notify.public_config(store)
    assert "password" not in public and public["has_password"] is False

    monkeypatch.setenv("TRACKER_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("TRACKER_SMTP_PORT", "2525")
    monkeypatch.setenv("TRACKER_SMTP_ENABLED", "yes")
    monkeypatch.setenv("TRACKER_SMTP_SECURITY", "none")
    merged = notify.config(store)
    assert merged["host"] == "smtp.example.com"
    assert merged["port"] == 2525
    assert merged["enabled"] is True
    for key in ("TRACKER_SMTP_HOST", "TRACKER_SMTP_PORT",
                "TRACKER_SMTP_ENABLED", "TRACKER_SMTP_SECURITY"):
        monkeypatch.delenv(key)

    with pytest.raises(ValueError):
        notify.test_email(store)
    with pytest.raises(ValueError):
        notify.save_config(store, {"security": "carrier-pigeon"})
    with pytest.raises(ValueError):
        notify.save_config(store, {"enabled": True, "host": "", "sender": "",
                                   "recipient": ""})
    with pytest.raises(ValueError):
        notify.save_config(store, {"recipient": "not-an-email"})
    saved = notify.save_config(store, {
        "enabled": True, "host": "smtp.example.com", "port": 465,
        "username": "mailer", "password": "secret", "sender": "track@example.com",
        "recipient": "owner@example.com", "security": "ssl", "cooldown_hours": 500})
    assert saved["port"] == 465
    assert saved["cooldown_hours"] == 168
    assert saved["has_password"] is True
    raw = store.get_setting(notify.SETTINGS_KEY, {})
    assert "password" not in raw and raw.get("password_enc", {}).get("alg") == "A256GCM"
    assert "secret" not in json.dumps(raw)
    stored = notify.config(store)
    assert stored["password"] == "secret"
    # an empty password keeps the saved one
    notify.save_config(store, {"password": ""})
    assert notify.config(store)["password"] == "secret"

    items = [{"severity": "warning", "title": "Budget close", "detail": "80% used",
              "href": "/p?key=path%3A%2Frepo%2Fdemo"}]
    subject, body = notify.compose(items, store)
    assert subject == "NikTrack: Budget close"
    assert "WARNING" in body and "/p?key=" in body
    subject, body = notify.compose(items * 2, store)
    assert "2 spend alerts" in subject

    monkeypatch.setattr(notify.smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", _FakeSMTP)
    _FakeSMTP.instances.clear()
    notify.send(stored, "hello", "body")
    assert _FakeSMTP.instances[-1].logged_in == ("mailer", "secret")
    assert len(_FakeSMTP.instances[-1].messages) == 1

    notify.save_config(store, {"security": "starttls"})
    notify.send(notify.config(store), "hello", "body")
    assert _FakeSMTP.instances[-1].started_tls is True

    assert notify.test_email(store)["sent"] is True
    assert store.recent_alerts(1)[0]["kind"] == "test"

    # delivery: no alerts -> nothing; real alerts -> one digest, deduped next time
    store.resolve_project(PROJECT)
    store.record_usage_event(_usage("50000000-0000-0000-0000-000000000001",
                                    cost=50.0,
                                    ts=dt.datetime.now(store.settings.tz).isoformat()))
    store.upsert_budget({"project_key": PROJECT, "metric": "cost", "period": "monthly",
                         "limit": 10, "hard_block": True})
    sent = notify.deliver(store)
    assert sent and sent[0]["severity"] == "critical"
    assert store.recent_alerts(1)[0]["status"] == "sent"
    assert notify.deliver(store) == []

    notify.save_config(store, {"enabled": False})
    assert notify.deliver(store) == []


def test_notify_deliver_records_smtp_errors(store, monkeypatch):
    store.resolve_project(PROJECT)
    store.record_usage_event(_usage("50000000-0000-0000-0000-000000000002",
                                    cost=50.0,
                                    ts=dt.datetime.now(store.settings.tz).isoformat()))
    store.upsert_budget({"project_key": PROJECT, "metric": "cost", "period": "monthly",
                         "limit": 10, "hard_block": True})
    notify.save_config(store, {"enabled": True, "host": "smtp.example.com",
                               "sender": "track@example.com",
                               "recipient": "owner@example.com", "security": "none"})

    def boom(*args, **kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(notify, "send", boom)
    with pytest.raises(RuntimeError):
        notify.deliver(store)
    assert store.recent_alerts(1)[0]["status"] == "error"
    assert store.recent_alerts(1)[0]["detail"]["error"] == "smtp down"


# ------------------------------------------------------------------ HTTP API
@pytest.fixture
def api(postgres_url, tmp_path, master_key):
    settings = _settings(postgres_url)
    db = TrackerStore(postgres_url, settings)
    db.clear()
    for key in ("alerts.smtp", "alerts.thresholds"):
        db.delete_setting(key)
    (tmp_path / "catalog.yaml").write_text(yaml.safe_dump({
        "presets": {"low": {"max_cost": 1}},
        "models": [{"id": "fake/model", "provider": "fake", "cost_in": 1,
                    "cost_out": 2, "context": 1000, "tools": True}],
    }), encoding="utf-8")
    app = create_tracker_app(settings, db, config_dir=tmp_path, state_dir=tmp_path)
    app.state.wt_app_mode = "all"
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://tracker")
    yield db, client, app
    run(client.aclose())
    db.clear()
    db.close()


def _cookie_client(client: httpx.AsyncClient) -> None:
    # httpx keeps cookies on the client automatically; cookie-authenticated
    # unsafe methods also need same-origin CSRF metadata.
    client.headers["origin"] = "http://tracker"


def test_owner_auth_flow_over_http(api):
    store, client, _app = api
    status = run(client.get("/worktracker/api/auth/status")).json()
    assert status["setup_required"] is True
    assert status["authenticated"] is False
    assert status["open"] is False
    assert status["name"] == "NikTrack"

    weak = run(client.post("/worktracker/api/auth/setup", json={"password": "short"}))
    assert weak.status_code == 400
    setup = run(client.post("/worktracker/api/auth/setup",
                            json={"password": "correct horse battery"}))
    assert setup.status_code == 200
    assert setup.json()["authenticated"] is True
    assert web_auth.SESSION_COOKIE in setup.cookies
    _cookie_client(client)

    status = run(client.get("/worktracker/api/auth/status")).json()
    assert status["authenticated"] is True
    assert status["method"] == "session"
    assert run(client.get("/worktracker/api/whoami")).json()["scope"] == "admin"

    again = run(client.post("/worktracker/api/auth/setup",
                            json={"password": "another password"}))
    assert again.status_code == 409

    run(client.post("/worktracker/api/auth/logout"))
    status = run(client.get("/worktracker/api/auth/status")).json()
    assert status["authenticated"] is False

    assert run(client.post("/worktracker/api/auth/login",
                           json={"password": "wrong password"})).status_code == 401
    login = run(client.post("/worktracker/api/auth/login",
                            json={"password": "correct horse battery", "remember": False}))
    assert login.status_code == 200
    assert login.cookies.get(web_auth.SESSION_COOKIE)

    sessions = run(client.get("/worktracker/api/auth/sessions")).json()["sessions"]
    assert len(sessions) == 1 and sessions[0]["current"] is True
    other = store.create_web_session(web_auth.session_hash("other-token"),
                                     dt.datetime.now(dt.timezone.utc)
                                     + dt.timedelta(days=1), "pytest", "1.2.3.4")
    assert run(client.delete(
        f"/worktracker/api/auth/sessions/{other['id']}")).status_code == 200
    assert run(client.delete(
        "/worktracker/api/auth/sessions/00000000-0000-0000-0000-000000000000")).status_code == 404

    assert run(client.post("/worktracker/api/auth/password",
                           json={"current": "nope", "new": "brand new password"})).status_code == 403
    assert run(client.post("/worktracker/api/auth/password",
                           json={"current": "correct horse battery",
                                 "new": "short"})).status_code == 400
    changed = run(client.post("/worktracker/api/auth/password",
                              json={"current": "correct horse battery",
                                    "new": "brand new password"}))
    assert changed.status_code == 200
    assert web_auth.verify_password("brand new password", store.owner_hash())

    # Cookie writes must be same-origin (CSRF guard).
    refused = run(client.post("/worktracker/api/features",
                              json={"project_key": PROJECT, "name": "X"},
                              headers={"origin": "https://evil.example"}))
    assert refused.status_code == 403
    allowed = run(client.post("/worktracker/api/features",
                              json={"project_key": PROJECT, "name": "X"},
                              headers={"origin": "http://tracker"}))
    assert allowed.status_code == 200


def test_owner_auth_rejects_unknown_password_and_token_scopes(api):
    _store, client, _app = api
    # No owner yet: login says so instead of exposing a password check.
    assert run(client.post("/worktracker/api/auth/login",
                           json={"password": "x"})).status_code == 409
    assert run(client.get("/worktracker/api/overview",
                          headers={"authorization": "Bearer read"})).status_code == 200
    assert run(client.get("/worktracker/api/keys",
                          headers={"authorization": "Bearer read"})).status_code == 403
    assert run(client.get("/worktracker/api/overview",
                          headers={"authorization": "Bearer nope"})).status_code == 401


def test_attention_features_share_and_window_endpoints(api):
    store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    store.resolve_project(PROJECT)
    store.record_usage_event(_usage("60000000-0000-0000-0000-000000000001",
                                    ts=dt.datetime.now(dt.timezone.utc).isoformat(),
                                    branch="feature/sharing", cost=4.0))
    store.upsert_budget({"project_key": PROJECT, "metric": "cost", "period": "monthly",
                         "limit": 2, "hard_block": True})

    report = run(client.get("/worktracker/api/attention", headers=headers)).json()
    assert report["warning"] is True and report["items"]

    created = run(client.post("/worktracker/api/features", headers=headers,
                              json={"project_key": PROJECT, "name": "Sharing",
                                    "branch": "feature/sharing"})).json()["feature"]
    listed = run(client.get("/worktracker/api/features", headers=headers,
                            params={"project_key": PROJECT, "days": 30})).json()
    assert listed["features"][0]["totals"]["cost"] == pytest.approx(4.0)
    detail = run(client.get(f"/worktracker/api/features/{created['id']}",
                            headers=headers)).json()
    assert detail["totals"]["requests"] == 1

    link = run(client.post(f"/worktracker/api/features/{created['id']}/links",
                           headers=headers,
                           json={"kind": "session", "value": "sess-1"})).json()["link"]
    bad = run(client.post(f"/worktracker/api/features/{created['id']}/links",
                          headers=headers, json={"kind": "nope", "value": "x"}))
    assert bad.status_code == 400
    assert run(client.delete(
        f"/worktracker/api/features/{created['id']}/links/{link['id']}",
        headers=headers)).status_code == 200
    assert run(client.delete(
        f"/worktracker/api/features/{created['id']}/links/{link['id']}",
        headers=headers)).status_code == 404
    assert run(client.patch(f"/worktracker/api/features/{created['id']}",
                            headers=headers,
                            json={"name": "Renamed"})).json()["feature"]["name"] == "Renamed"
    assert run(client.get("/worktracker/api/features/suggest", headers=headers,
                          params={"project_key": PROJECT})).status_code == 200
    assert run(client.get("/worktracker/api/features/00000000-0000-0000-0000-000000000000",
                          headers=headers)).status_code == 404
    assert run(client.post("/worktracker/api/features", headers=headers,
                           json={"name": "No project"})).status_code == 400

    share = run(client.post("/worktracker/api/settings/shares", headers=headers,
                            json={"project_key": PROJECT, "label": "demo"})).json()["share"]
    assert share["absolute_url"].endswith(share["url"])
    public = run(client.get(f"/worktracker/api/share/{share['token']}"))
    assert public.status_code == 200
    payload = public.json()
    # The public DTO never exposes the stored project key or paths.
    assert "project_key" not in payload["link"]
    assert payload["project"]["project"]["key"] == "shared"
    assert PROJECT not in json.dumps(payload)
    assert payload["daily"] and payload["weekly"] and payload["monthly"]
    assert payload["features"][0]["totals"]["cost"] == pytest.approx(4.0)
    assert "budgets" not in payload["project"]
    assert run(client.get("/worktracker/api/share/shr_missing")).status_code == 404
    shares = run(client.get("/worktracker/api/settings/shares", headers=headers)).json()
    assert shares["shares"][0]["id"] == share["id"]
    assert run(client.delete(
        f"/worktracker/api/settings/shares/{share['id']}",
        headers=headers)).status_code == 200
    assert run(client.get(f"/worktracker/api/share/{share['token']}")).status_code == 404
    assert run(client.post("/worktracker/api/settings/shares", headers=headers,
                           json={"label": "no project"})).status_code == 400

    window = run(client.get("/worktracker/api/window", headers=headers,
                            params={"minutes": 60, "bucket_minutes": 5})).json()
    assert window["totals"]["requests"] == 1
    assert window["failures"] == []
    assert window["latency"]["models"] == [] and window["latency"]["providers"] == []
    matrix = run(client.get("/worktracker/api/matrix", headers=headers,
                            params={"days": 30})).json()["cells"]
    assert matrix[0]["project"] == PROJECT


def test_settings_alerts_catalog_benchmarks_and_pages(api):
    _store, client, app = api
    headers = {"authorization": "Bearer admin"}
    alerts = run(client.get("/worktracker/api/settings/alerts", headers=headers)).json()
    assert alerts["smtp"]["enabled"] is False
    assert alerts["thresholds"]["warn_pct"] == 80
    assert alerts["log"] == []

    saved = run(client.put("/worktracker/api/settings/alerts", headers=headers,
                           json={"smtp": {"enabled": False, "host": "smtp.example.com",
                                          "sender": "a@example.com",
                                          "recipient": "b@example.com",
                                          "password": "secret"},
                                 "thresholds": {"warn_pct": 70, "bogus": 1}})).json()
    assert saved["thresholds"]["warn_pct"] == 70
    assert saved["smtp"]["has_password"] is True
    assert run(client.put("/worktracker/api/settings/alerts", headers=headers,
                          json={"smtp": {"security": "nope"}})).status_code == 400
    assert run(client.post("/worktracker/api/settings/alerts/test",
                           headers=headers)).status_code == 400
    sent = run(client.post("/worktracker/api/settings/alerts/send", headers=headers))
    assert sent.status_code == 200 and sent.json()["sent"] == 0

    catalog = run(client.get("/worktracker/api/settings/catalog", headers=headers)).json()
    assert catalog["available"] is True and catalog["writable"] is True
    assert catalog["models"][0]["id"] == "fake/model"
    bad = run(client.put("/worktracker/api/settings/catalog", headers=headers,
                         json={"models": "nope", "presets": {}}))
    assert bad.status_code == 400
    missing = run(client.put("/worktracker/api/settings/catalog", headers=headers,
                             json={"models": [{"id": "x", "provider": "p"}],
                                   "presets": {}}))
    assert missing.status_code == 400
    duplicate = run(client.put("/worktracker/api/settings/catalog", headers=headers,
                               json={"models": [
                                   {"id": "x", "provider": "p", "cost_in": 1, "cost_out": 1},
                                   {"id": "x", "provider": "p", "cost_in": 1, "cost_out": 1}],
                                   "presets": {}}))
    assert duplicate.status_code == 400
    price = run(client.put("/worktracker/api/settings/catalog", headers=headers,
                           json={"models": [{"id": "x", "provider": "p",
                                             "cost_in": "free", "cost_out": 1}],
                                 "presets": {}}))
    assert price.status_code == 400
    saved_catalog = run(client.put("/worktracker/api/settings/catalog", headers=headers,
                                   json={"models": [{"id": "x", "provider": "p",
                                                     "cost_in": 1, "cost_out": 2}],
                                         "presets": {"cheap": {"max_cost": 0}}}))
    assert saved_catalog.status_code == 200
    assert yaml.safe_load((app.state.wt_config_dir / "catalog.yaml").read_text())[
        "models"][0]["id"] == "x"

    app.state.wt_app_mode = "tracker"
    refused = run(client.put("/worktracker/api/settings/catalog", headers=headers,
                             json={"models": [], "presets": {}}))
    assert refused.status_code == 409
    app.state.wt_app_mode = "all"
    assert run(client.get("/worktracker/api/settings/catalog", headers=headers)).json()[
        "writable"] is True

    benchmarks = run(client.get("/worktracker/api/benchmarks", headers=headers))
    assert benchmarks.status_code == 200
    assert "models" in benchmarks.json()

    for path, expected in (("/", "NikTrack"), ("/live", "NikTrack"),
                           ("/health", "NikTrack"), ("/spend", "NikTrack"),
                           ("/projects", "NikTrack"), ("/p", "NikTrack"),
                           ("/models", "NikTrack"), ("/skills", "NikTrack"),
                           ("/settings", "NikTrack")):
        page = run(client.get(path))
        assert page.status_code == 200, path
        assert expected in page.text
        assert "no-store" in page.headers["cache-control"]
    share_page = run(client.get("/share/anything"))
    assert share_page.status_code == 200
    assert share_page.headers["x-robots-tag"].startswith("noindex")
    assert share_page.headers["referrer-policy"] == "no-referrer"
    assert run(client.get("/healthz")).status_code == 200


def test_wakatime_account_export_is_accepted(api):
    store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    stamp = dt.datetime.now(dt.timezone.utc).timestamp()
    export = {
        "user": {"id": "owner", "timezone": "Europe/Berlin"},
        "range": {"start": stamp - 3600, "end": stamp},
        "days": [
            {"date": "2020-01-01", "heartbeats": []},
            {"date": "2020-01-02", "heartbeats": [{
                "id": "wakatime-export-1", "time": stamp, "project": "Docs site",
                "branch": "main", "entity": "/repo/demo/export.py",
                "language": "Python", "is_write": False, "category": "Coding",
                "machine_name_id": "machine-1", "user_agent_id": "agent-1",
                "type": "file",
            }]},
        ],
    }
    response = run(client.post(
        "/worktracker/api/settings/backups/wakatime",
        content=json.dumps(export).encode(),
        headers={**headers, "content-type": "application/json"}))
    assert response.status_code == 200
    report = response.json()
    assert report["parsed"] == 1 and report["valid"] == 1
    assert report["imported"] == 1
    assert report["projects"] == ["Docs site"]
    assert store.heartbeats(0, None, 10)[0]["entity"] == "/repo/demo/export.py"


def test_wakatime_backup_round_trip(api):
    store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    now = dt.datetime.now(dt.timezone.utc)
    old = "2020-01-01T09:00:00+00:00"
    heartbeats = [
        {"time": now.isoformat(), "project": "Docs site", "project_key": PROJECT,
         "branch": "main", "entity": "/repo/demo/a.py", "language": "Python",
         "is_write": True, "machine_name": "laptop", "duration": 120,
         "category": "coding", "source": "wakatime"},
        {"time": old, "project": "Docs site", "project_key": PROJECT,
         "branch": "main", "entity": "/repo/demo/b.py", "language": "Python",
         "machine_name": "laptop", "duration_s": 60},
    ]
    store.upsert_presence({"session": "live-only", "project_key": PROJECT})
    imported = run(client.post(
        "/worktracker/api/settings/backups/wakatime",
        content=json.dumps(heartbeats).encode(),
        headers={**headers, "content-type": "application/json"}))
    assert imported.status_code == 200
    report = imported.json()
    assert report["parsed"] == 2 and report["valid"] == 2
    assert report["imported"] == 2 and report["skipped"] == 0
    assert report["projects"] == [PROJECT]
    # Historical backups must not impersonate live editor sessions.
    assert {row["session_id"] for row in store.presence()} == {"live-only"}

    # Re-importing the same backup is idempotent.
    again = run(client.post(
        "/worktracker/api/settings/backups/wakatime",
        content=json.dumps({"heartbeats": heartbeats}).encode(),
        headers={**headers, "content-type": "application/json"})).json()
    assert again["imported"] == 0 and again["duplicates"] == 2

    # A dry run validates without writing.
    fresh = dict(heartbeats[0], time=(now + dt.timedelta(minutes=1)).isoformat(),
                 entity="/repo/demo/c.py")
    preview = run(client.post(
        "/worktracker/api/settings/backups/wakatime", params={"dry_run": 1},
        content=json.dumps({"data": [fresh]}).encode(),
        headers={**headers, "content-type": "application/json"})).json()
    assert preview["dry_run"] is True and preview["would_import"] == 1
    assert store.heartbeats(0, PROJECT, 100) and len(store.heartbeats(0, PROJECT, 100)) == 2

    # Invalid rows are reported, not fatal.
    mixed = [
        fresh,
        {"project": "Docs site", "entity": "/repo/demo/no-time.py"},
        "not a heartbeat",
        {"time": "nonsense", "project": "Docs site"},
    ]
    partial = run(client.post(
        "/worktracker/api/settings/backups/wakatime",
        content=json.dumps(mixed).encode(),
        headers={**headers, "content-type": "application/json"})).json()
    assert partial["parsed"] == 4 and partial["valid"] == 1
    assert partial["imported"] == 1 and partial["skipped"] == 3
    assert len(partial["errors"]) == 3

    export = run(client.get("/worktracker/api/settings/backups/wakatime",
                            headers=headers))
    assert export.status_code == 200
    assert export.headers["content-disposition"].endswith('.json"')
    payload = export.json()
    assert payload["format"] == "niktrack.wakatime-backup"
    assert payload["count"] == 3
    assert payload["heartbeats"][0]["project_key"] == PROJECT
    assert payload["heartbeats"][0]["machine_name"] == "laptop"
    assert payload["heartbeats"][0]["entity"]
    by_entity = {row["entity"]: row for row in payload["heartbeats"]}
    assert by_entity["/repo/demo/a.py"]["duration_s"] == 120

    recent = run(client.get("/worktracker/api/settings/backups/wakatime",
                            params={"days": 2}, headers=headers)).json()
    assert recent["count"] == 2
    scoped = run(client.get("/worktracker/api/settings/backups/wakatime",
                            params={"project_key": OTHER}, headers=headers)).json()
    assert scoped["count"] == 0

    csv_export = run(client.get("/worktracker/api/settings/backups/wakatime",
                                params={"format": "csv"}, headers=headers))
    assert csv_export.status_code == 200
    assert "text/csv" in csv_export.headers["content-type"]
    assert csv_export.text.splitlines()[0].startswith("id,time,project")
    csv_import = run(client.post(
        "/worktracker/api/settings/backups/wakatime",
        content=("\n".join([
            "time,project,project_key,entity,language,is_write,machine_name,duration_s",
            f'"{(now + dt.timedelta(minutes=2)).isoformat()}",Docs site,{PROJECT},'
            '/repo/demo/d.py,Python,true,laptop,45',
        ])).encode(),
        headers={**headers, "content-type": "text/csv"})).json()
    assert csv_import["imported"] == 1
    assert csv_import["valid"] == 1

    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime", content=b"",
        headers=headers)).status_code == 400
    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime", content=b"{bad",
        headers=headers)).status_code == 400
    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime", content=b"a,b\n1,2",
        headers=headers)).status_code == 400
    assert run(client.get("/worktracker/api/settings/backups/wakatime",
                          params={"format": "zip"}, headers=headers)).status_code == 400
    assert run(client.get(
        "/worktracker/api/settings/backups/wakatime",
        headers={"authorization": "Bearer read"})).status_code == 403


def test_wakatime_backup_accepts_chunked_uploads(api):
    store, client, _app = api
    headers = {"authorization": "Bearer admin",
               "content-type": "application/octet-stream"}
    now = dt.datetime.now(dt.timezone.utc)
    body = json.dumps([
        {"time": now.isoformat(), "project": "Docs site", "project_key": PROJECT,
         "entity": "/repo/demo/chunk-a.py", "duration_s": 20},
        {"time": (now - dt.timedelta(days=1)).isoformat(), "project": "Docs site",
         "project_key": PROJECT, "entity": "/repo/demo/chunk-b.py", "duration_s": 30},
    ]).encode()
    midpoint = len(body) // 2
    upload_id = str(uuid.uuid4())

    first = run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": upload_id, "index": 0, "total": 2},
        content=body[:midpoint], headers=headers))
    assert first.status_code == 200
    assert first.json()["complete"] is False
    assert first.json()["received"] == 1
    assert store.heartbeats(0, PROJECT, 100) == []

    second = run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": upload_id, "index": 1, "total": 2},
        content=body[midpoint:], headers=headers))
    assert second.status_code == 200
    report = second.json()
    assert report["complete"] is True and report["chunks"] == 2
    assert report["imported"] == 2

    # A dry run assembles and validates without writing.
    preview_id = str(uuid.uuid4())
    preview = run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": preview_id, "index": 0, "total": 1, "dry_run": 1},
        content=json.dumps([{"time": now.isoformat(), "project": "Docs site",
                             "project_key": PROJECT, "entity": "/repo/demo/preview.py"}]).encode(),
        headers=headers)).json()
    assert preview["dry_run"] is True and preview["would_import"] == 1
    assert len(store.heartbeats(0, PROJECT, 100)) == 2

    # Re-uploading the same slices is idempotent.
    again_id = str(uuid.uuid4())
    for index, chunk in enumerate((body[:midpoint], body[midpoint:])):
        again = run(client.post(
            "/worktracker/api/settings/backups/wakatime/chunk",
            params={"upload_id": again_id, "index": index, "total": 2},
            content=chunk, headers=headers)).json()
    assert again["complete"] is True
    assert again["imported"] == 0 and again["duplicates"] == 2

    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": "not-a-uuid", "index": 0, "total": 1},
        content=b"[]", headers=headers)).status_code == 400
    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": upload_id, "index": 2, "total": 2},
        content=b"[]", headers=headers)).status_code == 400
    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": upload_id, "index": 0, "total": 0},
        content=b"[]", headers=headers)).status_code == 400
    assert run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": str(uuid.uuid4()), "index": 1, "total": 2},
        content=b"[]", headers=headers)).status_code == 409
    oversized = run(client.post(
        "/worktracker/api/settings/backups/wakatime/chunk",
        params={"upload_id": str(uuid.uuid4()), "index": 0, "total": 2},
        content=b"x" * (1024 * 1024 + 1), headers=headers))
    assert oversized.status_code == 413


def test_jobs_and_refresh_endpoints_still_work(api):
    _store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    jobs = run(client.get("/worktracker/api/jobs", headers=headers))
    assert jobs.status_code == 200 and "jobs" in jobs.json()
    saved = run(client.put("/worktracker/api/jobs/review", headers=headers,
                           json={"base_preset": "high", "max_cost": 2.0}))
    assert saved.status_code == 200
    preview = run(client.post("/worktracker/api/jobs/preview", headers=headers,
                              json={"name": "review", "base_preset": "high",
                                    "max_cost": 2.0}))
    assert preview.status_code == 503  # no router runtime in tracker mode
    assert run(client.get("/worktracker/api/jobs/export",
                          headers=headers)).status_code == 200
    assert run(client.delete("/worktracker/api/jobs/review",
                             headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/refresh", headers=headers)).status_code == 200
    assert run(client.get("/worktracker/api/rejected", headers=headers)).status_code == 200


def test_tracker_mode_lists_and_validates_free_coding_router_jobs(api):
    """Split APP_MODE=tracker must not drop free-coding-router from the preset
    set: jobs referencing it validate, list, and reach preview (which then needs
    the router runtime and answers 503, not a 4xx validation error)."""
    _store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    listed = run(client.get("/worktracker/api/jobs", headers=headers)).json()
    assert "free-coding-router" in listed["presets"]
    saved = run(client.put("/worktracker/api/jobs/free-review", headers=headers,
                           json={"base_preset": "free-coding-router",
                                 "max_cost": 0.0}))
    assert saved.status_code == 200
    again = run(client.get("/worktracker/api/jobs", headers=headers)).json()
    assert any(job["name"] == "free-review"
               and job["base_preset"] == "free-coding-router"
               for job in again["jobs"])
    preview = run(client.post("/worktracker/api/jobs/preview", headers=headers,
                              json={"name": "free-review",
                                    "base_preset": "free-coding-router",
                                    "max_cost": 0.0}))
    assert preview.status_code == 503  # payload accepted; runtime missing
    assert run(client.delete("/worktracker/api/jobs/free-review",
                             headers=headers)).status_code == 200


def test_merge_multiple_projects_moves_all_references(store):
    source_a = "path:/repo/merge-a"
    source_b = "path:/repo/merge-b"
    target = "path:/repo/merge-target"
    for key, name in ((source_a, "Merge A"), (source_b, "Merge B"), (target, "Merge Target")):
        store.resolve_project(key, root=f"/repo/{key.rsplit('/', 1)[-1]}", display_name=name)

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for key, cost in ((source_a, 1), (source_b, 2), (target, 3)):
        store.record_usage_event(_usage(str(uuid.uuid4()), project_id=key,
                                        project_root=None, cost=cost, ts=now))
    store.upsert_budget({"project_key": source_a, "metric": "cost",
                         "period": "monthly", "limit": 10})
    store.upsert_budget({"project_key": source_b, "metric": "tokens",
                         "period": "weekly", "limit": 1000})
    store.upsert_budget({"project_key": target, "metric": "requests",
                         "period": "total", "limit": 50})

    feature_a = store.create_feature(source_a, "Shared")
    feature_b = store.create_feature(source_b, "Shared")
    feature_c = store.create_feature(target, "Shared")
    store.link_feature(feature_a["id"], "branch", "a-branch")
    store.link_feature(feature_b["id"], "branch", "b-branch")
    store.link_feature(feature_c["id"], "branch", "c-branch")

    store.record_commit({"project": source_a, "sha": "same-sha", "committed_at": now,
                         "subject": "A commit", "files": [{"path": "a.py"}]})
    store.record_commit({"project": source_b, "sha": "b-sha", "committed_at": now,
                         "subject": "B commit", "files": [{"path": "b.py"}]})
    store.record_commit({"project": target, "sha": "same-sha", "committed_at": now,
                         "subject": "Target commit", "files": [{"path": "c.py"}]})

    store.record_heartbeat({"time": now, "project": source_a, "project_key": source_a,
                            "entity": "/repo/merge-a/a.py", "duration_s": 60})
    store.record_heartbeat({"time": now, "project": source_b, "project_key": source_b,
                            "entity": "/repo/merge-b/b.py", "duration_s": 60})
    store.record_rejected({"project_key": source_a, "path": "/repo/merge-a/a.py",
                           "missing": ["project"], "session": "rejected-a"})
    store.upsert_presence({"session": "presence-a", "project_key": source_a})
    store.upsert_presence({"session": "presence-b", "project_key": source_b})
    share_a = store.create_share_link(source_a, "A share")
    share_b = store.create_share_link(source_b, "B share")

    result = store.merge_projects([source_a, source_b], target)
    assert result["ok"] is True
    assert result["target"] == target
    assert result["sources"] == [source_a, source_b]
    assert result["moved"] > 0

    projects = {row["key"]: row for row in store.list_projects(0)}
    assert set(projects) == {target}
    assert projects[target]["requests"] == 3
    assert projects[target]["cost"] == pytest.approx(6)
    assert projects[target]["active_s"] == 120
    assert store.lookup_project(source_a)["key"] == target
    assert store.lookup_project(source_b)["key"] == target
    assert store.lookup_project("/repo/merge-a")["key"] == target
    assert store.lookup_project("/repo/merge-b")["key"] == target
    aliases = {row["value"] for row in store.project_aliases(target) if row["kind"] == "merged"}
    assert aliases == {source_a, source_b}
    detail = store.project_detail(source_a, 0)
    assert detail["project"]["key"] == target
    assert detail["totals"]["requests"] == 3
    assert detail["totals"]["cost"] == pytest.approx(6)

    features = store.list_features(target)
    assert len(features) == 1 and features[0]["slug"] == "shared"
    assert {link["value"] for link in features[0]["links"]} == {
        "a-branch", "b-branch", "c-branch"}
    assert len(store.list_budgets(target)) == 3

    commits = {row["sha"] for row in store.commits(target, 0, 100)}
    assert commits == {"same-sha", "b-sha"}
    files = {row["path"] for row in store.project_files(target, 0, 100)}
    assert files == {"a.py", "b.py", "c.py"}

    assert store.resolve_share_link(share_a["token"])["project_key"] == target
    assert store.resolve_share_link(share_b["token"])["project_key"] == target
    assert {row["project_key"] for row in store.rejected()} == {target}
    presence = {row["session_id"]: row["project_key"] for row in store.presence()}
    assert presence["presence-a"] == target and presence["presence-b"] == target


def test_merge_project_api_validates_and_accepts_sources(api):
    store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    a, b, c, d = ("path:/repo/api-a", "path:/repo/api-b", "path:/repo/api-c",
                  "path:/repo/api-d")
    for key in (a, b, c, d):
        store.resolve_project(key)

    empty = run(client.post("/worktracker/api/projects/merge", headers=headers,
                            json={"sources": [], "target": c}))
    assert empty.status_code == 400
    shorthand = run(client.post("/worktracker/api/projects/merge", headers=headers,
                                json={"sources": d, "target": c}))
    assert shorthand.status_code == 200  # a single string is a convenient shorthand
    missing_target = run(client.post("/worktracker/api/projects/merge", headers=headers,
                                     json={"sources": [a]}))
    assert missing_target.status_code == 400
    unknown = run(client.post("/worktracker/api/projects/merge", headers=headers,
                              json={"sources": ["path:/repo/nope"], "target": c}))
    assert unknown.status_code == 404
    too_many = run(client.post("/worktracker/api/projects/merge", headers=headers,
                               json={"sources": [f"p{i}" for i in range(101)], "target": c}))
    assert too_many.status_code == 400

    merged = run(client.post("/worktracker/api/projects/merge", headers=headers,
                             json={"sources": [b], "target": c}))
    assert merged.status_code == 200 and merged.json()["target"] == c
    assert store.lookup_project(b)["key"] == c

    legacy = run(client.post("/worktracker/api/projects/merge", headers=headers,
                             json={"source": a, "target": c}))
    assert legacy.status_code == 200
    assert store.lookup_project(a)["key"] == c


def test_recompute_heartbeat_durations_uses_gaps(store):
    project = "path:/repo/recompute"
    store.resolve_project(project)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    for offset, name in ((1000, "a.py"), (100, "b.py"), (0, "c.py")):
        store.record_heartbeat({
            "time": (now + dt.timedelta(seconds=offset)).isoformat(),
            "project": project, "entity": f"/repo/recompute/{name}",
            "duration_s": 1,
        })
    result = store.recompute_heartbeat_durations(project)
    assert result["heartbeats"] == 3
    assert result["projects"] == 1
    assert result["active_s"] == 340
    durations = sorted(row["duration_s"] for row in store.heartbeats(0, project, 10))
    assert durations == [100, 120, 120]
    # Running it again is a no-op and keeps the same totals.
    again = store.recompute_heartbeat_durations(project)
    assert again["updated"] == 0
    assert again["active_s"] == 340


def test_list_projects_reports_range_and_all_time_active(store):
    project = "path:/repo/range-active"
    store.resolve_project(project)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    store.record_heartbeat({"time": now.isoformat(), "project": project,
                            "entity": "/repo/range-active/today.py", "duration_s": 30})
    store.record_heartbeat({"time": (now - dt.timedelta(days=90)).isoformat(),
                            "project": project, "entity": "/repo/range-active/old.py",
                            "duration_s": 45})
    recent = next(item for item in store.list_projects(1) if item["key"] == project)
    assert recent["active_s"] == 30
    assert recent["active_s_total"] == 75
    detail = store.project_detail(project, 1)
    assert detail["totals"]["active_s"] == 30
    assert detail["totals"]["active_s_total"] == 75


def test_archive_project_hides_it_but_keeps_history(store):
    project = "path:/repo/archive-me"
    store.resolve_project(project, display_name="Archive me")
    store.record_usage_event(_usage("archive-usage", project_id=project, cost=2.5))
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    store.record_heartbeat({"time": now.isoformat(), "project": project,
                            "entity": "/repo/archive-me/a.py", "duration_s": 90})
    store.upsert_budget({"project_key": project, "metric": "cost",
                         "period": "daily", "limit": 0.5})
    before = attention.evaluate(store)
    assert any(row["project_key"] == project for row in before["budgets"])
    assert any(row["project_id"] == project for row in before["outliers"])

    assert project in {row["key"] for row in store.list_projects(30)}
    archived = store.set_project_archived(project)
    assert archived["archived"] is True
    assert project not in {row["key"] for row in store.list_projects(30)}
    hidden = {row["key"]: row for row in store.list_projects(30, include_archived=True)}
    assert hidden[project]["archived"] is True
    # Hiding never removes the project, its alias or its history.
    assert store.lookup_project(project)["key"] == project
    detail = store.project_detail(project, 30)
    assert detail["totals"]["requests"] == 1
    assert detail["totals"]["cost"] == 2.5
    assert detail["totals"]["active_s"] == 90
    hidden_report = attention.evaluate(store)
    assert all(row["project_key"] != project for row in hidden_report["budgets"])
    assert all(row["project_id"] != project for row in hidden_report["outliers"])
    assert all(item.get("project_key") != project for item in hidden_report["items"])

    # Archiving is idempotent and restoring makes it visible again.
    assert store.set_project_archived(project)["archived"] is True
    restored = store.set_project_archived(project, False)
    assert restored["archived"] is False
    assert project in {row["key"] for row in store.list_projects(30)}
    with pytest.raises(KeyError):
        store.set_project_archived("path:/repo/does-not-exist")


def test_project_archive_and_restore_api(api):
    store, client, _app = api
    admin = {"authorization": "Bearer admin"}
    read = {"authorization": "Bearer read"}
    project = "path:/repo/archive-api"
    store.resolve_project(project)
    store.record_usage_event(_usage("archive-api-usage", project_id=project))

    denied = run(client.delete("/worktracker/api/project", params={"key": project},
                               headers=read))
    assert denied.status_code == 403
    hidden = run(client.delete("/worktracker/api/project", params={"key": project},
                               headers=admin))
    assert hidden.status_code == 200 and hidden.json()["project"]["archived"] is True
    listed = run(client.get("/worktracker/api/projects", headers=admin)).json()["projects"]
    assert project not in {row["key"] for row in listed}
    archived = run(client.get("/worktracker/api/projects",
                              params={"include_archived": "true"},
                              headers=admin)).json()["projects"]
    assert next(row for row in archived if row["key"] == project)["archived"] is True
    detail = run(client.get("/worktracker/api/project", params={"key": project},
                            headers=admin))
    assert detail.status_code == 200 and detail.json()["totals"]["requests"] == 1

    restored = run(client.post("/worktracker/api/project/restore",
                               params={"key": project}, headers=admin))
    assert restored.status_code == 200 and restored.json()["project"]["archived"] is False
    listed = run(client.get("/worktracker/api/projects", headers=admin)).json()["projects"]
    assert project in {row["key"] for row in listed}

    # Path-style aliases work for keys without slashes.
    path_key = "archive-api-flat"
    store.resolve_project(path_key)
    assert run(client.delete(f"/worktracker/api/projects/{path_key}",
                             headers=admin)).status_code == 200
    assert run(client.post(f"/worktracker/api/projects/{path_key}/restore",
                           headers=admin)).status_code == 200
    missing = run(client.delete("/worktracker/api/project",
                                params={"key": "path:/repo/nope"}, headers=admin))
    assert missing.status_code == 404


def test_recompute_endpoint_is_admin_only(api):
    store, client, _app = api
    headers = {"authorization": "Bearer admin"}
    project = "path:/repo/api-recompute"
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    for offset in (0, 60, 180):
        store.record_heartbeat({"time": (now + dt.timedelta(seconds=offset)).isoformat(),
                                "project": project, "entity": f"/repo/api-recompute/{offset}.py",
                                "duration_s": 1})
    denied = run(client.post("/worktracker/api/settings/backups/wakatime/recompute",
                             headers={"authorization": "Bearer read"}))
    assert denied.status_code == 403
    result = run(client.post("/worktracker/api/settings/backups/wakatime/recompute",
                             params={"project_key": project}, headers=headers))
    assert result.status_code == 200
    payload = result.json()
    assert payload["heartbeats"] == 3 and payload["active_s"] == 300
