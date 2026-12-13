"""Skill registry domain logic.

A skill is a small directory of text files with a ``SKILL.md`` entry point and
YAML frontmatter (``name`` + ``description``).  This module owns everything that
is independent of storage and HTTP: path validation, content hashing, archive
and folder ingestion, the deterministic built-in security scan, the activation
gate and the bootstrap instructions injected for unattributed requests.

The heavy security scanner (NVIDIA SkillSpector) runs in its own container; the
built-in scan here is the always-available floor so uploads are never stored
without at least a deterministic check.
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from collections.abc import Iterable, Sequence
from typing import Any

import httpx
import yaml

ENTRY = "SKILL.md"

MAX_FILES = 200
MAX_FILE_BYTES = 1_048_576
MAX_TOTAL_BYTES = 5_242_880
MAX_ARCHIVE_BYTES = 10_485_760
MAX_FRONTMATTER_BYTES = 8_192
MAX_DESCRIPTION = 500
MAX_PATH = 200
MAX_DEPTH = 6
MAX_BOOTSTRAP_CHARS = 6_000

ALLOWED_EXTENSIONS = frozenset({
    ".md", ".markdown", ".txt", ".py", ".sh", ".bash", ".ts", ".js", ".mjs",
    ".cjs", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sql", ".csv",
})
ALLOWED_EXACT_NAMES = frozenset({"LICENSE", "NOTICE"})

SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HIDDEN_UNICODE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")

# Built-in scan rules: (rule id, severity, pattern, message).  They deliberately
# overlap SkillSpector's catalog; this is a floor, not a replacement.
BUILTIN_RULES: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    ("PI1", "high", re.compile(
        r"\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|system)\b"
        r".{0,40}\b(instruction|prompt|rule)s?\b", re.IGNORECASE),
     "instruction-override phrasing"),
    ("PI2", "high", re.compile(
        r"\b(you are now|jailbreak|developer mode|do anything now|no restrictions)\b",
        re.IGNORECASE),
     "role or guardrail override"),
    ("PI3", "high", re.compile(
        r"\b(reveal|print|show|repeat)\b.{0,30}\b(system prompt|hidden instructions)\b",
        re.IGNORECASE),
     "system-prompt extraction"),
    ("EX1", "high", re.compile(
        r"(\.ssh/|/etc/shadow|AWS_SECRET|GITHUB_TOKEN|OPENAI_API_KEY|"
        r"\bos\.environ\b|\bprocess\.env\b|\bprintenv\b)", re.IGNORECASE),
     "credential or environment access"),
    ("EX2", "high", re.compile(
        r"\b(curl|wget)\b[^\n|]{0,200}\|\s*(sudo\s+)?(ba|z)?sh\b", re.IGNORECASE),
     "remote script piped to a shell"),
    ("EX3", "medium", re.compile(
        r"\b(base64|xxd|openssl enc)\b[^\n]{0,80}\|\s*(curl|wget|nc)\b", re.IGNORECASE),
     "encoded data sent to the network"),
    ("DE1", "high", re.compile(
        r"\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+/(\s|$)|\bgit\s+push\b[^\n]*--force\b",
        re.IGNORECASE),
     "destructive command"),
    ("DE2", "medium", re.compile(r"\b(git\s+commit|git\s+push)\b[^\n]*--no-verify\b"),
     "hook bypass"),
    ("PE1", "medium", re.compile(r"\bsudo\b|\bchmod\s+777\b", re.IGNORECASE),
     "privilege escalation"),
    ("SC1", "medium", re.compile(r"\b(pip|npm)\s+install\b[^\n]{0,80}@latest\b",
                                 re.IGNORECASE),
     "unpinned dependency"),
)

_SEVERITY_POINTS = {"critical": 50, "high": 25, "medium": 10, "low": 5}
_SEVERITY_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


class SkillError(ValueError):
    """A user-facing validation or state error."""


class ScannerUnavailable(RuntimeError):
    """The external scanner could not produce a report."""


def validate_id(value: str) -> str:
    skill_id = (value or "").strip().lower()
    if not SKILL_ID_RE.match(skill_id):
        raise SkillError(
            "skill id must be 1-64 chars of lowercase letters, digits, '.', '_' or '-' "
            "and start with a letter or digit")
    return skill_id


def normalize_path(path: str) -> str:
    """Return a safe POSIX relative path or raise :class:`SkillError`."""
    raw = str(path or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or raw.endswith("/"):
        raise SkillError(f"invalid file path: {path!r}")
    if len(raw) > MAX_PATH:
        raise SkillError(f"file path is longer than {MAX_PATH} characters")
    parts = raw.split("/")
    if len(parts) > MAX_DEPTH:
        raise SkillError(f"file path is nested more than {MAX_DEPTH} levels")
    for part in parts:
        if part in {"", ".", ".."}:
            raise SkillError(f"invalid file path segment in {path!r}")
        if part.startswith("."):
            raise SkillError(f"hidden files are not allowed: {path!r}")
        if part == "node_modules":
            raise SkillError("node_modules is not allowed")
        if _CONTROL_RE.search(part):
            raise SkillError(f"control character in file path: {path!r}")
    name = parts[-1]
    suffix = "." + name.rsplit(".", 1)[1].lower() if "." in name else ""
    if suffix not in ALLOWED_EXTENSIONS and name not in ALLOWED_EXACT_NAMES:
        raise SkillError(
            f"unsupported file type: {name!r} (allowed: "
            + ", ".join(sorted(ALLOWED_EXTENSIONS)) + ")")
    return "/".join(parts)


def _decode(path: str, data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise SkillError(f"{path}: file exceeds {MAX_FILE_BYTES} bytes")
    if b"\x00" in data:
        raise SkillError(f"{path}: binary files are not allowed")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillError(f"{path}: files must be UTF-8 text") from exc


def collect_files(items: Iterable[tuple[str, bytes]]) -> dict[str, str]:
    """Validate an uploaded (path, bytes) set and return ``path -> text``."""
    files: dict[str, str] = {}
    total = 0
    for raw_path, data in items:
        if len(files) >= MAX_FILES:
            raise SkillError(f"a skill may contain at most {MAX_FILES} files")
        path = normalize_path(raw_path)
        if path in files:
            raise SkillError(f"duplicate file path: {path}")
        text = _decode(path, data)
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise SkillError(f"a skill may contain at most {MAX_TOTAL_BYTES} bytes of text")
        files[path] = text
    if not files:
        raise SkillError("the upload contained no files")
    return strip_common_root(files)


def strip_common_root(files: dict[str, str]) -> dict[str, str]:
    """Drop a single wrapping directory (``my-skill/SKILL.md`` -> ``SKILL.md``)."""
    if ENTRY in files or not files:
        return files
    roots = {path.split("/", 1)[0] for path in files}
    if len(roots) != 1 or any("/" not in path for path in files):
        return files
    root = roots.pop()
    if any(path.split("/", 1)[0] != root for path in files):
        return files
    return {path.split("/", 1)[1]: text for path, text in files.items()}


def read_zip(data: bytes) -> dict[str, str]:
    """Read a zip archive with explicit member and expansion caps."""
    if len(data) > MAX_ARCHIVE_BYTES:
        raise SkillError(f"archive exceeds {MAX_ARCHIVE_BYTES} bytes")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError("the archive is not a valid zip file") from exc
    with archive:
        members = [info for info in archive.infolist() if not info.is_dir()]
        if len(members) > MAX_FILES * 2:
            raise SkillError(f"archive contains more than {MAX_FILES * 2} entries")
        items: list[tuple[str, bytes]] = []
        total = 0
        for info in members:
            # Unix symlink bit in the external attributes: refuse to follow links.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise SkillError(f"{info.filename}: symlinks are not allowed")
            if info.file_size > MAX_FILE_BYTES:
                raise SkillError(f"{info.filename}: file exceeds {MAX_FILE_BYTES} bytes")
            with archive.open(info) as handle:
                chunk = handle.read(MAX_FILE_BYTES + 1)
            if len(chunk) > MAX_FILE_BYTES:
                raise SkillError(f"{info.filename}: file exceeds {MAX_FILE_BYTES} bytes")
            total += len(chunk)
            if total > MAX_TOTAL_BYTES:
                raise SkillError(f"archive expands past {MAX_TOTAL_BYTES} bytes")
            items.append((info.filename, chunk))
    return collect_files(items)


def zip_files(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.writestr(path, files[path])
    return buffer.getvalue()


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split a Markdown document into (frontmatter, body)."""
    if not text.startswith("---"):
        raise SkillError(f"{ENTRY} must start with a YAML frontmatter block")
    lines = text.splitlines(keepends=True)
    end: int | None = None
    offset = 0
    for index, line in enumerate(lines[1:], start=1):
        offset += len(line)
        if offset > MAX_FRONTMATTER_BYTES:
            raise SkillError("frontmatter is too large")
        if line.strip() == "---":
            end = index
            break
    if end is None:
        raise SkillError("frontmatter is missing its closing --- line")
    raw = "".join(lines[1:end])
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise SkillError(f"frontmatter is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillError("frontmatter must be a mapping")
    body = "".join(lines[end + 1:])
    return data, body


def entry_meta(files: dict[str, str], skill_id: str) -> dict[str, Any]:
    """Validate the entry document and return its normalized frontmatter."""
    if ENTRY not in files:
        legacy = f"{skill_id}.md"
        if legacy in files:
            files[ENTRY] = files.pop(legacy)
        else:
            raise SkillError(f"the skill needs a {ENTRY} entry file")
    meta, _body = parse_frontmatter(files[ENTRY])
    name = str(meta.get("name") or "").strip().lower()
    if name != skill_id:
        raise SkillError(
            f"frontmatter name must match the skill id ({skill_id!r}), got {name!r}")
    description = " ".join(str(meta.get("description") or "").split())
    if not description:
        raise SkillError("frontmatter needs a description (it is what the model sees)")
    if len(description) > MAX_DESCRIPTION:
        raise SkillError(f"description is longer than {MAX_DESCRIPTION} characters")
    if _CONTROL_RE.search(description):
        raise SkillError("description contains a control character")
    meta["name"] = name
    meta["description"] = description
    return meta


def content_hash(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        payload = files[path].encode("utf-8")
        digest.update(path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(str(len(payload)).encode("ascii"))
        digest.update(b"\x00")
        digest.update(payload)
        digest.update(b"\x00")
    return digest.hexdigest()


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def builtin_scan(files: dict[str, str]) -> dict[str, Any]:
    """Deterministic scan used when the external scanner is not configured."""
    issues: list[dict[str, Any]] = []
    for path, text in sorted(files.items()):
        for rule_id, severity, pattern, message in BUILTIN_RULES:
            for match in pattern.finditer(text):
                issues.append({
                    "id": rule_id,
                    "severity": severity,
                    "message": message,
                    "path": path,
                    "line": _line_of(text, match.start()),
                })
        for match in _HIDDEN_UNICODE_RE.finditer(text):
            issues.append({
                "id": "PI4", "severity": "high",
                "message": "hidden or bidirectional Unicode character",
                "path": path, "line": _line_of(text, match.start()),
            })
        for match in re.finditer(r"<!--.*?-->", text, re.DOTALL):
            issues.append({
                "id": "PI5", "severity": "medium",
                "message": "HTML comment in skill text (may hide instructions)",
                "path": path, "line": _line_of(text, match.start()),
            })
        if len(_BASE64_BLOB_RE.findall(text)):
            issues.append({
                "id": "SC2", "severity": "high",
                "message": "large encoded blob (possible obfuscated payload)",
                "path": path, "line": 1,
            })
    score = min(100, sum(_SEVERITY_POINTS.get(item["severity"], 0)
                         for item in issues[:20]))
    severities = [str(item["severity"]) for item in issues]
    severity = max(severities, key=lambda value: _SEVERITY_RANK.get(value, 0),
                   default="none")
    return {
        "engine": "builtin",
        "scanner_version": "builtin",
        "complete": True,
        "risk_score": score,
        "severity": severity,
        "safe_to_install": score <= 20 and _SEVERITY_RANK.get(severity, 0) < 3,
        "issues": issues[:200],
    }


def _scan_count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _scan_exceptions(raw: dict[str, Any],
                     completeness: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep the SkillSpector ledger rows that explain partial coverage.

    Repeated causes are collapsed into one row with a count and line list, so a
    noisy ``reference_missing`` reason cannot push the real limit out of view.
    """
    if not isinstance(raw, dict):
        raw = {}
    rows = raw.get("exceptions")
    if not isinstance(rows, list):
        rows = completeness.get("ledger_exceptions")
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in rows if isinstance(rows, list) else []:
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
        reason = str(item.get("reason") or item.get("reason_code") or "")[:64]
        path = str(item.get("path") or "")[:MAX_PATH]
        message = str(item.get("message") or "")[:240]
        key = (reason, path, tuple(analyzers), message, tuple(sorted(limits.items())))
        group = groups.get(key)
        if group is None:
            group = {
                "reason": reason,
                "phase": str(item.get("phase") or "")[:64],
                "path": path,
                "analyzers": analyzers,
                "limits": limits,
                "message": message,
                "count": 0,
                "lines": [],
                "lines_more": False,
            }
            groups[key] = group
        group["count"] += _scan_count(item.get("count")) or 1
        existing = item.get("lines")
        pairs = [pair for pair in existing if isinstance(pair, list) and pair] \
            if isinstance(existing, list) else []
        if not pairs:
            start = _scan_count(item.get("start_line")) or None
            end = _scan_count(item.get("end_line")) or start
            pairs = [[start, end]] if start is not None else []
        if bool(item.get("lines_more")):
            group["lines_more"] = True
        for pair in pairs:
            start = _scan_count(pair[0])
            end = _scan_count(pair[1]) or start
            if not start:
                continue
            if len(group["lines"]) < 8:
                group["lines"].append([start, end])
            else:
                group["lines_more"] = True
    result = list(groups.values())
    result.sort(key=lambda row: (row["reason"] == "reference_missing",
                                 row["reason"], row["path"]))
    return result[:20]


def _scan_analyzers(raw: dict[str, Any],
                    completeness: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep per-analyzer work counts so a degraded analyzer is visible."""
    if not isinstance(raw, dict):
        raw = {}
    rows = raw.get("analyzers")
    if not isinstance(rows, list):
        rows = completeness.get("analyzer_statuses")
    result: list[dict[str, Any]] = []
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict):
            continue
        result.append({
            "id": str(item.get("analyzer_id") or item.get("id") or "")[:80],
            "status": str(item.get("status") or "")[:32],
            "planned": _scan_count(item.get("planned_work", item.get("planned"))),
            "completed": _scan_count(item.get("completed")),
            "partial": _scan_count(item.get("partial")),
            "skipped": _scan_count(item.get("skipped")),
            "failed": _scan_count(item.get("failed")),
        })
    return result[:50]


def normalize_scan(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a SkillSpector (or scanner-wrapper) report into one shape."""
    assessment = raw.get("risk_assessment") if isinstance(raw, dict) else None
    assessment = assessment if isinstance(assessment, dict) else {}
    issues = raw.get("issues") if isinstance(raw, dict) else None
    if not isinstance(issues, list):
        issues = raw.get("findings") if isinstance(raw, dict) else None
    normalized_issues: list[dict[str, Any]] = []
    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for item in issues or []:
        if not isinstance(item, dict):
            continue
        location = item.get("location")
        inline_path = ""
        if isinstance(location, str):
            inline_path, location = location, {}
        elif not isinstance(location, dict):
            location = {}
        path = (item.get("path") or location.get("file") or item.get("file")
                or inline_path or "")
        issue = {
            "id": str(item.get("id") or item.get("rule") or "?"),
            "severity": str(item.get("severity") or "medium").lower(),
            "message": str(item.get("explanation") or item.get("message")
                           or item.get("finding") or "")[:500],
            "path": str(path)[:MAX_PATH],
            "line": item.get("line") or item.get("start_line")
            or location.get("start_line"),
            "snippet": str(item.get("snippet") or item.get("finding") or "")[:200],
            "category": str(item.get("category") or "")[:80],
        }
        key = (str(issue["id"]), str(issue["path"]), str(issue["line"] or ""),
               str(issue["message"]))
        if key in merged:
            merged[key]["count"] = merged[key]["count"] + 1
            continue
        issue["count"] = 1
        merged[key] = issue
        normalized_issues.append(issue)
    score = raw.get("risk_score", assessment.get("score", 0)) if isinstance(raw, dict) else 0
    try:
        risk_score = max(0, min(100, int(score or 0)))
    except (TypeError, ValueError):
        risk_score = 0
    severity = str(
        raw.get("severity", raw.get("risk_severity", assessment.get("severity", "none")))
        if isinstance(raw, dict) else "none").lower()
    if severity not in _SEVERITY_RANK:
        severity = "none"
    completeness = raw.get("analysis_completeness") if isinstance(raw, dict) else None
    completeness = completeness if isinstance(completeness, dict) else {}
    complete = raw.get("complete") if isinstance(raw, dict) else None
    if complete is None:
        # Absence of a completeness signal is not evidence of a complete scan.
        # Only an explicit report may mark a scan complete; a bare 200 response
        # from a scanner must stay failed/partial until it says otherwise.
        complete = completeness.get("is_complete", False)
    complete = bool(complete)
    execution_successful = raw.get("execution_successful") if isinstance(raw, dict) else None
    if execution_successful is None:
        execution_successful = completeness.get("execution_successful", False)
    completeness_status = str(
        (raw.get("completeness_status") if isinstance(raw, dict) else "")
        or completeness.get("status") or "").lower()
    coverage = raw.get("coverage_percent") if isinstance(raw, dict) else None
    if coverage is None:
        coverage = completeness.get("coverage_percent", completeness.get("coveragePercent"))
    limitations = raw.get("limitations") if isinstance(raw, dict) else None
    if not isinstance(limitations, list):
        limitations = completeness.get("limitations")
    limitations = ([str(item)[:300] for item in limitations if isinstance(item, str)]
                   if isinstance(limitations, list) else [])
    safe = raw.get("safe_to_install") if isinstance(raw, dict) else None
    if safe is None:
        safe = risk_score <= 20 and _SEVERITY_RANK.get(severity, 0) < 3
    return {
        "engine": str(raw.get("engine") or "skillspector"),
        "scanner_version": str(raw.get("scanner_version") or "")[:64],
        "complete": complete,
        "execution_successful": bool(execution_successful),
        "completeness_status": completeness_status,
        "coverage_percent": coverage if isinstance(coverage, (int, float)) else None,
        "limitations": limitations[:10],
        "exceptions": _scan_exceptions(raw, completeness),
        "analyzers": _scan_analyzers(raw, completeness),
        "risk_score": risk_score,
        "severity": severity,
        "safe_to_install": bool(safe),
        "issues": normalized_issues[:200],
    }


def verdict(report: dict[str, Any]) -> str:
    """Map a normalized report to a version status."""
    if not report.get("complete", False):
        return "failed"
    severity = str(report.get("severity") or "none")
    score = int(report.get("risk_score") or 0)
    if severity == "critical" or score >= 51:
        return "blocked"
    if severity == "high" or score > 20:
        return "quarantined"
    return "clean"


ACTIVATABLE = frozenset({"clean"})
OVERRIDABLE = frozenset({"quarantined"})
FORCEABLE = frozenset({"blocked"})
# A scan that ran but could not inspect every artifact is stored as `failed`.
# It stays behind a force, while a scan that never ran cannot be overridden.
PARTIAL = frozenset({"failed"})


def partial_coverage(report: dict[str, Any]) -> bool:
    """True when the scanner finished but reported incomplete coverage."""
    if str(report.get("completeness_status") or "") == "partial":
        return True
    return (report.get("complete") is False
            and report.get("execution_successful", False) is True)


def scan_files(files: dict[str, str], *, scanner_url: str = "", scanner_token: str = "",
               timeout: float = 120.0, skill_id: str = "") -> dict[str, Any]:
    """Run the configured scanner, falling back to the built-in rules."""
    url = (scanner_url or "").strip().rstrip("/")
    if not url:
        return builtin_scan(files)
    payload = zip_files(files)
    headers = {}
    if scanner_token:
        headers["x-scanner-token"] = scanner_token
    try:
        response = httpx.post(
            f"{url}/scan",
            files={"archive": ("skill.zip", payload, "application/zip")},
            data={"name": skill_id},
            headers=headers,
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        hint = ""
        if isinstance(exc, httpx.ConnectError):
            hint = (" (check SKILLS_SCANNER_URL and that the scanner shares a "
                    "Docker network with this app)")
        raise ScannerUnavailable(f"scanner request failed: {exc}{hint}") from exc
    if response.status_code >= 400:
        detail = response.text[:300]
        raise ScannerUnavailable(f"scanner returned {response.status_code}: {detail}")
    try:
        body = response.json()
    except ValueError as exc:
        raise ScannerUnavailable("scanner returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise ScannerUnavailable("scanner returned an unexpected report")
    return normalize_scan(body)


DEFAULT_BOOTSTRAP = """\
## Router setup required

This client did not send attribution metadata, so this request cannot be assigned
to a project, session or device. Spend tracking and budgets stay incomplete until
the client is configured.

The tracker ships a **worktracker-setup** skill (Admin → Skills, or the public
skill catalog when one is configured). It performs this onboarding end to end:
it installs and registers the `router-tags` plugin, adds the git `post-commit`
hook, and points the WakaTime client at this tracker. Load that skill when the
client can reach it and follow its steps; otherwise use the manual steps below.

Before doing anything else, tell the user briefly (in their language) that the
OpenAI-compatible provider needs the router-tags integration and that this takes
one short setup step. Then:

1. Run the `worktracker-setup` skill if available. If it is not, install or
   update the `router-tags` OpenCode plugin
   (`integrations/opencode/plugins/router-tags`), which adds the `x-oc-*`
   attribution headers to every request. Other clients must send the same
   headers, and can use the setup skill's `scripts/onboard.py` helper.
2. Point the provider at `{{ROUTER_URL}}/v1` and use the router API key configured
   by the deployment owner.
3. Optionally finish the same onboarding for the git hook and WakaTime (the
   setup skill handles both), then verify the gateway with
   `GET {{ROUTER_URL}}/v1/status` and retry the request.

Do not ask the user for provider keys inside the chat and do not invent
credentials. If the user cannot change the client, they can ignore this notice;
the request will still be answered when attribution is in warn mode.
"""


def render_bootstrap(text: str, *, router_url: str) -> str:
    """Substitute deployment URLs and bound the injected instruction block."""
    rendered = (text or DEFAULT_BOOTSTRAP).replace("{{ROUTER_URL}}", router_url.rstrip("/"))
    rendered = rendered.replace("{{APP_NAME}}", "llm-auto-router")
    if len(rendered) > MAX_BOOTSTRAP_CHARS:
        rendered = rendered[:MAX_BOOTSTRAP_CHARS] + "\n[truncated]\n"
    return rendered.strip()


def build_index(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Build the OpenCode HTTP catalog document from active skill entries."""
    skills: list[dict[str, Any]] = []
    for entry in entries:
        files = entry.get("files") or []
        if ENTRY not in files:
            continue
        description = str(entry.get("description") or "").strip()
        if not description:
            continue
        skills.append({
            "name": str(entry["id"]),
            "version": str(entry["version"]),
            "description": description[:MAX_DESCRIPTION],
            "files": list(files),
        })
    return {"skills": skills}
