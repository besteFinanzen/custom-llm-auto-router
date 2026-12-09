"""Router-mode catalog proxying (no local database)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI

from worktracker.skills_catalog import router

pytest_plugins = ["tests.test_worktracker_postgres"]


def _client(remote: str):
    from tests.test_worktracker_postgres import Client

    app = FastAPI()
    app.include_router(router)
    app.state.wt_store = None
    app.state.wt_remote_url = remote
    return Client(app)


def test_proxy_without_remote_returns_503():
    response = _client("").get("/skills/skc_demo/index.json")
    assert response.status_code == 503


@pytest.mark.parametrize("remote", ["file:///etc/passwd", "not-a-url", "ftp://example.com"])
def test_proxy_rejects_unsafe_remote(remote):
    assert _client(remote).get("/skills/skc_demo/index.json").status_code == 503


def test_proxy_reports_unreachable_upstream():
    response = _client("http://127.0.0.1:1").get(
        "/skills/skc_demo/index.json", follow_redirects=True)
    assert response.status_code == 502
    assert "unavailable" in response.text
