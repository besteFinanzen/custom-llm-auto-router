# Work tracker

The work tracker turns the router's usage stream into per-project, per-branch,
per-commit AI work accounting: tokens, USD cost, latency, sessions, devices,
tools and human/AI/mixed time — plus budgets, benchmarks and job profiles. It
runs in the same image as the router (`APP_MODE=all`, the default), or as a
standalone service (`APP_MODE=tracker`).

- UI: `/` — the NikTrack app (Overview, Live, Spend, Projects, Models, Settings)
- WakaTime-compatible API (official VS Code extension): `/api/v1`
- Public read-only project summaries: `/share/<token>`
- Health (includes tracker status): `/healthz`
- Deployment guide: [`deploy/DOKPLOY.md`](../deploy/DOKPLOY.md)

## Modes

| `APP_MODE` | Behaviour |
| --- | --- |
| `all` (default) | Router **and** tracker in one process (including the PR review worker). One database, one volume. |
| `router` | Router only. Mirrors usage to, and runs budget checks against, `TRACKER_REMOTE_URL`. Never opens a local analytics database or starts the PR review worker. |
| `tracker` | Tracker only. Serves the UI, WakaTime API, PR review API/webhook and worker; does not route model requests. |

In `router` mode a remote tracker that is unreachable makes budget checks **fail
open** unless `TRACKER_BUDGET_FAIL_CLOSED=true`.

## The NikTrack UI

One app replaces the earlier worktracker, dashboard and history pages. It is
dark-first (light theme available), fully responsive and deep-linkable; every
number drills into a row, page or right-side inspector.

| Route | Contents |
| --- | --- |
| `/` | Home: today vs daily budget, month-to-date vs target, projected month end, top spenders, attention list, live strip, 30-day chart, heatmap, year calendar. |
| `/live` | Minute buckets, request feed, failed calls with reason/latency, average latency by provider and model, active sessions/presence, per-request inspector. |
| `/spend` | Range/group-by/cumulative controls, breakdown table, project × model matrix, human/AI/mixed time, outlier view (`?sort=cost`), single-day view (`?day=YYYY-MM-DD`). |
| `/projects` | Project table with budget health, local filter (`?q=`), create dialog. |
| `/p?key=…` | Project tabs: Overview, Requests (individual usage rows), Commits, Features, Sessions, Budgets, PR review; daily/weekly/monthly chart and feature buckets (`?bucket=`); share dialog. |
| `/models` | Usage, editable model inventory/overrides, one-click free models, provider onboarding (models.dev), custom ordered routers, presets/policy/blocklist, catalog editor and benchmarks. Model detail: `?model=…`; tabs: `?tab=usage|models|providers|presets|catalog|benchmarks`. |
| `/health` | Router health: every known model with its first eligibility rejection reason, cooldown countdown and failure count, provider balance/cap state, router availability and recent decision-log failures. |
| `/settings` | General, Security, Alerts, Sharing, Backup, API keys, Jobs, Attribution, Runtime. |
| `/share/<token>` | Standalone read-only project summary: daily/weekly/monthly spend and feature breakdowns. |

The time range is a URL control (`?range=live|today|7d|30d|90d|all`), so every
link keeps its context. Budgets live on the project page; Home rolls them up.
Legacy `/worktracker`, `/dashboard` and `/dashboard/history` return `308`
redirects in `all`/`tracker` mode; the old dashboards are still served in
`APP_MODE=router`.

## Authentication

The first visit to the UI asks for a single owner password (scrypt, stdlib only,
minimum 10 characters). Sign-in creates a random session token stored hashed in
`tracker_web_sessions` and sent as the HttpOnly, SameSite=Lax
`niktrack_session` cookie (`Secure` behind HTTPS, `__Host-` prefix when secure).
Cookie-authenticated writes must be same-origin; set `TRACKER_PUBLIC_URL` so the
CSRF origin check is stable behind a proxy. Settings → Security can change the
password, revoke sessions, and register passkeys.

Passkeys (WebAuthn) are a passwordless second way to prove the owner identity.
Settings → Security adds a passkey for the current device (Touch ID, Windows
Hello, or a phone); the browser keeps the private key and only the public key is
stored in `tracker_passkeys`. Sign-in offers “Sign in with a passkey” once one is
registered. Ceremonies require HTTPS (or localhost) and a relying-party ID that
matches the page host, so set `TRACKER_PUBLIC_URL` (for example
`https://tracker.example.com`) behind a TLS proxy. Challenges are one-shot rows
in `tracker_passkey_challenges`, so options and verify may be served by
different workers. GitHub OAuth is still a planned follow-up.

Administrative writes are fail-closed until an owner password or token exists.
Remote first boot requires a one-time `TRACKER_SETUP_TOKEN` (or
`state/setup_token` with mode `0600`); otherwise setup is loopback-only. For local
development only, `TRACKER_ALLOW_OPEN=1` restores the historical open mode.

API tokens carry explicit scopes (`admin` > `editor`/`hook` > `read`); a hook
token can ingest hook events but cannot read analytics. Tokens are accepted from
`Authorization: Bearer`/`Basic` or `X-API-Key`. Query-string `?api_key`/`?token`
is accepted only on the legacy WakaTime `/api/v1` prefix. Access logs redact
query credentials. When behind a reverse proxy, list it in
`TRACKER_TRUSTED_PROXIES`; forwarding headers from other peers are ignored. The
login throttle and audit trail use the resolved client address, so without a
trusted-proxy entry every request looks like the proxy; the server logs a
startup warning when the public URL is https but no proxy is configured. If TLS
terminates at a proxy that cannot send a trustworthy `X-Forwarded-Proto`, set
`TRACKER_REQUIRE_HTTPS=true` to keep `Secure`/`__Host-` session cookies.
`GET /worktracker/api/auth/status` reports `setup_required`, `open`, `method`,
`passkey_count` and `app_mode` for client bootstrapping.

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

Accepted requests whose stored `project_id` is empty appear under **Settings →
Attribution → Unassigned requests** (last 30 days). Select a project there, or
open an unassigned row in the Live request inspector and use **Assign project**.
Tick several rows (or **Select all**) and pick one project to assign the whole
batch in a single request. The correction updates only `usage_events.project_id`;
token counts, cost, latency and all other usage fields remain unchanged. It also
invalidates the router's budget-check cache. Requests rejected in `enforce` mode
never reach the gateway and have no usage row, so they appear only in the rejected
list and cannot be assigned. A project's **Requests** tab lists its individual
requests, newest first, with model, branch, tokens, cost, latency and outcome;
selecting a row opens session, job, device and timing details.

## Data model

`usage_events` is immutable except for project-attribution corrections: stored
tokens, cost and latency are never rewritten.
Token counts come from the upstream when reported. Streaming calls request
`stream_options.include_usage`, retry once without it if the provider rejects
the field, and fall back to assistant content/tool-argument character estimates
only when usage is absent; `estimated` marks those rows. A numeric `usage.cost`
from OpenRouter is stored as the actual USD cost. Cached prompt tokens
(`prompt_cache_hit_tokens` or `prompt_tokens_details.cached_tokens`) are billed
at the models.dev cache-read price rather than the full input price.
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
  audit, refresh history and per-model statistics. `router_model_stats` holds one
  row per upstream attempt with `success`, `status`, latency/TTFT and the failure
  `error`, so the Live view can list failed calls with their reason and average
  latency by provider and model.

