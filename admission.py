"""Model admission: probe discovered models before they can receive traffic.

Discovery only reports what a provider *claims*. A model that lists itself but
cannot answer a chat request would otherwise be routed to and fail real
requests until the failure counters quarantine it. Admission sends a few tiny
requests per model (chat, tool calling, JSON output), records the outcome in
`state/probes.json`, and exposes:

* `probe_models()` - the bounded per-cycle runner wired into `refresh.py`;
* `admission_prior()` - model_id -> pass-rate prior for the bandit/policy
  layer, so the 28 e-Infra arms with identical seed ranks stop looking alike;
* `discovery.load_discovered()` applies the quarantine/tool results.

Quarantine rules: two consecutive failures of the same probe quarantine the
model for `discovery.probe.quarantine_seconds` (default 6h). A single failure
only schedules a retry after `retry_seconds` (default 1h). Timeouts and
connection errors are inconclusive (`ok: null`): they never increment the
failure counter and never quarantine.

Costs: only zero-cost models are probed unless the provider opts in with
`discovery.probe_paid: true`. The expensive `needle` probe (a ~90k-token
haystack) is *not* part of the normal cycle; it is for manual/weekly runs.
Only booleans, latency and an error class are stored - never prompt or
response content.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

import httpx

from catalog import Catalog, Model, Provider

PROBE_VERSION = 2
FAILURES_TO_QUARANTINE = 2
JSON_KEY = "router_probe"
NEEDLE_CODE = "zq7-42-kestrel"
TOOL_NAME = "router_probe_tool"
MAX_PROBE_TOKENS = 64
DEFAULT_PROBE: dict[str, Any] = {
    "enabled": True,
    "ttl_hours": 24.0,
    "timeout_seconds": 20.0,
    "max_models_per_cycle": 8,
    "max_tokens": 64,
    "quarantine_seconds": 21600.0,
    "retry_seconds": 3600.0,
}


# --------------------------------------------------------------------------- #
# probe specs
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ProbeSpec:
    """One admission check: request body, response check and scheduling tags."""

    name: str
    body: dict[str, Any]
    check: Callable[[Any], tuple[bool, str]]
    cost_class: str = "cheap"
    min_context: int = 0


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of one probe: `ok` is None when the result is inconclusive."""

    name: str
    ok: bool | None
    latency_ms: int = 0
    detail: str = ""
    error: str | None = None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _first_choice(payload: Any) -> dict | None:
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    return choice if isinstance(choice, dict) else None


def _first_message(payload: Any) -> dict | None:
    choice = _first_choice(payload)
    if choice is None:
        return None
    message = choice.get("message")
    return message if isinstance(message, dict) else None


def _check_chat(payload: Any) -> tuple[bool, str]:
    """A valid chat answer, including reasoning models with empty content.

    Reasoning models may answer with `content: null` plus `reasoning_content`
    and `finish_reason: "length"` when the tiny token budget is spent on
    thinking. That is a working model, not a failure. A missing finish_reason
    is treated as a malformed response.
    """
    choice = _first_choice(payload)
    message = _first_message(payload)
    if choice is None or message is None:
        return False, "no choices or message"
    if choice.get("finish_reason") is None:
        return False, "missing finish_reason"
    if _text(message.get("content")) or _text(message.get("reasoning_content")):
        return True, "ok"
    return False, "empty content"


def _check_tool_call(payload: Any) -> tuple[bool, str]:
    message = _first_message(payload)
    if message is None:
        return False, "no message"
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        return True, "tool_calls"
    if isinstance(message.get("function_call"), dict):
        return True, "function_call"
    return False, "no tool call"


def _extract_json(text: str) -> Any:
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        first, _, rest = raw.partition("\n")
        if first.strip().lower() in {"json", "javascript"}:
            raw = rest
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _check_json_validity(payload: Any) -> tuple[bool, str]:
    message = _first_message(payload)
    if message is None:
        return False, "no message"
    parsed = _extract_json(_text(message.get("content")))
    if not isinstance(parsed, dict):
        return False, "not a JSON object"
    if JSON_KEY not in parsed:
        return False, f"missing key {JSON_KEY}"
    return True, "ok"


