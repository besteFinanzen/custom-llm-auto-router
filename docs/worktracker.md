# Work tracker

The work tracker turns the router's usage stream into per-project, per-branch,
per-commit AI work accounting: tokens, USD cost, latency, sessions, devices,
tools and human/AI/mixed time — plus budgets, benchmarks and job profiles. It
runs in the same image as the router (`APP_MODE=all`, the default), or as a
standalone service (`APP_MODE=tracker`).

- UI: `/worktracker` — prompts for an API token when authentication is enabled
- WakaTime-compatible API (official VS Code extension): `/api/v1`
- Health (includes tracker status): `/healthz`
- Deployment guide: [`deploy/DOKPLOY.md`](../deploy/DOKPLOY.md)

## Modes

| `APP_MODE` | Behaviour |
| --- | --- |
| `all` (default) | Router **and** tracker in one process. One database, one volume. |
| `router` | Router only. Mirrors usage to, and runs budget checks against, `TRACKER_REMOTE_URL`. Never opens a local analytics database. |
| `tracker` | Tracker only. Serves the UI and WakaTime API; does not route model requests. |

In `router` mode a remote tracker that is unreachable makes budget checks **fail
open** unless `TRACKER_BUDGET_FAIL_CLOSED=true`.

## Attribution

Every LLM request carries compact headers (set automatically by the
`integrations/opencode/plugins/router-tags` plugin) or an `x_oc` object in the
JSON body. The fields live in [`worktracker/attribution.py`](../worktracker/attribution.py).

Required: `kind`, `session`, `project`, `project_root`, `session_directory`,
`device`, `tool`, plus `branch` **or** `x-oc-no-git: 1`, and `git_head` when a
branch is present.

| Header | Meaning |
| --- | --- |
| `x-oc-kind` | Request kind: `primary`, `compaction`, `title`, `generate`, … |
| `x-oc-session` | OpenCode session id |
| `x-oc-project` | Stable project id |
| `x-oc-project-root` | Canonical project directory |
| `x-oc-session-directory` | Per-session working directory (project identity source) |
| `x-oc-device` | Hostname (`os.hostname()`) |
| `x-oc-tool` | Client: `opencode`, `vscode`, `cursor`, `cli`, … |
| `x-oc-branch` / `x-oc-no-git` | Current branch, or explicit "not a git session" |
| `x-oc-git-head` | Current commit SHA |
| `x-oc-job` / `x-oc-agent` | Job profile and agent name |
| `x-oc-repo-remote` | Normalised git remote (used for project matching) |

Attribution mode is set with `TRACKER_ATTRIBUTION_MODE`:

- `warn` (default): record the request, log missing fields.
- `enforce`: reject with an actionable `400` (`code: missing_attribution`) that
  lists each missing header and its fix; the request never reaches upstream.
- `off`: store usage without commit attribution.

## Data model

`usage_events` is immutable: stored tokens, cost and latency are never rewritten.
Everything else hangs off it:

- `tracker_projects` / `tracker_project_aliases` — user-named projects with
  aliases; `resolve_project()` maps a key, root or remote to one canonical row.
- `tracker_commit_usage` — commit → AI request attribution with confidence and
  evidence; `tracker_commit_files` holds churn.
- `tracker_git_snapshots`, `tracker_tool_events`, `tracker_heartbeats`,
  `tracker_presence` — git state, tool/file activity, WakaTime heartbeats, and
  live presence.
- `tracker_budgets`, `tracker_job_profiles` — caps and job definitions.
- `tracker_rejected_requests`, `tracker_refresh_runs`, `router_model_stats` —
  audit, refresh history and per-model statistics.
- `router_decisions`, `router_task_outcomes`, `router_bandit_arms`,
  `router_bandit_updates`, `router_admission` — router learning: per-request
  decision projections, per-task rewards, LinUCB arm state with its replayable
  update log, and the probe-admission projection. Counts, ids, timestamps and
  booleans only. `prune_router_tables()` age-limits only `router_decisions` and
  `router_bandit_updates` (defaults 90 and 30 days). `router_bandit_updates.task_id`
  is uniquely constrained (one observation per task) by a partial unique index
  (`router_bandit_updates_task_uidx … WHERE task_id IS NOT NULL`); opening the
  store first collapses any pre-existing duplicate task ids to the lowest `id`.