Opening a `TrackerStore` applies the idempotent schema (`CREATE TABLE IF NOT
EXISTS` / `ALTER TABLE … ADD COLUMN IF NOT EXISTS`).

## Commits and spend

Each commit traces to the AI requests that produced it: tokens, USD cost,
latency, model, session, device and tool, split into human / AI / mixed time.
Uncommitted work is shown as *uncommitted spend* and can be recomputed:

- `GET /worktracker/api/commit?key=…&sha=…`
- `POST /worktracker/api/commit/recompute?key=…&sha=…`

Project and commit routes are query-addressed (`?key=…`) so project keys with
slashes (e.g. `path:/repo/demo`) never break routing.

## Merging projects

WakaTime imports and attribution can create several project keys for the same
work — for example one per repository subdirectory or editor machine. Projects →
**Merge projects** folds any number of source projects into a target in one
irreversible transaction (`POST /worktracker/api/projects/merge` with
`{"sources": ["…"], "target": "…"}`; the legacy single `source` field still
works).

The merge moves usage, heartbeats, snapshots, tool events, commits, budgets,
features, share links, presence and rejected requests. Duplicate commit SHAs
keep the target commit and combine its files and attribution links; features
with the same slug are combined and their links and budgets follow. Source keys,
roots and remotes become aliases of the target, so late requests cannot recreate
the old projects. Use a database backup before a large cleanup.

## Archiving projects

Projects that are finished or no longer relevant can be hidden without deleting
anything. **Delete** on a project page means *archive*: the project disappears
from the Projects list and from Home/attention, but its requests, heartbeats,
commits, budgets, features and share links remain, and its spend and coding time
still count in totals. Direct links keep working; an archived project shows a
banner with **Restore**.

Projects → **Show archived** lists hidden projects and restores them with one
click. API: `DELETE /worktracker/api/project?key=…` archives,
`POST /worktracker/api/project/restore?key=…` restores, and
`GET /worktracker/api/projects?include_archived=1` includes hidden rows. Path
variants exist for keys without slashes (`DELETE /projects/{key}`,
`POST /projects/{key}/restore`). Archiving is idempotent and never removes
usage history.

## Spend health and alerts

`worktracker/attention.py` is the single evaluator behind Home and email alerts,
so the number you see and the number that emails you cannot disagree. It flags:

- **Blocked / over budget** — a budget at or past 100% of its period; hard-block
  budgets are critical, warn-only budgets are warnings.
- **Projected overspend** — burn rate reaches 100% of the budget before the
  period ends (evaluated against the elapsed fraction of the period).
- **Outliers** — requests above the 7-day p99 (times `outlier_min_ratio`) and the
  `outlier_floor_usd`, or above the hard `outlier_cap_usd`.
- **Attribution gaps** — rejected requests from the last 24 hours.

Thresholds are stored in `tracker_settings` (`alerts.thresholds`) and edited
under Settings → Alerts: `warn_pct`, `outlier_floor_usd`, `outlier_cap_usd`,
`outlier_min_ratio`, `outlier_hours`.

Email is stdlib `smtplib` and configured under Settings → Alerts or with
`TRACKER_SMTP_HOST`, `TRACKER_SMTP_PORT`, `TRACKER_SMTP_USERNAME`,
`TRACKER_SMTP_PASSWORD`, `TRACKER_SMTP_SENDER`, `TRACKER_SMTP_RECIPIENT`,
`TRACKER_SMTP_SECURITY` (`starttls`|`ssl`|`none`) and `TRACKER_SMTP_ENABLED`.
One digest is sent per evaluation; each alert is deduped per
`cooldown_hours` (default 20) in `tracker_alert_log`. Settings exposes **Send
test email** and **Send now**; the background loop runs every
`TRACKER_ALERT_INTERVAL_SECONDS` (default 300) when
`TRACKER_ALERTS_ENABLED=true`.

## Features and sharing

Features are explicit per-project entities (`tracker_features`) linked to
branches, commits or sessions (`tracker_feature_links`). Spend resolves with
commit > session > branch precedence in one scan; feature detail and the public
share page expose daily, weekly and monthly buckets. Unlinked branches with
prefixes such as `feature/`, `feat/`, `bugfix/`, `fix/`, `chore/`, `refactor/`,
`perf/`, `docs/`, `test/` or `ci/` are suggested as features. Budgets may target
a feature (`feature_id`); a budget naming an unknown or foreign feature is
rejected rather than silently widened to the whole project.

