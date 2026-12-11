"""Extra coverage for skill validation, the scanner wrapper and API edges."""
from __future__ import annotations

import importlib.util
import io
import pathlib
import zipfile

import pytest

from worktracker import skills

CLEAN = """\
---
name: demo-skill
description: A small demo skill.
---
Follow the project conventions.
"""


# ------------------------------------------------------------------ pure logic
def test_normalize_path_rejects_unsupported_and_deep_paths():
    with pytest.raises(skills.SkillError, match="unsupported file type"):
        skills.normalize_path("run.exe")
    with pytest.raises(skills.SkillError, match="nested more than"):
        skills.normalize_path("/".join(["a"] * 7) + "/x.md")
    with pytest.raises(skills.SkillError, match="longer than"):
        skills.normalize_path("a" * 201)


def test_collect_files_caps_duplicates_and_empty():
    with pytest.raises(skills.SkillError, match="no files"):
        skills.collect_files([])
    with pytest.raises(skills.SkillError, match="duplicate"):
        skills.collect_files([("a.md", b"x"), ("a.md", b"y")])
    with pytest.raises(skills.SkillError, match="file exceeds"):
        skills.collect_files([("a.md", b"x" * (skills.MAX_FILE_BYTES + 1))])
    with pytest.raises(skills.SkillError, match="bytes of text"):
        skills.collect_files(
            [(f"f{index}.md", b"x" * skills.MAX_FILE_BYTES) for index in range(6)])


def test_entry_meta_accepts_legacy_entry_name():
    files = {"demo-skill.md": CLEAN}
    meta = skills.entry_meta(files, "demo-skill")
    assert meta["name"] == "demo-skill"
    assert "SKILL.md" in files and "demo-skill.md" not in files


def test_parse_frontmatter_requires_and_reads_yaml():
    with pytest.raises(skills.SkillError, match="frontmatter"):
        skills.parse_frontmatter("no frontmatter here\n")
    meta, body = skills.parse_frontmatter("---\nname: x\n---\nbody")
    assert meta["name"] == "x" and body == "body"


def test_builtin_scan_flags_hidden_unicode_and_comments():
    report = skills.builtin_scan({"SKILL.md": CLEAN + "\u200b\n<!-- note -->\n"})
    codes = {issue["id"] for issue in report["issues"]}
    assert "PI4" in codes and "PI5" in codes


def test_scan_files_builtin_and_unreachable_scanner():
    assert skills.scan_files({"SKILL.md": CLEAN})["engine"] == "builtin"
    with pytest.raises(skills.ScannerUnavailable):
        skills.scan_files({"SKILL.md": CLEAN},
                          scanner_url="http://127.0.0.1:1", timeout=1)


def test_render_bootstrap_truncates_and_defaults():
    assert "Router setup required" in skills.render_bootstrap("", router_url="https://r")
    long_text = "x" * (skills.MAX_BOOTSTRAP_CHARS + 100)
    rendered = skills.render_bootstrap(long_text, router_url="https://r")
    assert rendered.endswith("[truncated]")


def test_read_zip_caps_member_count_and_expansion():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(skills.MAX_FILES * 2 + 1):
            archive.writestr(f"f{index}.md", "x")
    with pytest.raises(skills.SkillError):
        skills.read_zip(buffer.getvalue())


