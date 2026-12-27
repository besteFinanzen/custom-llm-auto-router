"""Multi-model discussion routing for presets configured with ``mode: discussion``.

A discussion preset turns one chat request into a structured debate:

* eligible candidates are grouped by canonical model, so every participant is a
  distinct model rather than another provider of the same model;
* the top-ranked model is reserved as the judge and its canonical group is
  removed from the participant pool;
* rounds 1..R run tool-free (round 1 independently in parallel, later rounds
  critique/revision seeing the previous round), then the judge synthesizes the
  final answer with the caller's original tools;
* the debate transcript is streamed as ``reasoning_content`` / returned as
  ``message.reasoning_content`` and never stored server-side;
* each upstream call has its own usage event (unique ``event_id``) while
  sharing the parent request id and recording role/round metadata.

When fewer distinct participants remain than requested, the proxy either asks
the client to choose via an in-chat ``question`` tool call (with short-lived
in-flight state keyed by session+turn) or, when the request has no ``question``
tool, shrinks the pool down to the available models (minimum 2).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Any, cast

from fastapi.responses import JSONResponse, Response, StreamingResponse

import balance as balance_mod
from catalog import Model

DEFAULT_CONFIG: dict[str, Any] = {
    "participants": 3,
    "rounds": 2,
    "judge": "auto",
    "show_thinking": True,
}
DEFAULT_POLL_TTL_SECONDS = 600.0
DEFAULT_DEADLINE_SECONDS = 300.0
DEFAULT_MAX_COST_USD = 0.0
MAX_PARTICIPANTS = 16
MAX_ROUNDS = 10


class DiscussionError(Exception):
    def __init__(self, status: int, message: str, typ: str = "discussion_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.typ = typ


def _error(status: int, message: str, typ: str = "discussion_error",
           **extra: Any) -> JSONResponse:
    error: dict[str, Any] = {
        "message": message,
        "type": typ,
        "code": str(status),
        **extra,
    }
    return JSONResponse(status_code=status, content={"error": error})


def _bool_config(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in {"true", "1", "yes", "on"}:
            return True
        if lower in {"false", "0", "no", "off", ""}:
            return False
    return default


def config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_CONFIG)
    if isinstance(raw, Mapping):
        if "participants" in raw:
            try:
                out["participants"] = min(
                    MAX_PARTICIPANTS, max(2, int(raw["participants"])))
            except (TypeError, ValueError):
                pass
        if "rounds" in raw:
            try:
                out["rounds"] = min(MAX_ROUNDS, max(1, int(raw["rounds"])))
            except (TypeError, ValueError):
                pass
        if "show_thinking" in raw:
            out["show_thinking"] = _bool_config(
                raw["show_thinking"], bool(DEFAULT_CONFIG["show_thinking"]))
        if raw.get("judge"):
            out["judge"] = str(raw["judge"]).strip().lower() or "auto"
    return out


def _normalize_path(value: object) -> str:
    parts = [part.strip().lower() for part in str(value or "").strip().strip("/").split("/")]
    return "/".join(part for part in parts if part)


def canonical_key(rt: Any, model: Model) -> str:
    """Stable identity for the canonical model family a candidate belongs to."""
    slug = rt.model_index.canonical_by_model.get(model.id)
    if slug:
        return f"group:{slug}"
    canonical = getattr(model, "canonical", None)
    if not canonical:
        components = rt.ranks.components(model.id)
        canonical = (components.get("canonical")
                     or (components.get("data") or {}).get("canonical"))
    if isinstance(canonical, str) and canonical.strip():
        explicit = _normalize_path(canonical)
        if explicit:
            return f"explicit:{explicit}"
    raw = getattr(model, "upstream", "") or model.id
    base = _normalize_path(raw).rsplit("/", 1)[-1]
    return f"implicit:{base}"


def plan_candidates(rt: Any, candidates: list[Model]) -> dict[str, Any]:
    """Group ranked candidates by canonical model and reserve the top as judge."""
    groups: dict[str, list[Model]] = {}
    order: list[str] = []
    for model in candidates:
        key = canonical_key(rt, model)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(model)
    judge_model = candidates[0]
    judge_key = canonical_key(rt, judge_model)
    return {
        "judge_model": judge_model,
        "judge_group": groups[judge_key],
        "participant_groups": [groups[key] for key in order if key != judge_key],
    }


def has_question_tool(body: Mapping[str, Any]) -> bool:
    tools = body.get("tools")
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        if tool.get("type") == "function":
            function = tool.get("function")
            if isinstance(function, Mapping) and function.get("name") == "question":
                return True
        if tool.get("name") == "question":
            return True
    return False


def _has_question_call(message: Mapping[str, Any]) -> bool:
    if message.get("role") != "assistant":
        return False
    for call in message.get("tool_calls") or []:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function")
        if isinstance(function, Mapping) and function.get("name") == "question":
            return True
    return False


def _without_bootstrap(messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, list):
        return []
    return [
        dict(item) for item in messages
        if isinstance(item, Mapping)
        and not (item.get("role") == "system"
                 and "Router setup required" in str(item.get("content") or ""))
    ]


def strip_question_exchange(messages: Any) -> list[dict[str, Any]]:
    """Drop a trailing assistant question tool call and its tool results."""
    items: list[Any] = _without_bootstrap(messages)
    cut = len(items)
    while cut > 0 and isinstance(items[cut - 1], Mapping) \
            and items[cut - 1].get("role") == "tool":
        cut -= 1
    if cut > 0 and isinstance(items[cut - 1], Mapping) \
            and _has_question_call(items[cut - 1]):
        items = items[:cut - 1]
    return [dict(item) for item in items if isinstance(item, Mapping)]


def conversation_prefix(messages: Any) -> list[dict[str, Any]]:
    """Return the user/assistant history before any trailing tool exchange.

    Used as the identity of a discussion turn: poll answers and repeated judge
    tool continuations append tool exchanges to the same base prefix.
    """
    items: list[Any] = _without_bootstrap(messages)
    while items:
        cut = len(items)
        while cut > 0 and isinstance(items[cut - 1], Mapping) \
                and items[cut - 1].get("role") == "tool":
            cut -= 1
        if cut == len(items):
            break
        if cut > 0 and isinstance(items[cut - 1], Mapping) \
                and items[cut - 1].get("role") == "assistant" \
                and items[cut - 1].get("tool_calls"):
            items = items[:cut - 1]
            continue
        break
    return [dict(item) for item in items if isinstance(item, Mapping)]


def is_judge_tool_continuation(messages: Any) -> bool:
    """True when the caller is returning a tool result for the judge.

    Gated by a recorded judge turn in :func:`handle_discussion`, so arbitrary
    tool history without an earlier debate still runs the full discussion. A
    ``question`` tool call from the judge is a judge continuation too, unlike
    the participant short-pool poll handled before this check.
    """
    items = _without_bootstrap(messages)
    if not items:
        return False
    index = len(items) - 1
    saw_tool = False
    while index >= 0:
        item = items[index]
        if isinstance(item, Mapping) and item.get("role") == "tool":
            saw_tool = True
            index -= 1
            continue
        break
    if not saw_tool:
        return False
    while index >= 0:
        item = items[index]
        if isinstance(item, Mapping) and item.get("role") == "assistant":
            calls = item.get("tool_calls") or []
            return any(isinstance(call, Mapping) for call in calls)
        index -= 1
    return False


def turn_key(session: str | None, messages: Any) -> str:
    # conversation_prefix also removes the router's first-run setup message,
    # which is transport scaffolding rather than part of the turn identity.
    prefix = conversation_prefix(messages)
    raw = json.dumps(prefix, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(raw.encode()).hexdigest()[:24]
    return f"{session or 'anon'}:{digest}"


def _find_tool_result(messages: Any, call_id: str) -> Any:
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if (isinstance(message, Mapping) and message.get("role") == "tool"
                and message.get("tool_call_id") == call_id):
            return message.get("content")
    return None


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(str(item["text"]))
            elif item is not None:
                parts.append(json.dumps(item, default=str))
        return " ".join(parts)
    if content is None:
        return ""
    return json.dumps(content, default=str)


def _parse_poll_choice(content: Any) -> tuple[str, int | None]:
    text = _content_text(content).strip()
    lower = text.lower()
    if not lower:
        raise DiscussionError(400, "empty answer to the discussion participant question",
                              "discussion_bad_answer")
    match = re.search(r"\buse\s+(\d+)\b", lower)
    if match:
        return "use", int(match.group(1))
    negative_cancel = re.search(r"\b(?:don'?t|do\s+not|not)\s+cancel\b", lower)
    if re.search(r"\bcancel\b", lower) and not negative_cancel:
        return "cancel", None
    raise DiscussionError(
        400,
        "could not understand the answer to the discussion participant question; "
        "reply with 'Use N participants' or 'Cancel'",
        "discussion_bad_answer")


def _purge_state(rt: Any, attribute: str) -> dict[str, dict[str, Any]]:
    states = getattr(rt, attribute, None)
    if not isinstance(states, dict):
        states = {}
        setattr(rt, attribute, states)
    now = time.time()
    for key, value in list(states.items()):
        if float(value.get("expires_at") or 0) <= now:
            states.pop(key, None)
    return states


def _purge_pending(rt: Any) -> dict[str, dict[str, Any]]:
    return _purge_state(rt, "discussion_pending")


def _purge_judge_turns(rt: Any) -> dict[str, dict[str, Any]]:
    return _purge_state(rt, "discussion_judge_turns")


def _sse_chunk(payload: Mapping[str, Any]) -> bytes:
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"


def _poll_payload(model_name: str, call_id: str, args: dict[str, Any],
                  stream: bool) -> Response:
    created = int(time.time())
    call: dict[str, Any] = {
        "id": call_id,
        "type": "function",
        "function": {"name": "question", "arguments": json.dumps(args, separators=(",", ":"))},
    }
    if stream:
        chunk_id = "chatcmpl-" + uuid.uuid4().hex
        base = {"id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model_name}
        frames = [
            {**base, "choices": [{
                "index": 0, "finish_reason": None,
                "delta": {"role": "assistant", "content": None, "tool_calls": [{
                    "index": 0, "id": call_id, "type": "function",
                    "function": {"name": "question", "arguments": ""}}]}}]},
            {**base, "choices": [{
                "index": 0, "finish_reason": None,
                "delta": {"tool_calls": [{
                    "index": 0,
                    "function": {"arguments": call["function"]["arguments"]}}]}}]},
            {**base, "choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {}}]},
        ]
        done = b"data: " + b"[DONE]" + b"\n\n"
        body = b"".join(_sse_chunk(frame) for frame in frames) + done
        return Response(content=body, media_type="text/event-stream",
                        headers={"x-router-model": model_name,
                                 "x-router-discussion-poll": "1"})
    payload = {
        "id": "chatcmpl-" + uuid.uuid4().hex,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None, "tool_calls": [call]},
        }],
    }
    return JSONResponse(content=payload,
                        headers={"x-router-model": model_name,
                                 "x-router-discussion-poll": "1"})


def _request_poll(rt: Any, body: Mapping[str, Any], rec: dict[str, Any], *,
                  preset_name: str, cfg: dict[str, Any], plan: dict[str, Any],
                  session: str | None, available: int) -> Response:
    pending = _purge_pending(rt)
    key = turn_key(session, body.get("messages"))
    call_id = "call_discussion_" + uuid.uuid4().hex[:24]
    ttl = float(rt.policy.get("discussion_poll_ttl_seconds") or DEFAULT_POLL_TTL_SECONDS)
    now = time.time()
    question = (
        f"This discussion preset asks for {cfg['participants']} distinct participant "
        f"models, but only {available} distinct model(s) remain after reserving the judge. "
        f"Run the discussion with {available} participants?")
    args = {
        "questions": [{
            "header": "Discussion participants",
            "question": question,
            "options": [
                {"label": f"Use {available} participants",
                 "description": f"Continue with the {available} available distinct models."},
                {"label": "Cancel",
                 "description": "Stop and do not run the discussion."},
            ],
            "multiple": False,
        }]
    }
    pending[key] = {
        "tool_call_id": call_id,
        "preset": preset_name,
        "judge_ids": [model.id for model in plan["judge_group"]],
        "participant_groups": [
            [model.id for model in group] for group in plan["participant_groups"]
        ],
        "requested_participants": cfg["participants"],
        "available": available,
        "rounds": cfg["rounds"],
        "show_thinking": cfg["show_thinking"],
        "expires_at": now + ttl,
        "created": now,
    }
    rec["discussion_poll"] = True
    rec["discussion_available"] = available
    rt.log_decision(rec)
    return _poll_payload(str(body.get("model") or preset_name), call_id, args,
                         bool(body.get("stream")))


def _resolve_groups(rt: Any, plan: Mapping[str, Any]) -> tuple[list[Model], list[list[Model]]]:
    judge_group: list[Model] = []
    for model_id in plan.get("judge_ids") or []:
        model = rt.models.get(str(model_id))
        if model is not None:
            judge_group.append(model)
    participant_groups: list[list[Model]] = []
    for raw_group in plan.get("participant_groups") or []:
        group: list[Model] = []
        for model_id in raw_group or []:
            model = rt.models.get(str(model_id))
            if model is not None:
                group.append(model)
        if group:
            participant_groups.append(group)
    return judge_group, participant_groups


def _call_rec(base: dict[str, Any], *, role: str, round_no: int | None,
              participant: str | None = None) -> dict[str, Any]:
    rec = dict(base)
    rec["tried"] = []
    rec["rejected"] = list(base.get("rejected") or [])
    parent_id = str(base.get("request_id") or uuid.uuid4())
    seed = f"{parent_id}:discussion:{role}:{round_no}:{participant or 'judge'}"
    rec["event_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, seed))
    rec["discussion_role"] = role
    rec["discussion_round"] = round_no
    if participant is not None:
        rec["discussion_participant"] = participant
    return rec


async def _call_group(rt: Any, group: list[Model], body: dict[str, Any],
                      rec: dict[str, Any], *, stream: bool) -> tuple[Model, Response]:
    import gateway

    failure_policy = rt.policy.get("failures") or {}
    max_age = float(rt.policy.get("balance_cache_seconds", 3600))
    errors: list[str] = []
    for model in group:
        if failure_policy.get("enabled", True) and (
                rt.state.is_model_failed(model.id, failure_policy)
                or rt.state.is_provider_failed(model.provider, failure_policy)):
            rec["rejected"].append({"id": model.id,
                                    "reason": "excluded after consecutive failures"})
            continue
        provider = rt.catalog.providers.get(model.provider)
        if provider is None:
            rec["rejected"].append({"id": model.id, "reason": "unknown provider"})
            continue
        ok, balance_detail = await balance_mod.balance_ok(
            provider, rt.state, rt.client, max_age)
        if not ok:
            rec["rejected"].append(
                {"id": model.id, "reason": f"balance: {balance_detail}"})
            continue
        upstream_body = dict(body)
        upstream_body["model"] = model.upstream
        try:
            response = await gateway.proxy_call(rt, model, upstream_body, stream, rec)
            return model, response
        except gateway.UpstreamFail as failure:
            rec["tried"].append({
                "id": model.id, "status": failure.status,
                "error": failure.detail[:200],
            })
            if failure.latency_ms is not None:
                rec["latency_ms"] = failure.latency_ms
            if failure.ttft_ms is not None:
                rec["ttft_ms"] = failure.ttft_ms
            await rt.track_failure(model, rec, failure.detail, failure.status)
            errors.append(f"{model.id}: {failure.status} {failure.detail[:120]}")
    detail = "; ".join(errors) or "no eligible model in canonical group"
    raise DiscussionError(503, f"discussion call failed: {detail}", "discussion_upstream_error")


def _participant_body(base: Mapping[str, Any], messages: list[dict[str, Any]],
                      prompt: str) -> dict[str, Any]:
    body = dict(base)
    for key in ("tools", "tool_choice", "parallel_tool_calls",
                "functions", "function_call", "stream_options"):
        body.pop(key, None)
    body["stream"] = False
    body["messages"] = [*messages, {"role": "user", "content": prompt}]
    return body


def _judge_body(base: Mapping[str, Any], messages: list[dict[str, Any]],
                transcript: str, *, stream: bool) -> dict[str, Any]:
    body = dict(base)
    body["stream"] = bool(stream)
    if not stream:
        body.pop("stream_options", None)
    content = (
        "You are the judge for a structured multi-model discussion. "
        "The debate transcript is below. Synthesize the best final answer to the "
        "user's request, using the participants' reasoning where it is correct and "
        "resolving disagreements. Return only the final answer for the user.\n\n"
        + transcript)
    body["messages"] = [*messages, {"role": "user", "content": content}]
    return body


def _participant_prompt(index: int, count: int, round_no: int, rounds: int,
                        previous_round: list[dict[str, Any]]) -> str:
    if round_no == 1:
        return (
            f"You are Participant {index} of {count} in a structured multi-model "
            f"discussion (round 1 of {rounds}). Answer the user's task independently "
            "and concretely. Do not call tools; return only your answer.")
    lines = [
        f"You are Participant {index} of {count} in a structured multi-model "
        f"discussion (round {round_no} of {rounds}).",
        "Answers from the previous round:",
    ]
    for item in previous_round:
        marker = " (you)" if int(item["index"]) == index else ""
        lines.append(f"\nParticipant {item['index']}{marker} ({item['model']}):\n"
                     f"{item['answer']}")
    lines.append(
        "\nCritique the other answers, correct mistakes, and give your improved "
        "final answer to the user's task. Do not call tools; return only your answer.")
    return "\n".join(lines)


def _response_raw(response: Response | Any) -> bytes | str:
    raw = getattr(response, "body", None)
    if raw is None:
        raw = getattr(response, "content", b"")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, str):
        return raw
    return b""


def _answer_from_response(response: Response) -> str:
    raw = _response_raw(response)
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list):
        return ""
    for choice in choices:
        if not isinstance(choice, Mapping):
            continue
        message = choice.get("message")
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            return content
        reasoning = message.get("reasoning_content")
        if isinstance(reasoning, str):
            return reasoning
    return ""


def _render_transcript(participants: list[str], rounds: list[list[dict[str, Any]]],
                       judge_id: str, *, stopped: str | None = None) -> str:
    lines = [
        f"Discussion transcript: {len(participants)} participant(s), "
        f"{len(rounds)} round(s); judge: {judge_id}",
    ]
    if stopped:
        lines.append(f"Debate stopped early: {stopped}")
    for round_index, answers in enumerate(rounds, start=1):
        lines.append(f"\n=== Round {round_index} ===")
        for item in answers:
            lines.append(f"\nParticipant {item['index']} ({item['model']}):\n"
                         f"{item['answer']}")
    return "\n".join(lines)


def _reasoning_frames(model_name: str, text: str, chunk_size: int = 400) -> list[bytes]:
    frames: list[bytes] = []
    created = int(time.time())
    chunk_id = "chatcmpl-discussion-" + uuid.uuid4().hex[:16]
    if not text:
        return frames
    for start in range(0, len(text), chunk_size):
        piece = text[start:start + chunk_size]
        frames.append(_sse_chunk({
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "delta": {"reasoning_content": piece},
                         "finish_reason": None}],
        }))
    return frames


def _discussion_metadata(cfg: dict[str, Any], participants: list[str],
                         rounds: int, judge_id: str, participant_cost: float,
                         total_cost: float | None = None,
                         stopped: str | None = None,
                         tool_continuation: bool = False) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "mode": "discussion",
        "participants": participants,
        "rounds": rounds,
        "judge": judge_id,
        "participant_cost_usd": round(participant_cost, 6),
    }
    if total_cost is not None:
        meta["total_cost_usd"] = round(total_cost, 6)
    if stopped:
        meta["stopped_early"] = stopped
    if tool_continuation:
        meta["tool_continuation"] = True
    return meta


def _remember_judge_turn(rt: Any, rec: dict[str, Any], messages: list[dict[str, Any]],
                         *, preset_name: str, cfg: dict[str, Any],
                         judge_group: list[Model], participant_ids: list[str],
                         rounds: int, participant_cost: float,
                         stopped: str | None) -> None:
    ttl = float(rt.policy.get("discussion_poll_ttl_seconds") or DEFAULT_POLL_TTL_SECONDS)
    _purge_judge_turns(rt)[turn_key(rec.get("session"), messages)] = {
        "preset": preset_name,
        "judge_ids": [model.id for model in judge_group],
        "participants": participant_ids,
        "rounds": rounds,
        "show_thinking": cfg.get("show_thinking", True),
        "participant_cost_usd": participant_cost,
        "stopped": stopped,
        "expires_at": time.time() + ttl,
    }


async def _run_debate(rt: Any, body: dict[str, Any], rec: dict[str, Any], *,
                      stream: bool, preset_name: str, cfg: dict[str, Any],
                      messages: list[dict[str, Any]], judge_group: list[Model],
                      participant_groups: list[list[Model]]) -> Response:
    import gateway

    started = time.monotonic()
    deadline_seconds = float(rt.policy.get("discussion_deadline_seconds")
                             or DEFAULT_DEADLINE_SECONDS)
    deadline = started + deadline_seconds
    max_cost = float(rt.policy.get("discussion_max_cost_usd") or DEFAULT_MAX_COST_USD)
    rounds_count = cfg["rounds"]
    participant_count = min(len(participant_groups), cfg["participants"])
    groups = participant_groups[:participant_count]
    participant_ids = [
        str(group[0].id) for group in groups
    ]
    judge_model = judge_group[0]
    participant_cost = 0.0
    all_rounds: list[list[dict[str, Any]]] = []
    previous_round: list[dict[str, Any]] = []
    stopped: str | None = None

    for round_no in range(1, rounds_count + 1):
        if time.monotonic() >= deadline:
            stopped = "deadline"
            break
        if max_cost > 0 and participant_cost >= max_cost:
            stopped = "cost_cap"
            break

        async def one(index: int, group: list[Model],
                     round_number: int = round_no,
                     prior: list[dict[str, Any]] = previous_round):
            participant_key = canonical_key(rt, group[0])
            call_rec = _call_rec(rec, role="participant", round_no=round_number,
                                 participant=participant_key)
            call_rec["discussion_preset"] = preset_name
            call_rec["discussion_participant_index"] = index
            prompt = _participant_prompt(index, participant_count, round_number,
                                         rounds_count, prior)
            request_body = _participant_body(body, messages, prompt)
            model, response = await _call_group(
                rt, group, request_body, call_rec, stream=False)
            answer = _answer_from_response(response)
            return {
                "index": index,
                "model": model.id,
                "answer": answer,
                "cost": float(call_rec.get("cost_usd") or 0.0),
            }

        tasks = [one(index, group) for index, group in enumerate(groups, start=1)]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failures = [item for item in results if isinstance(item, BaseException)]
        if failures:
            failure = failures[0]
            if isinstance(failure, DiscussionError):
                rec["error"] = failure.message
                rt.log_decision(rec)
                return _error(failure.status, failure.message, failure.typ,
                              discussion={"mode": "discussion", "preset": preset_name})
            rec["error"] = f"{type(failure).__name__}: {failure}"
            rt.log_decision(rec)
            return _error(503, f"discussion participant failed: {rec['error']}",
                          "discussion_upstream_error")
        answers = sorted([item for item in results if isinstance(item, dict)],
                         key=lambda item: int(item["index"]))
        for item in answers:
            participant_cost += float(item.get("cost") or 0.0)
        all_rounds.append(answers)
        previous_round = answers
        if time.monotonic() >= deadline:
            stopped = "deadline"
            break
        if max_cost > 0 and participant_cost >= max_cost:
            stopped = "cost_cap"
            break

    if not all_rounds:
        rec["error"] = "discussion produced no participant answers"
        rt.log_decision(rec)
        return _error(503, rec["error"], "discussion_empty")

    transcript = _render_transcript(participant_ids, all_rounds, judge_model.id,
                                    stopped=stopped)
    judge_rec = _call_rec(rec, role="judge", round_no=None)
    judge_rec["discussion_preset"] = preset_name
    judge_request = _judge_body(body, messages, transcript, stream=stream)
    try:
        judge_model, judge_response = await _call_group(
            rt, judge_group, judge_request, judge_rec, stream=stream)
    except DiscussionError as exc:
        rec["error"] = exc.message
        rt.log_decision(rec)
        return _error(
            exc.status, exc.message, exc.typ,
            discussion={
                "mode": "discussion",
                "preset": preset_name,
                "participants": participant_ids,
                "rounds": len(all_rounds),
                "participant_cost_usd": round(participant_cost, 6),
            })
    except Exception as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
        rt.log_decision(rec)
        return _error(
            503, f"discussion judge failed: {rec['error']}",
            "discussion_upstream_error",
            discussion={
                "mode": "discussion",
                "preset": preset_name,
                "participants": participant_ids,
                "rounds": len(all_rounds),
                "participant_cost_usd": round(participant_cost, 6),
            })

    _remember_judge_turn(
        rt, rec, messages, preset_name=preset_name, cfg=cfg,
        judge_group=judge_group, participant_ids=participant_ids,
        rounds=len(all_rounds), participant_cost=participant_cost,
        stopped=stopped)

    base_meta = _discussion_metadata(
        cfg, participant_ids, len(all_rounds), judge_model.id, participant_cost,
        stopped=stopped)
    headers = {
        "x-router-model": judge_model.id,
        "x-router-discussion": json.dumps(base_meta, separators=(",", ":")),
        **gateway._extra_headers(rec),
    }

    if stream:
        show_thinking = bool(cfg.get("show_thinking", True))
        media_type = judge_response.headers.get("content-type", "text/event-stream")

        async def combined() -> AsyncIterator[bytes]:
            if show_thinking:
                for frame in _reasoning_frames(judge_model.id, transcript):
                    yield frame
            held_done: bytes | None = None
            iterator = cast(Any, judge_response).body_iterator
            async for frame in iterator:
                if b"[DONE]" in frame:
                    held_done = frame
                    continue
                yield frame
            total = participant_cost + float(judge_rec.get("cost_usd") or 0.0)
            meta = _discussion_metadata(
                cfg, participant_ids, len(all_rounds), judge_model.id,
                participant_cost, total_cost=total, stopped=stopped)
            yield _sse_chunk({
                "id": "chatcmpl-discussion-" + uuid.uuid4().hex[:16],
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": judge_model.id,
                "choices": [],
                "discussion": meta,
            })
            if held_done is not None:
                yield held_done

        response_headers = {**headers}
        response_headers["x-router-discussion"] = json.dumps(
            base_meta, separators=(",", ":"))
        return StreamingResponse(combined(), media_type=media_type,
                                 headers=response_headers)

    raw = _response_raw(judge_response)
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    total_cost = participant_cost + float(judge_rec.get("cost_usd") or 0.0)
    meta = _discussion_metadata(
        cfg, participant_ids, len(all_rounds), judge_model.id,
        participant_cost, total_cost=total_cost, stopped=stopped)
    if isinstance(payload, dict):
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict) and cfg.get("show_thinking", True):
                message["reasoning_content"] = transcript
        payload["discussion"] = meta
        headers["x-router-discussion"] = json.dumps(meta, separators=(",", ":"))
        headers["x-router-cost-usd"] = f"{total_cost:.6f}"
        return JSONResponse(content=payload, headers=headers)
    headers["x-router-discussion"] = json.dumps(meta, separators=(",", ":"))
    headers["x-router-cost-usd"] = f"{total_cost:.6f}"
    return Response(content=raw, media_type="application/json", headers=headers)


async def handle_discussion(rt: Any, *, body: dict[str, Any], rec: dict[str, Any],
                            stream: bool, preset_name: str,
                            candidates: list[Model],
                            raw_config: Mapping[str, Any] | None) -> Response:
    """Handle one discussion-preset request (poll/resume or full debate)."""
    cfg = config(raw_config)
    messages = body.get("messages")
    session = rec.get("session")
    key = turn_key(session, messages)
    pending_map = _purge_pending(rt)
    pending = pending_map.get(key)

    # Detect a follow-up carrying the answer to a previous participant poll.
    if pending is not None:
        tool_call_id = str(pending.get("tool_call_id") or "")
        result = _find_tool_result(messages, tool_call_id) if tool_call_id else None
        if result is not None:
            pending_map.pop(key, None)
            try:
                choice, requested_count = _parse_poll_choice(result)
            except DiscussionError as exc:
                rec["error"] = exc.message
                rt.log_decision(rec)
                return _error(exc.status, exc.message, exc.typ)
            if choice == "cancel":
                rec["error"] = "discussion cancelled by user"
                rec["outcome"] = "cancelled"
                rt.log_decision(rec)
                return _error(409, "discussion cancelled by user", "discussion_cancelled")
            judge_group, participant_groups = _resolve_groups(rt, pending)
            available = len(participant_groups)
            if available < 2 or not judge_group:
                message = (
                    f"discussion preset '{preset_name}' cannot run: fewer than 2 "
                    "distinct participant models remain after reserving the judge")
                rec["error"] = message
                rt.log_decision(rec)
                return _error(400, message, "discussion_short_pool")
            target = available
            if requested_count is not None:
                target = max(2, min(available, requested_count))
            cfg = config({
                "participants": target,
                "rounds": pending.get("rounds", cfg["rounds"]),
                "judge": "auto",
                "show_thinking": pending.get("show_thinking", cfg["show_thinking"]),
            })
            clean_messages = strip_question_exchange(messages)
            return await _run_debate(
                rt, body, rec, stream=stream, preset_name=preset_name, cfg=cfg,
                messages=clean_messages, judge_group=judge_group,
                participant_groups=participant_groups)

    plan = plan_candidates(rt, candidates)
    judge_group = plan["judge_group"]
    participant_groups = plan["participant_groups"]

    judge_turn = (
        _purge_judge_turns(rt).get(key)
        if is_judge_tool_continuation(messages) else None)
    if judge_turn is not None:
        stored_group: list[Model] = []
        for model_id in judge_turn.get("judge_ids") or []:
            model = rt.models.get(str(model_id))
            if model is not None:
                stored_group.append(model)
        if stored_group:
            judge_group = stored_group
        judge_rec = _call_rec(rec, role="judge", round_no=None)
        judge_rec["discussion_preset"] = preset_name
        judge_rec["discussion_tool_continuation"] = True
        try:
            judge_model, judge_response = await _call_group(
                rt, judge_group, body, judge_rec, stream=stream)
        except DiscussionError as exc:
            rec["error"] = exc.message
            rt.log_decision(rec)
            return _error(exc.status, exc.message, exc.typ)
        except Exception as exc:
            rec["error"] = f"{type(exc).__name__}: {exc}"
            rt.log_decision(rec)
            return _error(503, f"discussion judge failed: {rec['error']}",
                          "discussion_upstream_error")

        ttl = float(rt.policy.get("discussion_poll_ttl_seconds")
                    or DEFAULT_POLL_TTL_SECONDS)
        judge_turn["expires_at"] = time.time() + ttl
        participants = [str(item) for item in (judge_turn.get("participants") or [])]
        rounds_count = int(judge_turn.get("rounds") or 0)
        participant_cost = float(judge_turn.get("participant_cost_usd") or 0.0)
        meta = _discussion_metadata(
            cfg, participants, rounds_count, judge_model.id, participant_cost,
            tool_continuation=True)
        headers = {
            "x-router-model": judge_model.id,
            "x-router-discussion": json.dumps(meta, separators=(",", ":")),
        }
        if stream:
            media_type = judge_response.headers.get("content-type", "text/event-stream")

            async def continued() -> AsyncIterator[bytes]:
                held_done: bytes | None = None
                iterator = cast(Any, judge_response).body_iterator
                async for frame in iterator:
                    if b"DONE]" in frame:
                        held_done = frame
                        continue
                    yield frame
                total = participant_cost + float(judge_rec.get("cost_usd") or 0.0)
                final_meta = _discussion_metadata(
                    cfg, participants, rounds_count, judge_model.id, participant_cost,
                    total_cost=total, tool_continuation=True)
                yield _sse_chunk({
                    "id": "chatcmpl-discussion-" + uuid.uuid4().hex[:16],
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": judge_model.id,
                    "choices": [],
                    "discussion": final_meta,
                })
                if held_done is not None:
                    yield held_done

            return StreamingResponse(continued(), media_type=media_type, headers=headers)

        raw = _response_raw(judge_response)
        total = participant_cost + float(judge_rec.get("cost_usd") or 0.0)
        meta["total_cost_usd"] = round(total, 6)
        headers["x-router-discussion"] = json.dumps(meta, separators=(",", ":"))
        headers["x-router-cost-usd"] = f"{total:.6f}"
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            payload["discussion"] = meta
            return JSONResponse(content=payload, headers=headers)
        return Response(content=raw, media_type="application/json", headers=headers)

    available = len(participant_groups)
    if available < 2 or not judge_group:
        message = (
            f"discussion preset '{preset_name}' needs at least 2 distinct participant "
            f"models besides the judge; only {available} distinct model(s) are eligible")
        rec["error"] = message
        rt.log_decision(rec)
        return _error(400, message, "discussion_short_pool",
                      discussion={"available_participants": available})

    requested_participants = cfg["participants"]
    if available < requested_participants:
        if has_question_tool(body):
            return _request_poll(
                rt, body, rec, preset_name=preset_name, cfg=cfg, plan=plan,
                session=session, available=available)
        cfg = {**cfg, "participants": available}

    clean_messages = strip_question_exchange(messages)
    return await _run_debate(
        rt, body, rec, stream=stream, preset_name=preset_name, cfg=cfg,
        messages=clean_messages, judge_group=judge_group,
        participant_groups=participant_groups)
