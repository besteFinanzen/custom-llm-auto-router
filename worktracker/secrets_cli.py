"""Small operator CLI for the provider-secret master key.

Examples::

    python -m worktracker.secrets_cli status
    python -m worktracker.secrets_cli generate --path /etc/llm-auto-router/master.key
    python -m worktracker.secrets_cli rotate --old old.key --new new.key
"""

from __future__ import annotations

import argparse
import pathlib
import sys

from .secrets import (
    SecretBox,
    SecretError,
    SecretStore,
    generate_master_key,
    key_id,
    load_master_key,
    write_master_key,
)


def _status(args: argparse.Namespace) -> int:
    loaded = load_master_key(args.master_key)
    if loaded is None:
        print("master key: missing", file=sys.stderr)
        print("provider keys cannot be written until it is mounted", file=sys.stderr)
        return 1
    key, path = loaded
    store = SecretStore(args.store)
    print(f"master key: loaded ({path})")
    print(f"key id: {key_id(key)}")
    configured = store.status()
    print(f"encrypted provider keys: {len(configured)}")
    for provider in sorted(configured):
        print(f"  {provider}: {configured[provider]}")
    return 0


def _generate(args: argparse.Namespace) -> int:
    path = pathlib.Path(args.path)
    if path.exists() and not args.force:
        print(f"refusing to overwrite existing {path}; use --force", file=sys.stderr)
        return 2
    key = generate_master_key()
    write_master_key(path, key)
    print(f"wrote master key to {path} (mode 0400)")
    print(f"key id: {key_id(key)}")
    print("Back this file up in a password manager. Losing it loses stored provider keys.")
    return 0


def _rotate(args: argparse.Namespace) -> int:
    old_loaded = load_master_key(args.old)
    new_loaded = load_master_key(args.new)
    if old_loaded is None or new_loaded is None:
        print("both --old and --new must point at readable master keys", file=sys.stderr)
        return 2
    old_key, _ = old_loaded
    new_key, _ = new_loaded
    store = SecretStore(args.store)
    try:
        store.reencrypt(SecretBox(old_key), SecretBox(new_key))
    except SecretError as exc:
        print(f"rotation failed: {exc}", file=sys.stderr)
        return 1
    print("re-encrypted provider keys with the new master key")
    print("keep the old key until the new deployment has been verified")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--store",
        default="state/provider-secrets.json",
        help="encrypted provider-secret store (default: state/provider-secrets.json)",
    )
    parser.add_argument(
        "--master-key",
        default=None,
        help="explicit master key path (otherwise standard Docker/systemd paths)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="show whether a master key is available")
    status.set_defaults(func=_status)

    generate = sub.add_parser("generate", help="generate a new master key file")
    generate.add_argument("--path", required=True)
    generate.add_argument("--force", action="store_true")
    generate.set_defaults(func=_generate)

    rotate = sub.add_parser("rotate", help="re-encrypt the store with a new master key")
    rotate.add_argument("--old", required=True)
    rotate.add_argument("--new", required=True)
    rotate.set_defaults(func=_rotate)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
