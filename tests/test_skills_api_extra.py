"""Admin API edges for the skill registry (archive upload, files, errors)."""
from __future__ import annotations

import dataclasses

import pytest

from worktracker import skills
from worktracker.app import create_tracker_app

pytest_plugins = ["tests.test_worktracker_postgres"]
pytestmark = pytest.mark.postgres

ADMIN = {"authorization": "Bearer admin"}

CLEAN = """\
---
name: demo-skill
description: A small demo skill.
---
Follow the project conventions.
"""


@pytest.fixture
def app(store, tmp_path):
    settings = dataclasses.replace(
        store.settings, public_url="https://router.example.com")
    return create_tracker_app(settings, store, config_dir=tmp_path, state_dir=tmp_path)


@pytest.fixture
def api(app):
    from tests.test_worktracker_postgres import Client
    return Client(app)


def _folder(api, skill_id="demo-skill", extra=True):
    body = CLEAN.replace("name: demo-skill", f"name: {skill_id}")
    files = [("files", (f"{skill_id}/SKILL.md", body.encode(), "text/markdown"))]
    if extra:
        files.append(("files", (f"{skill_id}/references/policy.md",
                                b"policy text", "text/markdown")))
    return api.post("/worktracker/api/skills", data={"id": skill_id},
                    files=files, headers=ADMIN)


def test_archive_upload_and_file_browsing(api):
    payload = skills.zip_files({"demo-skill/SKILL.md": CLEAN,
                                "demo-skill/references/policy.md": "policy text"})
    created = api.post("/worktracker/api/skills", data={"id": "demo-skill"},
                       files=[("archive", ("skill.zip", payload, "application/zip"))],
                       headers=ADMIN)
    assert created.status_code == 200, created.text
    version = created.json()["version"]["version"]

    detail = api.get("/worktracker/api/skills/demo-skill", headers=ADMIN)
    assert detail.status_code == 200
    assert detail.json()["versions"][0]["version"] == version
    report = detail.json()["versions"][0]["scan_report"]
    assert report["engine"] == "builtin" and report["complete"] is True

    listing = api.get(f"/worktracker/api/skills/demo-skill/versions/{version}",
                      headers=ADMIN).json()
    paths = {item["path"] for item in listing["files"]}
    assert paths == {"SKILL.md", "references/policy.md"}

    file = api.get(
        f"/worktracker/api/skills/demo-skill/versions/{version}/file",
        params={"path": "references/policy.md"}, headers=ADMIN)
    assert file.status_code == 200 and file.json()["content"] == "policy text"
    assert api.get(f"/worktracker/api/skills/demo-skill/versions/{version}/file",
                   params={"path": "../secret"}, headers=ADMIN).status_code == 400
    assert api.get(f"/worktracker/api/skills/demo-skill/versions/{version}/file",
                   params={"path": "missing.md"}, headers=ADMIN).status_code == 404


def test_rescan_and_bootstrap_requires_active(api):
    version = _folder(api).json()["version"]["version"]
    rescanned = api.post(
        f"/worktracker/api/skills/demo-skill/versions/{version}/scan", headers=ADMIN)
    assert rescanned.status_code == 200
    assert rescanned.json()["version"]["status"] == "clean"
    assert rescanned.json()["version"]["scan_report"]["engine"] == "builtin"
    detail = api.get("/worktracker/api/skills/demo-skill", headers=ADMIN).json()
    assert detail["versions"][0]["scan_status"] == "clean"
    assert detail["versions"][0]["scan_report"]["engine"] == "builtin"
    denied = api.post("/worktracker/api/skills/demo-skill/bootstrap",
                      json={"enabled": True}, headers=ADMIN)
    assert denied.status_code == 400
    assert api.post("/worktracker/api/skills/demo-skill/activate",
                    json={"version": "f" * 64}, headers=ADMIN).status_code == 404


def test_error_paths_and_unknown_ids(api):
    assert api.get("/worktracker/api/skills/missing", headers=ADMIN).status_code == 404
    bad_id = api.post("/worktracker/api/skills", data={"id": "Bad ID"},
                      files=[("files", ("SKILL.md", CLEAN.encode(), "text/markdown"))],
                      headers=ADMIN)
    assert bad_id.status_code == 400
    no_entry = api.post("/worktracker/api/skills", data={"id": "demo-skill"},
                        files=[("files", ("README.md", b"x", "text/markdown"))],
                        headers=ADMIN)
    assert no_entry.status_code == 400
    assert api.post("/worktracker/api/skills/demo-skill/archive",
                    headers=ADMIN).status_code == 404
    assert api.delete("/worktracker/api/skills/catalog/tokens/missing",
                      headers=ADMIN).status_code == 404


