# llm-auto-router

OpenAI-compatible gateway that routes each request to your best available model,
chosen by **requested intelligence tier** → **blended cost ceiling** →
**highest-ranked eligible model**, with live rate-limit, balance and availability
handling.

```
OpenCode ──► router/low|medium|high|orchestrator|coder|free-coding-router
              │  (+ plugin header x-oc-kind: forced to `low` for title/compaction/generate)
              ▼
        llm-auto-router :4141
          presets → cost ceiling + floors → rank
          ranks  ← Artificial Analysis + opencode.ai/data + models.dev (daily)
          state  ← 429 cooldowns, token/request budgets, balance cache
              ▼
        e-Infra · SAIA · OpenCode free · OpenRouter · DeepSeek · Google AI
```

## Quick start

```bash
cd ~/llm-auto-router
source .venv/bin/activate
# 1. create your env file and fill in the keys you have (empty ones = provider auto-disabled)
cp .env.example .env
$EDITOR .env
# 2. refresh ranks/costs (works without AA key; AA adds benchmark indices)
python refresh.py
# 3. optional durable history (PostgreSQL 15+; does not modify system PostgreSQL)
deploy/setup-postgres.sh

# 4. run
python gateway.py            # 127.0.0.1:4141
#    or: uvicorn gateway:app --host 127.0.0.1 --port 4141
```

`/v1` fails closed until a router key exists. Open
`http://127.0.0.1:4141/`, create the owner password, then mint a router-scoped
key under **Settings → API keys** (or set `ROUTER_API_KEY`). For a local-only
throwaway instance, `ROUTER_ALLOW_OPEN=1 python gateway.py` keeps `/v1` open.

In OpenCode, run the onboarding helper from this checkout (or merge
[`integrations/opencode/opencode.jsonc.example`](integrations/opencode/opencode.jsonc.example)
manually). The plugin registers the `router` provider and mirrors the gateway's
`/v1/models` inventory; the presets `low`, `medium`, `high`, `orchestrator`,
`coder` and `free-coding-router` stay available as a fallback. Pick one with `/models`,
`--model router/high`, or pin it in an agent definition:

```bash
python3 .opencode/skills/worktracker-setup/scripts/onboard.py \
  --url https://tracker.example.com --project /path/to/project --dry-run
```

```jsonc
"model": "router/orchestrator"   // primary agent
"model": "router/coder"          // execution subagent
```

The companion plugin (`integrations/opencode/plugins/router-tags`) tags every
request with `x-oc-kind`, so title/compaction calls always use the `low` tier.
It also forwards the session, stable project identifier (`x-oc-project`),
canonical project root and worktree, enabling project costs and work attribution
without an additional session lookup.

## Durable usage and history

Set the standard `DATABASE_URL` to a local or external PostgreSQL database to
store one event per successful upstream call, including tokens, cost, selected
model/provider/preset, latency, session and optional project identity. Schema
creation and the one-time legacy aggregate import run automatically at startup;
the original JSON state remains intact for routing/budget checks. No prompts or
responses are stored. `ROUTER_DATABASE_URL` remains a supported legacy alias.

Daily history is no longer pruned. Older lifetime totals and daily aggregates
are migrated as separate baselines, avoiding double-counting overlapping JSON
buckets. Migrate only once; a database marker makes restarts idempotent.

```bash
# Optional local PostgreSQL 18 Docker instance on localhost:55432
deploy/setup-postgres.sh

# Or use an existing, external, or managed instance (works with SSL URL options)
export DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/DATABASE'

# Test-only, disposable database (never a database containing real history)
TEST_ROUTER_DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/router_test' \
  .venv/bin/python -m pytest -q tests/test_postgres.py
```

The JSON totals continue to drive budgets even if the analytics database is
temporarily unavailable; usage-event write failures are exposed in `/v1/status`
under `tracking`. For production PostgreSQL (including Dokploy/private-network
services), see **[deploy/DOKPLOY.md](deploy/DOKPLOY.md)**. No database container is
required alongside the application when `DATABASE_URL` points elsewhere.

## Presets

| Preset | Cost ceiling (blended $/1M) | Floors | Best for |
|---|---|---|---|
| `low` | 0 (free only) | 200k ctx | aux calls, trivial work |
| `medium` | 0.60 | 131k ctx, tools | everyday coding |
| `high` | 5.00 | 131k ctx, tools | hard problems |
| `orchestrator` | 5.00 | 200k ctx, tools, agentic-weighted | primary agent that spawns subagents |
| `coder` | 2.00 | 131k ctx, tools, coding-weighted | execution subagents |
| `free-coding-router` | 0 (free only) | none; all free models | planning + coding over every free model (no paid escalation) |

Tune everything in `catalog.yaml` (`presets.*.max_cost`, `weights`, `min_context`).

