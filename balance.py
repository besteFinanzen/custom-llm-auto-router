"""Per-provider balance/capacity checks, cached in state (default 1h).

Types:
  none       - always ok
  budget     - no real API: local daily token cap from our own usage accounting
  rate_only  - local daily and/or hourly request cap (providers with undisclosed
               free quotas or documented per-hour rate limits); the hourly cap is
               a rolling 60-minute window of our own usage accounting
  openrouter - GET {base}/auth/key -> limit_remaining (credits); fail-open on error
  deepseek   - GET {base}/user/balance -> sum(total_balance) >= min_balance; fail-open on error
"""
from __future__ import annotations

import httpx

from catalog import Provider
from state import State


async def refresh_balance(prov: Provider, state: State, client: httpx.AsyncClient, max_age: float) -> dict:
    cached = state.balance_cached(prov.id, max_age)
    if cached:
        return cached
    bal = prov.balance
    t = bal.get("type", "none")
    try:
        if t == "openrouter":
            r = await client.get(f"{prov.base_url}/auth/key", headers=prov.auth_headers(), timeout=15)
            r.raise_for_status()
            lr = (r.json().get("data") or {}).get("limit_remaining")
            ok = True if lr is None else float(lr) > 0.01
            detail = {"type": t, "limit_remaining": lr}
        elif t == "deepseek":
            r = await client.get(f"{prov.base_url}/user/balance", headers=prov.auth_headers(), timeout=15)
            r.raise_for_status()
            infos = (r.json().get("balance_infos")) or []
            total = sum(float(i.get("total_balance", 0)) for i in infos)
            ok = total >= float(bal.get("min_balance", 0))
            detail = {"type": t, "total_balance": total}
        else:
            return {"type": t, "ok": True}
    except Exception as exc:  # fail-open; availability is enforced by cooldowns
        old = state.balance_any(prov.id)
        if old is not None:
            return old
        return {"type": t, "ok": True, "assumed": True, "error": str(exc)[:200]}
    await state.set_balance(prov.id, ok, detail)
    return {"ok": ok, **detail}


async def balance_ok(prov: Provider, state: State, client: httpx.AsyncClient, max_age: float) -> tuple[bool, dict]:
    bal = prov.balance
    t = bal.get("type", "none")
    if t == "none":
        return True, {"type": t}
    if t == "budget":
        u = state.usage_today(prov.id)
        cap = bal.get("daily_tokens")
        ok = cap is None or (u["in"] + u["out"]) < cap
        cost_cap = bal.get("daily_cost_usd")
        if cost_cap is not None:
            ok = ok and u.get("cost", 0.0) < float(cost_cap)
        return ok, {"type": t, "used": u["in"] + u["out"], "cap": cap,
                    "cost_today": u.get("cost", 0.0), "cost_cap": cost_cap}
    if t == "rate_only":
        u = state.usage_today(prov.id)
        cap = bal.get("daily_requests")
        ok = cap is None or u["reqs"] < cap
        detail = {"type": t, "used": u["reqs"], "cap": cap}
        hour = state.usage_hourly(prov.id)
        hour_cap = bal.get("hourly_requests")
        if hour_cap is not None:
            ok = ok and hour["reqs"] < hour_cap
            detail["used_1h"] = hour["reqs"]
            detail["cap_1h"] = hour_cap
        return ok, detail
    d = await refresh_balance(prov, state, client, max_age)
    return bool(d.get("ok", True)), d


def capacity_reason(prov: Provider, state: State) -> str | None:
    """Synchronous (no network) reason the provider is over its cap/balance, else None.

    Shared by the routing loop and by selector eligibility so the model list and the
    router agree on availability.  Local caps (`budget`, `rate_only`) are computed
    straight from our own usage accounting; remote balances (`openrouter`,
    `deepseek`) use the last fetched value and fail open when it is absent.
    """
    bal = getattr(prov, "balance", None) or {}
    t = bal.get("type", "none")
    if t == "budget":
        u = state.usage_today(prov.id)
        used = u["in"] + u["out"]
        cap = bal.get("daily_tokens")
        if cap is not None and used >= cap:
            return f"daily token budget reached ({used}/{cap})"
        cost_cap = bal.get("daily_cost_usd")
        if cost_cap is not None and u.get("cost", 0.0) >= float(cost_cap):
            return (f"daily cost budget reached "
                    f"(${u.get('cost', 0.0):.4f}/${float(cost_cap):.2f})")
        return None
    if t == "rate_only":
        u = state.usage_today(prov.id)
        cap = bal.get("daily_requests")
        if cap is not None and u["reqs"] >= cap:
            return f"daily request cap reached ({u['reqs']}/{cap})"
        hour_cap = bal.get("hourly_requests")
        if hour_cap is not None:
            hour = state.usage_hourly(prov.id)
            if hour["reqs"] >= hour_cap:
                return f"hourly request cap reached ({hour['reqs']}/{hour_cap})"
        return None
    cached = state.balance_any(prov.id)
    if cached is not None and cached.get("ok") is False:
        return "balance exhausted"
    return None