Deleting a feature (`DELETE /features/{id}`, or the Delete button on the
project's Features tab) removes the feature, its links and any budget scoped to
it. Stored usage is untouched: requests lose their grouping, not their history,
and a mis-created feature leaves no enforcement rule behind.

A share link (`tracker_share_links`) is a hashed, revocable, optionally expiring
token served at `/share/<token>` with no login. It exposes time and spend
summaries, weekly/monthly intervals, spend grouped by feature, and a commit list
— never budgets, settings or the rest of the app. The page is `noindex` with
`Referrer-Policy: no-referrer`. Create and revoke links under Settings → Sharing
or from a project header; the full URL is shown once at creation.

## WakaTime

The tracker implements the WakaTime API at `/api/v1`, so an editor can report
coding activity directly to it instead of wakatime.com. The `worktracker-setup`
skill does this automatically; the manual steps are:

1. OpenCode: add `opencode-wakatime@1.4.0` to the `plugin` (v1) or `plugins`
   (v2) array in the OpenCode config, or run
   `npm i -g opencode-wakatime && opencode-wakatime --install`. Restart OpenCode
   afterwards.
2. Point the client at the tracker in `~/.wakatime.cfg` (mode 0600):

   ```ini
   [settings]
   api_key = <editor or hook token>
   api_url = https://<tracker>/api/v1
   ```

The plugin spawns the official `wakatime-cli` with only file/entity arguments;
the config file is what selects the server, and an `editor` or `hook` token is
enough. Heartbeats carry entity path, project, branch, language, category,
`is_write` and AI line changes — no file contents or prompts. The official VS
Code WakaTime extension uses the same URL and token. A `hook` token may ingest
heartbeats and read the status-bar endpoint, but the read-heavy routes
(`/users/current/summaries`, `/users/current/durations`, `/projects`) still
need a `read`-scoped token or better.

Verify with
`curl -H "Authorization: Bearer <token>" https://<tracker>/api/v1/users/current`
and watch the live feed (`GET /worktracker/api/events`) or the Activity page.
Query-string `?api_key=` is accepted only on this `/api/v1` prefix. Do not
repoint a `~/.wakatime.cfg` that already reports to another WakaTime server
unless that is intended; the setup helper leaves such a file untouched.

## WakaTime backup import/export

Settings → Backup moves existing editor history into or out of NikTrack.
`GET /settings/backups/wakatime` (admin) downloads heartbeats as JSON
(`{"format": "niktrack.wakatime-backup", …}`) or `?format=csv`; filters are
`days=0|N` and `project_key=…`. The JSON shape is WakaTime-compatible
(`time`, `project`, `branch`, `entity`, `language`, `category`, `is_write`,
`machine_name`, `user_agent`, `duration_s`) plus NikTrack's project key, session
and original id for an exact round trip.

`POST /settings/backups/wakatime` (admin) accepts the same JSON envelope, a raw
heartbeat array, a WakaTime account export (top-level `days` with per-day
`heartbeats`), a `{"data": [...]}` response, or CSV with a `time`/`ts` column.
Large imports are inserted in one batch; 33,000 heartbeats take seconds rather
than minutes.
`?dry_run=1` validates without writing. Rows are validated individually,
invalid rows are reported with their line number, and duplicate heartbeat ids
are skipped, so re-uploading a backup is safe. Unknown project names are created
through the normal project/alias resolver. Only `tracker_heartbeats` is touched:
LLM usage, spend, budgets and commits are never imported or rewritten.

The UI uploads large backups in 512 KB slices through
`POST /settings/backups/wakatime/chunk?upload_id=<uuid>&index=N&total=M`
(admin, raw bytes per slice), so a proxy body limit or request timeout cannot
abort the whole file; the last slice assembles and imports it. The UI accepts
files up to 100 MB this way. Direct single-request API uploads remain available
and are capped at 20 MB.

WakaTime account exports contain timestamps but usually no per-heartbeat
duration, so imported coding time initially uses the configured heartbeat
interval. Settings → Backup → **Repair active time**
(`POST /settings/backups/wakatime/recompute?project_key=…`, admin) derives each
duration from the gap to the next heartbeat in the same project, capped at the
heartbeat interval. It is idempotent and changes heartbeat durations only. The
Projects page always reports all-time active time (`active_s_total`) alongside
the range value, so imported history outside the selected range is visible
instead of looking like zero activity.

## Automatic PR review

Optional per-project GitHub pull-request review. Each project can point at one
repository (`github.com/owner/repo`) and either a router model/preset or a job
profile. A signed GitHub webhook queues a durable job; a background worker reads
the pull request and diff from GitHub, calls the router, and posts one review
back to GitHub. Configure it in the project's **PR review** tab (`/p?key=…`) or
through the API below.

### Configure

The **PR review** tab shows the project's webhook URL, a readiness strip
(`router configured`, `worker enabled`, `review enabled`), the config form and
the recent jobs table with **Save PR review**, **Test connection**, **Refresh**
and **Retry** actions. Secret fields show environment-active and
stored-in-database state separately; **Clear** is offered only when a stored
database copy exists. Fields:

| Field | Meaning |
| --- | --- |
| Enable automatic PR review | When off, webhook deliveries are ignored (`disabled`) and queued jobs for the project are superseded. |
| Repository | GitHub remote; accepts `github.com/owner/repo`, full URLs or `git@github.com:owner/repo.git`. Stored normalized with lowercased owner/repo as `github.com/owner/repo`, each segment capped at 100 characters; matching/lookup is case-insensitive and a repository can be configured for only one project. |
| Trigger actions | Subset of `opened`, `reopened`, `synchronize`, `ready_for_review` (default: all four; at least one is required when enabled). |
| Base branches | Comma/space/newline separated glob patterns matched case-sensitively against the PR base branch with Python `fnmatchcase` (`*` and `?`, e.g. `release/*`); empty means any base branch. |
| Selection mode | `model` (a router preset or any model id the router accepts) or `job` (an enabled job profile). |
| GitHub token | Write-only; used against the GitHub REST API. |
| Webhook secret | Write-only; verifies `X-Hub-Signature-256`. |

`PUT` rejects unknown fields and `*_enc` envelopes, validates `repo_remote`
case-insensitive uniqueness, and refuses archived projects (409). GitHub token
and webhook secret are encrypted at rest with AES-256-GCM using the router
master key and bound to their GitHub origin; the stored GitHub token envelope is
always bound to `https://api.github.com` regardless of project moves or API URL
overrides. The API never returns ciphertext or plaintext: responses expose only
`has_github_token`, `github_token_stored`,
`github_token_source` (`env`/`db`/`none`), `github_token_locked` (and the same
for `webhook_secret`), plus `webhook_url`, `presets`, `jobs`, `recent_jobs`,
`router_configured` and `worker_enabled`. `github_token_stored` /
`webhook_secret_stored` report whether a database ciphertext exists, regardless
of an environment override or locked state. Saving a secret requires the master
key (missing → 409); if the master key is missing or changed later, stored
secrets are reported `locked` and must be re-entered or overridden by
environment. Send `clear_github_token` / `clear_webhook_secret` to remove only
the stored database copy; a global environment override remains effective.

Environment overrides are global and take precedence over stored values for
every project:

- `TRACKER_PR_REVIEW_GITHUB_TOKEN` — GitHub API token (stored envelopes are
  bound to `https://api.github.com`). The environment value bypasses stored
  envelope decryption and is used for every project.
- `TRACKER_PR_REVIEW_WEBHOOK_SECRET` — webhook HMAC secret (stored envelopes
  are bound to `https://github.com`).

`TRACKER_PR_REVIEW_GITHUB_API_URL` (falling back to `GITHUB_API_URL`, default
`https://api.github.com`) redirects GitHub REST API calls — for example to a
test stub, trusted proxy or compatible endpoint — but does not change the stored
token envelope's `https://api.github.com` binding. GitHub Enterprise on another
origin is therefore unsupported for UI-stored tokens: use the environment
override `TRACKER_PR_REVIEW_GITHUB_TOKEN` instead.

**Test connection** uses the saved configuration and token to validate the
config and call GitHub `GET /repos/{owner}/{repo}`; save changes first. It
returns `ok` with the normalized repo, or an error code such as
`github_token_missing`, `secret_locked`, `github_auth`, `github_not_found` or
`github_rate_limited`.

Selection: with `selection_kind=model` the configured model string (preset or
model id) is sent to the router. With `selection_kind=job` the profile must exist
and be enabled when saved; the worker requests the profile's `base_preset` and
tags the request with `x-oc-job` / `x_oc.job` set to the profile name. A profile
that is deleted, disabled or lacks a `base_preset` when the job runs fails with
`job_profile_invalid`.

### Webhook

Point a GitHub repository webhook at the URL shown in the tab:

- `POST /worktracker/api/webhooks/github` (content type `application/json`);
- URL is `<base>/worktracker/api/webhooks/github`, where base comes from
  `TRACKER_PUBLIC_URL` (falling back to the request base URL);
- GitHub sends `X-GitHub-Event`, `X-GitHub-Delivery` and `X-Hub-Signature-256`
  (`sha256=` plus 64 hex characters; HMAC of the raw body with the project's
  webhook secret).

Subscribe the webhook to the `pull_request` event for automatic reviews, and to
`issue_comment` if you want a comment to trigger one manually.

The route has no API-token dependency; it verifies the HMAC signature and caps
the body at `TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES` (default 5 MiB = 5,242,880
bytes; returns 413 above it). `X-GitHub-Delivery` is required (400). Unknown,
unparseable, oversized (owner or repo segment over 100 characters) or missing
repository, missing or locked secret, and
missing/malformed/non-ASCII/invalid signature all return the same `401`
`{"detail":"invalid webhook signature"}`; the specific reason (`unknown_repo`,
`locked`, `missing`, etc.) is logged server-side: malformed or oversized names
are logged by length only (the name is omitted), while unknown valid
repositories are logged as normalized names bounded by the 100-character
owner/repo segment caps. Status codes and behaviour:

| Delivery | Result |
| --- | --- |
| Unknown/unparseable/oversized/missing repository, missing/locked secret or missing/malformed/non-ASCII/invalid `X-Hub-Signature-256` | `401` `{"detail":"invalid webhook signature"}` (reason logged server-side: malformed/oversized names by length only, unknown valid repositories as bounded normalized names; unknown repositories are not distinguishable, avoiding enumeration) |
| Missing/archived project, unsupported event/action, draft, fork or base-branch mismatch | `202` `ignored` with a reason (`unknown_project`, `archived_project`, `unsupported_event`, `unsupported_action`, `draft`, `fork`, `base_branch`, `disabled`, …) |
| `X-GitHub-Event: ping` (after signature check) | `200` `{"status":"pong"}` |
| `pull_request` action in the configured trigger actions, open non-draft non-fork PR | `202` `{"status":"queued","job_id":…}` |
| Duplicate `X-GitHub-Delivery`, or same `(repo, PR, head SHA)` with status `queued`/`running`/`succeeded`/`failed` | `200` `{"status":"duplicate",…}` |
| Same `(repo, PR, head SHA)` with status `superseded` or `skipped` | Requeues that job and returns `202` `{"status":"queued","job_id":…}` |
| `pull_request` action `closed` | Supersedes queued jobs for that repo/PR and returns `202` `ignored` (`closed`) |
| `issue_comment` action `created` on a pull request issue, body matching `TRACKER_PR_REVIEW_TRIGGER` (default `/review`), author allowed | `202` `{"status":"queued","job_id":…}` with `trigger_action=comment` |
| `issue_comment` action `created` whose body does not match the trigger, or on a plain (non-PR) issue | `202` `ignored` (`no_trigger`, `not_a_pull_request`) |
| `issue_comment` action `created` matching the trigger but by a commenter who may not trigger | `202` `ignored` (`trigger_forbidden`) |

Only same-repository PRs are reviewed: forks are ignored because the head
repository must equal the configured base repository. Drafts are ignored at
webhook time and skipped again if the PR is draft/closed/merged when the worker
runs. Base-branch filters are case-sensitive glob patterns (`fnmatchcase`; `*`,
`?`, e.g. `release/*`). A new head SHA supersedes older queued jobs for the same
repo/PR; a later delivery for the same SHA with a `superseded` or `skipped` job
reopens it as a fresh queued job instead of being treated as a duplicate.

**Manual review by comment.** A pull-request comment whose body is the trigger
phrase (case-insensitive, optionally followed by more text — e.g. `/review
please`) enqueues a review for the PR's current head. The `issue_comment`
payload carries no head SHA, so the worker fetches it from the GitHub API when
the event arrives; that fetch needs the configured GitHub token. By default only
commenters with `OWNER`, `COLLABORATOR` or `MEMBER` author association may
trigger; set `TRACKER_PR_REVIEW_TRIGGER_USERS` to a comma-separated allowlist of
logins (or `*` for anyone, e.g. trusted bots) to override this on public
repositories where arbitrary commenters must not spend budget.

### Worker and pipeline

The background worker runs in `APP_MODE=all` (default) and `APP_MODE=tracker`;
it never starts in `APP_MODE=router`. It is enabled by default
(`TRACKER_PR_REVIEW_WORKER_ENABLED=true`) and only claims jobs when a tracker
store exists and both `router_url` and `router_token` are configured; otherwise
it logs an idle warning and leaves jobs queued. Jobs lease with
`TRACKER_PR_REVIEW_LEASE_SECONDS` (renewed while running; lease renewal retries
transient database errors), stale leases are recovered with exponential backoff
(a stale job at `TRACKER_PR_REVIEW_MAX_ATTEMPTS` fails with `lease_expired`),
and retryable failures back off up to `TRACKER_PR_REVIEW_MAX_ATTEMPTS` using
`min(TRACKER_PR_REVIEW_MAX_BACKOFF_SECONDS, max(backoff, Retry-After))`. Router
HTTP 429 (`router_rate_limited`) and GitHub 429 or rate-limit 403
(`github_rate_limited`) are retryable and honor `Retry-After` /
`x-ratelimit-reset`. Claiming uses `FOR UPDATE SKIP LOCKED` and leases, so
multiple instances can share the queue. If a claimed task is cancelled before
work starts, its orphaned claim is released back to `queued`. If cancellation
happens during a running job, the detached thread keeps lease renewal alive
until it finishes and then attempts claim release best-effort (a safe no-op if
the job already reached a terminal state). On shutdown, the worker tracks all
store-executor threads (stale recovery, lease renewal, claimed jobs and claim
releases) and waits for them up to
`TRACKER_PR_REVIEW_SHUTDOWN_GRACE_SECONDS` (default 10); on grace expiry or
caller cancellation it stops waiting, cancels pending job tasks, and
`stop_pr_review_worker` reports not drained, while detached threads and lease
renewals continue and stale-lease recovery remains the safety net. Lifespans
still close the independent usage tracker and HTTP client on cancellation, skip
closing the tracker store unless drained, and re-raise shutdown cancellation
instead of reporting drained.
Failed jobs can be retried from the UI or API with
a fresh attempt budget; succeeded/skipped/superseded jobs cannot be retried.
Requeued and retried job rows reset per-attempt metrics (`served_model`,
`tokens_in`, `tokens_out`, `cost_usd`, `github_review_id`) because the row
represents a fresh attempt; authoritative usage history in `usage_events`
remains immutable and untouched.

Before calling GitHub or the router, the pipeline returns `skipped` when the
project's config is missing/disabled or the project is archived. Disabling PR
review or archiving a project supersedes that project's queued jobs.

For each claimed job the worker:

1. fetches the PR from GitHub; if it is closed, merged or a draft the job ends
   `skipped`; if the live head SHA differs it ends `superseded`;
2. checks existing PR reviews for the hidden marker
   `<!-- worktracker-pr-review:{job_id} -->`, following GitHub `Link`
   `rel=next` pagination up to 20 pages; if found it finishes `succeeded` with
   that review id (idempotent, no duplicate review);
3. lists changed files and patches, capped by `TRACKER_PR_REVIEW_MAX_FILES` and
   `TRACKER_PR_REVIEW_MAX_PATCH_CHARS` (remaining files are listed as omitted);
4. calls `POST {router_url}/v1/chat/completions` with the selected model/preset
   (or the job profile's `base_preset`) and a strict-JSON review prompt
   (`temperature: 0.1`, `max_tokens: 8192`, `reasoning_effort: low`).
   `max_tokens` is an output cap, not a target: short completions stop early, so
   small reviews are not slowed down. If a completion is truncated on the cap
   (`finish=length`, typically chain-of-thought on a large diff), the worker
   retries the request with escalating budgets (x2, x4, capped at 32768) before
   failing; a failure after escalation is marked retryable so the job is
   re-attempted with backoff.
   Attribution is sent both as
   `x-oc-*` headers and an `x_oc` body object: kind `primary`, session
   `pr-review-{job_id}`, device `worktracker`, tool `worktracker-pr-review`,
   agent `pr-review`, the job's project/root, branch `head_ref`, git head
   `head_sha`, repository remote and (for job-profile selection)
   `job`/`x-oc-job`; `x-oc-no-git` is sent when there is no branch. The router
   therefore records usage, cost and project/commit attribution like any other
   request;
5. re-checks the live PR state (closed/merged/draft → `skipped`, new SHA →
   `superseded`), re-checks the marker immediately before posting (if found it
   finishes `succeeded` with that review id without posting again), and posts
   **one** review via GitHub with `event: COMMENT` and `commit_id` = head SHA
   (never `APPROVE` or `REQUEST_CHANGES`). The body is a summary plus up to 20
   severity-tagged comments; summary, file paths and comment text are
   HTML-escaped and truncated to `TRACKER_PR_REVIEW_MAX_REVIEW_CHARS` (capped at
   65,536 chars) without splitting HTML entities, while always preserving the
   full hidden job marker even if that leaves less room for content. Every
   posted review ends with the model that served it — the router's
   `x-router-model` response header, rendered as
   `---\n<sub>Reviewed by {model}</sub>` — followed by the hidden marker;
   Model-supplied marker-like text is stripped to avoid spoofing.

The job row stores only operational metadata (status, attempts, timestamps,
configured model/job profile, `served_model`, `tokens_in`, `tokens_out`,
`cost_usd`, `github_review_id`, `error_code`, `error`). Terminal finish
(`succeeded`/`skipped`/`superseded`) clears `error_code`/`error` left by earlier
attempts; unexpected internal exceptions persist the generic error `Unexpected
internal error` (details logged server-side) rather than raw exception text.
Prompts, diffs and the rendered review body are never stored in the tracker
database. Job statuses are
`queued`, `running`, `succeeded`, `failed`, `skipped` and `superseded`.

### API

Routes live under `/worktracker/api`; project-scoped routes accept `?key=…` and
the usual token/cookie auth. `read` scope can view configuration and jobs;
`admin` scope (with a configured owner/token; open mode is refused) is required
for changes and retries.

| Method and path | Scope | Purpose |
| --- | --- | --- |
| `GET /worktracker/api/pr-review?key=…` | `read` | Public config (including `webhook_url`, secret presence/source/locked/stored, presets, jobs) |
| `PUT /worktracker/api/pr-review?key=…` | `admin` | Save config and/or secrets (write-only; `409` archived project) |
| `POST /worktracker/api/pr-review/test?key=…` | `admin` | Test GitHub connection with saved config |
| `GET /worktracker/api/pr-review/jobs?key=…&limit=` | `read` | Recent jobs, newest first (`limit` 1–200, default 25) |
| `POST /worktracker/api/pr-review/jobs/{job_id}/retry?key=…` | `admin` | Requeue a `failed` job with fresh attempts (`404` unknown/foreign job, `409` archived project, missing/disabled PR review config, or job not failed) |
| `POST /worktracker/api/webhooks/github` | HMAC | GitHub webhook ingestion (no API token; `X-Hub-Signature-256` verified) |

### Environment variables

| Variable | Default / fallback |
| --- | --- |
| `TRACKER_PR_REVIEW_WORKER_ENABLED` | `true` |
| `TRACKER_PR_REVIEW_POLL_SECONDS` | `5` (minimum 0.05) |
| `TRACKER_PR_REVIEW_CONCURRENCY` | `1` |
| `TRACKER_PR_REVIEW_LEASE_SECONDS` | `900` |
| `TRACKER_PR_REVIEW_MAX_ATTEMPTS` | `3` |
| `TRACKER_PR_REVIEW_BACKOFF_SECONDS` | `30` |
| `TRACKER_PR_REVIEW_MAX_BACKOFF_SECONDS` | `3600` |
| `TRACKER_PR_REVIEW_SHUTDOWN_GRACE_SECONDS` | `10` (worker waits this long for tracked store-executor threads; on grace expiry/caller cancellation it stops waiting, cancels pending job tasks and reports not drained; detached work continues) |
| `TRACKER_PR_REVIEW_LLM_TIMEOUT_SECONDS` | `600` — router generation timeout. Budgets escalate to 32768 tokens on big diffs, which free-tier reasoning models take minutes to produce; keep this generous (review jobs run in the background). |
| `TRACKER_PR_REVIEW_GITHUB_TIMEOUT_SECONDS` | `20` |
| `TRACKER_PR_REVIEW_MAX_FILES` | `100` |
| `TRACKER_PR_REVIEW_MAX_PATCH_CHARS` | `120000` |
| `TRACKER_PR_REVIEW_MAX_REVIEW_CHARS` | `4000` (hard cap 65536) |
| `TRACKER_PR_REVIEW_MAX_TOKENS` | `8192` (minimum 256) — output budget for the review request; needs room for chain-of-thought on reasoning models. When a completion is truncated on this cap (`finish=length`), the worker retries with escalating budgets (x2, x4, capped at 32768) before failing |
| `TRACKER_PR_REVIEW_REASONING_EFFORT` | `low` — sent as `reasoning_effort` so free reasoning models keep thinking short; `low` is the smallest level deepseek-style gateways accept, non-reasoning models drop it, unknown models pass it through |
| `TRACKER_PR_REVIEW_TRIGGER` | `/review` — comment body (trimmed, case-insensitive, optionally followed by more text) that enqueues a review for the PR's current head via the `issue_comment` webhook |
| `TRACKER_PR_REVIEW_TRIGGER_USERS` | empty — comma-separated GitHub logins allowed to trigger reviews by comment; `*` allows anyone; empty restricts to `OWNER`/`COLLABORATOR`/`MEMBER` commenters |
| `TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES` | `5242880` (minimum 1024) |
| `TRACKER_PR_REVIEW_ROUTER_URL` | fallback `ROUTER_URL`; in `all` mode defaults to `http://127.0.0.1:${PORT:-4141}`; must be set in `tracker` mode |
| `TRACKER_PR_REVIEW_ROUTER_TOKEN` | fallbacks `ROUTER_API_KEY`, `ROUTER_TOKEN` |
| `TRACKER_PR_REVIEW_GITHUB_API_URL` | fallback `GITHUB_API_URL`; default `https://api.github.com`; redirects API calls only, not stored-secret binding |
| `TRACKER_PR_REVIEW_GITHUB_TOKEN` | optional global env override; bypasses stored envelope decryption (required for GitHub Enterprise at another origin) |
| `TRACKER_PR_REVIEW_WEBHOOK_SECRET` | optional env override for the stored webhook secret |
| `TRACKER_PUBLIC_URL` | public base used to display/copy the webhook URL |
| `ROUTER_MASTER_KEY_FILE` / `CREDENTIALS_DIRECTORY` | master-key location (also `/run/secrets/router_master_key`, `/etc/llm-auto-router/master.key`) |

### Split deployment

In `APP_MODE=all`, the webhook, API and worker run in the same process as the
router; the worker defaults to `http://127.0.0.1:${PORT:-4141}` and falls back
from `TRACKER_PR_REVIEW_ROUTER_TOKEN` to `ROUTER_API_KEY`/`ROUTER_TOKEN`. If no
router URL/token is configured the worker stays idle and the tab shows **router
not configured**.

In `APP_MODE=tracker`, the tracker owns the UI, API, webhook and worker. Set
`TRACKER_PR_REVIEW_ROUTER_URL` to the router's URL and
`TRACKER_PR_REVIEW_ROUTER_TOKEN` to a token the router accepts for
`/v1/chat/completions` (a router-scoped key or admin token; the
`ROUTER_API_KEY`/`ROUTER_TOKEN` fallbacks also apply). There is no default
router URL in tracker mode; without both values the worker does not claim jobs.

In `APP_MODE=router`, the process never starts the PR review worker and does not
mount the PR review API or webhook routes. Point `TRACKER_REMOTE_URL` at the
same tracker so usage from the PR-review LLM calls (and other router traffic) is
forwarded and recorded there. GitHub webhooks must be sent to the tracker's
public URL (`TRACKER_PUBLIC_URL`), not the router-only app.

## Data model additions

- `tracker_owner` — the single owner password hash.
- `tracker_web_sessions` — hashed browser session tokens with expiry/last seen.
- `tracker_passkeys` — registered WebAuthn public keys (never private keys).
- `tracker_passkey_challenges` — one-shot registration/sign-in challenges.
- `tracker_settings` — JSONB settings (SMTP, thresholds, feature flags).
- `tracker_features` / `tracker_feature_links` — features and their links.
- `tracker_share_links` — hashed public share tokens and view timestamps.
- `tracker_alert_log` — delivered/failed alerts for dedupe and audit.
- `tracker_pr_review_configs` / `tracker_pr_review_jobs` — per-project PR review
  settings (case-insensitively unique repo, actions, base-branch globs,
  model/job profile, encrypted secrets) and durable review jobs with lease,
  attempt, usage and review-id state.

`TrackerStore.clear()` truncates usage and tracker data, including the owner,
sessions and passkeys; it deliberately leaves `tracker_settings`
(SMTP/threshold config) in place.

## Budgets

Budgets are per project, branch or feature, in USD (`cost_usd`), `tokens` or
`requests`, for a `daily`, `weekly`, `monthly` or `total` period. A budget warns
at `warn_pct`, then hard-blocks when `hard_block` is set. A USD cost limit of
`0` is a free-only policy: the project may keep using zero-cost models, while
paid presets, canonical models, aliases and direct requests are filtered out.
If no free model matches, the router returns `code: free_only`. Other metrics
keep the normal zero-cap meaning. The router returns an actionable
`budget_exceeded` error (`code: budget_exceeded`) listing every blocked budget
and the fix.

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

## Router models and providers

`/v1/models` exposes the five presets plus canonical model IDs and
`provider/upstream` aliases. Canonical IDs route across every provider serving
that model, cheapest blended cost first (`0.75 × input + 0.25 × output`), with
same-model failover before falling back to `policy.canonical_fallback_preset`.
Aliases pin one provider and never fall back to another provider. A canonical ID
is only minted when two or more providers serve the same upstream model; with a
single provider it would route exactly like the alias while doubling the model
list, so those models stay alias-only.

**Models → Presets & policy** can create custom named routers. With no ordered
list, a router uses live benchmark scoring. Adding `candidates` pins an ordered
allow-list of concrete `provider/upstream` aliases; availability gates still
apply, then routing walks the list in order. The editor opens a searchable
catalog browser (the same model list as the Models tab) that filters by text,
maximum blended price (`$/1M`), minimum context window (accepts `200k`/`1m`)
and a **Free only** toggle, with drag-and-drop, up/down buttons and removal.
**Load benchmark order** snapshots the current
eligible benchmark ranking into the list; **Automatic** clears it. Benchmark
weights do not affect a pinned list; they only seed that snapshot and rank the
fallback when the list is empty. By default an entirely unavailable list falls
back to scored routing; `on_no_match: error` fails closed and suppresses preset
escalation. `/v1/models` exposes this as `router.candidate_ids`,
`router.ordered` and `router.on_no_match`.

A request that is too large for the router returns `400 context_too_large` only
when the largest context among models that can actually serve that router (cost,
tools, cooldown, failures and a closed allow-list included) is still below the
required size. A 4M-token model that is over the cost ceiling, outside a pinned
list or cooling down is not reported as "available"; in that case the response
is the normal `503` with the concrete rejection reasons.

The router also fits requests that only miss because of the output reserve or
safety padding. When the prompt itself fits the largest eligible window but
prompt + reserve + headroom does not, the output reserve is reduced to the room
the window leaves (dropping the 10% safety headroom only when the padded prompt
alone would not leave room for output), so the request is served instead of
failing at the margin. The reduction is recorded in the decision log as
`context.clamped` with `context.requested_output_reserve` /
`context.requested_required_context`, and the upstream call's `max_tokens` is
capped to the fitted reserve so generation cannot overflow the window if the
real prompt is larger than the estimate. A prompt that genuinely exceeds every
eligible window (there is no room even for the 512-token minimum reserve) still
returns `400 context_too_large`.

In YAML:

```yaml
presets:
  coding-team:
    max_cost: 2.0
    min_context: 131072
    require_tools: true
    effort: high                # minimal | low | medium | high | xhigh; blank = model default
    weights: {aa_coding: 0.60, aa_agentic: 0.20, aa_intelligence: 0.20}
    candidates: [provider-a/model-one, provider-b/model-two]
    on_no_match: fallback  # or error
```

The preset's `min_context` is also advertised as `router.context` in
`/v1/models` (a zero/blank value stays `null`), so clients can size their
compaction against the window the router actually requires.

### Discussion routers

Set `mode: discussion` on a router to turn it into a multi-model debate. The
preset's ordered `candidates` list (or the automatic benchmark order when none
is pinned) is grouped by canonical model so every participant is a distinct
model; other providers of the same canonical model remain failover for that
participant. The top-ranked eligible model is reserved as the judge and its
canonical group is removed from the participant pool. Participants run tool-free
in parallel for round 1, then see the previous round to critique and revise for
rounds 2..R; the judge then receives the transcript and the caller's original
tools to synthesize the final answer.

```yaml
presets:
  debate:
    max_cost: 2.0
    weights: {aa_intelligence: 0.60, aa_coding: 0.40}
    mode: discussion
    discussion:
      participants: 3      # distinct canonical models, 2..16
      rounds: 2            # revision rounds after round 1, 1..10
      judge: auto          # top-ranked eligible model, reserved
      show_thinking: true  # expose the transcript as reasoning_content
```

The transcript streams as `reasoning_content` deltas before the judge's answer
(or appears as `message.reasoning_content` in non-stream responses) and is never
stored server-side; final responses carry `discussion` metadata with the
participants, rounds, judge and total cost. Each participant and judge upstream
call is billed and recorded separately with a unique `event_id`, the same
parent `request_id`, and `discussion_role` / `discussion_round` metadata so
usage history stays immutable. `policy.discussion_max_cost_usd` and
`policy.discussion_deadline_seconds` optionally stop a debate early between
rounds.

If fewer distinct participants remain after reserving the judge than
`participants` asks for, a request that includes a `question` tool receives an
in-chat `question` tool call with "Use N participants" and "Cancel" options; the
proxy keeps short-lived in-flight state keyed by session+turn (TTL
`policy.discussion_poll_ttl_seconds`, default 600s) and resumes the debate when
the tool result arrives. Requests without a `question` tool silently shrink to
the available models (minimum 2); fewer than two distinct participants returns
`400 discussion_short_pool`. A judge tool call followed by a tool result is
routed straight back to the judge without restarting the debate, including
judge `question` calls; this continuation shortcut requires a recent recorded
debate turn in the same session+turn. Poll and judge-continuation state is
process-memory only, so it is not shared across multiple router workers and is
lost on restart.

`/v1/models` exposes the configuration as `router.mode` (`standard` or
`discussion`) and `router.discussion` for discussion presets. The dashboard's
custom router card has a **Discussion mode** toggle with participants, rounds,
auto judge and show-thinking controls.

Reasoning effort is applied per selected model: discovery, models.dev and a
catalog `efforts:` list provide the levels a model accepts, and an unsupported
requested level falls back to the nearest supported one (ties prefer the lower,
cheaper level). A model that cannot select an effort never receives
`reasoning_effort`; a client-sent level (an OpenCode variant such as
`router/coder#high`) overrides the preset default and is mapped the same way.

A request that carries `tools` is only routed to a model that can call them,
even when the preset does not set `require_tools` (that flag makes tool support
mandatory instead of request-dependent). If no tool-capable model is eligible,
the call is still served and the decision log records `tools_relaxed: true`
rather than failing with an upstream "no endpoints support tool use" 404.

**Models → Models** edits concrete aliases (costs, context/output limits,
canonical group, rank, tools/image/alias-only and enabled state); canonical rows
open their provider aliases. **Mark free** writes `cost_override: 0`, so the
model qualifies for free-only routing and `$0` budgets; **Use catalog price**
removes it. This does not alter provider-side billing.

The tracker's **Models → Providers** tab uses the models.dev snapshot to add
OpenAI-compatible providers, test `/models`, run discovery, and set a key.
Provider keys are write-only: they are encrypted with AES-256-GCM using a master
key mounted outside `/data`, and API responses expose only `has_key` /
`key_source`. Changing a provider's base-URL origin clears the stored key.
Native-only providers are marked unsupported; the gateway keeps its
OpenAI-compatible proxy path.

The model pool is the union of every enabled provider's `/models` reply.
`catalog.yaml` ships with `models: []`, so a fresh deployment discovers its pool
at startup before serving the first request, and each daily refresh reloads the
running index instead of waiting for a restart. List a model in `catalog.yaml`
only to override what discovery reports for that provider and upstream — a
pinned id, a forced price, `alias_only`, or a rank veto.

Each provider also carries a **Budget** cap (the **Budget** button on each
provider row), which decides when the router treats it as unavailable:

- `budget` — count input + output tokens per UTC day against `daily_tokens`,
  and optionally cost against `daily_cost_usd`;
- `rate_only` — count requests against `daily_requests` (per UTC day) and
  optionally `hourly_requests` (a rolling 60-minute window), so a documented
  per-hour rate limit can be enforced next to the daily one;
- `deepseek` / `openrouter` — query the provider's own balance/credits (optionally
  with a `min_balance` floor for DeepSeek);