Presets are not the only exposed models. `/v1/models` also lists canonical model
IDs such as `deepseek-v4.1-flash` and pinned aliases such as
`openrouter/deepseek-v4.1-flash`. A canonical ID routes across every provider
serving that model, cheapest blended cost first; an alias never silently falls
back to another provider. Canonical IDs therefore only exist for models that at
least two providers offer — one provider has nothing to fail over to, so those
models stay reachable as their alias alone. `direct/<provider>/<upstream>` remains
a debug bypass.

The context floor is **dynamic**: `policy.context_tiers` maps the estimated prompt
size to the smallest context window a request may use, so tiny aux/title/compaction
prompts can take small-context models while large prompts still require the preset's
minimum (and escalate to a bigger preset when nothing fits). Set `context_tiers: []`
to make every preset enforce its static `min_context`. Every preset uses the same
tier table; only the fallback `min_context` differs.

Finally, a request rejected only because the output reserve or safety headroom
pushes prompt + reserve just past every eligible window is fitted automatically:
the reserve is reduced to the room the largest window leaves (dropping the
headroom only when necessary), and the upstream `max_tokens` is capped to the
fitted reserve. Only a prompt that genuinely exceeds every eligible window
returns `400 context_too_large`.

### Custom routers and model overrides

In **Models → Presets & policy**, **Add router** creates a named preset. Each
router can keep the live benchmark order, or build an ordered model list with a
searchable model browser (the same catalog view as the Models tab) that filters
by text, maximum price per 1M tokens, minimum context window and a free-only
toggle, plus drag-and-drop and up/down controls. **Load benchmark order**
snapshots the currently eligible models in score order; **Automatic** removes
the list and resumes live scoring. Routing still applies the preset's context,
cost, tool, provider-balance and health gates, then tries the first available
candidate. The shipped `free-coding-router` is an automatic router over every
eligible free model, ranked equally by Artificial Analysis planning/intelligence
and coding scores; unmeasured models remain eligible but follow measured models
instead of receiving a placeholder score. It does not escalate to a paid router,
and it supports the same Discussion mode toggle as every other preset.
The optional fail-closed checkbox sets `on_no_match: error` instead of falling
back to benchmark order. **Reasoning effort** picks one of five levels
(`minimal`, `low`, `medium`, `high`, `xhigh`) or leaves the provider default.
Each selected model advertises the levels it accepts (from its `/models`
metadata, models.dev, or a catalog `efforts:` override); the router sends the
nearest supported level, so a router set to `xhigh` still works on a model that
only offers `low`/`medium`/`high`. Models that cannot reason never receive the
parameter. A client-sent level — for example an OpenCode variant such as
`router/coder#high` — overrides the router default and is mapped the same way.

A router can also run as a **discussion** (`mode: discussion`,
`discussion: {participants, rounds, judge: auto, show_thinking}`). Distinct
canonical models answer in parallel in round 1, then critique and revise each
other's answers for the remaining rounds, and the top-ranked eligible model is
reserved as the judge to synthesize the final answer with the caller's original
tools. Other providers of a participant's canonical model stay available as
failover; the judge's canonical group is excluded from the debaters. The debate
transcript streams as `reasoning_content` (or `message.reasoning_content` when
not streaming) and is never stored server-side. When fewer distinct participant
models remain than requested, a request with a `question` tool gets an in-chat
`question` tool call poll and resumes on its tool result (short-lived,
session+turn keyed); requests without that tool shrink to the available models
with a minimum of two, and fewer than two returns a clear `discussion_short_pool`
error. Each participant and judge call is recorded as its own usage event with a
unique event id, shared parent request id and role/round metadata; the response
metadata reports the participants, rounds, judge and total cost.

Weights are irrelevant to an ordered router: when `candidates` is set, the list
defines the order and weights never reorder it. They only seed **Load benchmark
order** and rank the fallback when the list is empty (or nothing in it is
available and fallback is allowed).

Routers, policy, blocklist, model overrides and providers (additions, edits and
budget caps) saved from the UI live in PostgreSQL, layered over the shipped
`catalog.yaml` — which is read-only inside the container. Edits survive restarts
and redeploys, and are superseded when a release ships a different
`catalog.yaml`; **Reset catalogue edits** returns to the shipped defaults. See
`deploy/DOKPLOY.md` for details.

**Models → Models** exposes per-alias overrides for input/output cost, context,
output tokens, canonical group, benchmark rank, capabilities and enabled state.
Canonical groups have a **Models** action for editing their concrete provider
aliases. **Mark free** sets `cost_override: 0`, making the model eligible for
free-only routing and `$0` budgets; **Use catalog price** removes that override.
This changes routing and local cost accounting, not what a paid upstream bills.

### Data policy

Each provider declares `trains_on_data: no | yes | unknown` (default `unknown`).
Set it in **Settings → Providers** or directly in `catalog.yaml`. Turning on
`policy.only_no_train` (dashboard **Presets & policy → only_no_train**) restricts
every preset, canonical model, alias and `direct/` request to providers that
declare `no`; `yes` and `unknown` are rejected with `error.type:
no_training_data_policy`. Unknown is excluded on purpose, so a provider has to
make an explicit no-training claim to pass. `/v1/models` exposes the flag as
`router.trains_on_data`, and the OpenCode plugin can sort, label and hide the
picker from it (see `integrations/opencode/README.md`).