def test_version_endpoint_requires_matching_id(api):
    payload = skills.zip_files({"other/SKILL.md": CLEAN.replace("demo-skill", "other")})
    response = api.post(
        "/worktracker/api/skills/demo-skill/versions", data={"id": "other"},
        files=[("archive", ("skill.zip", payload, "application/zip"))], headers=ADMIN)
    assert response.status_code == 400


def test_blocked_version_needs_force_and_reason(api, app):
    version = _folder(api).json()["version"]["version"]
    blocked = {
        "engine": "skillspector", "scanner_version": "2.13.8", "complete": True,
        "risk_score": 100, "severity": "high", "safe_to_install": False,
        "issues": [{"id": "PE3", "severity": "high", "message": "/etc/passwd",
                    "path": "SKILL.md", "line": 3}],
    }
    assert app.state.wt_store.skill_set_scan("demo-skill", version, blocked)["status"] == "blocked"
    url = "/worktracker/api/skills/demo-skill/activate"
    assert api.post(url, json={"version": version}, headers=ADMIN).status_code == 400
    assert api.post(url, json={"version": version, "reason": "reviewed"},
                    headers=ADMIN).status_code == 400
    forced = api.post(url, json={"version": version, "reason": "docs example", "force": True},
                      headers=ADMIN)
    assert forced.status_code == 200, forced.text
    detail = api.get("/worktracker/api/skills/demo-skill", headers=ADMIN).json()
    assert detail["active_version"] == version
    event = detail["audit"][0]
    assert event["action"] == "skill.activate" and event["detail"]["forced"] is True


def test_failed_version_cannot_be_forced(api, app):
    version = _folder(api, "other-skill").json()["version"]["version"]
    assert app.state.wt_store.skill_set_scan(
        "other-skill", version, {}, error="scanner down")["status"] == "failed"
    response = api.post("/worktracker/api/skills/other-skill/activate",
                        json={"version": version, "reason": "x", "force": True},
                        headers=ADMIN)
    assert response.status_code == 400
    assert "failed" in response.text


def test_partially_scanned_version_can_be_forced(api, app):
    version = _folder(api, "partial-skill").json()["version"]["version"]
    report = {"complete": False, "execution_successful": True,
              "completeness_status": "partial", "risk_score": 0, "severity": "none",
              "issues": []}
    assert app.state.wt_store.skill_set_scan(
        "partial-skill", version, report)["status"] == "failed"
    url = "/worktracker/api/skills/partial-skill/activate"
    assert api.post(url, json={"version": version, "force": True},
                    headers=ADMIN).status_code == 400
    assert api.post(url, json={"version": version, "reason": "reviewed docs",
                               "force": True}, headers=ADMIN).status_code == 200
    detail = api.get("/worktracker/api/skills/partial-skill", headers=ADMIN).json()
    assert detail["active_version"] == version
    event = detail["audit"][0]
    assert event["detail"]["incomplete"] is True
    assert event["detail"]["forced"] is True


def test_partial_scan_without_execution_cannot_be_forced(api, app):
    version = _folder(api, "broken-skill").json()["version"]["version"]
    report = {"complete": False, "execution_successful": False,
              "completeness_status": "failed", "risk_score": 0, "issues": []}
    app.state.wt_store.skill_set_scan("broken-skill", version, report)
    response = api.post("/worktracker/api/skills/broken-skill/activate",
                        json={"version": version, "reason": "x", "force": True},
                        headers=ADMIN)
    assert response.status_code == 400


def test_audit_catalog_settings_and_archive_flow(api):
    version = _folder(api).json()["version"]["version"]
    _folder(api, "other-skill")
    assert api.post("/worktracker/api/skills/demo-skill/activate",
                    json={"version": version}, headers=ADMIN).status_code == 200
    detail = api.get("/worktracker/api/skills/demo-skill", headers=ADMIN).json()
    assert detail["audit"] and {event["skill_id"] for event in detail["audit"]} == {"demo-skill"}
    audit = api.get("/worktracker/api/skills/audit", headers=ADMIN)
    assert audit.status_code == 200
    actions = {event["action"] for event in audit.json()["events"]}
    assert {"version.create", "skill.activate"} <= actions
    settings = api.get("/worktracker/api/skills/catalog", headers=ADMIN).json()
    assert settings["url_template"] == "https://router.example.com/skills/<token>/"
    assert settings["scanner"]["configured"] is False
    archived = api.post("/worktracker/api/skills/demo-skill/archive", headers=ADMIN)
    assert archived.status_code == 200
    remaining = api.get("/worktracker/api/skills", headers=ADMIN).json()["skills"]
    assert [skill["id"] for skill in remaining] == ["other-skill"]
