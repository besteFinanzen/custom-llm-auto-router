# AI / agent guide

Orientation for AI agents (and humans) working on `llm-auto-router`. The repo
root [`AGENTS.md`](../../AGENTS.md) has the condensed rules; this file is the
detailed map.

## Where a change belongs

| Change | Files |
| --- | --- |
| Routing / model selection | `selector.py`, `catalog.py`, `catalog.yaml`, `matching.py` |
| Canonical models & aliases | `model_index.py`, `gateway.py` |
| Provider onboarding & write-only keys | `worktracker/router_routes.py`, `worktracker/catalog_admin.py`, `worktracker/modelsdev.py`, `worktracker/secrets.py` |
| Outbound URL safety | `worktracker/netguard.py`, `worktracker/provider_probe.py` |
| Gateway endpoints, tracker mount | `gateway.py`, `sse.py` |
| Usage recording / live state | `tracker.py`, `state.py` |
| Tracker API routes | `worktracker/api.py`, `worktracker/app.py` |
| Skill validation, scan gate, bootstrap text | `worktracker/skills.py` |
| Skill admin API & public catalog | `worktracker/skills_api.py`, `worktracker/skills_catalog.py` |
| Skill scanner container | `deploy/scanner/`, `deploy/compose.yaml` |
| Tracker storage & schema | `worktracker/store.py`, `worktracker/cli.py` |
| Attribution contract | `worktracker/attribution.py` |
| Budgets & remote budget checks | `worktracker/budgets.py` |
| Job profiles & validation | `worktracker/jobs.py`, `jobs.yaml` |
| Automatic PR review | `worktracker/pr_review.py`, `worktracker/pr_review_api.py`, `worktracker/ui/assets/js/views/project.js` |
| Benchmarks & refresh | `worktracker/benchmarks.py`, `worktracker/refresh_scheduler.py`, `refresh.py` |
| Tracker UI | `worktracker/ui/` |
| OpenCode identity headers | `integrations/opencode/plugins/router-tags/` |
| Onboarding an existing project | `.opencode/skills/worktracker-setup/` |
| Git hook | `integrations/git/` |
| Deploy | `deploy/`, `Dockerfile`, `.env.example` |
| Live end-to-end verification | `scripts/e2e_worktracker.py` |

## Data flow

1. OpenCode (with the `router-tags` plugin) sends `x-oc-*` headers.
2. `gateway.py` extracts them via `worktracker/attribution.py`; in `enforce` mode
   a missing field returns an actionable `400` before any upstream call.
3. The request is routed; usage (tokens, cost, latency, model) is recorded in the
   immutable `usage_events` table through `TrackerStore`.
4. Commit hooks and WakaTime heartbeats attach git state, tool/file events and
   presence, giving per-project / per-branch / per-commit accounting.
5. `budgets.py` gates the next request; `jobs.py` + `benchmarks.py` score models.
6. Skill uploads are validated, hashed and scanned before activation; the active
   versions are published at `/skills/<token>/…` and a missing-attribution
   request may receive the setup skill once per session/device/IP.
7. Automatic PR review accepts signed GitHub webhooks, enqueues durable jobs and
   calls the router from a background worker with normal attribution. It posts
   one `COMMENT` review per job using a hidden marker; prompts, diffs and review
   bodies are never stored.

## Contracts that must not drift

- **Attribution** (`worktracker/attribution.py`): `FIELD_HEADERS`, `REQUIRED`,
  `FIXES`, `_ALIASES`. The plugin must send the same names.
- **Immutability**: stored tokens/cost/latency are never rewritten.
- **Idempotent schema**: safe to apply on every connect.
- **Scopes**: `admin > editor`/`hook` > `read`; any authenticated token may read.
- **Budget failure mode**: fail-open by default, fail-closed only with
  `TRACKER_BUDGET_FAIL_CLOSED=true`.
- **Split mode**: `APP_MODE=router` mirrors usage to
  `<TRACKER_REMOTE_URL>/worktracker/api/usage` and checks
  `<TRACKER_REMOTE_URL>/worktracker/api/budget/check`.
