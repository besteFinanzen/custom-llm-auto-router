"""File-to-database ingest for router decisions and probe admission.

The router writes ``state/decisions.jsonl`` and ``state/probes.json`` as its
live, human-readable sources.  This module projects them into PostgreSQL so the
learning loop can join them with usage history.  Both inputs are replay-safe:

* decisions are inserted with ``ON CONFLICT (id) DO NOTHING`` and the JSONL
  byte offset is persisted in ``tracker_settings``;
* admission rows are upserted by ``model_id`` from the current probe file.

Only operational metadata is copied (ids, timestamps, counts, booleans, model
names); prompts and responses are never present in either source.
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
from collections.abc import Mapping
from typing import Any

DECISIONS_KEY = "router_decisions_ingest"
DECISIONS_NAME = "decisions.jsonl"
READ_CHUNK = 8 * 1024 * 1024

_LOG = logging.getLogger(__name__)
_MISSING_DECISIONS_WARNED = False


def _warn_missing_decisions(path: pathlib.Path) -> None:
    """Warn once per process that the router decision log is absent.

    In a split deployment the router writes its log under its own
    ``ROUTER_STATE_DIR``; the tracker can only ingest it when both processes
    mount the same volume (or decisions are forwarded).  Logging every tick
    would bury the real cause, so the module-level flag keeps it to one line.
    """
    global _MISSING_DECISIONS_WARNED
    if _MISSING_DECISIONS_WARNED:
        return
    _MISSING_DECISIONS_WARNED = True
    _LOG.warning(
        "router decision log not found at %s: the learning loop has nothing to "
        "ingest. In split deployments (APP_MODE=router) the router state volume "
        "must be shared with the tracker, or decisions must be forwarded.",
        path)


def _state_dir(state_dir: str | pathlib.Path) -> pathlib.Path:
    return pathlib.Path(state_dir)


def _mapping(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def read_jsonl(path: pathlib.Path, offset: int) -> tuple[list[dict], int, int]:
    """Read complete JSONL lines from ``offset`` in bounded chunks.

    Returns ``(records, new_offset, malformed)``.  A trailing partial line is
    left for the next tick, so a writer that is mid-append never causes data
    loss or a duplicate read.  The open handle is re-stat'ed before seeking so
    a rotation between the caller's ``stat`` and this open cannot make us seek
    past the new file: a file smaller than ``offset`` restarts from byte zero.
    """
    try:
        handle = path.open("rb")
    except OSError:
        return [], offset, 0
    records: list[dict] = []
    malformed = 0
    with handle:
        try:
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            size = 0
        start = max(0, offset)
        if size < start:
            start = 0
        handle.seek(start)
        new_offset = start
        pending = b""
        while True:
            chunk = handle.read(READ_CHUNK)
            if not chunk:
                break
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()
            for raw in lines:
                new_offset += len(raw) + 1
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(record, dict):
                    records.append(record)
                else:
                    malformed += 1
    return records, new_offset, malformed


def _archive_path(path: pathlib.Path) -> pathlib.Path:
    """``decisions.jsonl`` rotates to ``decisions.jsonl.1``."""
    return path.with_name(path.name + ".1")


def ingest_decisions(store: Any, state_dir: str | pathlib.Path) -> dict:
    """Project new decision-log lines, resuming after the last full line.

    The byte offset is persisted even when individual lines cannot be projected:
    a poison record is consumed exactly once instead of being retried forever.
    """
    path = _state_dir(state_dir) / DECISIONS_NAME
    if not path.exists():
        _warn_missing_decisions(path)
        return {"present": False, "read": 0, "inserted": 0, "skipped": 0,
                "malformed": 0, "offset": 0}
    stat = path.stat()
    state = store.get_setting(DECISIONS_KEY, {}) or {}
    try:
        previous_inode = int(state.get("inode") or 0)
    except (TypeError, ValueError):
        previous_inode = 0
    try:
        offset = max(0, int(state.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    archive_inode = state.get("archive_inode")
    archive_malformed = 0
    archive = _archive_path(path)
    if archive.exists():
        archive_stat = archive.stat()
        if archive_stat.st_ino != archive_inode:
            # Rotation leaves the previous file behind; consume it once so the
            # tail written just before rotation is not lost.
            records, _, malformed = read_jsonl(archive, 0)
            archived = store.upsert_router_decisions(records)
            archive_malformed = malformed + int(archived.get("malformed") or 0)
            archive_inode = archive_stat.st_ino
    if previous_inode and previous_inode != stat.st_ino:
        offset = 0
    if stat.st_size < offset:
        offset = 0
    records, new_offset, malformed = read_jsonl(path, offset)
    upserted = store.upsert_router_decisions(records)
    store.set_setting(DECISIONS_KEY, {
        "path": str(path),
        "inode": stat.st_ino,
        "offset": new_offset,
        "archive_inode": archive_inode,
    })
    return {"present": True, "read": len(records),
            "inserted": int(upserted.get("inserted") or 0),
            "skipped": int(upserted.get("skipped") or 0),
            "malformed": malformed + archive_malformed
                         + int(upserted.get("malformed") or 0),
            "offset": new_offset}


def admission_row(model_id: str, entry: Mapping,
                  updated_at: Any = None) -> dict | None:
    """Flatten one ``probes.json`` model entry onto ``router_admission``."""
    if not isinstance(entry, Mapping):
        return None
    checks = entry.get("checks") or {}
    probes: list[dict] = []
    passed = 0
    if isinstance(checks, Mapping):
        for name, value in checks.items():
            ok = value if isinstance(value, bool) else None
            probes.append({"name": str(name)[:80], "ok": ok})
            if ok:
                passed += 1
    elif isinstance(checks, list):
        for item in checks:
            if not isinstance(item, Mapping):
                continue
            ok = item.get("ok") if isinstance(item.get("ok"), bool) else None
            probes.append({"name": str(item.get("name") or "")[:80], "ok": ok})
            if ok:
                passed += 1
    raw_ok = entry.get("ok")
    reason = entry.get("reason") or entry.get("error")
    try:
        failures = int(entry.get("failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    return {
        "model_id": str(model_id),
        "admitted": raw_ok if isinstance(raw_ok, bool) else False,
        "passed": passed,
        "total": len(probes),
        "probes": probes,
        "failures": failures,
        "last_probe_at": entry.get("checked_at") or updated_at,
        "quarantine_until": entry.get("quarantine_until"),
        "reason": str(reason) if reason else None,
    }


def ingest_admission(store: Any, state_dir: str | pathlib.Path) -> dict:
    """Mirror the current probe file into ``router_admission``."""
    import admission as admission_module

    data = admission_module.load_probes(_state_dir(state_dir))
    entries = _mapping(data.get("models"))
    rows = [row for model_id, entry in entries.items()
            if (row := admission_row(model_id, entry, data.get("updated_at")))]
    result = store.upsert_router_admission(rows)
    return {"present": bool(data), "models": len(rows), **result}


def ingest_all(store: Any, state_dir: str | pathlib.Path) -> dict:
    """One scheduler tick: decisions and admission projections."""
    return {"decisions": ingest_decisions(store, state_dir),
            "admission": ingest_admission(store, state_dir)}
