"""Load catalog.yaml (+ optional .env) into runtime config objects."""
from __future__ import annotations

import os
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parent

DATA_POLICY_VALUES = ("no", "yes", "unknown")

# Reasoning effort is a first-class routing knob. The five levels are ordered
# from cheapest/shallowest to deepest; providers that publish a superset (e.g.
# "max") are folded into this scale so a router setting always maps somewhere.
EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
DEFAULT_EFFORTS = ("low", "medium", "high")
_EFFORT_ALIASES = {"max": "xhigh", "maximum": "xhigh", "x-high": "xhigh",
                   "extra-high": "xhigh", "xhigh": "xhigh"}


def normalize_efforts(value: object) -> list[str] | None:
    """Canonical supported-effort list, or ``None`` when the data is unknown.

    ``True`` means the model can reason but publishes no level list; the OpenAI
    low/medium/high trio is the safest common subset.  ``False`` and an empty
    list mean the model cannot select an effort level at all.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return list(DEFAULT_EFFORTS) if value else []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return None
    out: list[str] = []
    for item in value:
        level = str(item or "").strip().lower()
        level = _EFFORT_ALIASES.get(level, level)
        if level in EFFORT_LEVELS and level not in out:
            out.append(level)
    return out


def normalize_flag(value: object, default: bool = True) -> bool:
    """Parse a YAML/JSON boolean, tolerating the strings the admin API sends."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def normalize_data_policy(value: object) -> str:
    """Normalize a provider's ``trains_on_data`` declaration.

    Only an explicit ``no`` counts as safe for the "no training data" routing
    switch; anything missing or unrecognized is treated as ``unknown`` so a
    typo can never silently opt a provider into the safe set. YAML parses the
    bare words ``no``/``yes`` as booleans, so map those back before the text
    check; otherwise a documented ``trains_on_data: no`` would read ``unknown``.
    """
    if value is False:
        return "no"
    if value is True:
        return "yes"
    text = str(value or "").strip().lower()
    return text if text in DATA_POLICY_VALUES else "unknown"


def load_dotenv(path: pathlib.Path | None = None) -> None:
    """Populate os.environ from a KEY=VALUE file (no override of existing env)."""
    p = path or ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if v:
            os.environ.setdefault(k.strip(), v)


class Provider:
    key_locked: bool = False
    key_error: bool = False

    def __init__(self, pid: str, cfg: dict):
        self.id = pid
        self.base_url = cfg["base_url"].rstrip("/")
        self.api_key_env = cfg.get("api_key_env")
        self.api_key = os.environ.get(self.api_key_env) if self.api_key_env else None
        self.key_source = "env" if self.api_key and self.api_key_env else "none"
        # explicit enabled:false wins (e.g. a key that is valid only inside the
        # vendor's own client); otherwise env unset => provider disabled.
        # The explicit flag is kept so an encrypted secret can enable a provider
        # that was disabled only because its env var was absent.
        self.explicit_enabled = cfg.get("enabled") if "enabled" in cfg else None
        if self.explicit_enabled is not None:
            self.enabled = bool(self.explicit_enabled)
        else:
            self.enabled = bool(self.api_key) if self.api_key_env else True
        self.balance = cfg.get("balance") or {"type": "none"}
        self.headers = cfg.get("headers") or {}
        self.discovery = cfg.get("discovery") or {}
        # Ask streaming upstreams for a final usage chunk by default; providers
        # that reject stream_options can opt out here.
        self.stream_usage = bool(cfg.get("stream_usage", True))
        # optional: discovery URL when the OpenAI-compatible base differs from the
        # models-list endpoint (e.g. opencode.ai: /inference/openai/v1 vs /inference/v1)
        self.models_url = cfg.get("models_url")
        # Tie-breaker for canonical same-model routing: higher wins among equal costs.
        self.priority = int(cfg.get("priority", 0) or 0)
        # Operator declaration: does this provider train on submitted prompts?
        # ``no`` is the only value that passes the no-training-data switch.
        self.trains_on_data = normalize_data_policy(cfg.get("trains_on_data"))
        # Some free allocations sit behind a gateway (e.g. LiteLLM) that stamps
        # a nominal ``usage.cost`` from its own price map. When the operator
        # says that reported cost is not real spend, bill the catalog price.
        self.trust_reported_cost = normalize_flag(
            cfg.get("trust_reported_cost"), True)
        # models.dev key used for costs/limits/canonical ids (defaults to the
        # provider id when a snapshot has that key).
        self.mdev_provider = str(cfg.get("mdev_provider") or "").strip() or None
        # Local Ollama/vLLM gateways are allowed only with this explicit opt-in.
        self.allow_private = bool(cfg.get("allow_private", False))

    def set_secret_key(self, key: str, source: str = "secret") -> None:
        self.api_key = key
        self.key_source = source
        self.key_locked = False
        self.key_error = False
        if self.explicit_enabled is None:
            self.enabled = True

    def auth_headers(self) -> dict:
        h = dict(self.headers)
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h


