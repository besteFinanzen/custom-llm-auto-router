---
name: worktracker-setup
description: >-
  Onboard an existing project to the router and tracker: install the OpenCode
  plugin, the git hook and the WakaTime plugin, verify connectivity, and send a
  zero-cost presence event.
---

# Onboard a project

Use this skill when the user wants an existing repository to work with the
router and tracker. The helper is idempotent, prints what it will change, and
never writes a secret into a committed file.

## Quick start

Run the helper from the llm-auto-router checkout and point `--project` at the
repository being onboarded (the helper must be able to find the plugin and git
installer, or receive `--plugin-source`/`--hook-installer`):

```bash
python3 .opencode/skills/worktracker-setup/scripts/onboard.py \
  --url https://tracker.example.com \
  --project /path/to/project \
  --dry-run
```

When the dry run looks right, remove `--dry-run`:

```bash
python3 .opencode/skills/worktracker-setup/scripts/onboard.py \
  --url https://tracker.example.com \
  --project /path/to/project
```

When the skill is loaded from the tracker catalog instead of a checkout, save
`scripts/onboard.py` beside this file and run it there; the helper needs the
plugin and git installer, or explicit `--plugin-source`/`--hook-installer`
paths.

The helper:

1. Detects the git root and the existing OpenCode config.
2. Checks `/healthz` and `/v1/models` when the tracker is reachable.
3. Installs the `router-tags` plugin and adds it to the OpenCode `plugins`
   entry with `baseURL` and `options.apiKey` (a `{file:...}`/`{env:...}` reference
   so `/v1/models` discovery is authenticated). The dynamic plugin registers
   the `router` provider and mirrors the gateway's `/v1/models` inventory at
   runtime, so the config only gets a minimal provider block (no stale model
   list).
4. Writes the five preset models only when the plugin is unavailable, when the
   plugin source has no `discovery.ts`, or when `--no-plugin` is used.
5. Copies the plugin only from a local checkout or an explicit
   `--plugin-source`; it never downloads a model list or plugin.
6. Installs the git `post-commit` hook through the local
   `integrations/git/install-hook.sh` (or an explicit `--hook-installer`).
7. Registers the pinned `opencode-wakatime` plugin and points
   `~/.wakatime.cfg` at `<tracker>/api/v1`, unless it already reports to another
   WakaTime server.
8. Sends a zero-cost presence event and reports whether it is visible.
9. Prints manual steps instead of guessing when the checkout, plugin source or
   installer is missing.

It supports `--url`, `--project`, `--repo`, `--plugin-source`, `--hook-installer`,
`--scope global|project`, `--config`, `--plugin-dir`, `--token-file`,
`--api-key-env`, `--router-token`, `--hook-token`, `--no-config`, `--no-plugin`,
`--no-provider`, `--no-hook`, `--no-wakatime`, `--wakatime-config`,
`--no-presence`, `--with-completion`, `--allow-unreachable`, `--interactive`,
`--yes`, `--no-prompt`, `--dry-run`, `--json`, `--self-test` and `--version`.

## Credentials

Prefer an environment variable or a mode-0600 file:

```bash
onboard.py --api-key-env ROUTER_API_KEY
onboard.py --token-file ~/.config/opencode/router-token
```

Never pass a literal token in a command that will be committed to shell
history, and never put one in a project `opencode.json`. The helper refuses to
print token values. The hook token is stored in `.git/worktracker.env` mode
0600 by the installer; the router token is stored only in the location the user
selected.

Both the OpenCode provider and the dynamic plugin accept a `{file:...}` or
`{env:...}` reference (OpenCode resolves it before handing options to plugins).
`onboard.py` writes the same reference to `providers.router.settings.apiKey` and
to the plugin's `options.apiKey` (used by `/v1/models` discovery) unless
`--api-key-env` is given, which sets `apiKeyEnv` and `{env:NAME}` instead. Literal
keys are stripped from plugin options on re-runs; `{file:...}` and `{env:...}`
references are preserved. Set `OPENCODE_ROUTER_URL` plus
`OPENCODE_ROUTER_HOOK_TOKEN` for presence and commit reporting; do not export
`OPENCODE_ROUTER_TOKEN` for discovery when hook scope differs, because tracking
prefers `OPENCODE_ROUTER_TOKEN` over `OPENCODE_ROUTER_HOOK_TOKEN`.

