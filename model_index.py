"""Canonical model index and provider aliases.

Every curated and discovered model is reachable in two ways:

* **canonical** — a provider-independent slug (no ``/``) that routes across every
  provider serving the same upstream model, cheapest blended cost first.  Groups
  come from an explicit ``canonical`` field on :class:`catalog.Model`; otherwise
  the last path segment of the upstream id is used, with deterministic
  vendor-prefixed encoding when that segment is ambiguous or reserved.  Only
  models that **two or more providers** serve get a canonical slug: with a single
  provider there is no failover to gain, so the model stays reachable as its
  ``provider/upstream`` alias instead of duplicating every entry in ``/v1/models``.
* **alias** — the model's catalog id (``provider/upstream``, possibly with more
  slashes).  An alias pins exactly one provider/upstream and never falls back to
  another provider.

Presets are owned by :mod:`selector`; this module only resolves their names so
the gateway can keep ``low``/``router/low`` precedence over canonical/alias ids.
"""
from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from catalog import EFFORT_LEVELS, Model
from selector import (
    Ranks,
    blended_cost,
    context_requirement,
    effective,
    efforts_for,
    eligibility_reason,
    score,
)
from state import State

# A single neutral weighting gives every model one benchmark score for the
# inventory UI: it drives the picker's "best first" order and the "sort by
# benchmark" action, independent of any one preset's tuning.
_INVENTORY_WEIGHTS = {
    "aa_intelligence": 0.30,
    "aa_coding": 0.30,
    "aa_agentic": 0.20,
    "oc_retention": 0.10,
    "oc_popularity": 0.10,
}


@dataclass
class _ProviderFallback:
    """Provider view for tests/indices built without a full catalog."""

    id: str
    enabled: bool = True
    api_key_env: str | None = None
    api_key: str | None = None
    priority: int = 0
    trains_on_data: str = "unknown"


@dataclass
class _Family:
    """Models that normalize to the same upstream (or explicit canonical) model."""

    explicit: str | None
    base: str
    raw_paths: list[str] = field(default_factory=list)
    models: list[Model] = field(default_factory=list)

    @property
    def raw_path(self) -> str:
        return min(self.raw_paths) if self.raw_paths else self.base


def _normalize_path(value: object) -> str:
    parts = [part.strip().lower() for part in str(value or "").strip().strip("/").split("/")]
    return "/".join(part for part in parts if part)