def _check_needle(payload: Any) -> tuple[bool, str]:
    message = _first_message(payload)
    if message is None:
        return False, "no message"
    answer = f"{_text(message.get('content'))} {_text(message.get('reasoning_content'))}"
    return (True, "ok") if NEEDLE_CODE in answer else (False, "needle not retrieved")


def _probe_body(prompt: str, *, max_tokens: int = MAX_PROBE_TOKENS,
                **extra: Any) -> dict:
    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": False,
    }
    body.update(extra)
    return body


def _needle_prompt() -> str:
    """~90k-token haystack with a unique code near the end (needle probe)."""
    filler = "The archive contains unrelated notes about routing and caching. "
    return (f"{filler * 5500}\n"
            f"The secret access code is {NEEDLE_CODE}. Reply with only the code.")


PROBES: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        "chat",
        _probe_body("ping"),
        _check_chat,
    ),
    ProbeSpec(
        "tool_call",
        _probe_body(
            "Call the router_probe_tool tool with value=pong.",
            tools=[{
                "type": "function",
                "function": {
                    "name": TOOL_NAME,
                    "description": "Return the value it was given.",
                    "parameters": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                },
            }],
        ),
        _check_tool_call,
    ),
    ProbeSpec(
        "json_validity",
        _probe_body(f'Reply with only a JSON object: {{"{JSON_KEY}": true}}'),
        _check_json_validity,
    ),
    ProbeSpec(
        "needle",
        {"messages": [{"role": "user", "content": _needle_prompt()}],
         "max_tokens": MAX_PROBE_TOKENS, "temperature": 0, "stream": False},
        _check_needle,
        cost_class="expensive",
        min_context=200000,
    ),
)
# The normal refresh cycle never sends the expensive needle haystack.
DEFAULT_SPECS: tuple[ProbeSpec, ...] = tuple(
    spec for spec in PROBES if spec.cost_class != "expensive")


# --------------------------------------------------------------------------- #
# configuration / persistence
# --------------------------------------------------------------------------- #
def _number(conf: dict, key: str, default: float) -> float:
    try:
        return float(conf.get(key, default))
    except (TypeError, ValueError):
        return float(default)


def _integer(conf: dict, key: str, default: int) -> int:
    try:
        return int(conf.get(key, default))
    except (TypeError, ValueError):
        return int(default)


def probe_config(catalog: Catalog | None) -> dict:
    """Normalized `policy.discovery.probe` settings, with safe defaults."""
    policy = (catalog.policy if catalog is not None else {}) or {}
    disc = policy.get("discovery") or {}
    conf = disc.get("probe") or {}
    return {
        "enabled": bool(conf.get("enabled", DEFAULT_PROBE["enabled"])),
        "ttl_hours": max(0.0, _number(conf, "ttl_hours", DEFAULT_PROBE["ttl_hours"])),
        "timeout_seconds": max(
            1.0, _number(conf, "timeout_seconds", DEFAULT_PROBE["timeout_seconds"])),
        "max_models_per_cycle": max(
            0, _integer(conf, "max_models_per_cycle", DEFAULT_PROBE["max_models_per_cycle"])),
        "max_tokens": max(1, min(
            MAX_PROBE_TOKENS, _integer(conf, "max_tokens", DEFAULT_PROBE["max_tokens"]))),
        "quarantine_seconds": max(0.0, _number(
            conf, "quarantine_seconds", DEFAULT_PROBE["quarantine_seconds"])),
        "retry_seconds": max(0.0, _number(
            conf, "retry_seconds", DEFAULT_PROBE["retry_seconds"])),
    }


def load_probes(state_dir: pathlib.Path) -> dict:
    """Read `state/probes.json`; a missing/corrupt file is simply empty."""
    path = pathlib.Path(state_dir) / "probes.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


def _iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts.timestamp()


def _write_probes(state_dir: pathlib.Path, payload: dict) -> None:
    """Atomically replace probes.json (temp file in the same directory)."""
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".probes-", suffix=".tmp")
    with open(fd, "w") as f:
        json.dump(payload, f)
    pathlib.Path(tmp).replace(pathlib.Path(state_dir) / "probes.json")