- `none` — no cap.

Local caps (`budget`, `rate_only`) are computed from the gateway's own usage
accounting, for providers that expose no balance API; daily caps reset at 00:00
UTC and hourly caps use the last 60 minutes of activity (per-minute buckets,
not a wall-clock hour, so a burst across an hour boundary still counts). Both
are worked into the same availability check as cooldowns and failures, so a
capped provider shows as unavailable in the model list. On a deployment the cap
is stored in PostgreSQL (it is a provider field of `catalog.yaml`, which ships
read-only) and cleared by setting the cap back to the shipped value. Providers
added or edited in **Models → Providers** are stored there too, so the read-only
image no longer blocks provider management; a release that ships a different
`catalog.yaml` supersedes stored edits to shipped providers (their balance caps
carry forward), while operator-added providers survive.

A **router** (preset) is only hidden from `/v1/models` when its candidates fail
on their merits — cost ceiling, context window, tool support, disabled provider.
When every candidate is merely cooling down, excluded after consecutive
failures or over a daily cap, the preset stays `available: true` with
`cooling: true`, because a client that dropped the model would have to be
reconfigured by hand for a condition that clears itself. OpenCode disables
models whose entry reports `available: false`.

Provider **parallel-slot** limits are handled separately. Preset routing queues
excess work behind the learned cap and retries the same model briefly. Explicit
canonical, alias or `direct/` requests instead skip a saturated model (short
cooldown reason `too many concurrent connections`) and fail over to the next
candidate. If every attempt is throttled, the response is `429` with
`error.type: concurrency_error`, `error.code: concurrency_limited`, the model,
`limit`, `retry_after`, and a matching `Retry-After` header. The cooldown
duration is `failures.parallel_cooldown_seconds` (default 2 s), and routing
rejections show the reason rather than only a countdown.