- **PR review**: repository lookup is case-insensitive (owner/repo segments
  capped at 100 characters), and base branches are case-sensitive `fnmatchcase`
  globs. Webhook deliveries are HMAC-SHA256 verified (`X-Hub-Signature-256`,
  uniform `401` for unknown/unparseable/oversized repositories, secret failures
  and bad signatures; malformed/oversized names are logged by length only and
  unknown valid repositories as bounded normalized names) and
  body-capped; PR review secrets are write-only, encrypted with the master key,
  and overridden by
  `TRACKER_PR_REVIEW_GITHUB_TOKEN`/`TRACKER_PR_REVIEW_WEBHOOK_SECRET` (clearing
  removes only the stored database copy). Stored GitHub token envelopes are
  always bound to `https://api.github.com`; `TRACKER_PR_REVIEW_GITHUB_API_URL`
  only redirects API calls, so GitHub Enterprise at another origin needs the env
  token override (which bypasses stored-envelope decryption). The worker posts
  `COMMENT` reviews only, uses the hidden job marker for idempotency, never
  stores prompts, diffs or review bodies, truncates without splitting HTML
  entities, and retryable rate limits honor `Retry-After` /
  `x-ratelimit-reset`. Terminal finishes clear prior attempt errors;
  requeue/retry resets per-attempt job metrics without touching immutable
  `usage_events`. Retry returns `409` for archived projects, missing/disabled
  config or non-failed jobs. Cancelled running jobs keep lease renewal alive in
  their detached thread and release the claim best-effort when it finishes (a
  no-op if terminal). Shutdown tracks all store-executor threads (stale recovery,
  lease renewal, claimed jobs and claim releases) and waits up to the grace
  period; on grace expiry or caller cancellation it stops waiting, cancels
  pending job tasks and reports not drained while detached threads and renewals
  continue. Lifespans still close the independent usage tracker and HTTP client
  on cancellation, close the tracker store only when drained and re-raise
  cancellation, with stale-lease recovery as the safety net. Split-mode tracker
  needs
  `TRACKER_PR_REVIEW_ROUTER_URL`/`TRACKER_PR_REVIEW_ROUTER_TOKEN`; router mode
  never starts the worker.
- **Skill gate**: `clean` activates, `quarantined` needs an audited reason,
  `blocked` needs `force` plus an audited reason, `failed` needs `force` plus a
  reason only when the scan ran but coverage was partial; a scan that never
  completed never activates. The catalog `version` is the content hash and must
  change whenever bytes change. A configured scanner is authoritative and fails
  closed; never fall back silently.

## Project agent roster

Defined in `.opencode/agents/` (default agent `orchestrator`, todo lists enabled):

| Agent | Mode | Model | Owns |
| --- | --- | --- | --- |
| `orchestrator` | primary | `router/orchestrator` | planning, routing, cross-cutting changes |
| `backend-worker` | subagent | `router/coder` | Python tracker/router code and tests |
| `plugin-worker` | subagent | `router/coder` | OpenCode plugin TypeScript |
| `db-migration` | subagent | `router/coder` | schema changes, backfills |
| `architect` | subagent | `router/medium` | read-only design advice |
| `reviewer` | subagent | `router/medium` | read-only review and gates |
| `release` | all | `router/medium` | Docker build, Dokploy deploy, release gates |

## Project skills

Defined in `.opencode/skills/`:

- `worktracker-verify` — quality gates, coverage, Docker smoke, live E2E.
- `worktracker-attribution` — the header/attribution/budget contract to follow
  when touching identity headers, commit linkage or budget enforcement.
- `worktracker-setup` — idempotent onboarding for an existing project:
  dynamic OpenCode router provider/plugin, git hook, and zero-cost presence.

## Validation pipeline

Run from the repo root:

```bash
.venv/bin/ruff check .
.venv/bin/mypy
TEST_ROUTER_DATABASE_URL='postgresql://user:pass@localhost:55432/db' \
  .venv/bin/python -m pytest --cov
```

Plugin changes additionally run `npm run check && npm test -- --run` in
`integrations/opencode/plugins/router-tags`. CI also builds the Docker image and
smoke-tests `/healthz` and `/worktracker`, audits Python and npm dependencies,
and enforces >=85% coverage over `worktracker/` + `integrations/git/`.

## Maintenance CLI

```bash
python -m worktracker migrate | backfill | recompute | status
```