## Plugin-first config

- **Plugin available** (normal): the config gets the `router-tags` plugin entry
  with `baseURL` options and a minimal `providers.router` block. The plugin adds
  the live models and refreshes them every few minutes.
- **`--no-plugin` or source missing**: the config gets the five preset models
  (`low`, `medium`, `high`, `orchestrator`, `coder`) and no new plugin entry.
  Existing unrelated plugin entries are preserved.
- **`--no-provider`**: only the plugin entry is configured; the plugin registers
  the provider itself.
- JSONC comments outside the rewritten provider block are preserved; unrelated
  settings are never replaced.

## WakaTime

The helper registers the pinned `opencode-wakatime@1.4.0` plugin when the
OpenCode config has no WakaTime entry, and writes `~/.wakatime.cfg` so the
official `wakatime-cli` reports to this tracker instead of wakatime.com:

```ini
[settings]
api_key = <editor or hook token>
api_url = https://tracker.example.com/api/v1
```

- Both OpenCode config spellings are understood (`plugin` and `plugins`). An
  existing `opencode-wakatime` or `opencode-wakatime@<version>` entry is left
  alone, so a user's own version is not downgraded.
- The plugin passes no key or URL to the CLI; `~/.wakatime.cfg` is the only
  place the destination is set. If that file already has an `api_key` pointing
  at a different `api_url`, the helper leaves both untouched and prints the
  server it found — it never silently redirects an existing WakaTime account.
- Existing unrelated keys and comments in both files are preserved; the helper
  writes a backup and uses mode 0600 for the config.
- `--no-wakatime` skips the step; `--wakatime-config <path>` writes a different
  file; `--dry-run` prints the change without touching either file.
- Restart OpenCode after the plugin entry is added. Verify the endpoint with
  `curl -H "Authorization: Bearer <token>" https://tracker.example.com/api/v1/users/current`
  and check that coding activity appears in the tracker within a minute.
- VS Code users can skip the plugin: point the official WakaTime extension at
  the same `/api/v1` URL with the same token.

## Safety

- The helper never installs downloaded code with `curl | sh`. It uses the
  local checkout or a path the user explicitly provides, and refuses an
  installer that has no sibling `worktracker_hook.py`.
- If the tracker is unreachable, it fails before changing files unless
  `--allow-unreachable` is passed.
- If an existing OpenCode config, plugin directory, or git hook is present, it
  merges the config, refreshes the plugin copy, and appends or updates only the
  Worktracker block in an existing hook.
- The presence event is zero-cost. A completion is only sent with
  `--with-completion` and explicit approval.
- `--json` writes the machine-readable summary to stdout and human progress to
  stderr. Errors are redacted before they appear in either stream.
- Run `--self-test` after changing the helper. It has no network access.

## When the tracker is unreachable

Without `--allow-unreachable` the helper stops before touching the config, the
token file, the plugin or the hook. With `--allow-unreachable` it prints a
warning, still writes the config/plugin/token file, skips live model and
presence checks, and reports `"health": {"unreachable": true}` in `--json`
output. A git hook installed during an outage queues commits and flushes them
on the next successful run.

## Manual fallback

If the project cannot use the helper:

1. Add the `router` provider from `integrations/opencode/opencode.jsonc.example`
   to the user's OpenCode config, using `{env:ROUTER_API_KEY}` or a mode-0600
   file reference. That example contains the preset fallback models.
2. Copy `integrations/opencode/plugins/router-tags` (including `discovery.ts`)
   to `~/.config/opencode/plugins/router-tags` and add the plugin entry. Pass
   `baseURL` in the plugin options when using the dynamic provider.
3. Run `sh integrations/git/install-hook.sh --url <tracker> --token <hook-token>`
   from a pinned checkout.
4. Verify with `curl <tracker>/healthz` and `curl <tracker>/v1/models`.