Each provider also carries `trains_on_data: no | yes | unknown` (default
`unknown`), editable in the provider form. With `policy.only_no_train: true`,
every preset, canonical model, alias and `direct/` request is restricted to
providers that explicitly declare `no`; the rest are filtered with reason
`no-training-data policy: provider <id> is yes|unknown`, and an empty candidate
list returns `503` with `error.type: no_training_data_policy`. `/v1/models`
reports the flag as `router.trains_on_data` so clients such as the OpenCode
plugin can label and filter the picker locally.

Providers whose upstream gateway reports a nominal `usage.cost` it never
charges can set `trust_reported_cost: false` (e-Infra runs LiteLLM, which
stamps a price from its own model map on streaming responses). The router then
bills the catalog price — zero for e-Infra — instead of the reported one.

## Skills registry

Skills are operational user data, not repository content. **Admin → Skills**
accepts a folder (`webkitdirectory`), a zip archive, or a single Markdown
document; all three paths run through the same inventory validator. Limits are
200 files, 1 MiB per file, 5 MiB of text and 10 MiB per archive. Paths must be
relative, non-hidden, at most six levels deep and use a text extension.

Each upload is stored as an immutable, content-hashed version in `skills`,
`skill_versions`, `skill_files` and `skill_audit`. The version hash is the
catalog `version` and the file `ETag`; re-uploading identical bytes is
idempotent. Catalog tokens live in `skill_catalog_tokens`; only the SHA-256 hash
is stored, they are prefixed `skc_`, shown once, revocable, and masked in uvicorn
access logs.