## Selection algorithm

1. Resolve `model` in this order: `direct/<provider>/<upstream>` debug bypass;
   a preset (`low`, `medium`, `high`, `orchestrator`, `coder`, `free-coding-router`) or
   `router/<preset>`; a canonical model ID; a `provider/upstream` alias. Unknown
   IDs return `404` with the available presets/canonical IDs.
2. Canonical IDs gather every provider serving that model and sort by live
   blended cost (provider priority, then seed rank on ties). Try the cheapest
   provider, then the next provider for the *same model*; after the group is
   exhausted, fall back to `policy.canonical_fallback_preset` (default `medium`).
   Aliases pin one provider and never cross-provider fall back.
   A preset may instead declare `candidates: [provider/upstream, …]`. Those
   aliases form an ordered allow-list: routing tries the first available entry,
   then the next. If none is available, the default `on_no_match: fallback` uses
   normal benchmark scoring; `on_no_match: error` returns no candidates and does
   not escalate to another preset.
3. `x-oc-kind` ∈ `{title, compaction, generate}` → forced to
   `policy.aux_preset` (`low`) for preset-routed requests.
4. Candidates = models with `enabled`, provider key present, blended cost ≤ ceiling
   (preset routing only), context ≥ the dynamic floor (tiered by prompt size),
   tools if required, not cooling down, balance/capacity OK, and not excluded by
   consecutive-failure thresholds.
5. Preset candidates sort by score (weighted blend of AA
   intelligence/coding/agentic indices, opencode.ai retention + popularity share,
   or `seed_rank` prior) desc, cost asc. An ordered preset instead preserves its
   explicit `candidates` order. Canonical candidates sort by cost.
6. Try in order; on 429/5xx/timeout → cooldown (honors `Retry-After`) → next model.
   Models/providers already excluded by failure tracking are skipped without
   consuming a failover attempt. A 429 that only reports busy **parallel slots**
   is transient: the router learns the advertised cap (`Current limit: N`) and
   queues excess preset work instead of racing into more 429s. An explicit
   canonical model, alias or `direct/` request never queues or retries a saturated
   model: it cools that model briefly (`too many concurrent connections`) and
   fails over immediately. When no alternate succeeds, the gateway returns `429`
   with `error.type: concurrency_error`, the model/limit/retry hint and a
   `Retry-After` header. Other total failures return `503` with the last
   status/reason (Cloudflare masks `502` bodies but passes `503` through).
7. Every decision is appended to `state/decisions.jsonl`:
   `{ts, kind, requested, preset, rejected[], tried[], chosen, latency_ms, usage}`.
   `rejected[]` is capped at 40 entries (`rejected_total` keeps the full count);
   the log rotates to `decisions.jsonl.1` at 64 MB.

Inspect live state: `curl -s localhost:4141/v1/status | python -m json.tool`.

## Costs

**Approximate cost per preset** — for each preset the router reports the blended
price ($/1M tokens, 0.75·input + 0.25·output) of the model it would pick right now:

- `GET /v1/models` → each preset entry has `"router": {approx_cost_per_1m,
  approx_cost_in, approx_cost_out, top_model, max_cost, candidates, context}`
- `GET /v1/status` → `preset_estimates` for all presets
- OpenCode `/models` shows the cost *ceiling* in each preset's display name
  (`Router Low (~free)`, `Router High (≤$5/1M)`, …)

**Actual cost per request** — taken from the upstream's reported usage when
available, otherwise from a chars/4 estimate:

- streaming calls request `stream_options.include_usage` so providers report
  final prompt/completion tokens; if a provider rejects the field the call is
  retried once without it (set `stream_usage: false` on a provider to skip it)
- a numeric `usage.cost` (OpenRouter) is stored as the actual USD cost instead
  of recomputing from catalog prices; set `trust_reported_cost: false` on a
  provider whose gateway reports a nominal price it never charges (e-Infra
  runs LiteLLM, which stamps `usage.cost` on streaming responses)
- cached prompt tokens (DeepSeek `prompt_cache_hit_tokens`, OpenAI
  `prompt_tokens_details.cached_tokens`) are billed at the models.dev
  `cache_read` price, which is much cheaper than fresh input
- fallback stream estimates count assistant content/tool-argument characters,
  not raw SSE bytes, so JSON and framing overhead are not billed
- `estimated: true` is recorded only when the provider did not report tokens
- appended to every decision line: `cost_usd` + `price: {in, out}`
- response headers: `x-router-model`, `x-router-cost-usd` (non-stream)
- aggregated in `state/state.json` and exposed by `GET /v1/status` →
  `costs.{today, totals, by_preset, by_model}` (today's buckets pruned after 3
  days; totals kept forever)

Optional spend caps: `balance.budget.daily_cost_usd` on a budget provider stops
routing to it once today's recorded cost reaches the cap (e.g. e-Infra, or any
provider without a balance API).

