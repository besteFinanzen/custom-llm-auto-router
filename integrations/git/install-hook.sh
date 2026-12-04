#!/bin/sh
# Optional Worktracker git hook installer.
#
# Run from a pinned llm-auto-router checkout:
#
#   sh integrations/git/install-hook.sh
#
# The Worktracker setup helper invokes this local copy. Do not pipe an
# unpinned copy into a shell; it needs the sibling worktracker_hook.py.
#
# Opens a guided setup on /dev/tty: it pre-fills saved values, validates the
# tracker URL and hook token, lets you name the device, and asks for
# confirmation before writing. The OpenCode plugin already covers commits made
# inside OpenCode; this hook also credits commits made from a terminal, IDE or
# script.
#
# Flags (forwarded to worktracker_hook.py):
#   --url URL --token TOKEN   skip the corresponding prompt
#   --interactive             always open the wizard, even with saved values
#   --no-prompt               never prompt; fail if credentials are missing
#
# Environment overrides (skip the prompts when both are set):
#   WORKTRACKER_URL=https://ai.example.com WORKTRACKER_TOKEN=wt_hook_... sh install-hook.sh
set -eu

PYTHON="$(command -v python3 || true)"
if [ -z "$PYTHON" ]; then
  echo "python3 is required for the worktracker hook" >&2
  exit 1
fi

if ! git rev-parse --git-dir >/dev/null 2>&1; then
  echo "run this inside a git repository" >&2
  exit 1
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if [ ! -f "$(dirname "$0")/worktracker_hook.py" ]; then
  echo "worktracker_hook.py is missing next to install-hook.sh" >&2
  echo "run this from a pinned llm-auto-router checkout; do not pipe unpinned code into sh" >&2
  exit 1
fi
cp "$(dirname "$0")/worktracker_hook.py" "$TMP/worktracker_hook.py"

# Accept `install-hook.sh install` as well as a bare `install-hook.sh`.
if [ "${1:-}" = "install" ]; then
  shift
fi

install_hook() {
  "$PYTHON" "$TMP/worktracker_hook.py" install "$@"
}

force_interactive=0
for arg in "$@"; do
  case "$arg" in
    --interactive) force_interactive=1 ;;
  esac
done

# A fully configured install needs no terminal at all (CI, containers, ssh).
# Otherwise hand the wizard the controlling terminal: a piped install leaves
# stdin as a pipe, so /dev/tty is the only interactive stream.
if [ "$force_interactive" -eq 0 ] && [ -n "${WORKTRACKER_URL:-}" ] \
    && [ -n "${WORKTRACKER_TOKEN:-}" ]; then
  install_hook "$@"
elif (exec 3<>/dev/tty) 2>/dev/null; then
  # /dev/tty can exist yet be unopenable when there is no controlling terminal.
  install_hook "$@" </dev/tty
else
  # No terminal at all: let the reporter explain how to pass credentials.
  install_hook "$@"
fi