Scanning happens inline before a version can be activated:

| Verdict | Meaning | Activation |
| --- | --- | --- |
| `clean` | complete, score ≤ 20, no high/critical | allowed |
| `quarantined` | 21–50 or any high finding | allowed only with an audited reason |
| `blocked` | ≥ 51, critical, or a hard rule | allowed only with `force` plus an audited reason |
| `failed` | scanner unreachable, timeout, or execution failed | never |
| `failed` | scan ran but coverage was partial | allowed only with `force` plus an audited reason |

`SKILLS_SCANNER_URL` selects the external container in `deploy/scanner`
(pinned `skillspector`, static `--no-llm` scan, token-authenticated, internal
network only). Point it at a stable DNS alias — a Compose service name, or a
Dokploy Swarm network alias — never at a container ID, because names change on
every deploy. A configured scanner is authoritative: if it is down, the version
is `failed`; the built-in deterministic rules are used only when no scanner is
configured. Every new hash is scanned again. The report keeps SkillSpector's
per-analyzer work counts and the ledger reason for each partial work item
(`RUNTIME_LIMIT`, `static_parse_limit`, `reference_missing`, …) with its
explanation, line numbers and any observed/limit values. Repeated reasons are
grouped with a count, so a noisy reason cannot hide the one that degraded an
analyzer.