## History, projects and work tracking

**http://127.0.0.1:4141/dashboard/history** provides 7/30/90-day and all-time
ranges; token/input/output/cost/request metrics; a daily chart with a cumulative
line; detailed daily rows; provider/preset/model breakdowns; project selection;
and separate human/AI/mixed activity durations. These legacy pages are only
served in `APP_MODE=router`; in `all`/`tracker` mode they redirect to the NikTrack
app (`/` and `/spend`). In the NikTrack app, selecting a project filters the
historical usage and work panels; lifetime aggregates cannot be assigned to a
project retroactively. The legacy live dashboard also shows total cost, requests
and input/output tokens, with per-provider lifetime tokens.

`GET /v1/history?days=90&metric=tokens&project=PROJECT_ID` returns the same data;
`days=0` means unlimited history. `GET /v1/spend` now contains `all_time` and
`tracking`. The `POST /v1/work/events` endpoint accepts optional external
activity records (`actor: human|ai|mixed`, `duration_s`, project/session/root,
source, kind and category). These are explicit caller-reported durations, not a
claim that model latency equals total human/AI coding time. Widget or WakaTime
adapters can use stable UUIDs for idempotent event ingestion; operational
metadata is sanitized to exclude prompts, responses and other content fields.

See the integration guide for the plugin setup. Upgrade/recopy it to start
project attribution for new events.

### Work tracker

**http://127.0.0.1:4141/** is **NikTrack**, the self-hosted work tracker and
spend console: every commit is linked to the AI requests, tokens, USD cost,
latency, model, session, device, tool and job that produced it (plus uncommitted
spend and re-derivable attribution). It adds project/branch/feature budgets with
warnings and hard blocks, day/week heatmaps, live presence, model/provider
statistics and UI-editable job profiles backed by the benchmark refresh. A USD
cost limit of `0` means free models only.

One app replaces the old three dashboards. The pages are deep-linkable and every
number drills down:

| Page | What it answers |
| --- | --- |
| `/` | Am I spending too much right now? Today vs daily budget, month-to-date vs target, projection, top spenders, attention list, live strip, heatmap and year calendar. |
| `/live` | What is happening this minute? Request feed, active sessions, last-hour chart, per-session inspector and missing-project assignment. |
| `/spend` | Where did the money go? Range and group-by controls (project, model, provider, kind, device, tool, branch, job, day), cumulative chart, project × model matrix, time split. |
| `/projects`, `/p?key=…` | Per-project overview, individual Requests tab, commits, features, budgets and PR review, with daily/weekly/monthly chart buckets; read-only share links. |
| `/models` | Usage, editable model inventory/overrides, one-click free models, provider onboarding, renameable custom ordered routers, presets/policy/blocklist, catalog editing and benchmarks. |
| `/health` | Router health: model availability and first rejection reason, cooldown countdowns, provider balance/cap state, router status and the latest failed decisions. |
| `/settings` | General, security, alerts, sharing, WakaTime backup import/export, API keys, jobs, attribution setup/unassigned-request correction and runtime/refresh. |
| `/share/<token>` | Public, read-only project summary with weekly and monthly intervals plus spend by feature. |

Accepted requests stored without a project can be corrected from **Settings →
Attribution → Unassigned requests** — one at a time or in bulk — or the Live
request inspector. This updates only `usage_events.project_id` and refreshes
budget caches; measured usage is unchanged. Requests rejected before upstream
execution have no usage row and therefore cannot be assigned retroactively. A
project's **Requests** tab lists its individual usage rows and opens
token/latency/session details.

The time range is a control, not a page (`?range=live|today|7d|30d|90d|all`), so
links keep their context. The first visit asks you to create the single owner
password; after that the UI uses an HttpOnly session cookie (send a cookie-safe
`Origin` on writes). Passkeys can be added under **Settings → Security** and
then used from the sign-in screen; GitHub sign-in is a planned follow-up. API
tokens still work unchanged for the router, hooks and scripts, and can be minted
under **Settings → API keys**; use `TRACKER_ADMIN_TOKEN` for full control or
`TRACKER_READ_TOKEN` for viewing.

**Models → Providers** adds OpenAI-compatible providers from models.dev, tests
their `/models` endpoint, runs discovery and stores the API key write-only. Keys
are encrypted with AES-256-GCM using a master key mounted outside `/data`
(`/run/secrets/router_master_key`, a systemd `router_master_key` credential, or
`ROUTER_MASTER_KEY_FILE`); the API never returns the key. Changing a provider's
base-URL origin clears the stored key. Native-only providers are marked
unsupported — the gateway deliberately keeps one OpenAI-compatible proxy path.

