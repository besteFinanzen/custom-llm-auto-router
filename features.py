"""Request features for the cost-per-successful-turn policy.

Everything here is derived from the request body and the attribution metadata
that the gateway already extracts: token counts, turn counts, tool/image/JSON
usage, and a boolean "this looks like a correction" flag.  No storage, no
database and no network access - the module is pure so `APP_MODE=router` keeps
working without a tracker.

Only aggregates leave this module.  The correction detector reads the last user
message but returns a single boolean; prompt and response text are never stored,
logged or returned.

Token estimation is delegated to `selector.estimate_prompt_tokens` /
`selector.context_requirement` so the policy layer can never disagree with the
eligibility gate about how big a request is.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from selector import context_requirement

# `as_vector` scaling constants (see the bandit feature layout).
LOG_PROMPT_SCALE = 12.0
OUTPUT_RESERVE_SCALE = 8192.0
TOOL_CALL_SCALE = 10.0
MESSAGE_SCALE = 20.0
USER_TURN_SCALE = 10.0

# Hard-request thresholds; overridable under `policy.routing.hard`.
DEFAULT_HARD: dict[str, float] = {
    "min_prompt_tokens": 12000,
    "min_tool_calls": 3,
    "min_messages": 12,
}
MIN_HARD_USER_TURNS = 3
MIN_CORRECTION_ASSISTANT_TURNS = 2
TASK_CLASSES = ("mechanical", "standard", "hard")

# Correction signals, matched case-insensitively against the LAST user message.
# They are deliberately phrase-shaped so ordinary prose ("add error handling",
# "no problem") is not mistaken for a correction.
_CORRECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:no|nope)\s*[,.:;!]", re.IGNORECASE),
    re.compile(r"\bthat(?:'s| is| was)?\s+wrong\b", re.IGNORECASE),
    re.compile(r"\b(?:doesn't|does not|didn't|did not|dont|doesnt|didnt)\s+work\b",
               re.IGNORECASE),
    re.compile(r"\b(?:still|not)\s+(?:fails?|failing|broken|wrong)\b", re.IGNORECASE),
    re.compile(r"\bfailed\b", re.IGNORECASE),
    re.compile(r"\btry again\b", re.IGNORECASE),
    re.compile(r"\bnot what i (?:asked|wanted)\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class RequestFeatures:
    """Derived, prompt-free description of one chat request."""

    prompt_tokens: int
    output_reserve: int
    message_count: int
    user_turns: int
    assistant_turns: int
    tool_calls: int
    tool_results: int
    has_tools: bool
    has_image: bool
    json_mode: bool
    is_correction: bool
    kind: str
    job: str | None
    preset: str
    session: str | None
    project_id: str | None
    task_class: str
    hard_reasons: tuple[str, ...]
    # True only when `x-oc-task-class` pinned the class; `hard_rule` treats a
    # pinned class as authoritative instead of re-deriving it.
    explicit_task_class: bool = False


def _messages(body: Mapping | None) -> list[Mapping]:
    raw = body.get("messages") if isinstance(body, Mapping) else None
    if not isinstance(raw, list):
        return []
    return [message for message in raw if isinstance(message, Mapping)]


def _content_text(value: Any) -> str:
    """Plain text of a message content field (string or text parts only)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(
            part["text"] for part in value
            if isinstance(part, Mapping) and isinstance(part.get("text"), str))
    return ""