def _normalize_explicit(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    path = _normalize_path(value)
    return path or None


class ModelIndex:
    """Built view of canonical groups, aliases and model-list entries."""

    def __init__(
        self,
        models: Mapping[str, Model],
        presets: Mapping[str, Mapping],
        ranks: Ranks,
        *,
        providers: Mapping[str, Any] | None = None,
        policy: Mapping[str, Any] | None = None,
        blocklist: set[str] | None = None,
    ) -> None:
        self.models = dict(models)
        self.presets = dict(presets or {})
        self.ranks = ranks
        self.providers: dict[str, Any] = dict(providers or {})
        self.policy = dict(policy or {})
        self.blocklist = set(blocklist or ())
        for model in self.models.values():
            self.providers.setdefault(model.provider, _ProviderFallback(model.provider))
        self.canonical_groups: dict[str, list[Model]] = {}
        self.canonical_by_model: dict[str, str] = {}
        self.aliases: dict[str, Model] = {}
        self.encoded_aliases: dict[str, Model] = {}
        self._build()

    # ---- construction ----------------------------------------------------
    def _build(self) -> None:
        families: dict[tuple[str, str], _Family] = {}
        for model_id in sorted(self.models):
            model = self.models[model_id]
            if getattr(model, "alias_only", False):
                continue
            raw_path = _normalize_path(getattr(model, "upstream", "") or model_id)
            if not raw_path:
                continue
            canonical = getattr(model, "canonical", None)
            if not canonical:
                components = self.ranks.components(model.id)
                canonical = (components.get("canonical")
                             or (components.get("data") or {}).get("canonical"))
            explicit = _normalize_explicit(canonical)
            if explicit:
                key = ("explicit", explicit)
                # Prefer the readable last segment; _choose_slug falls back to
                # vendor--base (and then the full encoded path) on collisions.
                base = explicit.rsplit("/", 1)[-1]
            else:
                # Same last path segment across providers -> same canonical model.
                base = raw_path.rsplit("/", 1)[-1]
                key = ("implicit", base)
            family = families.get(key)
            if family is None:
                family = _Family(explicit=explicit, base=base)
                families[key] = family
            if raw_path not in family.raw_paths:
                family.raw_paths.append(raw_path)
            family.models.append(model)

        taken: set[str] = set(self.presets)
        # Explicit canonical ids win ties; then process implicit families in a
        # deterministic order so duplicate bases always produce the same slug.
        ordered = sorted(
            families.values(),
            key=lambda family: (0 if family.explicit else 1,
                                family.explicit or family.base,
                                family.raw_path),
        )
        for family in ordered:
            if len(self._family_providers(family)) < 2:
                continue
            slug = self._choose_slug(family, taken)
            if slug is None:
                continue
            taken.add(slug)
            group = sorted(family.models, key=self._sort_key)
            self.canonical_groups[slug] = group
            for model in group:
                self.canonical_by_model[model.id] = slug

        # Aliases must never shadow presets or canonical ids.
        for model_id in sorted(self.models):
            if model_id in self.presets or model_id in self.canonical_groups:
                continue
            self.aliases[model_id] = self.models[model_id]
        # OpenCode model ids cannot contain ``/`` (it splits on the first one),
        # so the plugin encodes aliases as ``provider--upstream``. Accept that
        # spelling too, unless it would shadow a preset or canonical slug.
        for alias, model in sorted(self.aliases.items()):
            encoded = alias.replace("/", "--")
            if (encoded in self.presets or encoded in self.canonical_groups
                    or encoded in self.aliases):
                continue
            self.encoded_aliases[encoded] = model

    @staticmethod
    def _family_providers(family: _Family) -> set[str]:
        """Distinct providers serving one upstream model.

        Canonical routing exists to fail over between providers, so a family
        with a single provider keeps only its alias id: a canonical slug there
        would add a second, never-failing-over entry to ``/v1/models`` and to
        the Models tab for no benefit.
        """
        return {str(getattr(model, "provider", "") or "") for model in family.models}

    def _choose_slug(self, family: _Family, taken: set[str]) -> str | None:
        base = family.base
        if base and "/" not in base and base not in taken and base not in self.presets:
            return base
        for candidate in self._encoded_candidates(family):
            if (candidate and "/" not in candidate and candidate not in taken
                    and candidate not in self.presets):
                return candidate
        return None

    @staticmethod
    def _encoded_candidates(family: _Family) -> list[str]:
        """Deterministic fallbacks when the plain last-segment slug is taken."""
        candidates: list[str] = []
        vendors = {
            raw_path.split("/", 1)[0]
            for raw_path in family.raw_paths if "/" in raw_path
        }
        if not vendors:
            vendors = {_normalize_path(model.provider) for model in family.models}
        if family.base:
            for vendor in sorted(v for v in vendors if v):
                candidates.append(f"{vendor}--{family.base}")
            for provider in sorted({_normalize_path(model.provider)
                                    for model in family.models}):
                if provider:
                    candidates.append(f"{provider}--{family.base}")
        for raw_path in sorted(family.raw_paths):
            encoded_raw = raw_path.replace("/", "--")
            if encoded_raw and encoded_raw != family.base:
                candidates.append(encoded_raw)
        for model_id in sorted(model.id for model in family.models):
            encoded_id = _normalize_path(model_id).replace("/", "--")
            if encoded_id:
                candidates.append(encoded_id)
        return list(dict.fromkeys(candidates))

    def _sort_key(self, model: Model) -> tuple[float, int, float, str]:
        """Cheapest blended cost, then provider priority, then seed rank."""
        cost_in, cost_out, _, _ = effective(model, self.ranks)
        provider = self.providers.get(model.provider)
        priority = int(getattr(provider, "priority", 0) or 0)
        return (blended_cost(cost_in, cost_out), -priority,
                -float(getattr(model, "seed_rank", 0) or 0), model.id)

    # ---- resolution ------------------------------------------------------
    def resolve(self, requested: str) -> dict[str, Any] | None:
        """Resolve a requested model id: direct -> preset -> canonical -> alias."""
        if not isinstance(requested, str) or not requested:
            return None
        if requested.startswith("direct/"):
            parts = requested.split("/", 2)
            if len(parts) == 3 and parts[1]:
                return {"kind": "direct", "requested": requested,
                        "provider": parts[1], "upstream": parts[2]}
            return None
        # Presets keep precedence, including the historical router/<preset> form.
        if requested in self.presets:
            return {"kind": "preset", "requested": requested, "preset": requested}
        if requested.startswith("router/") and requested[len("router/"):] in self.presets:
            return {"kind": "preset", "requested": requested,
                    "preset": requested[len("router/"):]}
        if requested in self.canonical_groups:
            return {"kind": "canonical", "requested": requested, "canonical": requested}
        if requested in self.aliases:
            return {"kind": "alias", "requested": requested, "alias": requested,
                    "model": self.aliases[requested],
                    "canonical": self.canonical_by_model.get(requested)}
        encoded = self.encoded_aliases.get(requested)
        if encoded is not None:
            return {"kind": "alias", "requested": requested, "alias": encoded.id,
                    "model": encoded,
                    "canonical": self.canonical_by_model.get(encoded.id)}
        # Handle ~ prefix for OpenRouter "Latest" models (e.g. ~Latest)
        if requested.startswith("~"):
            # The alias's last segment is exactly this ~-prefixed name (e.g. ~Latest)
            for alias, model in self.aliases.items():
                if alias.split("/")[-1] == requested:
                    return {"kind": "alias", "requested": requested, "alias": alias,
                            "model": model,
                            "canonical": self.canonical_by_model.get(alias)}
            # Also check for canonical groups with this short name (without ~)
            plain_name = requested[1:]
            if plain_name in self.canonical_groups:
                return {"kind": "canonical", "requested": requested, "canonical": plain_name}
        return None

    # ---- eligibility -----------------------------------------------------
    def fallback_preset(self) -> str:
        name = str(self.policy.get("canonical_fallback_preset") or "medium")
        if name in self.presets:
            return name
        for candidate in ("medium", *self.presets):
            if candidate in self.presets:
                return str(candidate)
        return next(iter(self.presets), "")

    def context_requirement(self, body: Mapping | None = None) -> dict:
        preset = self.presets.get(self.fallback_preset()) or {}
        return context_requirement(preset, self.policy, body)

    def candidates(
        self,
        requested: str | Model,
        state: State | None,
        body: Mapping | None = None,
        *,
        required_context: int | None = None,
        require_tools: bool | None = None,
        metrics: Mapping[str, Mapping] | None = None,
        cost_ceiling: float | int | None = None,
    ) -> tuple[list[Model], list[dict]]:
        """Eligible models for a canonical slug or alias id.

        Canonical ids return the whole group cheapest-first; aliases return only
        their pinned model.  ``cost_ceiling`` is off by default because canonical
        and alias requests are explicit and bypass preset ceilings.
        """
        source: list[Model]
        if isinstance(requested, Model):
            source = [requested]
        elif requested in self.canonical_groups:
            source = list(self.canonical_groups[requested])
        elif requested in self.aliases:
            source = [self.aliases[requested]]
        else:
            resolved = self.resolve(requested)
            if resolved and resolved["kind"] == "canonical":
                source = list(self.canonical_groups[resolved["canonical"]])
            elif resolved and resolved["kind"] == "alias":
                source = [resolved["model"]]
            else:
                return [], []
        if required_context is None:
            required_context = int(self.context_requirement(body).get("required_context") or 0)
        if require_tools is None:
            require_tools = bool((body or {}).get("tools"))
        return self._filter(
            source, state,
            required_context=required_context,
            require_tools=require_tools,
            metrics=metrics,
            cost_ceiling=cost_ceiling,
        )

    def _filter(
        self,
        source: list[Model],
        state: State | None,
        *,
        required_context: int,
        require_tools: bool,
        metrics: Mapping[str, Mapping] | None = None,
        cost_ceiling: float | int | None = None,
    ) -> tuple[list[Model], list[dict]]:
        accepted: list[Model] = []
        rejected: list[dict] = []
        for model in source:
            reason = None
            if state is not None:
                reason = eligibility_reason(
                    model, self.ranks, state, self.providers, self.policy,
                    self.blocklist,
                    cost_ceiling=cost_ceiling,
                    context_floor=required_context,
                    require_tools=require_tools,
                    metrics=metrics)
            if reason:
                rejected.append({"id": model.id, "reason": reason})
            else:
                accepted.append(model)
        accepted.sort(key=self._sort_key)
        return accepted, rejected

    # ---- model list ------------------------------------------------------
    def list_models(
        self,
        state: State | None = None,
        *,
        preset_estimates: Mapping[str, Mapping] | None = None,
        created: int | None = None,
    ) -> list[dict]:
        """Presets first, then canonical models, then provider aliases."""
        now = int(time.time()) if created is None else int(created)
        data: list[dict] = []
        seen: set[str] = set()

        for name in self.presets:
            if name in seen:
                continue
            estimate = dict((preset_estimates or {}).get(name) or {})
            router = {**self._base_router("preset"), **estimate}
            router["kind"] = "preset"
            router["source"] = "preset"
            preset_cfg = self.presets.get(name) or {}
            pinned = [str(x).strip() for x in (preset_cfg.get("candidates") or [])
                      if str(x).strip()]
            router["on_no_match"] = str(preset_cfg.get("on_no_match") or "fallback")
            discussion_mode = str(preset_cfg.get("mode") or "").strip().lower()
            router["mode"] = discussion_mode or "standard"
            if discussion_mode == "discussion":
                router["discussion"] = dict(preset_cfg.get("discussion") or {})
            router["effort"] = str(preset_cfg.get("effort") or "") or None
            # A preset accepts every level: the gateway maps the requested one to
            # the nearest level the model it routes to supports. Clients build
            # per-request effort variants from this list.
            router["efforts"] = list(EFFORT_LEVELS)
            if pinned:
                router["ordered"] = True
                router["candidate_ids"] = pinned
            if self.policy.get("only_no_train"):
                # every candidate has passed the provider-level policy filter
                router["trains_on_data"] = "no"
            if estimate:
                router["preset_estimate"] = estimate
                # A router that only lost its candidates to cooldowns or daily
                # caps keeps advertising itself; hiding it would disable the
                # model in clients at the one moment it is about to recover.
                router["available"] = bool(
                    estimate.get("available", estimate.get("candidates")))
            data.append({"id": name, "object": "model", "created": now,
                         "owned_by": "router", "router": router})
            seen.add(name)

        for slug in sorted(self.canonical_groups):
            if slug in seen:
                continue
            group = self.canonical_groups[slug]
            available = self._available(group, state)
            top = available[0] if available else group[0]
            data.append(self._model_entry(
                slug, "canonical", slug, top,
                available=bool(available), created=now))
            seen.add(slug)

        for alias in sorted(self.aliases):
            if alias in seen:
                continue
            model = self.aliases[alias]
            available = self._available([model], state)
            data.append(self._model_entry(
                alias, "alias", self.canonical_by_model.get(alias), model,
                available=bool(available), created=now))
            seen.add(alias)

        return data

    def _available(self, models: list[Model], state: State | None) -> list[Model]:
        accepted, _ = self._filter(
            models, state, required_context=0, require_tools=False)
        return accepted

    @staticmethod
    def _base_router(kind: str) -> dict[str, Any]:
        return {
            "kind": kind,
            "canonical": None,
            "provider": None,
            "upstream": None,
            "cost_in": None,
            "cost_out": None,
            "blended_cost": None,
            "context": None,
            "output": None,
            "tools": None,
            "efforts": None,
            "image": None,
            "alias_only": None,
            "trains_on_data": None,
            "source": kind,
            "available": True,
        }

    def _model_entry(
        self,
        model_id: str,
        kind: str,
        canonical: str | None,
        model: Model,
        *,
        available: bool,
        created: int,
    ) -> dict:
        cost_in, cost_out, context, tools = effective(model, self.ranks)
        router = self._base_router(kind)
        router.update({
            "canonical": canonical,
            "provider": model.provider,
            "upstream": model.upstream,
            "cost_in": cost_in,
            "cost_out": cost_out,
            "blended_cost": round(blended_cost(cost_in, cost_out), 6),
            "context": context,
            "output": int(getattr(model, "output", 8192) or 0),
            "tools": tools,
            "efforts": efforts_for(model, self.ranks),
            "image": bool(getattr(model, "image", False)),
            "alias_only": bool(getattr(model, "alias_only", False)),
            "trains_on_data": str(getattr(
                self.providers.get(model.provider), "trains_on_data", "unknown")),
            "source": str(getattr(model, "source", "curated") or "curated"),
            "available": bool(available),
            "score": (None if (raw_score := score(
                model, {"weights": _INVENTORY_WEIGHTS}, self.ranks)) is None
                else round(raw_score, 4)),
            "scores": self.ranks.scores(model.id),
        })
        return {
            "id": model_id,
            "object": "model",
            "created": created,
            "owned_by": "router" if kind == "canonical" else model.provider,
            "router": router,
        }