**Automatic PR review** — each project has a **PR review** tab (backed by the
`/worktracker/api/pr-review` API) where you configure a GitHub repository, trigger
actions, optional case-sensitive base-branch globs, a router model/preset or job
profile, and write-only secrets. Signed GitHub `pull_request` webhooks at
`/worktracker/api/webhooks/github` enqueue durable jobs; the worker calls the
router with normal attribution and posts one `COMMENT` review, using a hidden
marker for idempotency. Prompts, diffs and review bodies are never stored, and the
router records token/cost usage. See
[Automatic PR review](docs/worktracker.md#automatic-pr-review).

Spend health is evaluated in one place and drives both the Home screen and email
alerts: budgets past their warning line, budgets projected to exceed by period
end, and outlier requests above the 7-day p99 and/or a hard cost cap. Alerts are
deduped per budget period; SMTP is configured under **Settings → Alerts** (or
`TRACKER_SMTP_*`). Features are explicit per-project entities with branch,
commit and session links; branches named `feature/…`, `feat/…`, `fix/…` and
similar are suggested automatically, and budgets can target a feature. If an
import or attribution creates several keys for the same work, **Projects → Merge
projects** folds any number of them into one; old keys, roots and remotes keep
resolving to the target, so late requests cannot recreate them. **Delete** on a
project archives it instead: it leaves the list but keeps all data, history and
totals, and can be restored from **Projects → Show archived**.

Existing editor history can be moved with **Settings → Backup**: download a
WakaTime-style JSON or CSV heartbeat backup, or upload one. Imports accept a
NikTrack export, a WakaTime heartbeat array, a WakaTime account export (`days`),
a `{"data": […]}` response or a CSV with a `time` column; unknown projects are
created, duplicate heartbeats are skipped, and a preview validates a file
without writing. Large files upload in
512 KB slices (up to 100 MB), so reverse-proxy body limits and request timeouts
do not abort the restore. This restores coding time only — LLM usage and spend
are separate and are never rewritten. Imported WakaTime history often has
timestamps but no durations; **Settings → Backup → Repair active time** derives
them from heartbeat gaps, and the Projects page shows all-time active time when
the selected range contains none.

The gateway's `/v1/*` endpoints require a bearer key (the OpenCode plugin reads
it from `OPENCODE_ROUTER_TOKEN`). Set `ROUTER_API_KEY` (or `ROUTER_API_KEYS`) in
`.env`, or generate router-scoped keys in the UI under API Keys. If no key is
configured, `/v1` fails closed unless `ROUTER_ALLOW_OPEN=1` (local development
only).

The same image runs three roles (`APP_MODE=all|router|tracker`); the router-only
role forwards usage and budget checks to `TRACKER_REMOTE_URL`. Configure
`TRACKER_DATABASE_URL` and the `TRACKER_ADMIN_TOKEN` / `TRACKER_EDITOR_KEY` /
`TRACKER_HOOK_TOKEN` / `TRACKER_READ_TOKEN` scopes (see `.env.example`).

```bash
# storage is migrated automatically on start; the CLI also works in the image
python -m worktracker migrate     # create/upgrade every tracker table
python -m worktracker backfill    # project rows for pre-existing usage events
python -m worktracker recompute   # re-derive commit -> AI attribution
python -m worktracker status      # connectivity + row counts
python -m worktracker keys create --name laptop --scope router   # mint a key
python -m worktracker keys list                                        # list keys
python -m worktracker keys revoke <id>                                 # revoke a key
```

Tracking is plugin-first (OpenCode plugin tags each request with session,
project, device, tool and job identity); an interactive
`sh integrations/git/install-hook.sh` adds an optional stdlib `post-commit` hook
that validates the token before writing, never blocks a commit and queues
reports during outages. The same helper registers the pinned
`opencode-wakatime@1.4.0` plugin and points `~/.wakatime.cfg` at
`https://<host>/api/v1` when that file is not already reporting to another
WakaTime server; VS Code uses the same WakaTime-compatible API.

### Skills catalog

Upload skill packs in **Admin → Skills** as a folder, a zip archive, or a single
`SKILL.md`. Every upload becomes an immutable content-hashed version and is
scanned before it can be activated:

| Scan result | Action |
| --- | --- |
| `clean` (complete, score ≤ 20, no high/critical) | one click to activate |
| `quarantined` (21–50 or any high) | activate with a typed, audited reason |
| `blocked` (≥ 51, critical, or a hard rule) | force-activate with a typed, audited reason |
| `failed` (scanner down, timeout, execution failed) | not activatable |
| `failed` (scan ran but coverage was partial) | force-activate with a typed, audited reason |

The registry ships **worktracker-setup** by default: it is seeded as an active
version on startup (a forced activation with an audited reason, because its own
instructions mention credentials and `curl | sh`), and a user-owned skill with
the same id is never overwritten.