class Model:
    # Declared here so type checkers see the attributes the catalog YAML always
    # supplies; ``__init__`` still copies arbitrary extra keys via setattr.
    id: str
    provider: str
    upstream: str
    cost_cache_in: float | None

    def __init__(self, cfg: dict):
        self.rank_override = None
        self.cost_override = None
        self.mdev_id = None
        self.aa_slug = None
        self.oc_id = None
        self.image = False
        self.output = 8192
        # canonical groups the same upstream model across providers (a slug is
        # only minted when at least two providers serve it, since a lone provider
        # offers no failover); alias_only keeps a model reachable by provider
        # alias but out of canonical routing.
        self.canonical = None
        self.alias_only = False
        self.source = "curated"
        # None = unknown, [] = model cannot select an effort level, otherwise
        # the levels the provider accepts (see EFFORT_LEVELS).
        self.efforts: list[str] | None = None
        for k, v in cfg.items():
            setattr(self, k, v)
        self.enabled = cfg.get("enabled", True)
        self.cost_in = float(cfg.get("cost_in", 0))
        self.cost_out = float(cfg.get("cost_out", 0))
        self.cost_cache_in = (float(cfg["cost_cache_in"])
                              if cfg.get("cost_cache_in") is not None else None)
        self.seed_rank = float(cfg.get("seed_rank", 0))
        self.context = int(cfg.get("context", 32768))
        self.tools = bool(cfg.get("tools", True))
        self.efforts = normalize_efforts(self.efforts)
        if self.canonical is not None:
            self.canonical = str(self.canonical).strip() or None
        self.alias_only = bool(self.alias_only)


class Catalog:
    def __init__(self, raw: dict):
        self.policy = raw.get("policy") or {}
        self.blocklist = set(raw.get("blocklist") or [])
        self.model_overrides = raw.get("model_overrides") or {}
        self.providers = {pid: Provider(pid, p) for pid, p in (raw.get("providers") or {}).items()}
        self.presets = raw.get("presets") or {}
        self.models = {}
        for mcfg in raw.get("models") or []:
            m = Model(mcfg)
            self.models[m.id] = m
            if m.provider not in self.providers:
                raise ValueError(f"model {m.id}: unknown provider {m.provider}")

    @classmethod
    def load(cls, path: pathlib.Path | None = None) -> Catalog:
        return cls(yaml.safe_load((path or ROOT / "catalog.yaml").read_text()))

    def disabled_providers(self) -> list[str]:
        return [p.id for p in self.providers.values() if not p.enabled]

    def apply_overrides(self, models: dict) -> dict:
        """Apply tracker-managed per-model overrides to a merged model map.

        Overrides are keyed by the exposed model id and deliberately limited to
        routing/display fields: they must never change the upstream model a
        provider serves. Unknown fields are ignored so an old UI cannot corrupt
        the runtime catalog.
        """
        numeric = {
            "cost_in": float, "cost_out": float, "seed_rank": float,
            "context": int, "output": int, "priority": int,
        }
        boolean = {"enabled", "tools", "image", "alias_only"}
        for model_id, override in self.model_overrides.items():
            model = models.get(model_id)
            if model is None or not isinstance(override, dict):
                continue
            for key, value in override.items():
                if key in numeric:
                    if value is None or value == "":
                        continue
                    try:
                        setattr(model, key, numeric[key](value))
                    except (TypeError, ValueError):
                        continue
                elif key in boolean:
                    setattr(model, key, bool(value))
                elif key in {"canonical", "rank_override", "cost_override"}:
                    if value in (None, ""):
                        setattr(model, key, None)
                    elif key == "canonical":
                        setattr(model, key, str(value).strip() or None)
                    else:
                        try:
                            setattr(model, key, float(value))
                        except (TypeError, ValueError):
                            continue
        return models


def apply_provider_secrets(catalog: Catalog, store, *,
                           master_key_path: str | os.PathLike[str] | None = None) -> dict:
    """Decrypt write-only provider keys into the in-memory catalog.

    Environment keys keep precedence. A provider whose envelope cannot be opened
    is disabled rather than silently calling the upstream without its key.
    """
    from worktracker.secrets import (
        SecretBox,
        SecretDecryptError,
        SecretError,
        load_master_key,
    )

    status: dict[str, dict] = {}
    load_error: str | None = None
    try:
        loaded = load_master_key(master_key_path)
    except SecretError as exc:
        # A broken mount must not take every provider edit down with it. Keep
        # the encrypted keys locked and report the reason through the status.
        loaded = None
        load_error = str(exc)
    box = None if loaded is None else SecretBox(loaded[0])
    for provider in catalog.providers.values():
        provider.key_locked = False
        provider.key_error = False
    for pid, provider in catalog.providers.items():
        envelope = store.get(pid) if store is not None else None
        if envelope is None:
            status[pid] = {"configured": bool(provider.api_key),
                           "source": provider.key_source,
                           "locked": False}
            continue
        if provider.api_key and provider.key_source == "env":
            status[pid] = {"configured": True, "source": "env", "locked": False}
            continue
        if box is None:
            provider.key_locked = True
            provider.key_source = "locked"
            if provider.explicit_enabled is None:
                provider.enabled = False
            status[pid] = {"configured": False, "source": "locked", "locked": True}
            if load_error:
                status[pid]["error"] = load_error
            continue
        try:
            provider.set_secret_key(
                box.decrypt(envelope, provider_id=pid, base_url=provider.base_url)
            )
            status[pid] = {"configured": True, "source": "secret", "locked": False}
        except SecretDecryptError:
            provider.key_error = True
            provider.key_source = "invalid"
            if provider.explicit_enabled is None:
                provider.enabled = False
            status[pid] = {"configured": False, "source": "invalid", "locked": False}
    return status
