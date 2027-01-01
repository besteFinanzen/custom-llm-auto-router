#!/usr/bin/env python3
"""Idempotent onboarding for llm-auto-router + Worktracker.

The script is deliberately standard-library only.  It detects a git project,
verifies the tracker/router, merges the OpenCode provider and attribution
plugin into the user's config without replacing unrelated settings, installs
the git post-commit hook through the bundled installer, and sends a zero-cost
presence event.

No token is ever written to an OpenCode config or printed.  A router key can
live in a mode-0600 file referenced as ``{file:...}`` or in an environment
variable referenced as ``{env:...}``.
"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

VERSION = "1.0.0"
USER_AGENT = f"llm-auto-router-setup/{VERSION}"
TIMEOUT = 12
MARKER = "# >>> worktracker hook >>>"
WAKATIME_PLUGIN = "opencode-wakatime"
WAKATIME_PINNED = "opencode-wakatime@1.4.0"
WAKATIME_DEFAULT_CONFIG = "~/.wakatime.cfg"
DEFAULT_MODEL_CONFIG: dict[str, Any] = {
    "name": "Auto Router (llm-auto-router)",
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": {"baseURL": "http://127.0.0.1:4141/v1"},
    "models": {
        "low": {
            "name": "Router Low (~free)",
            "limit": {"context": 200000, "output": 32000},
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
        },
        "medium": {
            "name": "Router Medium (<=$0.60/1M)",
            "limit": {"context": 131072, "output": 32000},
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
        },
        "high": {
            "name": "Router High (<=$5/1M)",
            "limit": {"context": 131072, "output": 32000},
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
        },
        "orchestrator": {
            "name": "Router Orchestrator (<=$5/1M, agentic)",
            "limit": {"context": 200000, "output": 32000},
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
        },
        "coder": {
            "name": "Router Coder (<=$2/1M)",
            "limit": {"context": 131072, "output": 32768},
            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
        },
    },
}


class SetupError(RuntimeError):
    """A user-actionable setup failure."""


# --------------------------------------------------------------------------- output
class Reporter:
    def __init__(self, json_mode: bool = False) -> None:
        self.json_mode = json_mode
        self.lines: list[str] = []

    def _write(self, text: str = "") -> None:
        stream = sys.stderr if self.json_mode else sys.stdout
        stream.write(text + "\n")
        stream.flush()

    def info(self, text: str = "") -> None:
        self.lines.append(text)
        self._write(text)

    def detail(self, text: str) -> None:
        self.info(f"  {text}")

    def warn(self, text: str) -> None:
        self.info(f"warning: {text}")

    def error(self, text: str) -> None:
        self.info(f"error: {text}")


def redact(text: str, secrets: Iterable[str]) -> str:
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "***")
    return result


# --------------------------------------------------------------------------- prompts
class Console:
    """Prompt on the controlling terminal when stdin is a pipe."""

    def __init__(self) -> None:
        self.stream = None
        try:
            self.stream = open("/dev/tty", "r+")  # noqa: SIM115 - closed by close()
        except OSError:
            self.stream = None

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()

    def _readline(self, label: str) -> str:
        stream = self.stream or sys.stdin
        if self.stream is None and not sys.stdin.isatty():
            raise SetupError("no interactive terminal; pass the value as a flag or use --no-prompt")
        stream.write(label)
        stream.flush()
        line = stream.readline()
        if line == "":
            raise SetupError("cancelled")
        return line.strip()

    def ask(self, label: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        return self._readline(f"{label}{suffix}: ") or default

    def secret(self, label: str) -> str:
        stream = self.stream or sys.stdin
        if self.stream is None and not sys.stdin.isatty():
            raise SetupError("no interactive terminal; pass the token as a flag or use --no-prompt")
        try:
            import getpass

            value = getpass.getpass(f"{label}: ", stream=stream)
        except (EOFError, KeyboardInterrupt) as exc:
            raise SetupError("cancelled") from exc
        return value.strip()

    def confirm(self, label: str, default: bool = False) -> bool:
        suffix = "[Y/n]" if default else "[y/N]"
        answer = self._readline(f"{label} {suffix} ").lower()
        if not answer:
            return default
        return answer in {"y", "yes"}


def prompt_value(args: argparse.Namespace, console: Console, label: str, default: str = "") -> str:
    if args.no_prompt:
        raise SetupError(f"{label} is required with --no-prompt")
    return console.ask(label, default)


def prompt_secret(args: argparse.Namespace, console: Console, label: str) -> str:
    if args.no_prompt:
        raise SetupError(f"{label} is required with --no-prompt")
    return console.secret(label)


def normalize_env_name(raw: str) -> str:
    value = raw.strip().strip("{}")
    if value.startswith("env:"):
        value = value[len("env:") :]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise SetupError("--api-key-env must be an environment variable name")
    return value


# --------------------------------------------------------------------------- JSONC parser
@dataclasses.dataclass
class Member:
    key: str
    key_start: int
    key_end: int
    value: Node


@dataclasses.dataclass
class Node:
    kind: str
    start: int
    end: int
    value: Any = None
    members: list[Member] = dataclasses.field(default_factory=list)
    items: list[Node] = dataclasses.field(default_factory=list)


class JsoncParser:
    """Small JSONC parser that keeps source spans for surgical edits."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)

    def parse(self) -> Node:
        index = self._skip(0)
        node = self._value(index)
        index = self._skip(node.end)
        if index != self.n:
            raise SetupError(f"invalid JSONC at offset {index}")
        return node

    def _skip(self, index: int) -> int:
        text = self.text
        while index < self.n:
            char = text[index]
            if char in " \t\r\n\ufeff":
                index += 1
            elif text.startswith("//", index):
                newline = text.find("\n", index + 2)
                index = self.n if newline < 0 else newline + 1
            elif text.startswith("/*", index):
                end = text.find("*/", index + 2)
                if end < 0:
                    raise SetupError("unterminated JSONC block comment")
                index = end + 2
            else:
                break
        return index

    def _string(self, index: int) -> tuple[str, int]:
        text = self.text
        cursor = index + 1
        while cursor < self.n:
            char = text[cursor]
            if char == "\\":
                cursor += 2
            elif char == '"':
                raw = text[index : cursor + 1]
                try:
                    return json.loads(raw), cursor + 1
                except json.JSONDecodeError as exc:
                    raise SetupError(f"invalid JSON string at offset {index}") from exc
            elif char == "\n":
                raise SetupError(f"newline in JSON string at offset {index}")
            else:
                cursor += 1
        raise SetupError(f"unterminated JSON string at offset {index}")

    def _value(self, index: int) -> Node:
        index = self._skip(index)
        if index >= self.n:
            raise SetupError("unexpected end of JSONC")
        char = self.text[index]
        if char == "{":
            return self._object(index)
        if char == "[":
            return self._array(index)
        if char == '"':
            value, end = self._string(index)
            return Node("string", index, end, value=value)
        match = re.match(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", self.text[index:])
        if match:
            return Node("number", index, index + len(match.group(0)), value=match.group(0))
        for literal in ("true", "false", "null"):
            if self.text.startswith(literal, index):
                return Node("literal", index, index + len(literal), value=literal)
        raise SetupError(f"invalid JSONC value at offset {index}")

    def _object(self, index: int) -> Node:
        start = index
        index = self._skip(index + 1)
        members: list[Member] = []
        if index < self.n and self.text[index] == "}":
            return Node("object", start, index + 1, members=members)
        while True:
            index = self._skip(index)
            if index >= self.n or self.text[index] != '"':
                raise SetupError(f"expected object key at offset {index}")
            key_start = index
            key, key_end = self._string(index)
            index = self._skip(key_end)
            if index >= self.n or self.text[index] != ":":
                raise SetupError(f"expected ':' after object key at offset {index}")
            index = self._skip(index + 1)
            value = self._value(index)
            members.append(Member(key, key_start, key_end, value))
            index = self._skip(value.end)
            if index >= self.n:
                raise SetupError("unterminated JSON object")
            if self.text[index] == ",":
                index = self._skip(index + 1)
                if index < self.n and self.text[index] == "}":
                    return Node("object", start, index + 1, members=members)
                continue
            if self.text[index] == "}":
                return Node("object", start, index + 1, members=members)
            raise SetupError(f"expected ',' or '}}' at offset {index}")

    def _array(self, index: int) -> Node:
        start = index
        index = self._skip(index + 1)
        items: list[Node] = []
        if index < self.n and self.text[index] == "]":
            return Node("array", start, index + 1, items=items)
        while True:
            item = self._value(index)
            items.append(item)
            index = self._skip(item.end)
            if index >= self.n:
                raise SetupError("unterminated JSON array")
            if self.text[index] == ",":
                index = self._skip(index + 1)
                if index < self.n and self.text[index] == "]":
                    return Node("array", start, index + 1, items=items)
                continue
            if self.text[index] == "]":
                return Node("array", start, index + 1, items=items)
            raise SetupError(f"expected ',' or ']' at offset {index}")


def to_python(node: Node) -> Any:
    if node.kind == "object":
        result: dict[str, Any] = {}
        for member in node.members:
            if member.key in result:
                raise SetupError(f"duplicate JSON key {member.key!r}")
            result[member.key] = to_python(member.value)
        return result
    if node.kind == "array":
        return [to_python(item) for item in node.items]
    if node.kind == "string":
        return node.value
    if node.kind == "number":
        return json.loads(node.value)
    if node.kind == "literal":
        return json.loads(node.value)
    raise SetupError(f"unknown JSON node kind {node.kind}")


def find_member(node: Node, key: str) -> Member | None:
    if node.kind != "object":
        return None
    found = [member for member in node.members if member.key == key]
    if len(found) > 1:
        raise SetupError(f"duplicate JSON key {key!r}")
    return found[0] if found else None


def parse_jsonc(text: str) -> Node:
    return JsoncParser(text).parse()


def line_indent(text: str, index: int) -> str:
    start = text.rfind("\n", 0, index) + 1
    match = re.match(r"[ \t]*", text[start:index])
    return match.group(0) if match else ""


def render_value(value: Any, indent: str) -> str:
    raw = json.dumps(value, indent=2, ensure_ascii=False)
    return raw.replace("\n", "\n" + indent)


def _skip_ws_comments(text: str, index: int) -> int:
    return JsoncParser(text)._skip(index)


def insert_member(text: str, node: Node, key: str, value: Any) -> str:
    if node.kind != "object":
        raise SetupError("cannot insert a member into a non-object")
    close = node.end - 1
    if node.members:
        last = node.members[-1]
        after = _skip_ws_comments(text, last.value.end)
        has_comma = after < close and text[after] == ","
        if not has_comma:
            text = text[: last.value.end] + "," + text[last.value.end :]
            close += 1
        indent = line_indent(text, node.members[0].key_start)
        outdent = line_indent(text, node.start)
        insertion = "\n" + indent + json.dumps(key) + ": " + render_value(value, indent) + "\n" + outdent
        return text[:close] + insertion + text[close:]
    indent = line_indent(text, node.start) + "  "
    outdent = line_indent(text, node.start)
    insertion = "\n" + indent + json.dumps(key) + ": " + render_value(value, indent) + "\n" + outdent
    return text[:close] + insertion + text[close:]


def replace_node(text: str, node: Node, value: Any) -> str:
    indent = line_indent(text, node.start)
    return text[: node.start] + render_value(value, indent) + text[node.end :]


def append_array(text: str, node: Node, value: Any) -> str:
    if node.kind != "array":
        raise SetupError("cannot append to a non-array")
    close = node.end - 1
    if node.items:
        last = node.items[-1]
        after = _skip_ws_comments(text, last.end)
        has_comma = after < close and text[after] == ","
        if not has_comma:
            text = text[: last.end] + "," + text[last.end :]
            close += 1
        indent = line_indent(text, node.items[0].start)
        outdent = line_indent(text, node.start)
        insertion = "\n" + indent + render_value(value, indent) + "\n" + outdent
        return text[:close] + insertion + text[close:]
    indent = line_indent(text, node.start) + "  "
    outdent = line_indent(text, node.start)
    insertion = "\n" + indent + render_value(value, indent) + "\n" + outdent
    return text[:close] + insertion + text[close:]


# --------------------------------------------------------------------------- config merge
def _merge_router(
    existing: Any,
    base_url: str,
    api_key: Any,
    defaults: Mapping[str, Any],
    include_models: bool = True,
) -> dict[str, Any]:
    if existing is None:
        result = copy.deepcopy(dict(defaults))
        if not include_models:
            result.pop("models", None)
    elif isinstance(existing, Mapping):
        result = copy.deepcopy(dict(existing))
    else:
        raise SetupError("providers.router must be a JSON object")
    result.setdefault("name", defaults.get("name"))
    result["package"] = defaults.get("package") or result.get("package")
    settings = result.get("settings")
    if not isinstance(settings, dict):
        settings = {}
    default_settings_value = defaults.get("settings")
    default_settings: Mapping[str, Any] = (
        default_settings_value if isinstance(default_settings_value, Mapping) else {}
    )
    for key, value in default_settings.items():
        if key not in {"baseURL", "apiKey"}:
            settings.setdefault(key, copy.deepcopy(value))
    settings["baseURL"] = base_url.rstrip("/") + "/v1"
    if api_key is None:
        settings.pop("apiKey", None)
    else:
        settings["apiKey"] = api_key
    result["settings"] = settings
    default_models_value = defaults.get("models")
    default_models: Mapping[str, Any] = (
        default_models_value if isinstance(default_models_value, Mapping) else {}
    )
    if include_models:
        models = result.get("models")
        if not isinstance(models, dict):
            models = {}
        for name, model in default_models.items():
            models.setdefault(name, copy.deepcopy(model))
        if models:
            result["models"] = models
        else:
            result.pop("models", None)
    else:
        # Switching to the dynamic plugin: drop the preset entries this script
        # wrote before, but keep any model the user customised or added.
        models = result.get("models")
        if isinstance(models, dict) and isinstance(default_models, Mapping):
            pruned = {
                name: model
                for name, model in models.items()
                if not (name in default_models and model == default_models[name])
            }
            if pruned:
                result["models"] = pruned
            else:
                result.pop("models", None)
    return result


def _plugin_package(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, Mapping):
        package = entry.get("package")
        return package if isinstance(package, str) and package else None
    return None


def _plugin_matches(entry: Any, entry_path: pathlib.Path, config_dir: pathlib.Path) -> bool:
    package = _plugin_package(entry)
    if not package:
        return False
    if package.startswith(("http://", "https://", "github:", "git+")):
        return False
    candidate = pathlib.Path(os.path.expanduser(package))
    if not candidate.is_absolute():
        candidate = config_dir / candidate
    try:
        if candidate.resolve() == entry_path.resolve():
            return True
    except OSError:
        pass
    return pathlib.Path(package.rstrip("/")).name == "router-tags"


def _plugin_entry_value(
    plugin_entry: str,
    plugin_options: Mapping[str, Any] | None,
    existing: Any = None,
) -> Any:
    """Return the config entry for the plugin.

    The dynamic provider needs ``baseURL`` (and ``apiKey``/``apiKeyEnv``) in the
    plugin options.  Older plugin sources are loaded as a plain string entry.
    """
    if plugin_options is None:
        return plugin_entry
    options: dict[str, Any] = {}
    if isinstance(existing, Mapping) and isinstance(existing.get("options"), Mapping):
        options.update(copy.deepcopy(dict(existing["options"])))
    # A literal key must not survive in a committed config, but {file:...} and
    # {env:...} references are non-secret and must survive re-runs: /v1/models
    # discovery reads options.apiKey, not providers.router.settings.apiKey.
    existing_key = options.get("apiKey")
    if not (isinstance(existing_key, str) and existing_key.startswith(("{file:", "{env:"))):
        options.pop("apiKey", None)
    options.update(copy.deepcopy(dict(plugin_options)))
    # An explicit apiKeyEnv must win over a previously stored apiKey reference,
    # because the plugin checks options.apiKey first.
    if "apiKeyEnv" in plugin_options and "apiKey" not in plugin_options:
        options.pop("apiKey", None)
    return {"package": plugin_entry, "options": options}


def _plugin_basename(entry: Any) -> str:
    package = _plugin_package(entry) or ""
    if package.startswith(("http://", "https://", "git+", "github:")):
        return ""
    return re.sub(r"@[^@/]+$", "", package.strip()).rstrip("/").split("/")[-1]


def has_wakatime_plugin(values: Sequence[Any]) -> bool:
    return any(_plugin_basename(value) == WAKATIME_PLUGIN for value in values)


def merge_wakatime_plugin(text: str) -> tuple[str, bool]:
    """Register the WakaTime OpenCode plugin, keeping existing plugin entries.

    OpenCode installs the pinned npm package on start; older hand-copied
    ``wakatime.js`` bundles are detected and left alone.
    """
    if not text.strip():
        text = '{\n  "$schema": "https://opencode.ai/config.json"\n}\n'
    root = parse_jsonc(text)
    if root.kind != "object":
        raise SetupError("OpenCode config root must be an object")
    key = "plugins"
    member = find_member(root, "plugins")
    if member is None:
        member = find_member(root, "plugin")
        key = "plugin"
    if member is None:
        return insert_member(text, root, "plugins", [WAKATIME_PINNED]), True
    if member.value.kind != "array":
        raise SetupError(f"OpenCode '{key}' setting must be an array")
    values = to_python(member.value)
    if has_wakatime_plugin(values):
        return text, False
    return append_array(text, member.value, WAKATIME_PINNED), True


def read_wakatime_settings(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    in_settings = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_settings = stripped == "[settings]"
            continue
        if in_settings and "=" in stripped and not stripped.startswith(("#", ";")):
            name, _, value = stripped.partition("=")
            values[name.strip().lower()] = value.strip()
    return values


def merge_wakatime_config(text: str, api_url: str, api_key: str) -> tuple[str, bool]:
    lines = text.splitlines()
    out: list[str] = []
    in_settings = False
    seen_section = False
    seen_key = False
    seen_url = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_settings and not seen_url:
                out.append(f"api_url = {api_url}")
                seen_url = True
            if in_settings and not seen_key:
                out.append(f"api_key = {api_key}")
                seen_key = True
            in_settings = stripped == "[settings]"
            seen_section = seen_section or in_settings
            out.append(line)
            continue
        if in_settings and "=" in stripped and not stripped.startswith(("#", ";")):
            name = stripped.partition("=")[0].strip().lower()
            if name == "api_key":
                line = f"api_key = {api_key}"
                seen_key = True
            elif name in {"api_url", "apiurl"}:
                line = f"api_url = {api_url}"
                seen_url = True
        out.append(line)
    if in_settings:
        if not seen_url:
            out.append(f"api_url = {api_url}")
        if not seen_key:
            out.append(f"api_key = {api_key}")
    elif not seen_section:
        out.extend(["", "[settings]", f"api_url = {api_url}", f"api_key = {api_key}"])
    merged = "\n".join(out).rstrip() + "\n"
    return merged, merged != text


def install_wakatime(reporter: Reporter, config: pathlib.Path, base_url: str,
                     token: str, wakatime_config: pathlib.Path,
                     *, dry_run: bool = False) -> dict[str, Any]:
    """Register the plugin and point wakatime-cli at the tracker.

    A ``~/.wakatime.cfg`` that already sends to another server (WakaTime cloud
    or a different tracker) is never redirected silently.
    """
    state: dict[str, str] = {}
    existing_text = read_text(config) if config.exists() else ""
    merged, changed = merge_wakatime_plugin(existing_text)
    if changed and not dry_run:
        backup = backup_config(config)
        mode = (0o600 if config.exists()
                and stat.S_IMODE(config.stat().st_mode) & 0o077 == 0 else 0o644)
        atomic_write(config, merged, mode)
        reporter.detail(
            f"wakatime: registered {WAKATIME_PINNED} in {config}"
            + (f" (backup {backup.name})" if backup else ""))
        state["plugin"] = "registered"
    elif changed:
        reporter.detail(f"wakatime: would register {WAKATIME_PINNED} in {config}")
        state["plugin"] = "would register"
    else:
        reporter.detail("wakatime: OpenCode plugin already registered")
        state["plugin"] = "already registered"

    api_url = base_url.rstrip("/") + "/api/v1"
    if not token:
        state["config"] = "manual"
        reporter.warn(
            "wakatime: no editor token; set api_key in ~/.wakatime.cfg manually")
        return state
    current_text = read_text(wakatime_config) if wakatime_config.exists() else ""
    current = read_wakatime_settings(current_text)
    remote = (current.get("api_url") or current.get("apiurl") or "").rstrip("/")
    if current.get("api_key") and remote != api_url:
        state["config"] = "kept (other server)"
        target = remote or "WakaTime cloud"
        reporter.warn(
            f"wakatime: {wakatime_config} already sends to {target}; leaving it unchanged. "
            f"To use this tracker, set api_url = {api_url} and a tracker token manually.")
        return state
    merged_config, changed_config = merge_wakatime_config(current_text, api_url, token)
    if not changed_config:
        reporter.detail(f"wakatime: {wakatime_config} is up to date")
        state["config"] = "up to date"
    elif dry_run:
        reporter.detail(f"wakatime: would write mode-0600 {wakatime_config}")
        state["config"] = "would write"
    else:
        write_private(wakatime_config, merged_config)
        reporter.detail(
            f"wakatime: wrote mode-0600 {wakatime_config} (api_url {api_url})")
        state["config"] = "written"
    return state


def merge_opencode_config(
    text: str,
    router: Mapping[str, Any],
    base_url: str,
    api_key: Any,
    plugin_entry: str,
    config_dir: pathlib.Path,
    token_value: str = "",
    *,
    include_provider: bool = True,
    include_plugin: bool = True,
    plugin_options: Mapping[str, Any] | None = None,
    include_fallback_models: bool = True,
) -> tuple[str, bool]:
    """Merge the provider and plugin entry, preserving all unrelated text.

    ``plugin_options`` is set only for the dynamic provider plugin; it must
    contain ``baseURL``.  ``include_fallback_models`` writes the preset model
    list when the plugin cannot register the live inventory.

    Returns ``(new_text, changed)``.  Existing comments outside the rewritten
    ``providers.router`` object survive.
    """
    original = text
    if not include_provider and not include_plugin:
        return text, False
    if not text.strip():
        text = '{\n  "$schema": "https://opencode.ai/config.json"\n}\n'
    root = parse_jsonc(text)
    if root.kind != "object":
        raise SetupError("OpenCode config root must be an object")

    entry_path = (
        (config_dir / plugin_entry).resolve()
        if not os.path.isabs(plugin_entry)
        else pathlib.Path(plugin_entry)
    )

    if include_provider:
        providers_member = find_member(root, "providers")
        if providers_member is None:
            new_router = _merge_router(None, base_url, api_key, router, include_fallback_models)
            text = insert_member(text, root, "providers", {"router": new_router})
        else:
            providers_node = providers_member.value
            if providers_node.kind != "object":
                raise SetupError("OpenCode 'providers' setting must be an object")
            router_member = find_member(providers_node, "router")
            if router_member is None:
                new_router = _merge_router(None, base_url, api_key, router, include_fallback_models)
                text = insert_member(text, providers_node, "router", new_router)
            else:
                existing = to_python(router_member.value)
                merged = _merge_router(existing, base_url, api_key, router, include_fallback_models)
                text = replace_node(text, router_member.value, merged)

    if include_plugin:
        root = parse_jsonc(text)
        plugins_member = find_member(root, "plugins")
        if plugins_member is None:
            desired = _plugin_entry_value(plugin_entry, plugin_options)
            text = insert_member(text, root, "plugins", [desired])
        else:
            plugins_node = plugins_member.value
            if plugins_node.kind != "array":
                raise SetupError("OpenCode 'plugins' setting must be an array")
            values = to_python(plugins_node)
            match_index = next(
                (
                    index
                    for index, value in enumerate(values)
                    if _plugin_matches(value, entry_path, config_dir)
                ),
                None,
            )
            if match_index is None:
                desired = _plugin_entry_value(plugin_entry, plugin_options)
                text = append_array(text, plugins_node, desired)
            else:
                existing = values[match_index]
                desired = _plugin_entry_value(plugin_entry, plugin_options, existing)
                if existing != desired:
                    text = replace_node(text, plugins_node.items[match_index], desired)

    # A literal token must never be newly written into the config.  Tokens that
    # already existed elsewhere are preserved, not blamed on this merge.
    if token_value and token_value in text and token_value not in original:
        raise SetupError("refusing to write a config containing a literal token")
    parse_jsonc(text)
    return text, text != original


# --------------------------------------------------------------------------- files
def read_text(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def atomic_write(path: pathlib.Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp = pathlib.Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def write_private(path: pathlib.Path, value: str) -> None:
    if path.is_symlink():
        raise SetupError(f"refusing to replace symlink {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp = pathlib.Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value.strip() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        os.chmod(path, 0o600)
    finally:
        if temp.exists():
            temp.unlink()


def read_private(path: pathlib.Path) -> str:
    if path.is_symlink():
        raise SetupError(f"refusing to read symlink {path}")
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise SetupError(f"cannot read {path}: {exc}") from exc
    return value


def backup_config(path: pathlib.Path) -> pathlib.Path | None:
    if not path.exists():
        return None
    backup = path.with_name(path.name + ".worktracker-backup")
    shutil.copy2(path, backup)
    os.chmod(backup, 0o600)
    return backup


# --------------------------------------------------------------------------- detection
def run_command(argv: Sequence[str], cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )


def find_repo(start: pathlib.Path) -> pathlib.Path | None:
    candidates = [start, *start.parents, pathlib.Path.cwd(), *pathlib.Path.cwd().parents]
    seen: set[pathlib.Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if (resolved / "integrations" / "opencode" / "plugins" / "router-tags" / "index.ts").is_file():
            return resolved
    return None


def git_value(root: pathlib.Path, *args: str) -> str:
    result = run_command(["git", *args], cwd=root)
    return result.stdout.strip() if result.returncode == 0 else ""


def normalize_remote(remote: str) -> str | None:
    if not remote:
        return None
    raw = remote.strip()
    host = ""
    path = ""
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path
    else:
        host_path = raw.split("@", 1)[-1]
        if ":" in host_path:
            host, _, path = host_path.partition(":")
            host = host.lower()
        else:
            path = host_path
    path = "/" + path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return f"{host}{path}" if host else path.strip("/")


def project_identity(root: pathlib.Path) -> dict[str, Any]:
    branch = git_value(root, "rev-parse", "--abbrev-ref", "HEAD")
    head = git_value(root, "rev-parse", "HEAD")
    remote = normalize_remote(git_value(root, "config", "--get", "remote.origin.url"))
    key = remote or f"path:{root}"
    return {
        "root": str(root),
        "is_git": bool(git_value(root, "rev-parse", "--git-dir")),
        "branch": branch if branch and branch != "HEAD" else None,
        "head": head or None,
        "remote": remote,
        "key": key,
        "git_dir": git_value(root, "rev-parse", "--absolute-git-dir") or str(root / ".git"),
    }


def detect_project(path: pathlib.Path) -> tuple[pathlib.Path, dict[str, Any]]:
    if not path.exists():
        raise SetupError(f"project path does not exist: {path}")
    top = git_value(path, "rev-parse", "--show-toplevel")
    root = pathlib.Path(top).resolve() if top else path.resolve()
    return root, project_identity(root)


def normalize_base_url(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise SetupError("server URL is required")
    if "://" not in value:
        host = value.split("/", 1)[0].split(":", 1)[0].lower()
        scheme = "http" if host in {"localhost", "127.0.0.1", "::1", "[::1]"} else "https"
        value = f"{scheme}://{value}"
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"}:
        raise SetupError("server URL must start with http:// or https://")
    if not parsed.netloc or parsed.username or parsed.password:
        raise SetupError("server URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise SetupError("server URL must not contain a query or fragment")
    path = parsed.path.rstrip("/")
    for suffix in ("/v1", "/worktracker/api", "/worktracker"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def choose_config(scope: str, project: pathlib.Path, explicit: str | None) -> pathlib.Path:
    if explicit:
        return pathlib.Path(os.path.expanduser(explicit)).resolve()
    if scope == "project":
        candidates = [
            project / "opencode.jsonc",
            project / "opencode.json",
            project / ".opencode" / "opencode.jsonc",
            project / ".opencode" / "opencode.json",
        ]
        existing = [path for path in candidates if path.exists()]
        if len(existing) > 1:
            chosen = existing[0]
            # The caller reports the ambiguity; the first direct file wins.
            return chosen
        return existing[0] if existing else project / "opencode.jsonc"
    config_home = pathlib.Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
    directory = config_home / "opencode"
    candidates = [directory / "opencode.jsonc", directory / "opencode.json"]
    existing = [path for path in candidates if path.exists()]
    if existing:
        return existing[0]
    return directory / "opencode.jsonc"


def choose_plugin_dir(scope: str, project: pathlib.Path, config: pathlib.Path, explicit: str | None) -> pathlib.Path:
    if explicit:
        return pathlib.Path(os.path.expanduser(explicit)).resolve()
    if scope == "project":
        return project / ".opencode" / "plugins" / "router-tags"
    return config.parent / "plugins" / "router-tags"


def relative_plugin_entry(plugin_dir: pathlib.Path, config_dir: pathlib.Path) -> str:
    relative = os.path.relpath(plugin_dir, config_dir)
    if not relative.startswith("."):
        relative = "./" + relative
    return relative.replace(os.sep, "/")


# --------------------------------------------------------------------------- HTTP
@dataclasses.dataclass
class HttpResult:
    status: int
    body: Any
    text: str
    headers: Mapping[str, str]


def http_json(
    method: str,
    url: str,
    token: str = "",
    payload: Any = None,
    timeout: int = TIMEOUT,
) -> HttpResult:
    data = None
    headers = {"accept": "application/json", "user-agent": USER_AGENT}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["content-type"] = "application/json"
    if token:
        headers["authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
            status = response.status
            response_headers = dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        status = exc.code
        response_headers = dict(exc.headers.items()) if exc.headers else {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise SetupError(f"cannot reach {url}: {reason}") from exc
    try:
        body = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        body = None
    return HttpResult(status, body, text, response_headers)


SAFE_HEALTH_KEYS = (
    "ok",
    "status",
    "mode",
    "database",
    "worktracker",
    "enabled",
    "usage_events",
    "projects",
    "heartbeats",
    "commits",
    "budgets",
    "jobs",
)


def safe_health(body: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only known non-secret health fields in the JSON summary."""
    return {key: body[key] for key in SAFE_HEALTH_KEYS if key in body}


def check_health(reporter: Reporter, base_url: str) -> Mapping[str, Any]:
    result = http_json("GET", base_url + "/healthz")
    if result.status != 200 or not isinstance(result.body, Mapping):
        raise SetupError(f"/healthz returned HTTP {result.status}")
    if not result.body.get("ok"):
        raise SetupError("/healthz did not report ok=true")
    reporter.detail(
        "healthz: ok={ok} mode={mode} database={database} worktracker={worktracker}".format(
            ok=result.body.get("ok"),
            mode=result.body.get("mode"),
            database=result.body.get("database"),
            worktracker=result.body.get("worktracker"),
        )
    )
    return result.body


def check_models(reporter: Reporter, base_url: str, token: str) -> list[str]:
    result = http_json("GET", base_url + "/v1/models", token)
    if result.status != 200 or not isinstance(result.body, Mapping):
        detail = ""
        if isinstance(result.body, Mapping) and result.body.get("detail"):
            detail = f" ({result.body['detail']})"
        raise SetupError(f"/v1/models returned HTTP {result.status}{detail}")
    data = result.body.get("data")
    if not isinstance(data, list):
        raise SetupError("/v1/models did not return a data array")
    ids = [str(item.get("id")) for item in data if isinstance(item, Mapping) and item.get("id")]
    reporter.detail(f"models: {len(ids)} available" + (f" ({', '.join(ids[:8])}{'…' if len(ids) > 8 else ''})" if ids else ""))
    return ids


def check_whoami(reporter: Reporter, base_url: str, token: str) -> Mapping[str, Any]:
    result = http_json("GET", base_url + "/worktracker/api/whoami", token)
    if result.status != 200 or not isinstance(result.body, Mapping):
        detail = ""
        if isinstance(result.body, Mapping) and result.body.get("detail"):
            detail = f" ({result.body['detail']})"
        raise SetupError(f"/worktracker/api/whoami returned HTTP {result.status}{detail}")
    reporter.detail(
        "credential: scope={scope} source={source}".format(
            scope=result.body.get("scope"), source=result.body.get("source")
        )
    )
    return result.body


def post_presence(
    reporter: Reporter,
    base_url: str,
    token: str,
    identity: Mapping[str, Any],
    session: str,
    device: str,
) -> bool:
    payload = {
        "session": session,
        "project_key": identity["key"],
        "project": identity["key"],
        "project_root": identity["root"],
        "branch": identity.get("branch"),
        "device": device,
        "tool": "worktracker-setup",
        "editor": "opencode",
        "status": "active",
        "metadata": {"source": "worktracker-setup", "version": VERSION},
    }
    result = http_json("POST", base_url + "/worktracker/api/presence", token, payload)
    if result.status != 200:
        detail = ""
        if isinstance(result.body, Mapping) and result.body.get("detail"):
            detail = f" ({result.body['detail']})"
        raise SetupError(f"presence POST returned HTTP {result.status}{detail}")
    listing = http_json("GET", base_url + "/worktracker/api/presence", token)
    if listing.status != 200 or not isinstance(listing.body, Mapping):
        raise SetupError(f"presence GET returned HTTP {listing.status}")
    rows = listing.body.get("presence")
    if not isinstance(rows, list):
        raise SetupError("presence response did not contain a list")
    for row in rows:
        if isinstance(row, Mapping) and row.get("session_id") == session:
            reporter.detail(
                "presence: visible (session={session}, project={project}, last_seen={seen})".format(
                    session=session, project=row.get("project_key"), seen=row.get("last_seen")
                )
            )
            return True
    raise SetupError("presence event was accepted but did not appear in the presence list")


def send_completion(
    reporter: Reporter,
    base_url: str,
    token: str,
    identity: Mapping[str, Any],
    session: str,
    device: str,
    model: str,
) -> Mapping[str, Any]:
    headers = {
        "x-oc-kind": "primary",
        "x-oc-session": session,
        "x-oc-project": str(identity["key"]),
        "x-oc-project-root": str(identity["root"]),
        "x-oc-session-directory": str(identity["root"]),
        "x-oc-device": device,
        "x-oc-tool": "worktracker-setup",
    }
    if identity.get("branch"):
        headers["x-oc-branch"] = str(identity["branch"])
        if identity.get("head"):
            headers["x-oc-git-head"] = str(identity["head"])
    else:
        headers["x-oc-no-git"] = "1"
    if identity.get("remote"):
        headers["x-oc-repo-remote"] = str(identity["remote"])
    headers["x-oc-repo-root"] = str(identity["root"])

    url = base_url + "/v1/chat/completions"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
        "max_tokens": 8,
        "temperature": 0,
        "stream": False,
    }
    data = json.dumps(body).encode()
    request_headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "user-agent": USER_AGENT,
        **headers,
    }
    if token:
        request_headers["authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, method="POST", headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            text = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        status = exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SetupError(f"completion request failed: {getattr(exc, 'reason', exc)}") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = {}
    if status != 200:
        detail = payload.get("error", {}).get("message") if isinstance(payload, Mapping) else ""
        raise SetupError(f"completion returned HTTP {status}" + (f": {detail}" if detail else ""))
    choices = payload.get("choices") if isinstance(payload, Mapping) else None
    content = ""
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        message = choices[0].get("message")
        if isinstance(message, Mapping):
            content = str(message.get("content") or "")
    usage = payload.get("usage") if isinstance(payload, Mapping) else {}
    reporter.detail(
        "completion: model={model} tokens={tokens} response={response}".format(
            model=payload.get("model", model) if isinstance(payload, Mapping) else model,
            tokens=usage if isinstance(usage, Mapping) else {},
            response=(content[:120] + "…") if len(content) > 120 else content,
        )
    )
    return payload if isinstance(payload, Mapping) else {}


# --------------------------------------------------------------------------- plugin copy
def copy_plugin(source: pathlib.Path, destination: pathlib.Path, reporter: Reporter, dry_run: bool) -> list[str]:
    if not (source / "index.ts").is_file() or not (source / "tracking.ts").is_file():
        raise SetupError(f"plugin source is incomplete: {source}")
    changed: list[str] = []
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(source)
        if any(part in {"node_modules", "__tests__", ".git", "__pycache__", "dist"} for part in relative.parts):
            continue
        target = destination / relative
        source_bytes = path.read_bytes()
        existing = target.read_bytes() if target.is_file() else None
        if existing != source_bytes:
            changed.append(str(relative))
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source_bytes)
                shutil.copymode(path, target)
    if changed:
        reporter.detail(
            f"plugin: {'would update' if dry_run else 'updated'} {len(changed)} file(s) in {destination}"
        )
    else:
        reporter.detail(f"plugin: up to date in {destination}")
    return changed


# --------------------------------------------------------------------------- hook
def _hook_manual_step(reporter: Reporter, project: pathlib.Path, base_url: str) -> None:
    reporter.detail(
        "manual: from a pinned llm-auto-router checkout run "
        f"`WORKTRACKER_URL={base_url} sh integrations/git/install-hook.sh --no-prompt` "
        f"inside {project} (set WORKTRACKER_TOKEN to a hook/editor token), or pass "
        "`--hook-installer /path/to/install-hook.sh` with its local worktracker_hook.py"
    )


def install_hook(
    args: argparse.Namespace,
    reporter: Reporter,
    project: pathlib.Path,
    identity: Mapping[str, Any],
    installer: pathlib.Path | None,
    base_url: str,
    hook_token: str,
) -> str:
    if not identity.get("is_git"):
        reporter.warn("not a git repository; skipping the post-commit hook")
        return "skipped (not git)"
    hook_dir = pathlib.Path(str(identity["git_dir"])) / "hooks"
    hook_path = hook_dir / "post-commit"
    existed = hook_path.exists()
    had_marker = MARKER in read_text(hook_path)
    if installer is None or not installer.is_file():
        reporter.warn("git hook installer not found; skipping the post-commit hook")
        _hook_manual_step(reporter, project, base_url)
        return "skipped (installer missing)"
    if not (installer.parent / "worktracker_hook.py").is_file():
        # Never let a standalone installer fall back to downloading an
        # unpinned reporter at runtime.
        reporter.warn("hook installer has no local worktracker_hook.py; refusing to run it")
        _hook_manual_step(reporter, project, base_url)
        return "skipped (installer incomplete)"
    if args.dry_run:
        action = "update the Worktracker block" if had_marker else ("append a Worktracker block" if existed else "install")
        reporter.detail(f"hook: would {action} in {hook_path}")
        return "would install" if not existed else "would update"
    if not hook_token and not args.interactive:
        raise SetupError("a hook/editor tracker token is required to install the git hook")

    env = dict(os.environ)
    env["WORKTRACKER_URL"] = base_url
    if hook_token:
        env["WORKTRACKER_TOKEN"] = hook_token
    env["WORKTRACKER_DEVICE"] = str(identity.get("device") or socket.gethostname())
    command = ["sh", str(installer), "--url", base_url]
    if args.interactive:
        command.append("--interactive")
    elif args.no_prompt:
        command.append("--no-prompt")
    result = subprocess.run(
        command,
        cwd=str(project),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = redact((result.stdout or "") + (result.stderr or ""), [hook_token])
    if result.returncode != 0:
        raise SetupError("git hook installer failed" + (f":\n{output.strip()}" if output.strip() else ""))
    helper = hook_dir / "post-commit.d" / "post_commit.py"
    if not helper.is_file():
        raise SetupError("git hook installer finished but post_commit.py is missing")
    if existed and not had_marker:
        reporter.detail(f"hook: installed in {hook_path} (existing hook preserved)")
        return "installed (existing hook preserved)"
    if had_marker:
        reporter.detail(f"hook: updated in {hook_path}")
        return "updated"
    reporter.detail(f"hook: installed in {hook_path}")
    return "installed"


# --------------------------------------------------------------------------- setup
def read_existing_router(config: pathlib.Path) -> Mapping[str, Any]:
    text = read_text(config)
    if not text.strip():
        return {}
    try:
        root = parse_jsonc(text)
        providers = find_member(root, "providers")
        if providers is None or providers.value.kind != "object":
            return {}
        router = find_member(providers.value, "router")
        if router is None:
            return {}
        value = to_python(router.value)
        return value if isinstance(value, Mapping) else {}
    except SetupError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise SetupError(f"cannot parse {config}: {exc}") from exc


def resolve_file_reference(value: Any, config: pathlib.Path) -> pathlib.Path | None:
    if not isinstance(value, str) or not value.startswith("{file:") or not value.endswith("}"):
        return None
    raw = value[len("{file:") : -1]
    path = pathlib.Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = config.parent / path
    return path


def resolve_credentials(
    args: argparse.Namespace,
    reporter: Reporter,
    console: Console,
    existing_router: Mapping[str, Any],
    config: pathlib.Path,
    project: pathlib.Path,
) -> dict[str, Any]:
    settings = existing_router.get("settings") if isinstance(existing_router.get("settings"), Mapping) else {}
    existing_api_key = settings.get("apiKey") if isinstance(settings, Mapping) else None
    existing_file = resolve_file_reference(existing_api_key, config)

    router_token = args.router_token or os.environ.get("ROUTER_API_KEY", "") or os.environ.get("OPENCODE_ROUTER_TOKEN", "")
    hook_token = (
        args.hook_token
        or os.environ.get("WORKTRACKER_TOKEN", "")
        or os.environ.get("TRACKER_HOOK_TOKEN", "")
        or os.environ.get("TRACKER_EDITOR_KEY", "")
        or os.environ.get("TRACKER_ADMIN_TOKEN", "")
    )
    token_file = (
        pathlib.Path(os.path.expanduser(args.token_file)).resolve()
        if args.token_file
        else (existing_file or pathlib.Path(os.path.expanduser("~/.config/opencode/router-token")).resolve())
    )

    if not router_token:
        router_token = read_private(token_file)
    if not router_token and isinstance(existing_api_key, str) and not existing_api_key.startswith(("{env:", "{file:")):
        router_token = existing_api_key

    saved_hook = ""
    if not hook_token:
        # Re-running the installer stores the hook credential in .git/worktracker.env.
        try:
            git_dir = pathlib.Path(git_value(project, "rev-parse", "--absolute-git-dir"))
            if git_dir.is_dir():
                env_file = git_dir / "worktracker.env"
                for line in read_text(env_file).splitlines():
                    if line.startswith("WORKTRACKER_TOKEN="):
                        saved_hook = line.split("=", 1)[1].strip().strip('"').strip("'")
                        hook_token = saved_hook
                        break
        except (OSError, ValueError):
            pass

    if args.router_token:
        router_source = "flag"
    elif os.environ.get("ROUTER_API_KEY") or os.environ.get("OPENCODE_ROUTER_TOKEN"):
        router_source = "env"
    elif router_token and token_file.exists():
        router_source = "file"
    elif router_token:
        router_source = "existing config"
    else:
        router_source = "none"
    if args.hook_token:
        hook_source = "flag"
    elif saved_hook:
        hook_source = "saved hook"
    elif hook_token:
        hook_source = "env"
    else:
        hook_source = "none"

    if args.api_key_env:
        args.api_key_env = normalize_env_name(args.api_key_env)
        api_key_value: Any = "{env:" + args.api_key_env + "}"
    elif isinstance(existing_api_key, str) and existing_api_key.startswith("{env:") and not (args.router_token or args.token_file):
        api_key_value = existing_api_key
    elif router_token:
        api_key_value = "{file:" + str(token_file) + "}"
    elif isinstance(existing_api_key, str) and existing_api_key.startswith("{file:"):
        api_key_value = existing_api_key
    else:
        api_key_value = None

    return {
        "router_token": router_token,
        "hook_token": hook_token,
        "token_file": token_file,
        "api_key_value": api_key_value,
        "api_key_env": args.api_key_env,
        "router_source": router_source,
        "hook_source": hook_source,
        "existing_api_key": existing_api_key,
    }


def setup(args: argparse.Namespace) -> int:
    reporter = Reporter(json_mode=args.json)
    console = Console()
    summary: dict[str, Any] = {"version": VERSION, "dry_run": args.dry_run, "ok": True}
    secrets: list[str] = []
    try:
        repo: pathlib.Path | None
        if args.repo:
            repo = pathlib.Path(os.path.expanduser(args.repo)).resolve()
            if not repo.is_dir():
                raise SetupError(f"repository checkout does not exist: {repo}")
        else:
            repo = find_repo(pathlib.Path(__file__).resolve().parent)
        if repo is None:
            reporter.warn(
                "llm-auto-router checkout not found; the plugin and git hook are skipped. "
                "Pass --repo /path/to/pinned/checkout, --plugin-source, or --hook-installer."
            )
        summary["repo"] = str(repo) if repo else "external"

        project_arg = pathlib.Path(os.path.expanduser(args.project or os.getcwd()))
        project, identity = detect_project(project_arg)
        identity["device"] = os.environ.get("OPENCODE_DEVICE") or socket.gethostname()
        summary["project"] = {"root": str(project), "key": identity["key"], "branch": identity["branch"], "git": identity["is_git"]}
        reporter.info(f"project: {project}")
        reporter.detail(f"project key: {identity['key']}" + (f" (branch {identity['branch']})" if identity["branch"] else ""))
        if not identity["is_git"]:
            reporter.warn("not a git repository; the git hook will be skipped")

        node = shutil.which("node")
        npm = shutil.which("npm")
        summary["node"] = node
        summary["npm"] = npm
        reporter.detail("node: " + (node or "not found") + "; npm: " + (npm or "not found"))
        if not (node and npm):
            reporter.warn("Node/npm not found; OpenCode is still required to load the plugin")

        raw_url = args.url or os.environ.get("WORKTRACKER_URL", "") or os.environ.get("ROUTER_URL", "")
        if not raw_url:
            raw_url = prompt_value(args, console, "Router/tracker URL")
        base_url = normalize_base_url(raw_url)
        summary["url"] = base_url
        reporter.info(f"server: {base_url}")

        config = choose_config(args.scope, project, args.config)
        plugin_dir = choose_plugin_dir(args.scope, project, config, args.plugin_dir)
        plugin_entry = relative_plugin_entry(plugin_dir, config.parent)
        summary["config"] = str(config)
        summary["plugin_dir"] = str(plugin_dir)
        summary["plugin_entry"] = plugin_entry

        plugin_source = (
            pathlib.Path(os.path.expanduser(args.plugin_source)).resolve()
            if args.plugin_source
            else (repo / "integrations" / "opencode" / "plugins" / "router-tags" if repo else None)
        )
        plugin_source_ok = bool(
            plugin_source
            and (plugin_source / "index.ts").is_file()
            and (plugin_source / "tracking.ts").is_file()
        )
        plugin_dynamic = bool(
            plugin_source is not None
            and plugin_source_ok
            and (plugin_source / "discovery.ts").is_file()
        )
        include_plugin = plugin_source_ok and not args.no_plugin
        include_provider = not args.no_provider
        include_fallback_models = not (include_plugin and plugin_dynamic)
        if not include_plugin and not args.no_plugin:
            reporter.warn(
                "plugin source not found or incomplete; writing the preset fallback models"
            )
        elif plugin_source_ok and not plugin_dynamic:
            reporter.warn(
                "plugin source has no discovery.ts; writing the preset fallback models"
            )
        plugin_options: dict[str, Any] | None = None
        summary["plugin"] = (
            "skipped (--no-config)" if args.no_config
            else ("dynamic (live /v1/models)" if include_plugin and plugin_dynamic
                  else ("static (no live discovery)" if include_plugin else "skipped"))
        )
        summary["provider"] = (
            "skipped (--no-config)" if args.no_config
            else ("preset fallback models" if include_provider and include_fallback_models
                  else ("dynamic plugin" if include_provider else "skipped"))
        )

        existing_router = read_existing_router(config)
        credentials = resolve_credentials(args, reporter, console, existing_router, config, project)
        secrets = [credentials["router_token"], credentials["hook_token"]]
        if not credentials["hook_token"] and not args.no_hook and not args.interactive and not args.no_prompt and sys.stdin.isatty():
            credentials["hook_token"] = prompt_secret(args, console, "Worktracker hook/editor token")
            secrets.append(credentials["hook_token"])
        if (
            not credentials["router_token"]
            and not args.api_key_env
            and not args.no_provider
            and not args.no_prompt
            and not args.dry_run
            and not str(credentials["api_key_value"]).startswith("{env:")
            and (args.interactive or sys.stdin.isatty())
        ):
            credentials["router_token"] = prompt_secret(
                args, console, "Router API key (Enter to try an open gateway)"
            )
            secrets.append(credentials["router_token"])
            if credentials["router_token"]:
                credentials["api_key_value"] = "{file:" + str(credentials["token_file"]) + "}"

        if include_plugin and plugin_dynamic:
            plugin_options = {"baseURL": base_url, "providerID": "router"}
            if args.api_key_env:
                plugin_options["apiKeyEnv"] = args.api_key_env
            if credentials["api_key_value"]:
                # /v1/models discovery authenticates with plugin options.apiKey,
                # not providers.router.settings.apiKey; give it the same reference.
                plugin_options["apiKey"] = credentials["api_key_value"]

        summary["auth"] = {
            "router": "present" if credentials["router_token"] else "absent",
            "router_source": credentials["router_source"],
            "hook": "present" if credentials["hook_token"] else "absent",
            "hook_source": credentials["hook_source"],
            "api_key": "env" if str(credentials["api_key_value"]).startswith("{env:") else ("file" if credentials["api_key_value"] else "none"),
        }
        reporter.detail(
            "credentials: router={router} ({router_source}); tracker={hook} ({hook_source}); provider key={api_key}".format(
                router="present" if credentials["router_token"] else "absent",
                router_source=credentials["router_source"],
                hook="present" if credentials["hook_token"] else "absent",
                hook_source=credentials["hook_source"],
                api_key=summary["auth"]["api_key"],
            )
        )

        if args.dry_run:
            reporter.info("dry-run: no files, hooks, credentials or requests will be changed")
        else:
            try:
                health = check_health(reporter, base_url)
                summary["health"] = safe_health(health)
            except SetupError:
                if not args.allow_unreachable:
                    raise
                reporter.warn("server is unreachable; continuing because --allow-unreachable is set")
                summary["health"] = {"unreachable": True}

            if summary.get("health", {}).get("unreachable"):
                reporter.warn("skipping live credential, model and presence checks")
            else:
                model_token = credentials["router_token"]
                if not model_token and credentials["hook_token"]:
                    model_token = credentials["hook_token"]
                try:
                    summary["models"] = check_models(reporter, base_url, model_token)
                except SetupError as exc:
                    if not credentials["router_token"] and credentials["hook_token"]:
                        reporter.warn(f"/v1/models rejected the tracker credential: {exc}")
                    else:
                        raise
                if credentials["hook_token"] and not args.no_presence:
                    who = check_whoami(reporter, base_url, credentials["hook_token"])
                    summary["whoami"] = {"scope": who.get("scope"), "source": who.get("source")}
                    if who.get("scope") not in {"hook", "editor", "admin", "open"}:
                        raise SetupError(
                            f"tracker token scope {who.get('scope')!r} cannot post presence; use a hook/editor/admin token"
                        )
                if not summary.get("models") and not credentials["router_token"]:
                    reporter.warn("no router key was available; /v1/models could not be verified")

        if not args.no_config and (include_provider or include_plugin):
            example = repo / "integrations" / "opencode" / "opencode.jsonc.example" if repo else None
            default_router = copy.deepcopy(DEFAULT_MODEL_CONFIG)
            if example and example.is_file():
                try:
                    example_root = parse_jsonc(read_text(example))
                    providers = find_member(example_root, "providers")
                    if providers and providers.value.kind == "object":
                        router_member = find_member(providers.value, "router")
                        if router_member:
                            parsed = to_python(router_member.value)
                            if isinstance(parsed, Mapping):
                                default_router.update(copy.deepcopy(dict(parsed)))
                except SetupError as exc:
                    reporter.warn(f"could not read {example}: {exc}; using built-in provider defaults")
            existing_text = read_text(config)
            merged_text, changed = merge_opencode_config(
                existing_text,
                default_router,
                base_url,
                credentials["api_key_value"],
                plugin_entry,
                config.parent,
                token_value=credentials["router_token"],
                include_provider=include_provider,
                include_plugin=include_plugin,
                plugin_options=plugin_options,
                include_fallback_models=include_fallback_models,
            )
            summary["config_changed"] = changed
            if args.dry_run:
                reporter.detail(f"config: {'would update' if changed else 'up to date'} {config}")
            elif changed:
                backup = backup_config(config)
                atomic_write(config, merged_text, 0o600 if config.exists() and stat.S_IMODE(config.stat().st_mode) & 0o077 == 0 else 0o644)
                reporter.detail(f"config: updated {config}" + (f" (backup {backup.name})" if backup else ""))
            else:
                reporter.detail(f"config: up to date {config}")

            if credentials["router_token"] and not args.api_key_env:
                token_file = credentials["token_file"]
                if args.dry_run:
                    reporter.detail(f"credential: would write mode-0600 token file {token_file}")
                else:
                    write_private(token_file, credentials["router_token"])
                    mode = stat.S_IMODE(token_file.stat().st_mode)
                    if mode & 0o077:
                        raise SetupError(f"credential file {token_file} is not private (mode {mode:o})")
                    reporter.detail(f"credential: wrote mode-0600 token file {token_file}")
            elif args.api_key_env:
                reporter.detail(f"credential: provider uses {{env:{args.api_key_env}}} (set it before starting OpenCode)")

            if include_plugin and plugin_source is not None:
                copy_plugin(plugin_source, plugin_dir, reporter, args.dry_run)
            elif args.no_plugin:
                reporter.detail("plugin: skipped (--no-plugin); provider uses the preset fallback models")
            else:
                reporter.detail("plugin: skipped (source unavailable); provider uses the preset fallback models")
        elif not args.no_config:
            summary["config_changed"] = False
            reporter.detail("config: nothing to change (--no-provider and no plugin)")

        if not args.no_wakatime and not args.no_config:
            wakatime_config = pathlib.Path(os.path.expanduser(
                args.wakatime_config or WAKATIME_DEFAULT_CONFIG))
            summary["wakatime"] = install_wakatime(
                reporter, config, base_url, credentials["hook_token"],
                wakatime_config, dry_run=args.dry_run)
        else:
            summary["wakatime"] = "skipped"

        if not args.no_hook:
            installer = (
                pathlib.Path(os.path.expanduser(args.hook_installer)).resolve()
                if args.hook_installer
                else (repo / "integrations" / "git" / "install-hook.sh" if repo else None)
            )
            summary["hook"] = install_hook(
                args, reporter, project, identity, installer, base_url, credentials["hook_token"]
            )

        if not args.no_presence and not args.dry_run and not summary.get("health", {}).get("unreachable"):
            if not credentials["hook_token"]:
                reporter.warn("no tracker token; skipping presence verification")
                summary["presence"] = "skipped (no token)"
            else:
                session = "setup-" + hashlib.sha1(str(project).encode()).hexdigest()[:12]
                try:
                    post_presence(reporter, base_url, credentials["hook_token"], identity, session, str(identity["device"]))
                    summary["presence"] = {"ok": True, "session": session}
                except SetupError as exc:
                    reporter.warn(str(exc))
                    summary["presence"] = {"ok": False, "error": str(exc)}
                    if not args.allow_unreachable:
                        raise
        elif args.no_presence:
            summary["presence"] = "skipped (--no-presence)"
        elif args.dry_run:
            summary["presence"] = "would send zero-cost presence"

        if args.with_completion:
            if args.dry_run:
                reporter.detail("completion: skipped in dry-run")
                summary["completion"] = "skipped (dry-run)"
            elif not credentials["router_token"]:
                raise SetupError("--with-completion needs --router-token")
            else:
                approved = True
                if not args.no_prompt and not args.json and not args.yes:
                    approved = console.confirm(
                        "Send a tiny completion through the router (may cost a fraction of a cent)?", False
                    )
                if not approved:
                    reporter.detail("completion: declined")
                    summary["completion"] = "declined"
                else:
                    session = "setup-" + hashlib.sha1(str(project).encode()).hexdigest()[:12]
                    send_completion(
                        reporter,
                        base_url,
                        credentials["router_token"],
                        identity,
                        session,
                        str(identity["device"]),
                        "low",
                    )
                    summary["completion"] = "ok"

        next_steps = ["restart OpenCode (or reload the window) to load the provider and plugin"]
        if args.no_config:
            next_steps.append("OpenCode config was not changed (--no-config)")
        elif include_plugin and plugin_dynamic:
            next_steps.append(
                "the router-tags plugin registers the `router` provider and mirrors GET /v1/models; "
                "no static model list is written"
            )
        elif include_provider and include_fallback_models:
            next_steps.append(
                "the config carries the five preset models; add the plugin later for live /v1/models discovery"
            )
        if not args.no_config:
            next_steps.append("select a router model interactively with /models or run `opencode --model router/high`")
        if args.api_key_env:
            next_steps.append(
                f"export {args.api_key_env}=... before starting OpenCode; the provider and plugin read it"
            )
        # With a token file, plugin options.apiKey already carries the {file:...}
        # reference for /v1/models discovery. Do not recommend exporting
        # OPENCODE_ROUTER_TOKEN: tracking prefers it over OPENCODE_ROUTER_HOOK_TOKEN.
        if (not args.no_config and include_plugin) or credentials["hook_token"]:
            next_steps.append(
                "set OPENCODE_ROUTER_URL and OPENCODE_ROUTER_HOOK_TOKEN in OpenCode's environment for "
                "presence and commit reporting"
            )
        summary["next"] = next_steps
        reporter.info("")
        reporter.info("summary")
        reporter.detail(f"project: {project} ({identity['key']})")
        reporter.detail(f"server: {base_url}")
        config_note = ""
        if summary.get("config_changed"):
            config_note = " (would update)" if args.dry_run else " (updated)"
        reporter.detail(f"opencode config: {config}{config_note}")
        plugin_status = str(summary.get("plugin", "skipped"))
        reporter.detail(
            f"plugin: {plugin_status}"
            if plugin_status.startswith("skipped")
            else f"plugin: {plugin_status} ({plugin_dir})"
        )
        reporter.detail(f"provider: {summary.get('provider', 'skipped')}")
        reporter.detail(f"git hook: {summary.get('hook', 'skipped')}")
        wakatime = summary.get("wakatime", "skipped")
        if isinstance(wakatime, Mapping):
            wakatime = (f"plugin {wakatime.get('plugin')}, "
                        f"config {wakatime.get('config')}")
        reporter.detail(f"wakatime: {wakatime}")
        presence = summary.get("presence", "skipped")
        if isinstance(presence, Mapping) and presence.get("ok"):
            presence = f"visible (session {presence.get('session')})"
        reporter.detail(f"presence: {presence}")
        reporter.detail(f"completion: {summary.get('completion', 'skipped')}")
        if args.dry_run:
            reporter.detail("dry-run: nothing was written")
        return 0
    except SetupError as exc:
        summary["ok"] = False
        summary["error"] = redact(str(exc), secrets)
        reporter.error(summary["error"])
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
        return 2
    except KeyboardInterrupt:
        summary["ok"] = False
        summary["error"] = "cancelled"
        reporter.error("cancelled")
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
        return 130
    finally:
        console.close()
        if args.json and summary.get("ok"):
            print(json.dumps(summary, indent=2, sort_keys=True))


# --------------------------------------------------------------------------- self-test
def self_test() -> int:
    checks = 0
    temp_root = pathlib.Path("/tmp/opencode")
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="worktracker-setup-", dir=str(temp_root)) as raw:
        temp = pathlib.Path(raw)
        sample = """{
  // keep this comment
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "other": {
      "settings": { "apiKey": "keep-me" },
    },
  },
  "plugins": ["existing-plugin"],
}
"""
        router = dict(DEFAULT_MODEL_CONFIG)
        dynamic_options = {
            "baseURL": "https://router.example.com",
            "apiKeyEnv": "OPENCODE_ROUTER_TOKEN",
        }
        merged, changed = merge_opencode_config(
            sample,
            router,
            "https://router.example.com",
            "{file:/tmp/opencode/router-token}",
            "./plugins/router-tags",
            temp,
            token_value="wt_test_secret",
            include_fallback_models=False,
            plugin_options=dynamic_options,
        )
        assert changed
        assert "// keep this comment" in merged
        assert "keep-me" in merged
        assert '"existing-plugin"' in merged
        assert "wt_test_secret" not in merged
        assert "{file:/tmp/opencode/router-token}" in merged
        parsed = to_python(parse_jsonc(merged))
        assert parsed["providers"]["other"]["settings"]["apiKey"] == "keep-me"
        assert parsed["providers"]["router"]["settings"]["baseURL"] == "https://router.example.com/v1"
        assert "models" not in parsed["providers"]["router"]
        plugin = parsed["plugins"][-1]
        assert isinstance(plugin, Mapping)
        assert plugin["package"] == "./plugins/router-tags"
        assert plugin["options"]["baseURL"] == "https://router.example.com"
        assert plugin["options"]["apiKeyEnv"] == "OPENCODE_ROUTER_TOKEN"
        checks += 1

        again, changed_again = merge_opencode_config(
            merged,
            router,
            "https://router.example.com",
            "{file:/tmp/opencode/router-token}",
            "./plugins/router-tags",
            temp,
            token_value="wt_test_secret",
            include_fallback_models=False,
            plugin_options=dynamic_options,
        )
        assert not changed_again and again == merged
        checks += 1

        moved, moved_changed = merge_opencode_config(
            merged,
            router,
            "https://other.example.com",
            "{file:/tmp/opencode/router-token}",
            "./plugins/router-tags",
            temp,
            token_value="wt_test_secret",
            include_fallback_models=False,
            plugin_options={"baseURL": "https://other.example.com"},
        )
        assert moved_changed
        moved_parsed = to_python(parse_jsonc(moved))
        assert moved_parsed["providers"]["router"]["settings"]["baseURL"] == "https://other.example.com/v1"
        assert moved_parsed["plugins"][-1]["options"]["baseURL"] == "https://other.example.com"
        assert moved_parsed["plugins"][-1]["options"]["apiKeyEnv"] == "OPENCODE_ROUTER_TOKEN"
        checks += 1

        literal_plugin = """{
  "plugins": [
    {"package": "./plugins/router-tags", "options": {"apiKey": "wt_literal", "refreshSeconds": 60}}
  ]
}"""
        sanitized, sanitized_changed = merge_opencode_config(
            literal_plugin,
            router,
            "https://router.example.com",
            None,
            "./plugins/router-tags",
            temp,
            include_provider=False,
            include_fallback_models=False,
            plugin_options={"baseURL": "https://router.example.com"},
        )
        assert sanitized_changed
        sanitized_parsed = to_python(parse_jsonc(sanitized))
        sanitized_options = sanitized_parsed["plugins"][0]["options"]
        assert "wt_literal" not in sanitized
        assert "apiKey" not in sanitized_options
        assert sanitized_options["refreshSeconds"] == 60
        checks += 1

        ref_plugin = """{
  "plugins": [
    {"package": "./plugins/router-tags", "options": {"apiKey": "{file:/tmp/opencode/router-token}"}}
  ]
}"""
        ref_kept, ref_kept_changed = merge_opencode_config(
            ref_plugin,
            router,
            "https://router.example.com",
            "{file:/tmp/opencode/router-token}",
            "./plugins/router-tags",
            temp,
            include_provider=False,
            include_fallback_models=False,
            plugin_options={"baseURL": "https://router.example.com"},
        )
        assert ref_kept_changed
        assert (
            to_python(parse_jsonc(ref_kept))["plugins"][0]["options"]["apiKey"]
            == "{file:/tmp/opencode/router-token}"
        )
        ref_env, _ = merge_opencode_config(
            ref_plugin,
            router,
            "https://router.example.com",
            "{env:OPENCODE_ROUTER_TOKEN}",
            "./plugins/router-tags",
            temp,
            include_provider=False,
            include_fallback_models=False,
            plugin_options={
                "baseURL": "https://router.example.com",
                "apiKeyEnv": "OPENCODE_ROUTER_TOKEN",
                "apiKey": "{env:OPENCODE_ROUTER_TOKEN}",
            },
        )
        ref_env_options = to_python(parse_jsonc(ref_env))["plugins"][0]["options"]
        assert ref_env_options["apiKey"] == "{env:OPENCODE_ROUTER_TOKEN}"
        ref_env_override, _ = merge_opencode_config(
            ref_plugin,
            router,
            "https://router.example.com",
            None,
            "./plugins/router-tags",
            temp,
            include_provider=False,
            include_fallback_models=False,
            plugin_options={
                "baseURL": "https://router.example.com",
                "apiKeyEnv": "OPENCODE_ROUTER_TOKEN",
            },
        )
        assert "apiKey" not in to_python(parse_jsonc(ref_env_override))["plugins"][0]["options"]
        checks += 1

        fallback, fallback_changed = merge_opencode_config(
            sample,
            router,
            "https://router.example.com",
            None,
            "./plugins/router-tags",
            temp,
            include_plugin=False,
        )
        assert fallback_changed
        fallback_parsed = to_python(parse_jsonc(fallback))
        assert "low" in fallback_parsed["providers"]["router"]["models"]
        assert fallback_parsed["plugins"] == ["existing-plugin"]
        checks += 1

        upgraded, upgraded_changed = merge_opencode_config(
            fallback,
            router,
            "https://router.example.com",
            None,
            "./plugins/router-tags",
            temp,
            include_fallback_models=False,
            plugin_options={"baseURL": "https://router.example.com"},
        )
        upgraded_parsed = to_python(parse_jsonc(upgraded))
        assert upgraded_changed
        assert "models" not in upgraded_parsed["providers"]["router"]
        assert upgraded_parsed["plugins"][-1]["package"] == "./plugins/router-tags"
        checks += 1

        only_plugin, only_plugin_changed = merge_opencode_config(
            sample,
            router,
            "https://router.example.com",
            None,
            "./plugins/router-tags",
            temp,
            include_provider=False,
            include_fallback_models=False,
            plugin_options={"baseURL": "https://router.example.com"},
        )
        assert only_plugin_changed
        only_plugin_parsed = to_python(parse_jsonc(only_plugin))
        assert "router" not in only_plugin_parsed["providers"]
        assert only_plugin_parsed["plugins"][-1]["package"] == "./plugins/router-tags"
        checks += 1

        empty, changed_empty = merge_opencode_config(
            "",
            router,
            "https://router.example.com",
            "{file:/tmp/opencode/router-token}",
            "./plugins/router-tags",
            temp,
            token_value="wt_test_secret",
            include_fallback_models=False,
            plugin_options={"baseURL": "https://router.example.com"},
        )
        empty_parsed = to_python(parse_jsonc(empty))
        assert changed_empty and "router" in empty_parsed["providers"]
        assert "models" not in empty_parsed["providers"]["router"]
        assert empty_parsed["plugins"][0]["options"]["baseURL"] == "https://router.example.com"
        checks += 1

        untouched, untouched_changed = merge_opencode_config(
            sample,
            router,
            "https://router.example.com",
            None,
            "./plugins/router-tags",
            temp,
            include_provider=False,
            include_plugin=False,
        )
        assert not untouched_changed and untouched == sample
        checks += 1

        token_file = temp / "router-token"
        write_private(token_file, "wt_test_secret")
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert read_private(token_file) == "wt_test_secret"
        checks += 1

        assert normalize_base_url("router.example.com/v1") == "https://router.example.com"
        assert normalize_base_url("http://127.0.0.1:4141/worktracker/api/") == "http://127.0.0.1:4141"
        assert normalize_base_url("https://example.com/prefix/v1") == "https://example.com/prefix"
        checks += 1

        assert normalize_remote("git@github.com:owner/repo.git") == "github.com/owner/repo"
        assert normalize_remote("https://user:secret@example.com/owner/repo.git") == "example.com/owner/repo"
        checks += 1

        assert normalize_env_name("OPENCODE_ROUTER_TOKEN") == "OPENCODE_ROUTER_TOKEN"
        assert normalize_env_name("{env:ROUTER_KEY}") == "ROUTER_KEY"
        try:
            normalize_env_name("not-a-name")
        except SetupError:
            pass
        else:
            raise AssertionError("invalid environment names must be rejected")
        assert safe_health({"ok": True, "database": True, "secret": "x"}) == {
            "ok": True,
            "database": True,
        }
        checks += 1

        config = temp / "opencode.jsonc"
        config.write_text(sample, encoding="utf-8")
        assert choose_config("project", temp, None) == temp / "opencode.jsonc"
        checks += 1

        assert MARKER not in "#!/bin/sh\necho hi\n"
        assert MARKER in MARKER + "\n"
        checks += 1

        waka_plugin, waka_plugin_changed = merge_wakatime_plugin(sample)
        assert waka_plugin_changed and WAKATIME_PINNED in waka_plugin
        assert '"existing-plugin"' in waka_plugin
        waka_plugin_again, waka_plugin_changed_again = merge_wakatime_plugin(waka_plugin)
        assert not waka_plugin_changed_again and waka_plugin_again == waka_plugin
        assert has_wakatime_plugin([{"package": "opencode-wakatime@1.4.0"}])
        waka_text, waka_changed = merge_wakatime_config(
            "", "https://tracker.example.com/api/v1", "wt_test")
        assert waka_changed
        assert "api_url = https://tracker.example.com/api/v1" in waka_text
        assert "api_key = wt_test" in waka_text
        waka_again, waka_changed_again = merge_wakatime_config(
            waka_text, "https://tracker.example.com/api/v1", "wt_test")
        assert not waka_changed_again and waka_again == waka_text
        checks += 1

        print(f"SELF-TEST OK ({checks} checks)")
        return 0


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onboard.py",
        description="Onboard an existing git project to llm-auto-router + Worktracker.",
    )
    parser.add_argument("--url", help="tracker/router base URL (env WORKTRACKER_URL/ROUTER_URL)")
    parser.add_argument("--hook-token", "--token", dest="hook_token", help="tracker hook/editor credential (env WORKTRACKER_TOKEN)")
    parser.add_argument("--router-token", help="router API key for /v1 and OpenCode (env ROUTER_API_KEY)")
    parser.add_argument("--api-key-env", help="write {env:NAME} instead of a 0600 token file")
    parser.add_argument("--token-file", help="router credential file (default ~/.config/opencode/router-token)")
    parser.add_argument("--project", help="project to onboard (default: git top-level of cwd)")
    parser.add_argument("--repo", help="llm-auto-router checkout (env WORKTRACKER_REPO)")
    parser.add_argument("--plugin-source", help="router-tags plugin directory")
    parser.add_argument("--hook-installer", help="integrations/git/install-hook.sh path")
    parser.add_argument("--scope", choices=("global", "project"), default="global", help="where to write OpenCode config (default: global)")
    parser.add_argument("--config", help="explicit opencode.json/opencode.jsonc path")
    parser.add_argument("--plugin-dir", help="explicit router-tags install directory")
    parser.add_argument("--no-config", action="store_true", help="skip OpenCode provider/plugin changes")
    parser.add_argument("--no-plugin", action="store_true", help="do not install/configure the plugin; write the preset model fallback")
    parser.add_argument("--no-provider", action="store_true", help="skip the router provider block")
    parser.add_argument("--no-hook", action="store_true", help="skip the git post-commit hook")
    parser.add_argument("--no-wakatime", action="store_true", help="do not register the OpenCode WakaTime plugin")
    parser.add_argument("--wakatime-config", help="wakatime-cli config file (default ~/.wakatime.cfg)")
    parser.add_argument("--no-presence", action="store_true", help="skip the zero-cost presence event")
    parser.add_argument("--with-completion", action="store_true", help="allow one tiny paid completion")
    parser.add_argument("--dry-run", action="store_true", help="show actions without writing or POSTing")
    parser.add_argument("--yes", action="store_true", help="assume yes for confirmations")
    parser.add_argument("--no-prompt", action="store_true", help="never prompt; fail when a value is missing")
    parser.add_argument("--interactive", action="store_true", help="force the hook installer wizard")
    parser.add_argument("--allow-unreachable", action="store_true", help="configure even when the server cannot be reached")
    parser.add_argument("--json", action="store_true", help="print a machine-readable summary (no secrets)")
    parser.add_argument("--self-test", action="store_true", help="run offline checks and exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.url:
        args.url = os.environ.get("WORKTRACKER_URL", "") or os.environ.get("ROUTER_URL", "")
    if not args.repo:
        args.repo = os.environ.get("WORKTRACKER_REPO", "")
    if args.no_prompt and args.interactive:
        parser.error("--no-prompt and --interactive are mutually exclusive")
    if args.yes:
        # Confirmation is only used by the completion offer; the flag is kept
        # for symmetry with install-hook.sh.
        pass
    return setup(args)


if __name__ == "__main__":
    raise SystemExit(main())
