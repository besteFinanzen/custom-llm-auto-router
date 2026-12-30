"""Model scoring and eligibility, per the routing policy.

request effort (preset) -> cost/context/score filters -> highest-ranked eligible model.

Context management is part of routing: the prompt is estimated from the request
body, an output reserve and safety headroom are added, and models whose effective
context window is smaller are rejected.  The context floor is dynamic: policy
`context_tiers` maps prompt size to the smallest usable window, so small prompts
can take small-context models while large ones keep the preset minimum.  Aux/
compaction requests use the same rule, so a large conversation is never compacted
by a tiny-context model.

Ranks come from state/ranks.json (Artificial Analysis + opencode.ai/data, via
refresh.py); public benchmark snapshots from state/benchmarks.json enrich the
components.  catalog seed_rank is the prior for unmatched AA data; rank_override
always wins.
"""
from __future__ import annotations

import json
import math
import pathlib
from collections.abc import Mapping
from typing import Any

from balance import capacity_reason
from catalog import EFFORT_LEVELS, Catalog, Model, Provider, normalize_efforts
from state import State


# Dynamic context floor: `policy.context_tiers` maps an upper bound on the estimated
# prompt size to the smallest context window a request may use, so small prompts can
# take small-context models while large prompts still require large windows.
def _effective_context_floor(preset: Mapping, policy: Mapping, prompt_tokens: int) -> int:
    tiers = policy.get("context_tiers") or []
    bounded = sorted(
        (t for t in tiers if t.get("max_prompt") is not None),
        key=lambda t: int(t["max_prompt"]),
    )
    for tier in bounded:
        if prompt_tokens <= int(tier["max_prompt"]):
            floor = tier.get("floor")
            if floor is not None:
                return int(floor)
    for tier in tiers:
        if tier.get("default"):
            floor = tier.get("floor")
            if floor is not None:
                return int(floor)
    return int(preset.get("min_context") or 0)


WEIGHT_IN = 0.75  # blended cost = 0.75*input + 0.25*output ($/1M)
DEFAULT_CONTEXT_HEADROOM = 1.1
DEFAULT_OUTPUT_RESERVE = 4096
MAX_OUTPUT_RESERVE = 32768
JOB_METRIC_MIN_SAMPLES = 5  # job latency/success floors need this many observations


def blended_cost(cost_in: float, cost_out: float) -> float:
    return WEIGHT_IN * cost_in + (1 - WEIGHT_IN) * cost_out


class Ranks:
    def __init__(self, path: pathlib.Path):
        self.path = path / "ranks.json"
        self.data: dict = {"models": {}, "unmatched": [], "fetched_at": None}
        self.benchmarks: dict = {"models": {}, "sources": {}}
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except Exception:
                pass
        benchmark_path = self.path.parent / "benchmarks.json"
        if benchmark_path.exists():
            try:
                self.benchmarks = json.loads(benchmark_path.read_text())
            except Exception:
                pass

    def components(self, model_id: str) -> dict:
        """Merged benchmark + Artificial Analysis/OpenCode components."""
        base = dict((self.data.get("models") or {}).get(model_id, {}))
        try:
            from worktracker.benchmarks import components as benchmark_components
            extra = benchmark_components(model_id, self.benchmarks)
        except Exception:
            extra = {}
        return {**extra, **base}

    def benchmark_names(self) -> list[str]:
        """Sorted numeric component keys available across all known models.

        These are the individual benchmarks the ordering UI can sort by:
        ``aa_*`` / ``oc_*`` from Artificial Analysis/opencode plus the public
        source names (aider_polyglot, swebench, terminalbench, bfcl, livebench).
        """
        names: set[str] = set()
        for group in (self.data.get("models") or {}, self.benchmarks.get("models") or {}):
            for values in group.values():
                for key, value in (values or {}).items():
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        names.add(str(key))
        return sorted(names)

    def scores(self, model_id: str) -> dict[str, float]:
        """Numeric benchmark components for one model, rounded for display."""
        out: dict[str, float] = {}
        for key, value in self.components(model_id).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[str(key)] = round(float(value), 2)
        return out


