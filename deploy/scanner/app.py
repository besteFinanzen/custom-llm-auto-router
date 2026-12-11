"""Isolated SkillSpector service.

The router never executes uploaded skill content.  It posts an archive here,
this process unpacks it into a throwaway directory, runs the pinned static
scanner, and returns a normalized report.  There is no shell, no LLM stage and
no network listener beyond the internal Compose network.
"""
from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_MEMBERS = 10_000
SCANNER_TOKEN = os.environ.get("SCANNER_TOKEN", "")
SCANNER_VERSION = os.environ.get("SKILLSPECTOR_VERSION", "2.13.8")
SCAN_TIMEOUT = float(os.environ.get("SCAN_TIMEOUT_SECONDS", "110"))

app = FastAPI(title="skillspector-scanner", docs_url=None, redoc_url=None)


def _authorized(token: str | None) -> bool:
    return bool(SCANNER_TOKEN and token
                and secrets.compare_digest(token, SCANNER_TOKEN))


def _safe_extract(data: bytes, root: Path) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="not a zip archive") from exc
    with archive:
        members = archive.infolist()
        if len(members) > MAX_MEMBERS:
            raise HTTPException(status_code=413, detail="too many archive members")
        total = 0
        for member in members:
            name = member.filename.replace("\\", "/")
            parts = Path(name).parts
            if name.startswith("/") or ".." in parts:
                raise HTTPException(status_code=400, detail="unsafe archive path")
            if (member.external_attr >> 16) & 0o170000 == 0o120000:
                raise HTTPException(status_code=400, detail="archive contains a symlink")
            total += member.file_size
            if total > MAX_ARCHIVE_BYTES:
                raise HTTPException(status_code=413, detail="archive expands too large")
        archive.extractall(root)


