"""Skills that ship with the application and appear in the registry by default.

The files live in the repository under ``.opencode/skills`` so the same skill is
used for development and for the image; the Dockerfile copies it into
``worktracker/builtin_skills``. Content is part of the application image and is
therefore trusted, which the stored scan report records explicitly.
"""
from __future__ import annotations

import logging
import pathlib
from typing import Any

from . import skills

log = logging.getLogger("worktracker.skills")

BUILTIN_SKILLS: tuple[dict[str, str], ...] = (
    {
        "id": "worktracker-setup",
        "dir": "worktracker-setup",
        "display_name": "Worktracker Setup",
    },
)

PACKAGED_ROOT = pathlib.Path(__file__).with_name("builtin_skills")
CHECKOUT_ROOT = pathlib.Path(__file__).resolve().parents[1] / ".opencode" / "skills"


def source_dir(name: str) -> pathlib.Path | None:
    """Return the packaged copy, falling back to the checkout for development."""
    for root in (PACKAGED_ROOT, CHECKOUT_ROOT):
        candidate = root / name
        if candidate.is_dir():
            return candidate
    return None


def load(name: str) -> dict[str, str]:
    """Read one builtin skill as ``{relative path: text}``; empty when missing."""
    root = source_dir(name)
    if root is None:
        return {}
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in rel.split("/") or path.suffix == ".pyc":
            continue
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("builtin skill %s: cannot read %s: %s", name, rel, exc)
    return files if skills.ENTRY in files else {}


def seed(store: Any, *, actor: str = "builtin") -> list[dict[str, Any]]:
    """Insert or refresh the builtin skills; never touches a user-owned id."""
    if store is None:
        return []
    results: list[dict[str, Any]] = []
    for spec in BUILTIN_SKILLS:
        files = load(spec["dir"])
        if not files:
            log.warning("builtin skill %s is missing from the image", spec["id"])
            continue
        try:
            results.append(store.skill_seed_builtin(
                spec["id"], files, display_name=spec["display_name"], actor=actor))
        except Exception as exc:  # a broken seed must not stop the app
            log.warning("builtin skill %s could not be seeded: %s", spec["id"], exc)
    return results