Opening a `TrackerStore` applies the idempotent schema (`CREATE TABLE IF NOT
EXISTS` / `ALTER TABLE … ADD COLUMN IF NOT EXISTS`).

### Router learning jobs

When the process owns the database (`APP_MODE=all` or `tracker`), an in-process
scheduler keeps the projections current without touching immutable usage rows.
Each tick runs the jobs in a fixed order — ingest, outcomes, prune, bandit —
and awaits each one before starting the next:

- every `TRACKER_DECISIONS_INTERVAL_SECONDS` (default 60) it appends new
  `state/decisions.jsonl` lines and mirrors `state/probes.json`;
- every `TRACKER_OUTCOMES_INTERVAL_SECONDS` (default 300) it rebuilds
  `router_task_outcomes` from usage, commits and tool activity;
- every `TRACKER_PRUNE_INTERVAL_SECONDS` (default 86400) it age-limits only the
  replayable `router_decisions` / `router_bandit_updates` tables;
- every `TRACKER_BANDIT_INTERVAL_SECONDS` (default 300) it folds the rewards
  into the shadow bandit (after the reward pass in the same tick) and persists
  `router_bandit_arms` / `router_bandit_updates`, skipping task ids already
  logged.

The loop re-checks at most once a minute (it sleeps
`min(max(decision_interval, 1), 60)` seconds), so shorter intervals are honoured
to that granularity.

`TRACKER_LEARNING_ENABLED=0` is the only switch for this loop and
`TRACKER_LEARNING_INITIAL_DELAY` (default 10s) delays the first tick.
`TRACKER_REFRESH_ENABLED` controls only model/cost/benchmark refresh, so turning
refresh off in `APP_MODE=all` keeps ingest, outcomes, bandit and prune running.
Each job has its own guard: a failure is logged (`learning job <name> failed:
<Class>: <message>`) and the tick continues with the remaining jobs.
`POST /worktracker/api/outcomes/rebuild?days=30` (admin token) forces a
rebuild. Both the JSONL ingest (byte offset in `tracker_settings`,
`ON CONFLICT (id) DO NOTHING`) and the reward upsert are replay-safe, and a
rebuild never downgrades a stored `reward_version`. Unparsable decision lines
and unprojectable records are counted as `malformed`, skipped, and still
advance the byte offset, so one poison line is consumed once instead of
blocking the loop forever.

The reward *formula* is frozen per `reward_version`; the derived row is
recomputed in place while the survival/churn horizon matures, so same-version
writes are last-write-wins and a database must have a single writer. The
recompute is bucketed by project/branch/session, but `days=0` still scans all
history: `max_tasks` (default 5000, `0` = unlimited) stops such a rebuild, logs
a warning and sets `last_outcomes_truncated` instead of pinning the worker.

A completed pass deletes derived `router_task_outcomes` rows made stale by a
moved boundary (a late commit or a changed idle timeout): only rows whose
`(project_id, branch, session_id)` was recomputed, whose `task_id` is absent
from the new set, and whose `started_at` falls inside the recompute window are
removed. Usage, commit and tool history are never touched, and a truncated pass
skips the sweep so it cannot delete work it did not examine.

### Shadow bandit

`bandit.py` is a stdlib-only LinUCB over the post-filter candidates. Arms are
canonical `provider|upstream` ids (`arm_id(model)`); display ids appear only in
`state/decisions.jsonl`. Each routed request logs
`routing.bandit = {arm, choice, propensity, explored, alpha, scores_top5}` and
stores the 12-dim request vector under `metadata.features`, but the served model
is unchanged: `_bandit_shadow` only logs its choice, and no serving path reads
the arm state today. `policy.routing.bandit.enabled` is `false` by default, and
`traffic_pct > 0` only enables the *policy* order, not the bandit. Paid arms are
never explored (propensity `1.0`); free arms split `epsilon` uniformly, and an
arm below `explore_share_floor` of the week's decisions is round-robined in.