Point each device at the read-only catalog in `opencode.json`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "skills": ["https://router.example.com/skills/skc_…/"]
}
```

Generate and rotate catalog tokens in the UI; only the SHA-256 hash is stored and
tokens are masked in access logs. The catalog serves active versions only at
`/skills/<token>/index.json` and `/skills/<token>/<id>/<file>`, with the content
hash as `ETag` so OpenCode refreshes changed skills.

Scanning uses the built-in deterministic rules unless `SKILLS_SCANNER_URL` is
set. The optional isolated container lives in `deploy/scanner` and is wired into
`deploy/compose.yaml`; it runs pinned `skillspector` with `--no-llm`, has no
published port and no network beyond the internal scanner network. A configured
scanner is authoritative: if it is down, uploads are stored as `failed` rather
than silently falling back. The scan report keeps SkillSpector's per-analyzer
work counts and the ledger reason for every partial work item (`RUNTIME_LIMIT`,
`static_parse_limit`, `reference_missing`, …) with its explanation, line numbers
and any observed/limit values. Repeated reasons are grouped with a count, so a
noisy reason cannot hide the one that degraded an analyzer.

When attribution is missing and `TRACKER_ATTRIBUTION_MODE=warn`, the gateway
injects a compact setup skill once per session/device/IP per hour and adds
`x-worktracker-setup: required`. The text points at the bundled
`worktracker-setup` skill, which completes the onboarding (router-tags plugin,
git hook and WakaTime) when the client can load it. In `enforce` mode the same
text is included in the `400` payload under `setup`. Clients can opt out with
`x-oc-no-bootstrap: 1`.

- Full reference: `docs/worktracker.md`
- Dokploy single-app and split deployments: `deploy/DOKPLOY.md`
- Live verification of a running deployment: `scripts/e2e_worktracker.py`
  (usage, presence, snapshots, tool events, VS Code heartbeats, a real git
  commit through the hook, attribution, budgets and every read surface).

## Live dashboard (legacy router mode)

In `APP_MODE=router` the gateway serves a self-contained live spending dashboard
(no extra deps). In `all`/`tracker` mode use NikTrack at `/live`.

**http://127.0.0.1:4141/dashboard** — also logged at startup:

```
llm-auto-router: dashboard at http://127.0.0.1:4141/dashboard
```

Shows, refreshing every 2 s (pause button available): today's spend / requests /
tokens, per-provider cards with live balance chips (OpenRouter credits, DeepSeek
balance, e-Infra budget, rate caps), spend by preset and top models for today,
a **live per-minute spend chart** (bars = cost/minute, line = cumulative, last
120 minutes with activity), a **tokens processed over time** diagram (stacked bars
= input/output tokens per minute, line = cumulative, plus a per-day token
history for the last 14 days), a **sessions** table for today (requests, kind mix,
last model, tokens, cost, last seen — click a row to filter the request feed),
a rolling feed of the latest 40 routing decisions (kind, preset, chosen model,
tokens, cost, latency, failovers), plus cooldown/rank-freshness alerts. Backed by
`GET /v1/spend` (the same JSON if you want to script it; includes `sessions`,
`timeline` and `tokens_daily`).

Session grouping comes from the `x-oc-session` header, set by the bundled
OpenCode plugin (`integrations/opencode/plugins/router-tags`) from `event.sessionID`.
Requests without it group under `(unknown)`.

**Session titles:** session IDs are resolved to their real OpenCode titles via
`opencode api get /api/session` (the local background service; the CLI handles
discovery/auth). The gateway refreshes lazily — max once a minute, in a
background task, whenever `/v1/spend` sees unknown IDs — and caches results in
`state/titles.json`. Titles show up in the sessions table, the request feed,
and the filter chip. A new session gets its title only after OpenCode's aux
`title` call completes, so it appears on a later refresh. Disable with
`ROUTER_TITLES_CMD=` (empty), or point that env var at a custom command.

Note: the per-preset/per-model/session *today* buckets and minute buckets start
accumulating when this feature is first deployed; lifetime `totals` are unaffected.
Restart the gateway after upgrading so `/v1/spend` exposes the new fields.

The per-day token history (`daily_history` in `state/state.json`) is durable —
it is kept for 90 days and is seeded from the shorter-lived daily usage buckets
on startup, so the day rows are populated right away and keep growing.

## Data refresh

`refresh.py` (run daily via the provided timer) first **discovers** each
provider's model list, then merges three free quality/cost sources.

**Discovery** — the model pool *is* each enabled provider's `/models` list
(OpenCode uses its separate list endpoint via `models_url`). `catalog.yaml`
ships with `models: []`; add an entry only to override what a provider reports
for one `provider/upstream` pair (pinned id, forced price, `alias_only`, rank
veto). A fresh state directory is discovered inline at startup, and the daily
refresh keeps it current — after each refresh the running gateway reloads its
index, so new models appear without `/v1/reload`. Results land in
`state/discovered.json` and `blocklist:` vetoes specific ids. Discovered models
are enabled automatically — preset ceilings, context/tool floors, balances and
cooldowns decide what actually gets routed. Non-chat ids (embeddings, audio,
moderation…) are filtered by `policy.discovery.exclude_patterns`. Models whose
price is unknown default to `999` so ceilings exclude them.

| Source | Used for | Notes |
|---|---|---|
| [Artificial Analysis](https://artificialanalysis.ai) Data API | intelligence / coding / agentic indices | free key (`AA_API_KEY`), 100 req/day, 1 request per refresh; **attribution required** |
| [opencode.ai/data](https://opencode.ai/data/index.json) | weekly retention + usage share | no key, no quota, daily updates; popularity intentionally low weight |
| [models.dev](https://models.dev/api.json) | prices, context limits, tool support | no key; overrides catalog seeds where matched |

`:free` variants are always priced at 0 and matched only against their exact
models.dev id: they never inherit the paid base model's price, and stale paid
data cannot push them over a `$0` preset ceiling.

Unmatched models keep their `seed_rank` prior and are listed under `unmatched`
in `state/ranks.json` and in `/v1/status`. Fix by adding `aa_slug` / `oc_id` /
`mdev_id` to a `catalog.yaml` entry for that provider and upstream — it
overrides the discovered record and disables fuzzy matching for it.

Manual vetoes always win: `rank_override` and `cost_override` per model.

### Reviewing fuzzy matches

Names are matched to benchmark/usage data in tiers: explicit ids → exact →
similarity → model family. Family and ambiguous guesses are recorded in
`state/ranks.json` → `review` (also surfaced in `/v1/status`) with confidence
and alternatives, and printed by `refresh.py`. To pin a match, set `aa_slug` /
`oc_id` in `catalog.yaml` — an explicit id disables fuzzy matching for that
source.

## Balance & availability

| Provider | Mechanism |
|---|---|
| e-Infra | no known API → local daily token budget (`budget.daily_tokens`). Its free key also caps **parallel** requests (currently 4); the router learns the cap from the 429 body, queues excess preset work, and skips a saturated model for explicit requests instead of cooling it down for the full upstream `Retry-After`. |
| SAIA (GWDG) | free academic tier with documented rate limits (1/s, 400/h, 800/day) → local daily request cap (`rate_only.daily_requests`); upstream 429s still cooldown/failover. |
| OpenCode | local daily request cap (`rate_only.daily_requests`); key required even for free models. Free models also have an undisclosed upstream quota (`Retry-After` on 429); paid models use the per-model prices published by `/models`. |
| OpenRouter | `GET /auth/key` credits check (+ price data from models.dev) |
| DeepSeek | `GET /user/balance` real balance check (`min_balance`) |
| Google AI (Gemini) | no public credit endpoint; upstream 429s trigger cooldown/failover (prices from models.dev) |

API-based checks are cached (`policy.balance_cache_seconds`), fail open, and
exhausted providers are excluded with an explicit reason in the decision log.
Availability is enforced passively from real outcomes (429/5xx/timeout → cooldown).

**Consecutive failures.** Every failed attempt increments the model counter and,
once, the provider counter. After `failures.model_threshold` consecutive model
failures (default 3) or `failures.provider_threshold` provider failures
(default 5), the model/provider is excluded from routing. A success resets both
counters. `failures.*_window_seconds` forgives stale failures (default 1800 s;
`0` means permanent), so a provider can recover after a transient outage or a
fixed key. Parallel-slot throttles are the exception: they do not increment the
failure counters and ignore the advertised `Retry-After`, because LiteLLM-based
free tiers report the whole quota window (e.g. 18000 s) for a slot that frees in
seconds. To re-enable everything immediately without touching usage/balance
accounting:

```bash
curl -s -X POST localhost:4141/v1/reset-failures
```

## Endpoints

| Route | Purpose |
|---|---|
| `POST /v1/chat/completions` | routing entrypoint (OpenAI-compatible, streaming supported) |
| `GET /v1/models` | presets + canonical models + provider aliases with live cost, limits, availability |
| `GET /v1/status` | providers, balances, usage, **costs**, preset estimates, cooldowns, **failures**, rank freshness, **discovery** snapshot |
| `GET /v1/spend` | live spending snapshot: today, all-time totals, providers, recent decisions |
| `GET /v1/history` | daily totals, project filter, range/metric, provider/preset/model breakdowns, work summary (PostgreSQL) |
| `POST /v1/work/events` | idempotent human/AI/mixed activity event with sanitized operational metadata |
| `GET /dashboard` | legacy live dashboard (only in `APP_MODE=router`; redirects to `/` otherwise) |
| `GET /dashboard/history` | legacy history dashboard (router mode; redirects to `/spend` otherwise) |
| `POST /v1/reload` | reload `catalog.yaml` + `state/ranks.json` |
| `POST /v1/reset-failures` | clear failure counters, backoff and cooldowns |
| `GET /healthz` | liveness |

Debug bypass: `"model": "direct/<provider>/<upstream>"`, e.g. `direct/e_infra/kimi`.

Streaming streams are normalized: if an upstream keeps sending `delta` chunks
after a `finish_reason`, the gateway withholds the finish reason and emits it in
a final synthetic chunk (with an empty delta) immediately before `data: [DONE]`.
This keeps strict OpenAI-compatible clients from rejecting the post-finish data.

## Integrate with your harness

The gateway speaks the OpenAI **chat completions** API, so anything that can be
pointed at a custom OpenAI-compatible base URL can use it. The `model` field can
be a preset (`low`, `medium`, `high`, `orchestrator`, `coder`, `free-coding-router`), a canonical model
ID (e.g. `deepseek-v4.1-flash`) or a provider alias (e.g.
`openrouter/deepseek-v4.1-flash`). Requests need `Authorization: Bearer <key>`
(see `.env.example` `ROUTER_API_KEY` or the UI API Keys page).

| Harness | How |
|---|---|
| **OpenCode** | Use the bundled config + plugin in [`integrations/opencode/`](integrations/opencode/) — registers the presets as models and tags aux calls. |
| **Continue / Cline / Roo** | Add an OpenAI-compatible provider with base URL `http://127.0.0.1:4141/v1`, any API key, and select a preset as the model. |
| **Cursor** | Settings → Models → OpenAI API key → *Override Base URL* `http://127.0.0.1:4141/v1`. |
| **Aider** | `aider --openai-api-base http://127.0.0.1:4141/v1 --openai-api-key dummy --model medium` |
| **OpenAI SDK (Python)** | `OpenAI(base_url="http://127.0.0.1:4141/v1", api_key="dummy")`, then `model="medium"`. |
| **curl** | `curl -s http://127.0.0.1:4141/v1/chat/completions -H 'content-type: application/json' -d '{"model":"medium","messages":[{"role":"user","content":"hi"}]}'` |

