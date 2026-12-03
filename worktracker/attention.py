"""Spend-health evaluation.

This is the single source of truth behind the Home screen and the email
notifier, so the number you see and the number that emails you can never
disagree.  It only reads; nothing here mutates usage history.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from .store import TrackerStore, _iso, parse_ts, utcnow

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "warn_pct": 80,
    "outlier_floor_usd": 0.25,
    "outlier_cap_usd": 2.0,
    "outlier_hours": 24,
    "outlier_min_ratio": 1.0,
}


def thresholds(store: TrackerStore) -> dict[str, Any]:
    configured = store.get_setting("alerts.thresholds", {}) or {}
    out = dict(DEFAULT_THRESHOLDS)
    for key, value in configured.items():
        if key in out and isinstance(value, (int, float)):
            out[key] = value
    return out


def _fraction(start: dt.datetime, end: dt.datetime, now: dt.datetime) -> float:
    total = (end - start).total_seconds()
    if total <= 0:
        return 1.0
    return min(1.0, max(0.01, (now - start).total_seconds() / total))


def _budget_rows(store: TrackerStore, now: dt.datetime) -> list[dict]:
    rows: list[dict] = []
    for budget in store.list_budgets():
        try:
            checked = store.budget_check(budget["project_key"], budget.get("branch"), now=now)
        except Exception:
            continue
        item = next((b for b in checked.get("budgets", []) if b["id"] == budget["id"]), None)
        if not item:
            continue
        start = parse_ts(item["period_start"])
        end = parse_ts(item["period_end"])
        fraction = _fraction(start, end, now)
        limit = float(item["limit"])
        used = float(item["used"])
        projected = used / fraction if fraction else used
        rows.append({
            **item,
            "name": budget.get("name") or budget.get("project_key"),
            "feature_id": budget.get("feature_id"),
            "enabled": budget.get("enabled", True),
            "fraction": round(fraction, 4),
            "projected": round(projected, 6),
            "projected_pct": round(projected / limit * 100, 2) if limit else 100.0,
            "status": ("blocked" if used >= limit and item["hard_block"]
                       else "over" if used >= limit
                       else "warning" if item["pct"] >= item["warn_pct"]
                       else "ok"),
        })
    return rows


def _items(budgets: list[dict], outliers: list[dict], rejected: int,
           warn_pct: float) -> list[dict]:
    items: list[dict] = []
    for budget in budgets:
        key = budget["project_key"]
        where = f"/p?key={_quote(key)}&tab=budgets"
        period = budget["period"]
        if budget["status"] == "blocked":
            items.append({
                "id": f"budget-blocked:{budget['id']}", "kind": "budget",
                "severity": "critical", "project_key": key,
                "title": f"{budget['name']} is blocked",
                "detail": (f"{budget['metric']} budget for {period} is at "
                           f"{budget['pct']:.0f}% — new requests are refused."),
                "value": budget["pct"], "href": where,
                "dedupe_key": f"budget:{budget['id']}:{budget['period_start']}",
            })
        elif budget["status"] == "over":
            items.append({
                "id": f"budget-over:{budget['id']}", "kind": "budget",
                "severity": "warning", "project_key": key,
                "title": f"{budget['name']} is over its {period} budget",
                "detail": f"{budget['pct']:.0f}% used; enforcement is warn-only.",
                "value": budget["pct"], "href": where,
                "dedupe_key": f"budget:{budget['id']}:{budget['period_start']}",
            })
        elif budget["projected_pct"] >= 100 and budget["enabled"]:
            items.append({
                "id": f"budget-projection:{budget['id']}", "kind": "projection",
                "severity": "warning", "project_key": key,
                "title": f"{budget['name']} is projected to exceed budget",
                "detail": (f"At the current burn, the {period} budget reaches "
                           f"{budget['projected_pct']:.0f}% by period end."),
                "value": budget["projected_pct"], "href": where,
                "dedupe_key": f"projection:{budget['id']}:{budget['period_start']}",
            })
        elif budget["pct"] >= warn_pct:
            items.append({
                "id": f"budget-warn:{budget['id']}", "kind": "budget",
                "severity": "notice", "project_key": key,
                "title": f"{budget['name']} crossed its warning line",
                "detail": f"{budget['pct']:.0f}% of the {period} budget is used.",
                "value": budget["pct"], "href": where,
                "dedupe_key": f"warning:{budget['id']}:{budget['period_start']}",
            })
    if outliers:
        total = sum(float(o["cost"]) for o in outliers)
        items.append({
            "id": "outliers", "kind": "outlier", "severity": "notice",
            "title": f"{len(outliers)} outlier request{'s' if len(outliers) != 1 else ''}",
            "detail": (f"{_money(total)} spent on requests far above the usual cost. "
                       "Open the costliest ones and check the model or context size."),
            "value": total, "href": "/spend?range=today&sort=cost",
            "dedupe_key": "outliers:" + utcnow().date().isoformat(),
        })
    if rejected:
        items.append({
            "id": "attribution", "kind": "attribution", "severity": "notice",
            "title": f"{rejected} request{'s' if rejected != 1 else ''} missing attribution",
            "detail": "Spend without a project, branch or session cannot be attributed.",
            "value": rejected, "href": "/settings?tab=attribution",
            "dedupe_key": "attribution:" + utcnow().date().isoformat(),
        })
    order = {"critical": 0, "warning": 1, "notice": 2}
    items.sort(key=lambda item: (order.get(item["severity"], 3), -float(item["value"] or 0)))
    return items


def evaluate(store: TrackerStore, now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    limits = thresholds(store)
    warn_pct = float(limits["warn_pct"])

    tz = store.settings.tz
    local = now.astimezone(tz)
    month_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_start.month == 12:
        month_end = month_start.replace(year=month_start.year + 1, month=1)
    else:
        month_end = month_start.replace(month=month_start.month + 1)
    month = store.spend_between(month_start.astimezone(dt.timezone.utc),
                                now.astimezone(dt.timezone.utc))
    month_fraction = _fraction(month_start, month_end, local)
    month["projected"] = round(month["cost"] / month_fraction, 6)
    month["fraction"] = round(month_fraction, 4)
    month["start"] = month_start.date().isoformat()
    month["end"] = month_end.date().isoformat()

    today = store.today_summary()
    today_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    hours = max((now - today_start.astimezone(dt.timezone.utc)).total_seconds() / 3600, 0.25)
    today["burn_per_hour"] = round(today["cost"] / hours, 6)

    percentile = store.cost_percentile(7, 0.99)
    floor = float(limits["outlier_floor_usd"])
    cap = float(limits["outlier_cap_usd"])
    ratio = float(limits["outlier_min_ratio"]) or 1.0
    dynamic = max(percentile * ratio, floor)
    effective = min(dynamic, cap)
    archived = store.archived_project_keys()
    outliers = store.outlier_requests(effective, int(limits["outlier_hours"]))
    outliers = [o for o in outliers
                if o["project_id"] not in archived
                and (float(o["cost"]) >= cap or float(o["cost"]) >= dynamic)]

    rejected_rows = store.rejected(100)
    cutoff = now - dt.timedelta(hours=24)
    rejected = 0
    for row in rejected_rows:
        try:
            if parse_ts(row.get("ts")) >= cutoff:
                rejected += 1
        except (TypeError, ValueError):
            continue

    budgets = [row for row in _budget_rows(store, now)
               if row["project_key"] not in archived]
    items = _items(budgets, outliers, rejected, warn_pct)

    project_rows = store.list_projects(30)
    by_key: dict[str, list[dict]] = {}
    for budget in budgets:
        by_key.setdefault(budget["project_key"], []).append(budget)
    projects = []
    for project in project_rows:
        project_budgets = by_key.get(project["key"], [])
        worst = max(project_budgets, key=lambda b: b["pct"], default=None)
        projects.append({
            "key": project["key"], "name": project["display_name"],
            "color": project.get("color"), "cost": project["cost"],
            "requests": project["requests"], "tokens": project["tokens"],
            "active_s": project["active_s"], "commits": project["commits"],
            "last_activity": project["last_activity"],
            "budget_pct": worst["pct"] if worst else None,
            "budget_projected_pct": worst["projected_pct"] if worst else None,
            "budget_status": worst["status"] if worst else None,
            "budget_period": worst["period"] if worst else None,
            "budget_limit": worst["limit"] if worst else None,
        })
    projects.sort(key=lambda p: -p["cost"])

    return {
        "generated_at": _iso(now),
        "thresholds": limits,
        "today": today,
        "month": month,
        "budgets": budgets,
        "projects": projects,
        "outliers": outliers[:20],
        "outlier_threshold": round(effective, 6),
        "outlier_cap": cap,
        "percentile_p99": round(percentile, 6),
        "attribution_gaps": rejected,
        "items": items,
        "warning": bool(items),
    }


def _quote(value: str) -> str:
    from urllib.parse import quote
    return quote(value, safe="")


def _money(value: float) -> str:
    return f"${value:,.2f}"