Every finished task contributes exactly one observation, credited to the served
model's arm, with the reward from `router_task_outcomes.reward_components->>'clean'`.
`worktracker/bandit_store.py` keeps arms in `router_bandit_arms` and appends to
`router_bandit_updates`; a task id already in the log is skipped, so a replay
never double-counts. Without a database the whole state lives in
`state/bandit.json` (never in `state/state.json`).

`python -m worktracker bandit-report --days 30` is a CLI, not a scheduled job:
it reads the decision/reward rows straight from PostgreSQL, computes SNIPS
(self-normalised importance sampling), the direct method (DM) estimate, the
effective sample size and a task-level bootstrap interval. It needs
`TRACKER_DATABASE_URL` and never writes state. `promote` stays `false` until
there are at least 200 tasks, SNIPS and DM agree within 20% and the bootstrap
interval is no wider than ±15% (and SNIPS is positive). The flag is advisory
only: nothing reads it to change serving, and the bandit stays log-only.

### Probe admission

`admission.py` probes discovered models before they can receive traffic and
writes `state/probes.json`; the scheduler mirrors that file into
`router_admission`. Settings live under `policy.discovery.probe`:

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Master switch for admission probing. |
| `ttl_hours` | `24` | Re-probe once a result is older than this. |
| `timeout_seconds` | `20` | Per-probe request timeout. |
| `max_models_per_cycle` | `8` | Bound on models probed per refresh cycle. |
| `max_tokens` | `64` | Probe completion budget (hard cap `64`). |
| `quarantine_seconds` | `21600` | Quarantine window after repeated failure. |
| `retry_seconds` | `3600` | Retry delay after a single failure. |

Only zero-cost models are probed unless a provider opts in with
`discovery.probe_paid: true`. Two consecutive failures of the same probe
quarantine the model for `quarantine_seconds`; one failure only schedules a
retry after `retry_seconds`. Timeouts and connection errors are inconclusive
(`ok: null`) and never count toward quarantine. The expensive `needle` probe is
not part of the normal cycle. `GET /v1/status` exposes the current counts as
`discovery.probe = {probed, ok, quarantined, last_run}`; the JSON file remains
the live source routing reads.

## Commits and spend

Each commit traces to the AI requests that produced it: tokens, USD cost,
latency, model, session, device and tool, split into human / AI / mixed time.
Uncommitted work is shown as *uncommitted spend* and can be recomputed:

- `GET /worktracker/api/commit?key=…&sha=…`
- `POST /worktracker/api/commit/recompute?key=…&sha=…`

Project and commit routes are query-addressed (`?key=…`) so project keys with
slashes (e.g. `path:/repo/demo`) never break routing.

## Dashboard sync

The live dashboard (`/dashboard`), history dashboard (`/dashboard/history`) and
worktracker (`/worktracker`) link to each other. `/v1/history` overlays the
tracker registry on the raw usage rows, so renamed projects, colours and
aliases appear consistently on both surfaces; projects that exist only in the
tracker are included with zero usage. A dashboard project filter is resolved
through `lookup_project()`, and the selection is kept in the page URL as
`?project=…`, making project links from the worktracker shareable.

## Budgets

Budgets are per project or branch, in USD (`cost_usd`), `tokens` or `requests`,
for a `daily`, `weekly`, `monthly` or `total` period. A budget warns at
`warn_pct`, then hard-blocks when `hard_block` is set. The router returns an
actionable `budget_exceeded` error (`code: budget_exceeded`) listing every
blocked budget and the fix.

Budget checks are cached for `TRACKER_BUDGET_CACHE_SECONDS`; a per-request cost
reservation is applied on top of the cached value so two concurrent requests
cannot both slip under a cap.

## Benchmarks and job profiles

`refresh.py` merges public benchmarks (Aider polyglot, SWE-bench, Terminal-Bench,
BFCL, LiveBench; optional Artificial Analysis with `AA_API_KEY`) plus observed
latency/success metrics. Job profiles combine score floors, context/cost limits,
`max_latency_p95_ms` and `min_success_rate`; they are edited in the UI and stored
in PostgreSQL, overriding the YAML defaults in [`jobs.yaml`](../jobs.yaml).