def _components(model: Model, ranks: Ranks) -> dict:
    return ranks.components(model.id)


def _component(model: Model, ranks: Ranks, key: str) -> float | None:
    value = _components(model, ranks).get(key)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def score_details(model: Model, preset: dict, ranks: Ranks,
                  job: Mapping | None = None) -> tuple[float | None, int]:
    """Return ``(benchmark score, measured component count)``.

    A missing benchmark is not a score: ``seed_rank`` is only an ordering prior
    for unmeasured models and must never masquerade as a measured 30.0.  Manual
    ``rank_override`` remains authoritative and counts as full coverage
    (``len(weights)`` components), so it is never demoted by `prefer_coverage`
    ranking just because one number was entered by hand.
    """
    weights = dict(preset.get("weights") or {})
    if model.rank_override is not None and not job:
        return float(model.rank_override), max(1, len(weights))
    if job and job.get("weights"):
        weights.update({str(k): float(v) for k, v in job["weights"].items()})
    total = weight_sum = 0.0
    measured = 0
    for key, w in weights.items():
        val = _component(model, ranks, key)
        if val is None:
            continue
        total += float(w) * val
        weight_sum += float(w)
        measured += 1
    if weight_sum == 0:
        return None, 0
    return total / weight_sum, measured


def score(model: Model, preset: dict, ranks: Ranks, job: Mapping | None = None) -> float | None:
    return score_details(model, preset, ranks, job)[0]


def _ranking_key(model: Model, rank: float | None, measured: int,
                 cost: float, *, prefer_coverage: bool = False) -> tuple:
    """Measured models first by score/coverage, then unmeasured models by prior."""
    if rank is not None:
        if prefer_coverage:
            return (0, -measured, -rank, cost, model.id)
        return (0, -rank, -measured, cost, model.id)
    return (1, -float(getattr(model, "seed_rank", 0) or 0), 0, cost, model.id)


def effective(model: Model, ranks: Ranks) -> tuple[float, float, int, bool]:
    """(cost_in, cost_out, context, tools) with ranks.json data overriding catalog.

    `:free` upstreams are always free: models.dev sometimes lists only the paid
    base model, and stale price data must not push free models over a $0 ceiling.
    An explicit cost_override still wins.
    """
    d = ranks.components(model.id).get("data") or {}
    if model.cost_override is not None:
        cost_in = cost_out = float(model.cost_override)
    elif str(getattr(model, "upstream", "")).endswith(":free"):
        cost_in = cost_out = 0.0
    else:
        cost_in = float(d.get("cost_in", model.cost_in))
        cost_out = float(d.get("cost_out", model.cost_out))
    return (
        cost_in,
        cost_out,
        int(d.get("context", model.context)),
        bool(d.get("tools", model.tools)),
    )


def efforts_for(model: Model, ranks: Ranks) -> list[str] | None:
    """Effort levels the model accepts, or None when nothing is known.

    Provider discovery/catalog data wins; the models.dev snapshot in ranks.json
    only fills models whose provider did not report effort support.
    """
    raw = getattr(model, "efforts", None)
    if raw is None:
        d = ranks.components(model.id).get("data") or {}
        raw = d.get("efforts")
    return normalize_efforts(raw)


def nearest_effort(requested: str, supported: list[str] | tuple[str, ...]) -> str | None:
    """Closest supported level to the requested one; ties pick the cheaper level.

    Ordering is EFFORT_LEVELS (minimal < low < medium < high < xhigh), so a
    router asking for a level the model lacks still gets a sensible depth
    instead of a rejected request.
    """
    req = normalize_efforts(requested)
    sup = normalize_efforts(supported)
    if not req or not sup:
        return None
    target = EFFORT_LEVELS.index(req[0])
    return min(sup, key=lambda level: (abs(EFFORT_LEVELS.index(level) - target),
                                       EFFORT_LEVELS.index(level)))


