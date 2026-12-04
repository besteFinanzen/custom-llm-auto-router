from __future__ import annotations

from fastapi.testclient import TestClient

from worktracker.app import create_tracker_app
from worktracker.config import Settings
from worktracker.security_headers import CSP


def _app():
    return create_tracker_app(
        settings=Settings(database_url="", admin_token="test-admin"),
        store=None,
    )


def test_security_headers_on_pages_and_errors():
    with TestClient(_app()) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert page.headers["content-security-policy"] == CSP
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert "strict-transport-security" not in page.headers

        missing = client.get("/assets/js/does-not-exist.js")
        assert missing.status_code == 404
        assert missing.headers["content-security-policy"] == CSP


def test_hsts_only_on_https():
    with TestClient(_app(), base_url="https://testserver") as client:
        page = client.get("/")
        assert page.headers["strict-transport-security"].startswith("max-age=")


def test_allowed_hosts_rejects_unknown_host():
    app = create_tracker_app(
        settings=Settings(database_url="", admin_token="test-admin",
                          allowed_hosts="tracker.example"),
        store=None,
    )
    with TestClient(app, base_url="https://tracker.example") as client:
        assert client.get("/").status_code == 200
        assert client.get("/", headers={"host": "evil.example"}).status_code == 400
