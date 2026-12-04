# OpenCode integration

The `router-tags` plugin is the primary integration:

1. **Dynamic provider** — registers `router` as an OpenAI-compatible provider
   and mirrors the gateway's `/v1/models` inventory at startup and on a timer.
   `discovery.ts` supplies the five preset models until the first successful
   fetch, so OpenCode is usable even during a gateway restart.
2. **Identity tags** — adds the OpenCode flow kind (`x-oc-kind`), session id
   (`x-oc-session`), stable project id (`x-oc-project`), project root
   (`x-oc-project-root`) and current worktree (`x-oc-worktree`) so the gateway
   can send auxiliary calls (title/compaction/generate) to the cheap `low`
   preset and attribute durable usage and work history to sessions and
   projects.
3. **Work tracking** — reports snapshots, commits, tool events and presence
   while the session is active.

`opencode.jsonc.example` is the static fallback for environments that cannot
load the plugin: it registers the five preset models directly. With the plugin,
the config needs only the plugin entry and a minimal provider block — do not
hand-maintain a model list.

## Install

Recommended, from a pinned `llm-auto-router` checkout:

```bash
python3 .opencode/skills/worktracker-setup/scripts/onboard.py \
  --url https://tracker.example.com \
  --project /path/to/project \
  --dry-run
# remove --dry-run when the plan looks right
```

The helper copies the plugin, merges the plugin/provider config, installs the
git hook from the local checkout, and sends a zero-cost presence event. Use
`--no-plugin` only when the plugin cannot be loaded; that writes the preset
model fallback instead.

Manual fallback:

```bash
# 1. plugin
mkdir -p ~/.config/opencode/plugins
cp -r integrations/opencode/plugins/router-tags ~/.config/opencode/plugins/router-tags

# 2. plugin entry and minimal provider block (see opencode.jsonc.example)
$EDITOR ~/.config/opencode/opencode.jsonc
```

The dynamic plugin entry carries its own options:

```jsonc
"plugins": [
  {
    "package": "./plugins/router-tags",
    "options": {
      "baseURL": "https://tracker.example.com",
      "apiKeyEnv": "OPENCODE_ROUTER_TOKEN"
    }
  }
]
```

Make sure the gateway is running first (`python gateway.py`, listening on
`http://[IP_ADDRESS]:4141` by default) and adjust `baseURL` if you bound it
elsewhere.

The gateway requires a bearer key on `/v1/*`. The provider block can use a
mode-0600 file reference such as `{file:~/.config/opencode/router-token}`. The
plugin reads its key from the environment name in `apiKeyEnv`
(`OPENCODE_ROUTER_TOKEN` by default), so export the same token before starting
OpenCode. OpenCode sends it as `Authorization: Bearer <key>` on every request,
so no VPN, tunnel, or per-session setup is needed.

For presence and commit reporting the plugin also reads
`OPENCODE_ROUTER_URL` and `OPENCODE_ROUTER_HOOK_TOKEN` from OpenCode's
environment. Never put either token in a committed config.

## Use

```bash
# pick a preset or any discovered canonical model interactively
/models

# or on the command line
opencode --model router/high

# or pin one in an agent definition
#   "model": "router/orchestrator"   // primary agent
#   "model": "router/coder"          // execution subagent
```

If the plugin is not installed, the static preset provider still works — the
gateway treats every call as a `primary` request and cannot attribute spend to
a session or project. Recopy the plugin after upgrading to enable dynamic model
discovery, project and worktree attribution. No API session lookup or prompt
content is needed for these identity headers.