def cache_input_cost(model: Model, ranks: Ranks) -> float:
    """USD per 1M cached prompt tokens, falling back to the normal input price."""
    d = ranks.components(model.id).get("data") or {}
    if model.cost_override is not None:
        return float(model.cost_override)
    if str(getattr(model, "upstream", "")).endswith(":free"):
        return 0.0
    if d.get("cost_cache_in") is not None:
        return float(d["cost_cache_in"])
    explicit = getattr(model, "cost_cache_in", None)
    if explicit is not None:
        return float(explicit)
    return float(d.get("cost_in", model.cost_in))


def eligibility_reason(
        model: Model, ranks: Ranks, state: State,
        providers: Mapping[str, Provider], policy: Mapping,
        blocklist: set[str], *,
        cost_ceiling: float | int | None = None,
        context_floor: int = 0,
        require_tools: bool = False,
        job_floors: Mapping[str, float] | None = None,
        max_latency: float | None = None,
        min_success: float | None = None,
        metrics: Mapping[str, Mapping] | None = None) -> str | None:
    """First routing-policy reason this model is ineligible, or None.

    Shared by preset ranking and canonical/alias routing so every route applies
    the same disabled/blocklist/context/tools/cooldown/failure/balance-capacity
    checks.  Preset-specific limits (max_cost, job floors) are optional and off by
    default.
    """
    prov = providers[model.provider]
    cost_in, cost_out, context, tools = effective(model, ranks)
    observed = (metrics or {}).get(model.id) or {}
    if model.id in blocklist:
        return "blocklisted"
    if not model.enabled:
        return "model disabled in catalog"
    if not prov.enabled:
        return (f"provider disabled (missing {prov.api_key_env})"
                if prov.api_key_env and not prov.api_key else "provider disabled in catalog")
    if cost_ceiling is not None and blended_cost(cost_in, cost_out) > float(cost_ceiling):
        return (f"over cost ceiling "
                f"({blended_cost(cost_in, cost_out):.2f} > {cost_ceiling})")
    if context < context_floor:
        return (f"context too small ({context} < required {context_floor}: "
                "prompt + output reserve)")
    if require_tools and not tools:
        return "no tool calling"
    if job_floors:
        missing = next((f"{key}={_component(model, ranks, key)} < {value}"
                        for key, value in job_floors.items()
                        if (_component(model, ranks, key) or 0.0) < value
                        and _component(model, ranks, key) is not None), None)
        if missing:
            return f"below job score floor ({missing})"
    # Job latency/success floors need enough samples to mean anything;
    # below the minimum the model is judged on other criteria only.
    enough = int(observed.get("rt_requests") or 0) >= JOB_METRIC_MIN_SAMPLES
    if (max_latency is not None and enough
            and observed.get("rt_latency_p95_ms") is not None
            and float(observed["rt_latency_p95_ms"]) > float(max_latency)):
        return (f"latency p95 {float(observed['rt_latency_p95_ms']):.0f}ms "
                f"> {float(max_latency):.0f}ms")
    if (min_success is not None and enough
            and observed.get("rt_success_rate") is not None
            and float(observed["rt_success_rate"]) < float(min_success) * 100):
        return (f"success rate {float(observed['rt_success_rate']):.1f}% "
                f"< {float(min_success) * 100:.1f}%")
    if (rem := state.cooldown_remaining(model.id)) > 0:
        reason = state.cooldown_reason(model.id)
        return (f"{reason} ({rem:.0f}s left)" if reason
                else f"cooling down ({rem:.0f}s left)")
    failures = policy.get("failures") or {}
    if failures.get("enabled", True) and state.is_model_failed(model.id, failures):
        return "model excluded after consecutive failures"
    if failures.get("enabled", True) and state.is_provider_failed(model.provider, failures):
        return f"provider {model.provider} excluded after consecutive failures"
    # Local caps (budget/rate_only) are enforced here too so the model list and the
    # router agree on availability; remote balances use the last fetched value.
    balance_issue = capacity_reason(prov, state)
    if balance_issue:
        return balance_issue
    return None


# Rejections that clear themselves: a cooldown expires, a daily cap resets at
# midnight, and a failure exclusion is dropped once the model succeeds again.
_TRANSIENT_REASONS = (
    "cooling down",
    "too many concurrent connections",
    "daily token budget reached",
    "daily cost budget reached",
    "daily request cap reached",
)