def _has_image_part(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for part in value:
        if isinstance(part, Mapping) and part.get("type") in {"image_url", "image",
                                                              "input_image"}:
            return True
    return False


def _count_tool_calls(messages: list[Mapping]) -> int:
    total = 0
    for message in messages:
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            total += len(calls)
        if isinstance(message.get("function_call"), Mapping):
            total += 1  # legacy single-call shape
    return total


def _preset_name(preset: Mapping | str | None) -> str:
    if isinstance(preset, str):
        return preset
    if isinstance(preset, Mapping):
        return str(preset.get("name") or "")
    return ""


def _job_name(job: Mapping | None, meta: Mapping) -> str | None:
    if isinstance(job, Mapping) and job.get("name"):
        return str(job["name"])
    value = meta.get("job") if isinstance(meta, Mapping) else None
    return str(value) if value else None


def _explicit_task_class(value: Any) -> str | None:
    text = str(value).strip().lower() if value is not None else ""
    return text if text in TASK_CLASSES else None


def is_correction(last_user_text: str) -> bool:
    """True when the text reads as a correction of the previous answer.

    The caller passes the last user message only; the text never leaves this
    function's caller as anything but this boolean.
    """
    if not last_user_text:
        return False
    return any(pattern.search(last_user_text) for pattern in _CORRECTION_PATTERNS)


def _last_user_text(messages: list[Mapping]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return _content_text(message.get("content"))
    return ""


def _hard_reasons(features: RequestFeatures, policy: Mapping) -> tuple[str, ...]:
    routing = (policy.get("routing") or {}) if isinstance(policy, Mapping) else {}
    conf = routing.get("hard") or {}
    min_prompt = int(conf.get("min_prompt_tokens", DEFAULT_HARD["min_prompt_tokens"]))
    min_tools = int(conf.get("min_tool_calls", DEFAULT_HARD["min_tool_calls"]))
    min_messages = int(conf.get("min_messages", DEFAULT_HARD["min_messages"]))
    reasons: list[str] = []
    if features.prompt_tokens >= min_prompt:
        reasons.append(f"prompt tokens {features.prompt_tokens} >= {min_prompt}")
    if features.tool_calls >= min_tools:
        reasons.append(f"tool calls {features.tool_calls} >= {min_tools}")
    if features.has_image:
        reasons.append("image input")
    if (features.is_correction
            and features.assistant_turns >= MIN_CORRECTION_ASSISTANT_TURNS):
        reasons.append(
            f"correction after {features.assistant_turns} assistant turns")
    if features.message_count >= min_messages and features.user_turns >= MIN_HARD_USER_TURNS:
        reasons.append(
            f"{features.message_count} messages with {features.user_turns} user turns")
    return tuple(reasons)


def hard_rule(features: RequestFeatures, policy: Mapping) -> bool:
    """True when the request should be treated as hard.

    An explicit `x-oc-task-class` header is authoritative: "hard" wins and
    "standard"/"mechanical" opt out even if a threshold is crossed.
    """
    if features.explicit_task_class:
        return features.task_class == "hard"
    return bool(_hard_reasons(features, policy))


def build(body: Mapping | None, meta: Mapping, *, policy: Mapping,
          preset: Mapping | str | None, job: Mapping | None) -> RequestFeatures:
    """Derive `RequestFeatures` from a request body and attribution metadata."""
    meta = meta if isinstance(meta, Mapping) else {}
    policy = policy if isinstance(policy, Mapping) else {}
    messages = _messages(body)
    requirement = context_requirement(
        preset if isinstance(preset, Mapping) else {}, policy, body)
    kind = str(meta.get("kind") or "primary")
    aux_kinds = {str(item) for item in (policy.get("aux_kinds") or [])}
    has_tools_field = False
    if isinstance(body, Mapping):
        has_tools_field = bool(body.get("tools") or body.get("functions"))
    response_format = body.get("response_format") if isinstance(body, Mapping) else None
    json_mode = (isinstance(response_format, Mapping)
                 and response_format.get("type") in {"json_object", "json_schema"})
    provisional = RequestFeatures(
        prompt_tokens=int(requirement["prompt_tokens"]),
        output_reserve=int(requirement["output_reserve"]),
        message_count=len(messages),
        user_turns=sum(1 for message in messages if message.get("role") == "user"),
        assistant_turns=sum(1 for message in messages if message.get("role") == "assistant"),
        tool_calls=_count_tool_calls(messages),
        tool_results=sum(1 for message in messages
                         if message.get("role") in {"tool", "function"}),
        has_tools=has_tools_field or _count_tool_calls(messages) > 0,
        has_image=any(_has_image_part(message.get("content")) for message in messages),
        json_mode=json_mode,
        is_correction=is_correction(_last_user_text(messages)),
        kind=kind,
        job=_job_name(job, meta),
        preset=_preset_name(preset),
        session=(str(meta["session"]) if meta.get("session") else None),
        project_id=(str(meta["project"]) if meta.get("project") else None),
        task_class="standard",
        hard_reasons=(),
    )
    explicit = _explicit_task_class(meta.get("task_class"))
    reasons: tuple[str, ...] = ()
    if explicit is not None:
        task_class = explicit
    elif kind in aux_kinds:
        task_class = "mechanical"
    else:
        reasons = _hard_reasons(provisional, policy)
        task_class = "hard" if reasons else "standard"
    return replace(provisional, task_class=task_class, hard_reasons=reasons,
                   explicit_task_class=explicit is not None)


def as_vector(features: RequestFeatures, dim: int = 12) -> list[float]:
    """Fixed-width feature vector for the bandit, in the documented order."""
    values = [
        1.0,
        math.log1p(max(0, features.prompt_tokens)) / LOG_PROMPT_SCALE,
        features.output_reserve / OUTPUT_RESERVE_SCALE,
        1.0 if features.has_tools else 0.0,
        features.tool_calls / TOOL_CALL_SCALE,
        1.0 if features.has_image else 0.0,
        1.0 if features.json_mode else 0.0,
        features.message_count / MESSAGE_SCALE,
        features.user_turns / USER_TURN_SCALE,
        1.0 if features.is_correction else 0.0,
        1.0 if features.task_class == "standard" else 0.0,
        1.0 if features.task_class == "hard" else 0.0,
    ]
    size = max(0, int(dim))
    if len(values) >= size:
        return values[:size]
    return values + [0.0] * (size - len(values))