The public catalog is active-versions-only:

- `GET /skills/<token>/index.json` → `{"skills":[{"name","version","description","files"}]}`
- `GET /skills/<token>/<id>/<path>` → `text/plain`

`Cache-Control: no-cache` plus a content-hash `ETag` lets OpenCode keep a cached
copy until the version changes. Invalid tokens and non-active versions return
`404`. In `APP_MODE=router` the catalog proxies to `TRACKER_REMOTE_URL`.

When attribution fields are missing and the mode is `warn`, the gateway appends
the active bootstrap skill (or built-in text) once per session/device/IP per
`SKILLS_BOOTSTRAP_THROTTLE_SECONDS` for primary requests, adds
`x-worktracker-setup: required` and `x-worktracker-bootstrap: <id>@<hash>`, and
records `bootstrap_injected` in the routing log. The built-in text points at the
bundled `worktracker-setup` skill so an unconfigured client can complete the
plugin, git hook and WakaTime onboarding in one step. `enforce` instead returns
the same text in the `400` body as `setup`. Scanner traffic and
`x-oc-no-bootstrap: 1` are exempt.

## API surface

Tracker management routes are under `/worktracker/api` (scopes: `admin` >
`editor`/`hook` > `read`; every authenticated token may read):

- Overview / stats / models / providers / sessions / presence / heatmap /
  calendar / day / model / window / matrix / attention