Optional headers for finer control:

- `x-oc-kind: title | compaction | generate` — force the cheap `low` preset for
  auxiliary calls regardless of the requested tier.
- `x-oc-session: <id>` — group spend per session on the dashboard.
- `x-oc-project: <stable project id>`, `x-oc-project-root: <canonical root>` and
  `x-oc-worktree: <working directory>` — attribute new usage/history records;
  sent automatically by the bundled OpenCode plugin.

## Install as a user service

```bash
mkdir -p ~/.config/systemd/user
cp deploy/llm-auto-router.service deploy/llm-auto-router-refresh.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now llm-auto-router.service llm-auto-router-refresh.timer
systemctl --user status llm-auto-router.service
```

The units assume the checkout lives at `~/llm-auto-router` (they use systemd's
`%h` for your home directory); edit `WorkingDirectory`/`ExecStart` if it lives
elsewhere.

## Tests

```bash
.venv/bin/python -m pytest -q     # 76 passed + 5 skipped, scriptable mock upstreams
```

## Caveats

- Tier ceilings and weights are policy seeds — tune with real experience.
- OpenCode free-tier quotas are undisclosed; the daily cap is a conservative guess.
- e-Infra is budget-accounted, not true balance-checked (no known API).
- DeepSeek upstream ids are assumed to alias the current v4 models; verify once the key exists.
- Fuzzy matches (especially e-Infra aliases and `family` guesses) are heuristics — review the
  `review` list after each refresh and pin `aa_slug`/`oc_id` where they are wrong.