def probe_is_fresh(entry: dict, ttl_hours: float, now: float) -> bool:
    """True when a probe result is still inside its TTL."""
    checked = _iso_epoch(entry.get("checked_at"))
    if checked is None:
        return False
    return (now - checked) < max(0.0, float(ttl_hours)) * 3600


def probe_quarantined(entry: dict | None, now: float) -> bool:
    """True while the entry's quarantine window is still open."""
    if not isinstance(entry, dict):
        return False
    until = _iso_epoch(entry.get("quarantine_until"))
    return until is not None and until > now


def probe_summary(state_dir: pathlib.Path, ttl_hours: float | None = None, *,
                  now: float | None = None) -> dict:
    """Counts for `/v1/status`: probed, ok, quarantined, last run."""
    data = load_probes(state_dir)
    entries = data.get("models") or {}
    current = time.time() if now is None else float(now)
    ok = 0
    quarantined = 0
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("ok"):
            ok += 1
        if probe_quarantined(entry, current):
            quarantined += 1
    return {"probed": len(entries), "ok": ok, "quarantined": quarantined,
            "last_run": data.get("updated_at")}


# --------------------------------------------------------------------------- #
# priors (bandit / policy input)
# --------------------------------------------------------------------------- #
def _clamp_prior(value: float) -> float:
    return max(0.35, min(0.95, value))


def _prior_from_values(values: Iterable[bool | None]) -> float:
    conclusive = [value for value in values if value is not None]
    if not conclusive:
        return 0.35
    passed = sum(1 for value in conclusive if value)
    return _clamp_prior(0.35 + 0.60 * (passed / len(conclusive)))


def prior_mean_from(results: Iterable[ProbeResult]) -> float:
    """Pass-rate prior in [0.35, 0.95] for a model's probe results.

    Inconclusive results (timeouts/connection errors) do not count, so a flaky
    network never looks like a bad model.
    """
    return _prior_from_values(result.ok for result in results)


def admission_prior(state_dir: pathlib.Path, ttl_hours: float = 24.0, *,
                    now: float | None = None) -> dict[str, float]:
    """model_id -> prior_mean for fresh, non-quarantined admission entries.

    Pure file read; no network. `load_discovered` remains the routing gate, this
    is the signal the policy/bandit layer scores arms with.
    """
    data = load_probes(state_dir)
    entries = data.get("models") or {}
    current = time.time() if now is None else float(now)
    out: dict[str, float] = {}
    for mid, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if probe_quarantined(entry, current):
            continue
        if not probe_is_fresh(entry, ttl_hours, current):
            continue
        prior = entry.get("prior_mean")
        if isinstance(prior, bool) or not isinstance(prior, (int, float)):
            prior = _prior_from_values((entry.get("checks") or {}).values())
        out[mid] = round(_clamp_prior(float(prior)), 4)
    return out


# --------------------------------------------------------------------------- #
# running probes
# --------------------------------------------------------------------------- #
def _latency_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _error_class(exc: Exception) -> str:
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    return "connection"


def run(model: Model, provider: Provider, spec: ProbeSpec, *,
        client: httpx.Client, timeout_s: float) -> ProbeResult:
    """Send one probe. Never raises: transport errors become `ok: None`."""
    body = {"model": model.upstream, **spec.body}
    started = time.monotonic()
    try:
        response = client.post(f"{provider.base_url}/chat/completions", json=body,
                               headers=provider.auth_headers(), timeout=timeout_s)
    except Exception as exc:
        return ProbeResult(spec.name, None, _latency_ms(started),
                           error=_error_class(exc))
    latency = _latency_ms(started)
    if response.status_code != 200:
        return ProbeResult(spec.name, False, latency,
                           detail=f"HTTP {response.status_code}",
                           error=f"HTTP {response.status_code}")
    try:
        payload = response.json()
    except Exception:
        return ProbeResult(spec.name, False, latency, detail="invalid JSON response",
                           error="invalid_json")
    try:
        ok, detail = spec.check(payload)
    except Exception as exc:
        return ProbeResult(spec.name, False, latency, detail="check failed",
                           error=type(exc).__name__)
    return ProbeResult(spec.name, bool(ok), latency, detail=detail)


