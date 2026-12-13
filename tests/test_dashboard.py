import pytest

from tests.conftest import build_client, run, write_catalog


@pytest.fixture
def spend_client(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    c = build_client(tmp_path)
    yield c
    run(c.aclose())


def test_spend_snapshot_aggregates(spend_client):
    r = run(spend_client.post("/v1/chat/completions",
                              json={"model": "high", "messages": [{"role": "user", "content": "hi"}]}))
    assert r.status_code == 200
    spend = run(spend_client.get("/v1/spend"))
    assert spend.headers["cache-control"] == "no-store"
    d = spend.json()

    assert d["today"]["reqs"] == 1
    assert d["today"]["cost"] > 0
    assert d["today"]["in"] > 0
    assert d["presets_today"]["high"]["reqs"] == 1
    assert d["models_today"][r.headers["x-router-model"]]["reqs"] == 1
    assert d["recent"] and d["recent"][0]["chosen"] == r.headers["x-router-model"]
    assert d["recent"][0]["cost_usd"] > 0
    assert d["providers"]["fake"]["today"]["cost"] > 0
    assert d["uptime_s"] >= 0
    assert "discovery" in d and "cooldowns" in d


def test_spend_sessions_and_timeline(spend_client):
    for sid in ("sess-a", "sess-b", "sess-a"):
        r = run(spend_client.post("/v1/chat/completions",
                                  headers={"x-oc-session": sid},
                                  json={"model": "high", "messages": [{"role": "user", "content": "hi"}]}))
        assert r.status_code == 200
    d = run(spend_client.get("/v1/spend")).json()
    by = {s["session"]: s for s in d["sessions"]}
    assert by["sess-a"]["reqs"] == 2
    assert by["sess-b"]["reqs"] == 1
    assert by["sess-a"]["last_model"]
    assert by["sess-a"]["kinds"].get("primary") == 2
    assert d["timeline"] and d["timeline"][0]["reqs"] >= 1
    assert all(len(p["t"]) == 5 and ":" in p["t"] for p in d["timeline"])
    assert all(r.get("session") in ("sess-a", "sess-b") for r in d["recent"])


def test_spend_recent_is_newest_first(spend_client):
    for _ in range(2):
        r = run(spend_client.post("/v1/chat/completions",
                                  json={"model": "high", "messages": [{"role": "user", "content": "hi"}]}))
        assert r.status_code == 200
    d = run(spend_client.get("/v1/spend")).json()
    ts = [rec["ts"] for rec in d["recent"]]
    assert ts == sorted(ts, reverse=True)


def test_spend_tokens_timeline_and_daily_history(spend_client):
    for _ in range(2):
        r = run(spend_client.post("/v1/chat/completions",
                                  json={"model": "high", "messages": [{"role": "user", "content": "hi"}]}))
        assert r.status_code == 200
    d = run(spend_client.get("/v1/spend")).json()

    # per-minute buckets carry the token split so the dashboard can chart them
    tl = d["timeline"]
    assert tl, "timeline should have at least one minute bucket"
    assert all(p["in"] > 0 for p in tl)
    assert all(p["tok"] for p in tl)
    assert sum(p["out"] for p in tl) > 0
    assert sum(p["in"] for p in tl) == d["today"]["in"]
    assert sum(p["out"] for p in tl) == d["today"]["out"]

    # per-day token history is kept separately (long-lived, not pruned daily)
    daily = d["tokens_daily"]
    assert daily and len(daily[-1]["date"]) == 10
    assert daily[-1]["in"] == d["today"]["in"]
    assert daily[-1]["out"] == d["today"]["out"]
    assert daily[-1]["reqs"] == d["today"]["reqs"]


def test_daily_history_backfilled_from_usage(tmp_path, stub, monkeypatch):
    import datetime

    from state import State

    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    today = datetime.date.today().isoformat()
    write_catalog(tmp_path, stub.base_url, extra_state={
        "usage": {today: {"fake": {"in": 100, "out": 20, "reqs": 3, "cost": 0.5}}},
    })
    st = State(tmp_path / "state")
    hist = st.data["daily_history"]
    assert today in hist
    assert hist[today]["in"] == 100
    assert hist[today]["out"] == 20
    assert hist[today]["reqs"] == 3


def test_root_serves_niktrack_shell(spend_client):
    r = run(spend_client.get("/"))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "NikTrack" in r.text
    assert 'id="nav"' in r.text and 'id="view"' in r.text and 'id="inspector"' in r.text
    assert "/assets/app.css" in r.text
    assert 'src="/assets/js/app.js"' in r.text
    assert "sessionStorage" not in r.text
    for page in ("/live", "/spend", "/projects", "/models", "/settings"):
        page_response = run(spend_client.get(page))
        assert page_response.status_code == 200, page
        assert "NikTrack" in page_response.text


def test_legacy_dashboards_redirect_to_new_pages(spend_client):
    dashboard = run(spend_client.get("/dashboard", follow_redirects=False))
    assert dashboard.status_code == 308
    assert dashboard.headers["location"] == "/"
    history = run(spend_client.get("/dashboard/history", follow_redirects=False))
    assert history.status_code == 308
    assert history.headers["location"] == "/spend"
    worktracker = run(spend_client.get("/worktracker", follow_redirects=False))
    assert worktracker.status_code == 308
    assert worktracker.headers["location"] == "/"
    assert run(spend_client.get("/v1/history")).status_code == 503


def test_router_mode_dashboards_use_external_scripts(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "k1")
    monkeypatch.setenv("FAKE2_KEY", "k2")
    write_catalog(tmp_path, stub.base_url)
    monkeypatch.setenv("APP_MODE", "router")
    client = build_client(tmp_path)
    try:
        for page, script in (("/dashboard", "/dashboard.js"),
                             ("/dashboard/history", "/history.js")):
            html = run(client.get(page))
            assert html.status_code == 200, page
            assert f'<script src="{script}" defer></script>' in html.text
            assert "<script>" not in html.text
            assert "script-src 'self'" in html.headers["content-security-policy"]
            js = run(client.get(script))
            assert js.status_code == 200
            assert js.headers["content-type"].startswith("application/javascript")
            assert js.headers["cache-control"] == "no-store"
            assert "const $" in js.text
            # `headers` must be declared before it is used; the extraction from
            # the inline block once dropped the declaration and broke both pages.
            assert "const headers" in js.text
    finally:
        run(client.aclose())


def test_assets_are_typed_and_path_traversal_is_blocked(spend_client):
    css = run(spend_client.get("/assets/app.css"))
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    js = run(spend_client.get("/assets/js/app.js"))
    assert js.status_code == 200
    assert js.headers["content-type"].startswith("text/javascript")
    assert js.headers["cache-control"] == "no-store"
    for path in ("/assets/../api.py", "/assets/%2e%2e/api.py", "/assets/js/../../api.py"):
        assert run(spend_client.get(path)).status_code == 404, path
    assert run(spend_client.get("/assets/missing.js")).status_code == 404