def transient_rejection(reason: str | None) -> bool:
    """True when a rejection reason is self-clearing rather than a mismatch."""
    if not reason:
        return False
    return (reason.startswith(_TRANSIENT_REASONS)
            or reason.endswith("excluded after consecutive failures"))


def _text_length(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        total = 0
        for part in value:
            if isinstance(part, Mapping):
                if part.get("type") in {"image_url", "image", "input_image"}:
                    total += 4000  # rough image token cost
                elif isinstance(part.get("text"), str):
                    total += len(part["text"])
                else:
                    total += len(json.dumps(part, default=str))
            else:
                total += _text_length(part)
        return total
    if isinstance(value, Mapping):
        return len(json.dumps(value, default=str))
    return 0


def estimate_prompt_tokens(body: Mapping | None) -> int:
    """Cheap, provider-agnostic prompt size estimate (chars/4 + structure)."""
    if not isinstance(body, Mapping):
        return 0
    chars = 0
    for message in body.get("messages") or []:
        if not isinstance(message, Mapping):
            continue
        chars += _text_length(message.get("content"))
        chars += _text_length(message.get("tool_calls"))
        chars += len(str(message.get("role") or ""))
    chars += _text_length(body.get("tools"))
    chars += _text_length(body.get("system"))
    chars += _text_length(body.get("prompt"))
    chars += len(str(body.get("response_format") or ""))
    return max(1, math.ceil(chars / 4) + 32)


def context_requirement(preset: Mapping, policy: Mapping,
                        body: Mapping | None) -> dict:
    prompt = estimate_prompt_tokens(body)
    headroom = float(preset.get("context_headroom")
                     or policy.get("context_headroom") or DEFAULT_CONTEXT_HEADROOM)
    requested_output = int(body.get("max_completion_tokens")
                           or body.get("max_tokens") or 0) if isinstance(body, Mapping) else 0
    reserve = (requested_output if requested_output > 0
               else int(policy.get("output_reserve_tokens") or DEFAULT_OUTPUT_RESERVE))
    reserve = max(512, min(reserve, MAX_OUTPUT_RESERVE))
    required = int(math.ceil(prompt * max(1.0, headroom)) + reserve)
    effective_floor = _effective_context_floor(preset, policy, prompt)
    required = max(required, effective_floor)
    return {
        "prompt_tokens": prompt,
        "output_reserve": reserve,
        "headroom": headroom,
        "required_context": required,
        "min_context": int(preset.get("min_context") or 0),
    }


def fit_context_requirement(requirement: Mapping, available_context: int, *,
                            floor: int = 0) -> dict | None:
    """Clamp a context requirement so the largest eligible window can serve it.

    The output reserve (and, only when unavoidable, the safety headroom) is
    reduced so a request whose prompt genuinely fits is served instead of
    failing solely because ``max_tokens`` or the padding pushed prompt + reserve
    just past every eligible model's context.  Returns ``None`` when the prompt
    itself cannot fit, or when the policy floor for this prompt size is larger
    than every available window.
    """
    prompt = int(requirement.get("prompt_tokens") or 0)
    available = int(available_context or 0)
    if prompt <= 0 or available <= 0:
        return None
    required_floor = int(floor or 0)
    if required_floor and available < required_floor:
        return None
    min_reserve = 512
    if prompt + min_reserve > available:
        return None
    requested_reserve = int(requirement.get("output_reserve") or 0)
    headroom = max(1.0, float(requirement.get("headroom") or 1.0))
    safe_prompt = math.ceil(prompt * headroom)
    reserve = min(requested_reserve, max(min_reserve, available - safe_prompt))
    used_headroom = headroom
    if safe_prompt + reserve > available:
        # Preserve room for output by dropping the safety headroom instead of
        # rejecting a prompt that truly fits.
        used_headroom = 1.0
        reserve = min(requested_reserve, max(min_reserve, available - prompt))
        safe_prompt = available - reserve
    required = max(safe_prompt + reserve, required_floor)
    if required > available:
        return None
    adjusted = dict(requirement)
    adjusted.update({
        "output_reserve": reserve,
        "headroom": used_headroom,
        "required_context": required,
        "requested_output_reserve": requested_reserve,
        "requested_required_context": int(requirement.get("required_context") or 0),
    })
    # Mark the relaxation only when something actually changed, so callers
    # (decision log, upstream max_tokens clamp) know the reserve was reduced.
    if reserve < requested_reserve or used_headroom < headroom:
        adjusted["clamped"] = True
    return adjusted


def _preset_for_job(preset: dict, job: Mapping | None) -> dict:
    if not job:
        return preset
    merged = dict(preset)
    if job.get("weights"):
        merged["weights"] = {**(preset.get("weights") or {}),
                             **{str(k): float(v) for k, v in job["weights"].items()}}
    if job.get("max_cost") is not None:
        merged["max_cost"] = min(float(preset["max_cost"]), float(job["max_cost"]))
    if job.get("min_context") is not None:
        merged["min_context"] = max(int(preset.get("min_context") or 0),
                                    int(job["min_context"]))
    if job.get("require_tools") is not None:
        merged["require_tools"] = bool(job["require_tools"]) or bool(preset.get("require_tools"))
    return merged


def rank_candidates(catalog: Catalog, preset_name: str, ranks: Ranks, state: State,
                    models: dict[str, Model] | None = None, *,
                    required_context: int | None = None,
                    job: Mapping | None = None,
                    metrics: Mapping[str, Mapping] | None = None,
                    require_tools: bool | None = None,
                    ignore_order: bool = False):
    """Returns (ordered candidates, rejected list) for decision logging.

    `models` is the candidate universe (curated catalog + discovered); defaults to
    catalog models.  `job` adds per-job score floors, weights and latency/success
    constraints.  `required_context` is the estimated prompt + output reserve.
    `require_tools` comes from the request itself: a preset that merely tolerates
    tool calling must still not pick a model that cannot serve it.
    """
    preset = _preset_for_job(catalog.presets[preset_name], job)
    need_tools = bool(preset.get("require_tools")) or bool(require_tools)
    source = models if models is not None else catalog.models
    floors = {str(k): float(v) for k, v in (job or {}).get("min_scores", {}).items()}
    max_latency = (job or {}).get("max_latency_p95_ms")
    min_success = (job or {}).get("min_success_rate")
    # required_context already folds in the policy's dynamic context tiers; when it is
    # absent (e.g. cost estimates) the preset's own minimum applies. An explicit job
    # floor is always honoured, even when the prompt tiers would allow smaller windows.
    context_floor = (int(required_context) if required_context is not None
                     else int(preset.get("min_context") or 0))
    if job and job.get("min_context") is not None:
        context_floor = max(context_floor, int(job["min_context"]))
    chosen: list[tuple[tuple, Model]] = []
    rejected: list[dict] = []
    for m in source.values():
        reason = eligibility_reason(
            m, ranks, state, catalog.providers, catalog.policy, catalog.blocklist,
            cost_ceiling=preset.get("max_cost"),
            context_floor=context_floor,
            require_tools=need_tools,
            job_floors=floors or None,
            max_latency=max_latency,
            min_success=min_success,
            metrics=metrics)
        if reason:
            rejected.append({"id": m.id, "reason": reason})
        else:
            cost_in, cost_out, _, _ = effective(m, ranks)
            rank, measured = score_details(m, preset, ranks, job)
            chosen.append((_ranking_key(
                m, rank, measured, blended_cost(cost_in, cost_out),
                prefer_coverage=bool(preset.get("prefer_coverage"))), m))
    # Measured benchmark scores come first, highest first; unmeasured models
    # follow in seed-prior order. Ties within either group go to the cheaper model.
    chosen.sort(key=lambda t: t[0])
    # A preset may pin an explicit ordered allow-list (`candidates`); when it is
    # set, only those models are routed and in exactly that order, so availability
    # walks the list in sequence. `on_no_match: error` yields nothing instead of
    # falling back. Without `candidates`, the benchmark score order above applies.
    ordered = ([str(x).strip() for x in (preset.get("candidates") or []) if str(x).strip()]
               if not ignore_order else [])
    if ordered:
        index = {mid: i for i, mid in enumerate(ordered)}
        eligible = [t for t in chosen if t[1].id in index]
        eligible.sort(key=lambda t: index[t[1].id])
        if eligible or str(preset.get("on_no_match") or "fallback") == "error":
            rejected.extend(
                {"id": t[1].id, "reason": "not_in_preset"}
                for t in chosen if t[1].id not in index)
            return [m for _, m in eligible], rejected
    return [m for _, m in chosen], rejected


def largest_context(catalog: Catalog, ranks: Ranks,
                    models: dict[str, Model] | None = None, *,
                    preset_name: str | None = None,
                    state: State | None = None,
                    job: Mapping | None = None,
                    metrics: Mapping[str, Mapping] | None = None,
                    require_tools: bool | None = None) -> dict:
    """Largest context the given universe can offer.

    Without a preset this is the absolute maximum. With ``preset_name`` and a
    state, models blocked by cost, tools, cooldown, failures or capacity are
    ignored: a huge-context model that cannot actually serve the preset must not
    make the context error claim that a 4M-token model was available.
    """
    source = models if models is not None else catalog.models
    pool = list(source.values())
    if preset_name is not None and state is not None:
        preset = _preset_for_job(catalog.presets[preset_name], job)
        ordered = [str(x).strip() for x in (preset.get("candidates") or [])
                   if str(x).strip()]
        # A pinned router that fails closed can only ever use its allow-list.
        if ordered and str(preset.get("on_no_match") or "fallback") == "error":
            pool = [source[mid] for mid in ordered if mid in source]
        need_tools = bool(preset.get("require_tools")) or bool(require_tools)
        floors = {str(k): float(v)
                  for k, v in (job or {}).get("min_scores", {}).items()}
        usable: list[Model] = []
        for model in pool:
            reason = eligibility_reason(
                model, ranks, state, catalog.providers, catalog.policy,
                catalog.blocklist,
                cost_ceiling=preset.get("max_cost"),
                context_floor=0,  # this helper is about every *other* constraint
                require_tools=need_tools,
                job_floors=floors or None,
                max_latency=(job or {}).get("max_latency_p95_ms"),
                min_success=(job or {}).get("min_success_rate"),
                metrics=metrics)
            if reason is None:
                usable.append(model)
        pool = usable
    best: tuple[int, str | None] = (0, None)
    for model in pool:
        context = effective(model, ranks)[2]
        if context > best[0]:
            best = (context, model.id)
    return {"context": best[0], "model": best[1]}


def _capacity_limited(catalog: Catalog, state: State, models: Mapping[str, Model] | None,
                      rejected: list[dict]) -> bool:
    """True when the preset lost candidates because a provider is out of capacity.

    Escalating around an exhausted daily budget/rate cap would silently spend on a
    costlier provider, so a capacity-limited preset fails closed instead.  A model
    is capacity-blocked exactly when its rejection reason equals the reason
    :func:`balance.capacity_reason` reports for its provider.
    """
    source = models if models is not None else catalog.models
    for item in rejected:
        mid = item.get("id")
        if not isinstance(mid, str):
            continue
        model = source.get(mid)
        if model is None:
            continue
        prov = catalog.providers.get(model.provider)
        if prov is not None and capacity_reason(prov, state) == item.get("reason"):
            return True
    return False


def rank_for_request(catalog: Catalog, preset_name: str, ranks: Ranks, state: State,
                     models: dict[str, Model] | None, body: Mapping | None, *,
                     job: Mapping | None = None,
                     metrics: Mapping[str, Mapping] | None = None,
                     allow_escalation: bool = True) -> dict:
    """Context-aware ranking with preset escalation.

    If the requested preset has no model with enough context, presets are tried
    in ascending cost order (never falling back to a smaller context window).
    """
    requirement = context_requirement(catalog.presets[preset_name], catalog.policy, body)
    # Tool calling is a property of the request, not only of the preset: a preset
    # that tolerates tools must still not answer a tool-bearing call with a model
    # that cannot call them (OpenRouter answers 404 "no endpoints support tool
    # use").  When no tool-capable model is eligible the call is still served
    # without tools and the decision records the relaxation.
    need_tools = bool((body or {}).get("tools"))
    candidates, rejected = rank_candidates(
        catalog, preset_name, ranks, state, models,
        required_context=requirement["required_context"], job=job, metrics=metrics,
        require_tools=need_tools)
    tools_relaxed = False
    if not candidates and need_tools:
        candidates, rejected = rank_candidates(
            catalog, preset_name, ranks, state, models,
            required_context=requirement["required_context"], job=job, metrics=metrics,
            require_tools=False)
        tools_relaxed = bool(candidates)
    if not candidates and any("context too small" in str(item.get("reason"))
                              for item in rejected):
        # A request can be rejected only because the requested output reserve or
        # safety headroom pushed prompt + reserve just past the largest eligible
        # model. Try fitting the requirement before escalating or failing: keep
        # the headroom and shrink the reserve to the largest eligible window, and
        # only drop the headroom if that still leaves room for output.
        prompt = int(requirement.get("prompt_tokens") or 0)
        floor = _effective_context_floor(
            _preset_for_job(catalog.presets[preset_name], job), catalog.policy, prompt)
        if job and job.get("min_context") is not None:
            floor = max(floor, int(job["min_context"]))
        tool_options = [need_tools, False] if need_tools else [False]
        for fit_tools in tool_options:
            largest = largest_context(
                catalog, ranks, models, preset_name=preset_name, state=state,
                job=job, metrics=metrics, require_tools=fit_tools)
            adjusted = fit_context_requirement(requirement, largest["context"], floor=floor)
            if adjusted is None:
                continue
            fitted, fitted_rejected = rank_candidates(
                catalog, preset_name, ranks, state, models,
                required_context=adjusted["required_context"], job=job, metrics=metrics,
                require_tools=fit_tools)
            if fitted:
                candidates, rejected = fitted, fitted_rejected
                requirement = adjusted
                if need_tools and not fit_tools:
                    tools_relaxed = True
                break
    result = {
        "preset": preset_name,
        "requested_preset": preset_name,
        "escalated": False,
        "tools_relaxed": tools_relaxed,
        "candidates": candidates,
        "rejected": rejected,
        "context": requirement,
    }
    if candidates or not allow_escalation:
        return result
    # A user-defined ordered router with `on_no_match: error` must fail closed
    # instead of escalating into an unrelated preset.
    requested = catalog.presets[preset_name]
    if requested.get("escalate") is False:
        return result
    if (requested.get("candidates")
            and str(requested.get("on_no_match") or "fallback") == "error"):
        return result
    # An exhausted provider budget is a hard stop, not a reason to reach for a
    # pricier preset: fail closed with the requested preset's rejections instead.
    if _capacity_limited(catalog, state, models, rejected):
        return result
    # Escalation must never downgrade: only presets at least as expensive as
    # the requested one are considered, cheapest first.
    budget = float(catalog.presets[preset_name].get("max_cost") or 0.0)
    order = sorted(
        (name for name in catalog.presets
         if name != preset_name
         and float(catalog.presets[name].get("max_cost") or 0.0) >= budget),
        key=lambda name: float(catalog.presets[name]["max_cost"]))
    for name in order:
        alt, alt_rejected = rank_candidates(
            catalog, name, ranks, state, models,
            required_context=requirement["required_context"], job=job, metrics=metrics,
            require_tools=need_tools)
        if alt:
            result.update(preset=name, escalated=True, candidates=alt, rejected=alt_rejected)
            return result
    return result


def context_error(catalog: Catalog, ranks: Ranks, preset_name: str,
                  requirement: Mapping, models: dict[str, Model] | None = None,
                  *, largest: Mapping | None = None) -> dict:
    largest = dict(largest) if largest is not None else largest_context(catalog, ranks, models)
    return {
        "error": {
            "message": (
                f"Request needs about {requirement['prompt_tokens']} prompt tokens plus a "
                f"{requirement['output_reserve']}-token output reserve "
                f"({requirement['required_context']} tokens required), but no eligible model "
                f"in preset '{preset_name}' fits; largest available context is "
                f"{largest['context']} tokens ({largest['model']})."
            ),
            "type": "context_error",
            "code": "context_too_large",
            "param": "messages",
            "context": dict(requirement),
            "largest_context": largest,
            "fix": (
                "The router automatically reduces the output reserve when the prompt itself "
                "fits, so this error means the prompt alone won't fit any eligible model. "
                "Reduce attachments/history, enable compaction with a "
                "larger-context preset, or raise the preset's max_cost so larger-context "
                "models become eligible."
            ),
        }
    }


def preview_job(catalog: Catalog, ranks: Ranks, state: State,
                models: dict[str, Model] | None, job: Mapping,
                metrics: Mapping[str, Mapping] | None = None,
                body: Mapping | None = None) -> dict:
    preset_name = job.get("base_preset") or "medium"
    requirement = context_requirement(catalog.presets[preset_name], catalog.policy, body)
    candidates, rejected = rank_candidates(
        catalog, preset_name, ranks, state, models,
        required_context=requirement["required_context"], job=job, metrics=metrics,
        require_tools=bool((body or {}).get("tools")))
    eligible = []
    for model in candidates[:25]:
        cost_in, cost_out, context, tools = effective(model, ranks)
        observed = (metrics or {}).get(model.id) or {}
        model_score = score(model, catalog.presets[preset_name], ranks, job)
        eligible.append({
            "id": model.id, "provider": model.provider,
            "score": round(model_score, 2) if model_score is not None else None,
            "cost_blended": round(blended_cost(cost_in, cost_out), 4),
            "cost_in": cost_in, "cost_out": cost_out, "context": context,
            "tools": tools, "metrics": observed,
        })
    return {
        "base_preset": preset_name,
        "context": requirement,
        "eligible": eligible,
        "rejected": rejected[:100],
        "would_route": eligible[0]["id"] if eligible else None,
        "on_no_match": job.get("on_no_match", "error"),
        "ok": bool(eligible) or job.get("on_no_match") != "error",
    }


def preset_estimate(catalog: Catalog, preset_name: str, ranks: Ranks, state: State,
                    models: dict[str, Model] | None = None, *,
                    job: Mapping | None = None,
                    metrics: Mapping[str, Mapping] | None = None) -> dict:
    """Approximate cost of the preset: what the top eligible model costs per 1M tokens."""
    preset = catalog.presets[preset_name]
    candidates, rejected = rank_candidates(catalog, preset_name, ranks, state, models,
                                           job=job, metrics=metrics)
    recovering = sum(1 for item in rejected
                     if transient_rejection(str(item.get("reason") or "")))
    # Advertise a window the client can compact against: a positive configured
    # floor is the guaranteed minimum (and stays advertised even while the pool
    # is momentarily empty, e.g. during a cooldown), otherwise the smallest
    # context actually present in the candidate pool.  With no floor and an
    # empty pool there is nothing to advertise.
    min_context = int(preset.get("min_context") or 0)
    if min_context > 0:
        advertised = min_context
    elif candidates:
        advertised = min(effective(m, ranks)[2] for m in candidates)
    else:
        advertised = None
    est = {
        "preset": preset_name,
        "max_cost": preset["max_cost"],           # ceiling ($/1M blended)
        "context": advertised,
        "candidates": len(candidates),
        # A router whose every candidate is merely cooling down is still worth
        # offering: the cooldown expires and the next request can use it, so the
        # model list keeps advertising it.  Only a preset whose candidates fail
        # on their merits (cost ceiling, context, tools, config) disappears.
        "available": bool(candidates) or recovering > 0,
        "cooling": not candidates and recovering > 0,
        "top_model": None,
        "approx_cost_per_1m": None,
        "approx_cost_in": None,
        "approx_cost_out": None,
    }
    if candidates:
        cost_in, cost_out, _, _ = effective(candidates[0], ranks)
        est.update(
            top_model=candidates[0].id,
            approx_cost_per_1m=round(blended_cost(cost_in, cost_out), 4),
            approx_cost_in=cost_in,
            approx_cost_out=cost_out,
        )
    return est