# --------------------------------------------------------------- scanner app
def _load_scanner():
    path = pathlib.Path(__file__).resolve().parents[1] / "deploy" / "scanner" / "app.py"
    spec = importlib.util.spec_from_file_location("skill_scanner_app", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_scanner_parse_normalizes_assessment():
    scanner = _load_scanner()
    report = scanner._parse({
        "risk_assessment": {"score": 65, "severity": "high"},
        "findings": [{"rule_id": "EX1", "severity": "HIGH", "message": "leak",
                      "file": "SKILL.md", "start_line": 3}],
    })
    assert report["engine"] == "skillspector"
    assert report["risk_score"] == 65
    assert report["severity"] == "high"
    assert report["safe_to_install"] is False
    assert report["issues"][0]["id"] == "EX1"
    assert report["issues"][0]["path"] == "SKILL.md"


def test_scanner_parse_reads_nested_location_and_completeness():
    scanner = _load_scanner()
    report = scanner._parse({
        "risk_score": 100,
        "risk_severity": "high",
        "analysis_completeness": {"is_complete": True, "status": "complete"},
        "findings": [{
            "id": "PE3", "severity": "HIGH",
            "finding": "/etc/passwd", "explanation": "Reads a credential file",
            "location": {"file": "SKILL.md", "start_line": 12},
            "category": "credential_access",
        }],
    })
    issue = report["issues"][0]
    assert report["complete"] is True and report["severity"] == "high"
    assert issue["message"] == "Reads a credential file"
    assert issue["path"] == "SKILL.md" and issue["line"] == 12
    assert issue["snippet"] == "/etc/passwd"
    assert issue["category"] == "credential_access"


def test_scanner_parse_keeps_ledger_details():
    scanner = _load_scanner()
    report = scanner._parse({
        "execution_successful": True,
        "analysis_completeness": {
            "is_complete": False, "status": "partial", "coverage_percent": 77.3,
            "ledger_exceptions": [{
                "reason_code": "RUNTIME_LIMIT", "phase": "analysis",
                "path": "validate-findings.cjs",
                "analyzers": ["static_patterns_tool_misuse"],
                "limits": {"observed_seconds": 0.25, "limit_seconds": 0.25},
            }],
            "analyzer_statuses": [{
                "analyzer_id": "static_patterns_tool_misuse", "status": "degraded",
                "planned_work": 3, "completed": 2, "partial": 1,
                "skipped": 0, "failed": 0,
            }],
        },
    })
    assert report["completeness_status"] == "partial"
    assert report["exceptions"] == [{
        "reason": "RUNTIME_LIMIT", "phase": "analysis",
        "path": "validate-findings.cjs",
        "analyzers": ["static_patterns_tool_misuse"],
        "limits": {"observed_seconds": 0.25, "limit_seconds": 0.25},
        "message": "", "count": 1, "lines": [], "lines_more": False,
    }]
    assert report["analyzers"][0]["id"] == "static_patterns_tool_misuse"
    assert report["analyzers"][0]["status"] == "degraded"
    assert report["analyzers"][0]["partial"] == 1


def test_scanner_parse_collapses_repeated_reference_exceptions():
    scanner = _load_scanner()
    missing = {"outcome": "partial", "phase": "reference_resolution",
               "reason_code": "reference_missing",
               "message": "A local path-like reference does not match any artifact.",
               "path": "SKILL.md"}
    limit = {"outcome": "partial", "phase": "static", "reason_code": "static_parse_limit",
             "message": "A security-relevant expression could not be fully resolved.",
             "path": "validate-findings.cjs", "analyzers": ["static_patterns_tool_misuse"]}
    report = scanner._parse({
        "execution_successful": True,
        "analysis_completeness": {
            "is_complete": False, "status": "partial",
            "ledger_exceptions": [
                dict(missing, start_line=58, end_line=58),
                dict(missing, start_line=60, end_line=64),
                dict(missing, start_line=86, end_line=86),
                limit,
            ],
        },
    })
    rows = report["exceptions"]
    assert [row["reason"] for row in rows] == ["static_parse_limit", "reference_missing"]
    assert rows[1]["count"] == 3
    assert rows[1]["lines"] == [[58, 58], [60, 64], [86, 86]]
    assert rows[1]["message"].startswith("A local path-like reference")
    assert rows[0]["message"].startswith("A security-relevant expression")


def test_scanner_safe_extract_rejects_traversal(tmp_path):
    scanner = _load_scanner()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../escape.md", "x")
    with pytest.raises(scanner.HTTPException):
        scanner._safe_extract(buffer.getvalue(), tmp_path)


def test_scanner_extract_and_root(tmp_path):
    scanner = _load_scanner()
    payload = skills.zip_files({"demo/SKILL.md": CLEAN})
    scanner._safe_extract(payload, tmp_path)
    root = scanner._root(tmp_path)
    assert (root / "SKILL.md").is_file()