- Browser auth: `GET /auth/status`, `POST /auth/setup`, `POST /auth/login`,
  `POST /auth/logout`, `POST /auth/password`, `GET /auth/sessions`,
  `DELETE /auth/sessions/{id}`, `GET /auth/passkeys`,
  `POST /auth/passkeys/register/options|verify`,
  `POST /auth/passkeys/login/options|verify`, `DELETE /auth/passkeys/{id}`
- Features: list, suggest, create, detail, update, delete, link/unlink
- Sharing: `GET/POST /settings/shares`, `DELETE /settings/shares/{id}`, public
  `GET /share/{token}`
- Settings: `GET/PUT /settings/catalog` (compatibility; provider secrets are
  redacted), `GET/PUT /settings/alerts`, `POST /settings/alerts/test`,
  `POST /settings/alerts/send`, `GET /benchmarks`
- Skills: `GET/POST /skills`, `GET /skills/{id}`, `POST /skills/{id}/versions`,
  `GET /skills/{id}/versions/{version}`, `GET .../file?path=`,
  `POST .../scan`, `POST /skills/{id}/activate`, `POST /skills/{id}/archive`,
  `POST /skills/{id}/bootstrap`, `GET /skills/audit`,
  `GET /skills/bootstrap/preview`, `GET /skills/catalog`,
  `POST/DELETE /skills/catalog/tokens[/{id}]` (all admin-only)
- Router control plane (`APP_MODE=all`): `GET /settings/router` (overview),
  `GET /settings/router/models`, `GET /settings/router/health`
  (per-model status/reason/cooldown, provider balance and failure state, router
  availability and recent decision-log failures for the Health page), `PUT /settings/router/settings` (presets,
  policy, blocklist, model overrides; with a tracker store the sections are
  persisted in PostgreSQL and layered over the read-only shipped
  `catalog.yaml`, and if the resulting catalog will not load the previous
  edits are restored and the response is a 500 naming the loader error;
  without a store the file is rewritten atomically),  `DELETE /settings/router/overrides` (drop every stored edit and fall back to
  the shipped defaults),
  `GET /settings/router/presets/{name}/candidates` (current benchmark order),
  `POST /settings/router/presets/{name}/rename` with `{name}` (moves a custom
  router to a new key with all of its settings, repoints the policy presets that
  referenced it and any job profile that used it, and reloads the runtime; an
  unknown source, a taken target or an illegal name is a 400, and a rename the
  loader rejects is rolled back as a 500; it needs a tracker store, without one
  the call answers 409 because the shipped file stays read-only),
  `GET /settings/router/catalog[/{id}]`
  (models.dev picker/prefill), provider `POST/PUT/DELETE
  /settings/router/providers` (with a tracker store the record is stored in
  PostgreSQL and layered over the shipped catalog; deleting a shipped provider
  is a 400, disable it instead), write-only `PUT/DELETE .../{id}/key`, legacy
  `POST .../{id}/migrate-key`, `POST .../{id}/test`, `PUT/DELETE
  .../{id}/balance` (set/clear a provider's daily cap — stored in PostgreSQL
  when a store is configured), and
  `POST /settings/router/discover`. All mutations require admin.
- WakaTime backups (admin): `GET /settings/backups/wakatime` (`format=json|csv`,
  `days`, `project_key`), `POST /settings/backups/wakatime` (`dry_run`),
  `POST /settings/backups/wakatime/chunk` for sliced uploads and
  `POST /settings/backups/wakatime/recompute` to derive active time from gaps
- Projects: create, merge, list (`include_archived`), archive, restore, aliases,
  rename, commits, commit detail, recompute
- Usage history: `GET /usage?project_key=&days=&limit=&offset=` (one project's
  requests), `GET /usage/unassigned?days=&limit=`, and editor-scoped
  `PATCH /usage/{event_id}` with `{project_key}` to correct attribution. Invalid
  or unknown event ids return 400/404; assignment never rewrites usage metrics.
- Ingestion: `heartbeats`, `snapshots`, `tool-events`, `commits`, `presence`,
  `usage` (batch; rejects invalid rows individually)
- Budgets: list, create, delete, `budget/check` (add `include_branches=true`
  for the project view; the router checks only the request's project-wide and
  matching branch budgets)
- Rejected requests: `GET /worktracker/api/rejected`, `DELETE` to clear the
  operational missing-attribution list (admin only; usage history is untouched)
- Jobs: list, put, delete, preview, export, import
- PR review (project-scoped with `?key=…`): `GET/PUT /worktracker/api/pr-review`,
  `POST /worktracker/api/pr-review/test`, `GET /worktracker/api/pr-review/jobs`,
  `POST /worktracker/api/pr-review/jobs/{job_id}/retry` (`read` for GETs,
  `admin` for mutations); unauthenticated HMAC-verified
  `POST /worktracker/api/webhooks/github`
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
If no key is configured anywhere, `/v1` fails closed unless
`ROUTER_ALLOW_OPEN=1` (local development only). The OpenCode plugin reads its key
from `options.apiKey` (a literal or `{file:...}` reference) or the environment
variable named by `apiKeyEnv` (`OPENCODE_ROUTER_TOKEN` by default); `onboard.py`
writes `options.apiKey` pointing at the token file automatically. Avoid exporting
`OPENCODE_ROUTER_TOKEN` when your tracker hook token has a different scope, since
tracking prefers `OPENCODE_ROUTER_TOKEN` over `OPENCODE_ROUTER_HOOK_TOKEN`. No VPN,
tunnel, or per-session setup is needed.

Key scopes for `/v1` routes: `router` unlocks `chat/completions` + `models`;
`read`/`editor`/`admin` unlock `models` + `status` + `spend` + `history`;
`hook`/`admin` unlock `work/events`; only `admin` unlocks `reload` +
`reset-failures`. Router keys cannot read spend, balances, provider health or
history.

## Maintenance CLI

```bash
python -m worktracker migrate      # create/upgrade every tracker table
python -m worktracker backfill     # project rows for legacy usage events
python -m worktracker recompute --days 90   # re-derive commit -> AI attribution
python -m worktracker status       # connectivity check + row counts (JSON)
python -m worktracker keys create --name laptop --scope router   # mint a key
python -m worktracker keys list                                        # list keys
python -m worktracker keys revoke <id>                                 # revoke a key
```

## Tests and coverage

Tracker tests run against a disposable PostgreSQL database via
`TEST_ROUTER_DATABASE_URL` (marker `postgres`; never commit credentials).
`tests/test_worktracker_features.py` covers spend health, owner auth/sessions,
features, share links, alert delivery and the new HTTP routes; the zero-build UI
is parse-checked and unit-tested by `tests/js/worktracker-auth.test.cjs` under
`node --test`:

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
