"""The registry ships the Worktracker Setup skill by default."""
from __future__ import annotations

import pytest

from worktracker import builtin_skills

pytest_plugins = ["tests.test_worktracker_postgres"]
pytestmark = pytest.mark.postgres

CLEAN = """\
---
name: worktracker-setup
description: A user copy of the setup skill.
---
User-owned instructions.
"""


def test_builtin_seed_activates_the_setup_skill(store):
    results = builtin_skills.seed(store)

    assert [row["id"] for row in results] == ["worktracker-setup"]
    skill = store.skill_get("worktracker-setup")
    assert skill is not None
    assert skill["status"] == "active"
    assert skill["created_by"] == "builtin"
    assert skill["active_version"]
    version = store.skill_version("worktracker-setup", skill["active_version"])
    assert version is not None
    assert version["scan_engine"] == "builtin"
    assert version["scan_report"]["complete"] is True
    assert "scripts/onboard.py" in [
        row["path"] for row in store.skill_files("worktracker-setup",
                                                 skill["active_version"])]


def test_builtin_seed_is_idempotent(store):
    builtin_skills.seed(store)
    first = store.skill_get("worktracker-setup")
    builtin_skills.seed(store)
    second = store.skill_get("worktracker-setup")

    assert first is not None and second is not None
    assert second["active_version"] == first["active_version"]
    assert len(store.skill_versions("worktracker-setup")) == 1


def test_builtin_seed_leaves_a_user_copy_alone(store):
    store.skill_create_version("worktracker-setup", {"SKILL.md": CLEAN},
                               actor="alice")

    results = builtin_skills.seed(store)

    assert results == [{"id": "worktracker-setup", "skipped": "owned by a user"}]
    skill = store.skill_get("worktracker-setup")
    assert skill is not None
    assert skill["created_by"] == "alice"
    assert skill["active_version"] is None
    assert len(skill["versions"]) == 1


def test_builtin_seed_does_not_revive_an_archived_skill(store):
    builtin_skills.seed(store)
    store.skill_archive("worktracker-setup", actor="admin")
    versions = len(store.skill_versions("worktracker-setup"))

    results = builtin_skills.seed(store)

    assert results == [{"id": "worktracker-setup", "skipped": "archived"}]
    skill = store.skill_get("worktracker-setup")
    assert skill is not None
    assert skill["status"] == "archived"
    assert skill["active_version"] is None
    assert len(store.skill_versions("worktracker-setup")) == versions