def _root(folder: Path) -> Path:
    entries = [item for item in folder.iterdir() if item.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return folder


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _text(*values: Any) -> str:
    for value in values:
        if value is not None and str(value).strip():
            return str(value)
    return ""


def _first_int(*values: Any) -> int | None:
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _exception_rows(items: Any) -> list[dict[str, Any]]:
    """Group ledger exceptions so one repeated reason cannot hide the others."""
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        raw_limits = item.get("limits")
        limits = ({
            str(name)[:40]: value
            for name, value in raw_limits.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        } if isinstance(raw_limits, dict) else {})
        limits = dict(list(limits.items())[:8])
        raw_analyzers = item.get("analyzers")
        analyzers = ([str(name)[:80] for name in raw_analyzers
                      if isinstance(name, str)][:8]
                     if isinstance(raw_analyzers, list) else [])
        reason = str(_text(item.get("reason_code"), item.get("reason")))[:64]
        path = str(_text(item.get("path")))[:200]
        message = str(_text(item.get("message")))[:240]
        key = (reason, path, tuple(analyzers), message, tuple(sorted(limits.items())))
        group = groups.get(key)
        if group is None:
            group = {
                "reason": reason,
                "phase": str(_text(item.get("phase")))[:64],
                "path": path,
                "analyzers": analyzers,
                "limits": limits,
                "message": message,
                "count": 0,
                "lines": [],
                "lines_more": False,
            }
            groups[key] = group
        group["count"] += _count(item.get("count")) or 1
        start = _first_int(item.get("start_line"))
        end = _first_int(item.get("end_line"))
        existing = item.get("lines")
        if start is None and isinstance(existing, list) and existing:
            pair = existing[0]
            if isinstance(pair, list) and pair:
                start = _first_int(pair[0])
                end = _first_int(pair[1]) if len(pair) > 1 else start
        if bool(item.get("lines_more")):
            group["lines_more"] = True
        if start is not None:
            if len(group["lines"]) < 8:
                group["lines"].append([start, end if end is not None else start])
            else:
                group["lines_more"] = True
    rows = list(groups.values())
    # Reasons that degrade an analyzer matter more than missing runtime references.
    rows.sort(key=lambda row: (row["reason"] == "reference_missing",
                               row["reason"], row["path"]))
    return rows[:20]


def _parse(report: dict[str, Any]) -> dict[str, Any]:
    assessment = report.get("risk_assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    summary = report.get("summary")
    summary = summary if isinstance(summary, dict) else {}

    def first(*values):
        for value in values:
            if value is not None and value != "":
                return value
        return None

    raw_score = first(report.get("risk_score"), assessment.get("score"),
                      summary.get("risk_score"), 0)
    try:
        score = max(0, min(100, int(raw_score)))
    except (TypeError, ValueError):
        score = 0
    severity = str(first(report.get("severity"), report.get("risk_severity"),
                         assessment.get("severity"), summary.get("severity"), "none")).lower()
    if severity not in {"none", "low", "medium", "high", "critical"}:
        severity = ("critical" if score >= 81 else "high" if score >= 51
                    else "medium" if score >= 21 else "low" if score else "none")
    completeness = report.get("analysis_completeness")
    completeness = completeness if isinstance(completeness, dict) else {}
    complete = report.get("complete", report.get("scan_complete"))
    if complete is None:
        complete = completeness.get("is_complete",
                                    report.get("execution_successful", True))
    if isinstance(complete, str):
        complete = complete.lower() in {"true", "1", "yes", "complete"}
    execution_successful = report.get("execution_successful",
                                      completeness.get("execution_successful", True))
    completeness_status = str(completeness.get("status")
                              or completeness.get("scan_status") or "").lower()
    coverage = completeness.get("coverage_percent", completeness.get("coveragePercent"))
    limitations = completeness.get("limitations")
    if not isinstance(limitations, list):
        limitations = completeness.get("notices")
    limitations = ([str(item)[:300] for item in limitations if isinstance(item, str)]
                   if isinstance(limitations, list) else [])
    raw_exceptions = completeness.get("ledger_exceptions")
    exceptions = _exception_rows(raw_exceptions)
    raw_statuses = completeness.get("analyzer_statuses")
    analyzers = []
    for item in raw_statuses if isinstance(raw_statuses, list) else []:
        if not isinstance(item, dict):
            continue
        analyzers.append({
            "id": str(first(item.get("analyzer_id"), item.get("id"), ""))[:80],
            "status": str(first(item.get("status"), ""))[:32],
            "planned": _count(item.get("planned_work")),
            "completed": _count(item.get("completed")),
            "partial": _count(item.get("partial")),
            "skipped": _count(item.get("skipped")),
            "failed": _count(item.get("failed")),
        })
    safe = first(report.get("safe_to_install"), assessment.get("safe_to_install"))
    if safe is None:
        safe = score <= 20 and severity not in {"high", "critical"}

    raw_issues = first(report.get("issues"), report.get("findings"),
                       report.get("results"), [])
    issues = []
    for item in raw_issues if isinstance(raw_issues, list) else []:
        if not isinstance(item, dict):
            continue
        location = item.get("location")
        inline_path = ""
        if isinstance(location, str):
            inline_path, location = location, {}
        elif not isinstance(location, dict):
            location = {}
        issues.append({
            "id": str(first(item.get("id"), item.get("rule_id"), item.get("rule"), "?")),
            "severity": str(first(item.get("severity"), "medium")).lower(),
            "message": str(first(item.get("explanation"), item.get("message"),
                                 item.get("finding"), item.get("title"), ""))[:500],
            "path": str(first(location.get("file"), item.get("path"),
                              item.get("file"), inline_path, ""))[:200],
            "line": first(location.get("start_line"), item.get("line"),
                          item.get("start_line")),
            "snippet": str(first(item.get("finding"), item.get("code_snippet"), ""))[:200],
            "category": str(first(item.get("category"), item.get("pattern"), ""))[:80],
        })
    return {
        "engine": "skillspector",
        "scanner_version": SCANNER_VERSION,
        "complete": bool(complete),
        "execution_successful": bool(execution_successful),
        "completeness_status": completeness_status,
        "coverage_percent": coverage if isinstance(coverage, (int, float)) else None,
        "limitations": limitations[:10],
        "exceptions": exceptions[:20],
        "analyzers": analyzers[:50],
        "risk_score": score,
        "severity": severity,
        "safe_to_install": bool(safe),
        "issues": issues[:200],
        "summary": str(first(summary.get("summary"), report.get("summary_text"), ""))[:1000],
    }


def _run_scanner(folder: Path) -> dict[str, Any]:
    executable = shutil.which("skillspector")
    if not executable:
        raise HTTPException(status_code=503, detail="skillspector is not installed")
    try:
        result = subprocess.run(
            [executable, "scan", str(folder), "--no-llm", "--format", "json"],
            capture_output=True, text=True, timeout=SCAN_TIMEOUT, cwd=folder,
            env={**os.environ, "HOME": "/tmp", "NO_COLOR": "1"},
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="scanner timed out") from exc
    stdout = (result.stdout or "").strip()
    start = stdout.find("{")
    if start < 0:
        detail = (result.stderr or stdout or "scanner produced no report")[-500:]
        raise HTTPException(status_code=502, detail=detail)
    try:
        report, _ = json.JSONDecoder().raw_decode(stdout[start:])
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="scanner returned invalid JSON") from exc
    if not isinstance(report, dict):
        raise HTTPException(status_code=502, detail="scanner returned an unexpected report")
    return _parse(report)


@app.get("/healthz")
def healthz():
    if not SCANNER_TOKEN or not shutil.which("skillspector"):
        return JSONResponse(
            {"ok": False, "engine": "skillspector", "scanner_version": SCANNER_VERSION},
            status_code=503)
    return {"ok": True, "engine": "skillspector", "scanner_version": SCANNER_VERSION,
            "ruleset": "static", "llm": False}


@app.post("/scan")
def scan(archive: UploadFile = File(...),
         x_scanner_token: str | None = Header(default=None)):
    if not _authorized(x_scanner_token):
        raise HTTPException(status_code=401, detail="unauthorized")
    data = archive.file.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail="archive is too large")
    with tempfile.TemporaryDirectory(prefix="skill-") as temp:
        root = Path(temp)
        _safe_extract(data, root)
        target = _root(root)
        if not (target / "SKILL.md").is_file():
            raise HTTPException(status_code=400, detail="archive has no SKILL.md")
        return _run_scanner(target)
