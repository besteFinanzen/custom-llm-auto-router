"""Command-line maintenance for the work tracker database.

Run it as a module so it works both from a checkout and inside the container::

    python -m worktracker migrate      # create or upgrade every tracker table
    python -m worktracker backfill     # project rows for legacy usage events
    python -m worktracker recompute    # re-derive commit -> AI attribution
    python -m worktracker status       # connectivity check plus row counts
    python -m worktracker bandit-report  # shadow bandit SNIPS/DM evaluation

The connection string comes from ``TRACKER_DATABASE_URL`` (or ``DATABASE_URL`` /
``ROUTER_DATABASE_URL``).  ``migrate`` is idempotent: opening a
:class:`~worktracker.store.TrackerStore` already applies ``CREATE TABLE IF NOT
EXISTS`` / ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` statements, so the
command simply connects and reports what is present.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from typing import Any

from .config import Settings
from .store import TrackerStore


def _connect() -> TrackerStore:
    settings = Settings.from_env()
    if not settings.database_url:
        raise SystemExit(
            "TRACKER_DATABASE_URL (or DATABASE_URL / ROUTER_DATABASE_URL) must be set")
    return TrackerStore(settings.database_url, settings)


def cmd_migrate(_: argparse.Namespace) -> int:
    store = _connect()
    try:
        row = store._fetchone(
            """SELECT count(*) AS tables FROM information_schema.tables
               WHERE table_schema = 'public'
                 AND (table_name LIKE 'tracker\\_%%' OR table_name = 'usage_events')""")
        tables = int((row or {}).get("tables") or 0)
        print(f"schema ready: {tables} tracker tables")
    finally:
        store.close()
    return 0


def cmd_backfill(_: argparse.Namespace) -> int:
    store = _connect()
    try:
        created = store.sync_projects_from_usage()
        print(f"backfilled {created} project row(s) from usage_events")
    finally:
        store.close()
    return 0


def cmd_recompute(args: argparse.Namespace) -> int:
    store = _connect()
    try:
        projects = store.list_projects(0)
        recomputed = 0
        for project in projects:
            key = project["key"]
            for commit in store.commits(key, days=args.days, limit=args.limit):
                store.recompute_commit(key, commit["sha"])
                recomputed += 1
        print(f"recomputed attribution for {recomputed} commit(s) "
              f"across {len(projects)} project(s)")
    finally:
        store.close()
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    store = _connect()
    try:
        print(json.dumps(store.status(), indent=2, sort_keys=True))
    finally:
        store.close()
    return 0


def cmd_bandit_report(args: argparse.Namespace) -> int:
    """Off-policy evaluation of the shadow bandit; prints one JSON object."""
    from . import bandit_report

    arms = None
    if args.policy:
        import pathlib

        import yaml

        data = yaml.safe_load(pathlib.Path(args.policy).read_text()) or {}
        arms = bandit_report.arms_from_policy(data) or None
    store = _connect()
    try:
        config = bandit_report.ReportConfig(seed=args.seed, resamples=args.resamples)
        report = bandit_report.report_from_db(
            store._conn, args.since, config=config, arms=arms, days=args.days)
    finally:
        store.close()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def cmd_keys_create(args: argparse.Namespace) -> int:
    store = _connect()
    try:
        expires_at: dt.datetime | None = None
        if args.expires_in_days:
            expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
                days=args.expires_in_days)
        key, key_id = store.create_api_key(
            name=args.name, scope=args.scope,
            created_by=args.created_by or "cli",
            expires_at=expires_at,
        )
        print(f"Created API key {key_id}")
        print(f"  name:    {args.name}")
        print(f"  scope:   {args.scope}")
        print(f"  prefix:  {key.split('_')[1]}")
        print(f"  key:     {key}")
        print("  Save the full key now — it will not be shown again.")
    finally:
        store.close()
    return 0


def cmd_keys_list(_: argparse.Namespace) -> int:
    store = _connect()
    try:
        keys = store.list_api_keys()
        if not keys:
            print("No API keys.")
            return 0
        for k in keys:
            status = "revoked" if k.get("revoked_at") else (
                "expired" if k.get("expires_at") else "active")
            print(f"{k['id']}  {k['name']:<28} {k['scope']:<10} {k['prefix']}  {status}")
    finally:
        store.close()
    return 0


def cmd_keys_revoke(args: argparse.Namespace) -> int:
    store = _connect()
    try:
        ok = store.revoke_api_key(args.key_id)
        if ok:
            print(f"Revoked API key {args.key_id}")
        else:
            print(f"API key {args.key_id} not found or already revoked")
    finally:
        store.close()
    return 0


def cmd_keys(args: argparse.Namespace) -> int:
    handlers: dict[str, Any] = {
        "create": cmd_keys_create, "list": cmd_keys_list, "revoke": cmd_keys_revoke,
    }
    return int(handlers[args.keys_command](args))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="worktracker",
                                     description="Work tracker database maintenance")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="create or upgrade the tracker schema")
    sub.add_parser("backfill", help="create project rows for legacy usage events")
    recompute = sub.add_parser("recompute", help="re-derive commit -> AI attribution")
    recompute.add_argument("--days", type=int, default=0,
                           help="only commits from the last N days (0 = all)")
    recompute.add_argument("--limit", type=int, default=200,
                           help="maximum commits per project")
    sub.add_parser("status", help="print connectivity and row counts as JSON")

    report = sub.add_parser("bandit-report",
                            help="off-policy evaluation of the shadow bandit (JSON)")
    report.add_argument("--days", type=int, default=30,
                        help="only tasks started in the last N days (default 30)")
    report.add_argument("--since", default=None,
                        help="ISO-8601 start of the window (overrides --days)")
    report.add_argument("--resamples", type=int, default=1000,
                        help="task-level bootstrap resamples (default 1000)")
    report.add_argument("--seed", type=int, default=7,
                        help="bootstrap seed, fixed for reproducible reports")
    report.add_argument("--policy", default=None,
                        help="catalog/policy YAML naming the evaluated arm set")

    keys = sub.add_parser("keys", help="manage API keys (create, list, revoke)")
    keys_sub = keys.add_subparsers(dest="keys_command", required=True)
    create = keys_sub.add_parser("create", help="create a new API key")
    create.add_argument("--name", required=True, help="display name for the key")
    create.add_argument("--scope", required=True,
                        choices=["router", "read", "editor", "hook", "admin"],
                        help="key scope")
    create.add_argument("--created-by", default="cli", help="creator identifier")
    create.add_argument("--expires-in-days", type=int, default=None,
                        help="expire the key after N days")
    keys_sub.add_parser("list", help="list all API keys")
    revoke = keys_sub.add_parser("revoke", help="revoke an API key")
    revoke.add_argument("key_id", help="key ID to revoke")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers: dict[str, Any] = {
        "migrate": cmd_migrate, "backfill": cmd_backfill,
        "recompute": cmd_recompute, "status": cmd_status,
        "bandit-report": cmd_bandit_report, "keys": cmd_keys,
    }
    return int(handlers[args.command](args))


if __name__ == "__main__":
    sys.exit(main())
