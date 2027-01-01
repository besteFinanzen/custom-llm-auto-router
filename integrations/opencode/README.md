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
      "apiKey": "{file:~/.config/opencode/router-token}"
    }
  }
]
```

Make sure the gateway is running first (`python gateway.py`, listening on
`http://[IP_ADDRESS]:4141` by default) and adjust `baseURL` if you bound it
elsewhere.

### Model list options

The plugin can reshape the OpenCode model picker from its own options, so no
gateway restart is needed:

```jsonc
"options": {
  "sort": "cost",                 // recommended | cost | name | context
  "order": ["low", "high"],       // pinned first, in this order
  "hideTraining": true,           // show only models whose provider is `no`
  "labels": { "cost": true, "context": true, "dataPolicy": true }
}
```

- `sort` — `recommended` keeps presets first, then canonical models, then
  aliases. `cost` sorts by blended `$/1M` (unknown prices last), `name` is
  alphabetical, `context` is largest window first.
- `order` — model ids (gateway ids, e.g. `low` or `openrouter/deepseek-v4`)
  pinned to the top of the list.
- `labels` — append compact facts to the model name in the picker, e.g.
  `Router High (<=$5/1M) · $0.40/1M · 200k · no-train`. `dataPolicy` prints
  `no-train` or `trains` from the provider's `trains_on_data` flag.
- `hideTraining` — hides every non-preset model whose provider is not
  explicitly `trains_on_data: no`. Presets are hidden server-side by the
  gateway policy instead (see below), so the picker labels them `no-train`
  when `only_no_train` is on.

### Composer badge (TUI)

The package also exports a `./tui` part. OpenCode loads it with the same
plugin entry and, while a `router` model is selected, renders a one-line badge
above the prompt composer:

```
$2.1/1M · 128k · no-train
```

The badge reads the same `/v1/models` inventory (and the same `apiKey` /
`apiKeyEnv`) as the server part, refreshed every `refreshSeconds`. It shows
the blended `$/1M`, the context window and the provider's data policy
(`no-train`, `trains`, or `policy unknown` when the provider has not declared
`trains_on_data`). If the gateway is unreachable it falls back to OpenCode's
cached model entry for cost/context and keeps the last known policy.

This is terminal-only. OpenCode Desktop has its own GUI plugin surface but no
model-picker slot, so the badge does not appear there; the ordered, labelled
model list still does.

Installing the TUI part needs the OpenTUI peers, so run `npm ci` in the plugin
directory after copying it:

```bash
cd ~/.config/opencode/plugins/router-tags && npm ci
```

The matching server-side switch lives in the dashboard under
**Presets & policy → only_no_train**, or in `catalog.yaml`:

```yaml
policy:
  only_no_train: true
providers:
  openrouter:
    trains_on_data: no      # no | yes | unknown (default unknown)
```

With `only_no_train: true` the gateway refuses any request that would route to
a provider marked `yes` or `unknown` and returns
`503 no_training_data_policy`. Set the flag per provider in
**Settings → Providers**. Treating `unknown` as disallowed is deliberate: only
an explicit claim that prompts are not used for training passes.

The gateway requires a bearer key on `/v1/*`. Both the provider block and the
plugin's `options.apiKey` (used for `/v1/models` discovery) accept a mode-0600
file reference such as `{file:~/.config/opencode/router-token}`, which OpenCode
resolves before passing options to the plugin. Alternatively set `apiKeyEnv`
(also honoured by discovery when `apiKey` is absent) and export that variable
before starting OpenCode — prefer a dedicated name if your hook token has a
different scope, since tracking prefers `OPENCODE_ROUTER_TOKEN` over
`OPENCODE_ROUTER_HOOK_TOKEN`. `onboard.py` configures `options.apiKey`
automatically. OpenCode sends it as `Authorization: Bearer <key>` on every
request, so no VPN, tunnel, or per-session setup is needed.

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

Every preset also appears with reasoning variants built from the gateway's
`router.efforts` list (`minimal`, `low`, `medium`, `high`, `xhigh`), so the
level can be chosen per run, session, agent or command:

```bash
opencode run --model router/coder#high "Refactor parseToken"
```

Canonical and alias models only advertise the levels their provider publishes;
presets accept every level because the gateway maps it to the nearest level the
model it routes to supports. The selected level overrides the preset's own
**Reasoning effort** default.

If the plugin is not installed, the static preset provider still works — the
gateway treats every call as a `primary` request and cannot attribute spend to
a session or project. Recopy the plugin after upgrading to enable dynamic model
discovery, project and worktree attribution. No API session lookup or prompt
content is needed for these identity headers.