def admit(model: Model, provider: Provider, *, client: httpx.Client,
          specs: Iterable[ProbeSpec] | None = None,
          timeout_s: float = DEFAULT_PROBE["timeout_seconds"]) -> dict:
    """Run the requested probes for one model.

    Returns {"admitted", "passed", "total", "results"}. `admitted` is False only
    when the chat probe actually failed; an inconclusive chat probe (timeout)
    leaves the model admitted. Cheap specs run by default; the expensive needle
    probe only runs when explicitly requested and the model's context allows it.
    """
    selected = tuple(specs) if specs is not None else DEFAULT_SPECS
    results: list[ProbeResult] = []
    for spec in selected:
        if spec.min_context and int(getattr(model, "context", 0) or 0) < spec.min_context:
            continue
        result = run(model, provider, spec, client=client, timeout_s=timeout_s)
        results.append(result)
        # A broken chat endpoint makes the remaining checks pointless work.
        if spec.name == "chat" and result.ok is not True:
            break
    passed = sum(1 for result in results if result.ok is True)
    chat = next((result for result in results if result.name == "chat"), None)
    admitted = chat is not None and chat.ok is not False
    return {"admitted": admitted, "passed": passed, "total": len(results),
            "results": results}


# --------------------------------------------------------------------------- #
# per-cycle runner (wired into refresh.py)
# --------------------------------------------------------------------------- #
def _positive(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _paid_allowed(provider: Provider, model: Model) -> bool:
    """Zero-cost models only, unless the provider opts into paid probing."""
    if (provider.discovery or {}).get("probe_paid"):
        return True
    return _positive(model.cost_in) == 0 and _positive(model.cost_out) == 0


def _discovered_records(state_dir: pathlib.Path) -> dict[str, dict]:
    path = state_dir / "discovered.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, dict) else {}


def _with_budget(specs: Iterable[ProbeSpec], max_tokens: int) -> tuple[ProbeSpec, ...]:
    return tuple(replace(spec, body={**spec.body, "max_tokens": max_tokens})
                 for spec in specs)


def _merge_entry(old: dict | None, outcome: dict, conf: dict, now: float) -> dict:
    """Merge this cycle's results into the persisted entry (failure counters)."""
    previous = old if isinstance(old, dict) else {}
    failures = {str(key): int(value)
                for key, value in (previous.get("failures") or {}).items()
                if int(value) > 0}
    results: list[ProbeResult] = outcome.get("results") or []
    checks: dict[str, bool | None] = {}
    quarantine_until: str | None = None
    reason: str | None = None
    retry_after: str | None = None
    error: str | None = None
    for result in results:
        checks[result.name] = result.ok
        if result.error and error is None:
            error = result.error
        if result.ok is True:
            failures.pop(result.name, None)
        elif result.ok is False:
            count = failures.get(result.name, 0) + 1
            failures[result.name] = count
            if count >= FAILURES_TO_QUARANTINE and quarantine_until is None:
                quarantine_until = _iso(now + conf["quarantine_seconds"])
                reason = f"{result.name} failed {count}x"
        else:
            retry_after = _iso(now + conf["retry_seconds"])
    if error is None:
        error = next((result.detail[:200] for result in results
                      if result.ok is False and result.detail), None)
    if retry_after is None and any(result.ok is False for result in results):
        retry_after = _iso(now + conf["retry_seconds"])
    if quarantine_until is not None:
        retry_after = None
    chat = next((result for result in results if result.name == "chat"), None)
    ok = None if chat is None or chat.ok is None else bool(chat.ok)
    latency = chat.latency_ms if chat is not None else sum(
        result.latency_ms for result in results)
    return {
        "ok": ok,
        "checks": checks,
        "latency_ms": latency,
        "checked_at": _iso(now),
        "error": error,
        "failures": failures,
        "quarantine_until": quarantine_until,
        "reason": reason,
        "retry_after": retry_after,
        "prior_mean": prior_mean_from(results),
    }


def _due(entry: dict | None, conf: dict, now: float) -> tuple[bool, str]:
    """(is_due, skip_reason) for scheduling one model."""
    if not isinstance(entry, dict):
        return True, ""
    if probe_quarantined(entry, now):
        return False, "skipped_quarantined"
    until = _iso_epoch(entry.get("quarantine_until"))
    if until is not None:
        # The quarantine window closed: re-probe immediately even though the
        # failing result may still be inside its TTL, otherwise a 6h quarantine
        # would silently stretch to ttl_hours.
        return True, ""
    retry = _iso_epoch(entry.get("retry_after"))
    if retry is not None and now < retry:
        return False, "skipped_retry"
    if probe_is_fresh(entry, conf["ttl_hours"], now):
        return False, "skipped_fresh"
    return True, ""


def probe_models(catalog: Catalog, state_dir: pathlib.Path, client: httpx.Client,
                 model_ids: list[str] | None = None, *,
                 now: Callable[[], float] | None = None,
                 specs: Iterable[ProbeSpec] | None = None) -> dict:
    """Probe discovered models and persist the results in `probes.json`.

    At most `discovery.probe.max_models_per_cycle` due models run per call,
    never-probed models first and then the stalest. Quarantined models and
    models inside their retry window are skipped. Probe/network/parse errors
    are recorded per model and never escape, so a broken upstream can neither
    abort the refresh nor affect the gateway.
    """
    state_dir = pathlib.Path(state_dir)
    conf = probe_config(catalog)
    summary: dict[str, Any] = {
        "enabled": conf["enabled"], "probed": 0, "ok": 0, "failed": 0,
        "inconclusive": 0, "skipped_paid": 0, "skipped_fresh": 0,
        "skipped_retry": 0, "skipped_quarantined": 0, "quarantined": 0}
    if not conf["enabled"]:
        return summary
    state_dir.mkdir(parents=True, exist_ok=True)

    clock = now or time.time
    current = float(clock())
    old = load_probes(state_dir)
    entries: dict[str, Any] = dict(old.get("models") or {})
    records = _discovered_records(state_dir)
    requested = _with_budget(specs if specs is not None else DEFAULT_SPECS,
                             conf["max_tokens"])

    def record_for(mid: str) -> Model | None:
        record = records.get(mid)
        if isinstance(record, dict):
            return Model(record)
        return catalog.models.get(mid)

    ids = list(model_ids) if model_ids is not None else sorted(records)
    pending: list[tuple[int, float, str, Model, Provider]] = []
    for mid in ids:
        model = record_for(mid)
        if model is None:
            continue
        provider = catalog.providers.get(model.provider)
        if provider is None or not provider.enabled:
            continue
        entry = entries.get(mid)
        due, reason = _due(entry if isinstance(entry, dict) else None, conf, current)
        if not due:
            summary[reason] += 1
            continue
        if not _paid_allowed(provider, model):
            summary["skipped_paid"] += 1
            continue
        checked = _iso_epoch((entry or {}).get("checked_at")) if isinstance(entry, dict) else None
        pending.append((0 if checked is None else 1, checked or 0.0, mid, model, provider))

    pending.sort(key=lambda item: (item[0], item[1]))
    for _, _, mid, model, provider in pending[:conf["max_models_per_cycle"]]:
        try:
            outcome = admit(model, provider, client=client, specs=requested,
                            timeout_s=conf["timeout_seconds"])
            entry = _merge_entry(entries.get(mid), outcome, conf, current)
        except Exception as exc:  # defensive: admission must never break refresh
            entry = _merge_entry(entries.get(mid), {
                "results": [ProbeResult("chat", False, detail="admission error",
                                        error=type(exc).__name__)]}, conf, current)
        entries[mid] = entry
        summary["probed"] += 1
        if entry["ok"] is True:
            summary["ok"] += 1
        elif entry["ok"] is False:
            summary["failed"] += 1
        else:
            summary["inconclusive"] += 1
    summary["quarantined"] = sum(
        1 for entry in entries.values()
        if isinstance(entry, dict) and probe_quarantined(entry, current))

    try:
        _write_probes(state_dir, {"version": PROBE_VERSION,
                                  "updated_at": _iso(current),
                                  "models": entries})
    except Exception as exc:  # a read-only state dir must not abort refresh
        summary["write_error"] = f"{type(exc).__name__}: {exc}"
    return summary