- Discovery lists provider ids as-is, including experimental variants and `*-latest`
  aliases; use `blocklist:` if any should never be routed.
- `state/` holds cooldowns, usage, balances and the decision log; safe to delete to reset.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). By submitting a contribution you agree it
is licensed under the same terms as the project (AGPL-3.0-or-later) and that you
accept the [Code of Conduct](CODE_OF_CONDUCT.md).

## Security

See [SECURITY.md](SECURITY.md) for reporting vulnerabilities, provider-key
encryption, master-key handling, fail-closed authentication and deployment
hardening. Never commit `.env`, provider keys or the master key.

## License

Licensed under the **GNU Affero General Public License v3.0 or later**
(`AGPL-3.0-or-later`) — see [LICENSE](LICENSE). This is an **OSI-approved**,
**copyleft** license:

- derivative works must be distributed under the same terms (AGPL-3.0 §5), and
- the copyright, license and attribution notices must be preserved (AGPL-3.0 §4).

In practice that means a fork of this router cannot be shipped as a closed
product: publish the source, keep the license and the author credit, and you
are free to do whatever else you like with it.

> Before publishing, replace `<YOUR NAME>` in `LICENSE` with the copyright holder.

**Network use is covered too.** This project is a network service, so the AGPL's
section 13 applies: if you modify it and let other users interact with it over
a network, you must also offer those users the source of your modified version.
A plain GPL would have left that gap — running a modified fork as a service
without publishing anything.

## Acceptable Use

The license above deliberately contains no field-of-use restrictions, so that
the project stays OSI-approved open source. What follows is therefore a
**statement of the maintainers' expectations — not a license condition**. It
does not limit anyone's legal rights under the AGPL; it is simply what we ask
for, and what we expect from contributors:

- no war, armed conflict, or military activities;
- no production, distribution, or trafficking of illegal drugs;
- no violations of human rights;
- no terrorism or support of terrorist activity.

If you use this project in a way that clashes with the above, we would rather
hear about it than find out later. Please also read the
[Code of Conduct](CODE_OF_CONDUCT.md).