Job gates enforce a sample floor (≥5 observations) and never downgrade on
escalation. Preview (`POST /worktracker/api/jobs/preview`) requires the router
catalog (`APP_MODE=all`) and returns `503` otherwise.

## API surface

Tracker management routes are under `/worktracker/api` (scopes: `admin` >
`editor`/`hook` > `read`; every authenticated token may read):

- Overview / stats / models / providers / sessions / presence / heatmap /
  calendar / day / model
- Projects: create, merge, list, aliases, rename, commits, commit detail,
  recompute
- Ingestion: `heartbeats`, `snapshots`, `tool-events`, `commits`, `presence`,
  `usage` (batch; rejects invalid rows individually)
- Budgets: list, create, delete, `budget/check`
- Jobs: list, put, delete, preview, export, import
- Refresh: status (`GET`) and run (`POST`)
- API keys (admin only): `GET /worktracker/api/keys` (list),
  `POST /worktracker/api/keys` (create; full key returned once),
  `DELETE /worktracker/api/keys/{id}` (revoke). Keys carry a single scope
  (`router`, `read`, `editor`, `hook`, `admin`) and are stored hashed; the
  full secret is never persisted or logged.
- Live presence stream: `GET /worktracker/api/events` (SSE)
- WakaTime: `/api/v1/users/current`, `/heartbeats`, `/heartbeats.bulk`,
  `/users/current/heartbeats`, `/users/current/heartbeats.bulk` (the official
  wakatime-cli spelling, including the VS Code extension),
  `/users/current/status_bar/today`, `/users/current/summaries`,
  `/users/current/durations`, `/projects`

## Gateway authentication

The gateway's `/v1/*` endpoints (`chat/completions`, `models`, `status`, `spend`,
`history`, `work/events`, `reload`, `reset-failures`) require
`Authorization: Bearer <key>` when `ROUTER_API_KEY` (or `ROUTER_API_KEYS`) is
configured, or when at least one router-scoped API key exists in the database.
OpenCode sends the key via `settings.apiKey`; no VPN, tunnel, or per-session
setup is needed. If no key is configured anywhere, `/v1` stays open for
backward compatibility — creating the first router-scoped key turns enforcement
on.

Key scopes for `/v1` routes: `router` unlocks `chat/completions` + `models` +
`status`; `read`/`editor`/`admin` unlock `models` + `status` + `spend` +
`history`; `hook`/`admin` unlock `work/events`; only `admin` unlocks `reload` +
`reset-failures`.

## Maintenance CLI

```bash
python -m worktracker migrate      # create/upgrade every tracker table
python -m worktracker backfill     # project rows for legacy usage events
python -m worktracker recompute --days 90   # re-derive commit -> AI attribution
python -m worktracker status       # connectivity check + row counts (JSON)
python -m worktracker bandit-report --days 30   # SNIPS/DM shadow evaluation (JSON)
python -m worktracker keys create --name laptop --scope router   # mint a key
python -m worktracker keys list                                        # list keys
python -m worktracker keys revoke <id>                                 # revoke a key
```

## Tests and coverage

Tracker tests run against a disposable PostgreSQL database via
`TEST_ROUTER_DATABASE_URL` (marker `postgres`; never commit credentials):

```bash
TEST_ROUTER_DATABASE_URL=postgresql://user:pass@localhost:55432/db \
  .venv/bin/python -m pytest --cov
```

CI enforces ruff, mypy, the PostgreSQL test suite, plugin checks
(`npm run check && npm test -- --run`), Docker build + `/healthz` + `/worktracker`
smoke tests, dependency audits (`pip-audit`, `npm audit`), and ≥85% coverage over
`worktracker/` + `integrations/git/`.

For a live end-to-end check of a running deployment (real git hook, VS Code
heartbeats, attribution, budgets and the read surfaces):

```bash
TRACKER_ADMIN_TOKEN=… TRACKER_EDITOR_KEY=… TRACKER_HOOK_TOKEN=… \
TRACKER_READ_TOKEN=… WORKTRACKER_URL=http://localhost:4143 \
  python3 scripts/e2e_worktracker.py
```
