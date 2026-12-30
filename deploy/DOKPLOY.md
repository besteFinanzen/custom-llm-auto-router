# Deploy on Dokploy with PostgreSQL

The app image contains the OpenAI-compatible gateway and **NikTrack**, the
work-tracking and spend console. PostgreSQL can be a Dokploy-managed service, any
external PostgreSQL server, or a separately managed database. **Do not put the
database connection inside the image.**

## 1. Create or select PostgreSQL

Create a database and a login for this application. Grant that login permission
to create tables and indexes in its database: the app applies its idempotent
schema creation on startup. It does not create the database itself. Back up this
database; it contains the unlimited usage and work-event history.

For an external database that requires TLS, use its supplied URL parameters, for
example `?sslmode=require`. The `psycopg` driver supports normal PostgreSQL URL
settings including host, port, database, username, password, and SSL mode.

## 2. Create the Dokploy application

Choose **Dockerfile** as the build type with the repository root as context. The
root `Dockerfile` runs as an unprivileged user and exposes port **4141**.

Set these environment variables in Dokploy (Secrets where available):

```dotenv
DATABASE_URL=postgresql://router:REPLACE_ME@postgres:5432/router
ROUTER_STATE_DIR=/data
PORT=4141
```

Also configure the provider keys used by `catalog.yaml`, such as
`OPENROUTER_API_KEY`, `E_INFRA_API_KEY`, `SAIA_API_KEY`, `OPENCODE_API_KEY`,
`DEEPSEEK_API_KEY`, and `GEMINI_API_KEY`. Only configured providers are enabled.
`AA_API_KEY` is optional for scheduled rank refreshes; rank/discovery snapshots
are persisted separately.

Provider keys can also be added in **Models → Providers** in the tracker, and
per-project PR review GitHub tokens and webhook secrets in the project's **PR
review** tab. They are encrypted at rest and never returned by the API. To enable
those flows, mount a master key outside `/data`:

1. Generate it once (do not commit it):
   `python -m worktracker.secrets_cli generate --path ./router_master_key`
2. Store a backup in your password manager.
3. Mount it as a Docker/Dokploy secret at `/run/secrets/router_master_key`, as a
   systemd credential named `router_master_key`, or set
   `ROUTER_MASTER_KEY_FILE=/etc/llm-auto-router/master.key` for a mode-`0400`
   file. The image runs as uid `10001`; for a bind mount, `chown 10001:10001`
   the file (or use a Docker secret, which is world-readable by default).
4. Do **not** put the master key in `/data` or PostgreSQL. Losing it makes stored
   provider, SMTP and PR review secrets unrecoverable; re-enter them after
   mounting a new one. Environment overrides
   `TRACKER_PR_REVIEW_GITHUB_TOKEN` and `TRACKER_PR_REVIEW_WEBHOOK_SECRET` take
   precedence over stored PR review secrets for every project and need no master
   key.

Set a public origin and proxy trust so CSRF checks, share links and the PR review
webhook URL are stable:

```dotenv
TRACKER_PUBLIC_URL=https://tracker.example.com
TRACKER_ALLOWED_HOSTS=tracker.example.com
TRACKER_TRUSTED_PROXIES=10.0.0.0/8
```

For automatic GitHub PR review, GitHub must be able to reach the public webhook
endpoint `https://<domain>/worktracker/api/webhooks/github` over HTTPS; the URL
shown in the **PR review** tab is derived from `TRACKER_PUBLIC_URL`. The tracker
caps the raw body at `TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES` (default `5242880`,
5 MiB; minimum `1024`) and returns `413` above it, so raise the reverse-proxy
request body limit (for example nginx `client_max_body_size` or the Traefik
buffering middleware's `maxRequestBodyBytes`) to at least that value. Do not
expose PR review webhook routes on a router-only app; GitHub sends signed
deliveries only to the tracker.

For a remote first boot, set `TRACKER_SETUP_TOKEN` or create
`/data/setup_token` with mode `0600`; otherwise owner setup is loopback-only.
Administrative writes are fail-closed until the owner or a token exists. Only
enable `TRACKER_ALLOW_OPEN=1` for local development.

Set `ROUTER_API_KEY` (or comma-separated `ROUTER_API_KEYS`) to require bearer
auth on `/v1/*`. OpenCode sends it via the dynamic plugin's `apiKeyEnv` (see
`integrations/opencode`); clients without a valid key get `401`. If neither is
set, `/v1` fails closed unless `ROUTER_ALLOW_OPEN=1`, which is for local
development only. Generate a key with `openssl rand -hex 32`.

Use the database's **private service hostname**, not `127.0.0.1` or `localhost`.
Those loopback names refer to the application container itself. For an external
provider use its externally reachable hostname and credentials.

Mount a persistent volume at **`/data`** for cooldown/budget state, discovery and
rank caches, titles, and the bounded recent-decision log. The image defaults
`ROUTER_STATE_DIR=/data`. Usage history itself is in PostgreSQL, not the volume.
Use a single application replica unless external coordination is added for the
JSON routing state and background refresh jobs. Automatic PR review jobs are
lease-based (`FOR UPDATE SKIP LOCKED` plus lease renewal and stale-lease recovery
with backoff, controlled by `TRACKER_PR_REVIEW_LEASE_SECONDS`, default 900), so
the PR review worker itself can safely share its queue across multiple instances;
`TRACKER_PR_REVIEW_SHUTDOWN_GRACE_SECONDS` (default 10) is how long shutdown
waits for tracked store-executor threads (stale recovery, lease renewal, claimed
jobs and claim releases); on grace expiry or caller cancellation the worker stops
waiting, cancels pending job tasks and reports not drained while detached threads
and renewals continue. Lifespans still close the independent usage tracker and
HTTP client on cancellation, close the tracker store only when drained and
re-raise cancellation; stale-lease recovery is the safety net, and the rest of
the app still assumes a single replica.

Set the health-check path to **`/healthz`** on port `4141`. The container also
declares a Docker `HEALTHCHECK`. TCP `PORT` can be changed if needed;
`ROUTER_HOST` defaults to `0.0.0.0` in the image.

## 3. Connect clients and dashboards

Point OpenCode's provider at the deployed gateway and run the onboarding helper
from a pinned checkout (`python3 .opencode/skills/worktracker-setup/scripts/onboard.py
--url https://<domain> --project /path/to/repo`). The plugin registers the
`router` provider, mirrors `/v1/models`, and supplies the session, stable project
ID, canonical project root and worktree in request headers. Usage then appears in
NikTrack at `/` (Overview / Spend / Projects / Models / Settings).

The gateway requires `Authorization: Bearer <key>` on `/v1/*` when `ROUTER_API_KEY`
(or `ROUTER_API_KEYS`) is set; the plugin reads it from `OPENCODE_ROUTER_TOKEN`.
If neither is set, `/v1` fails closed unless `ROUTER_ALLOW_OPEN=1` (local
development only). `/v1/work/events` accepts work activity, while `/v1/reload`
and `/v1/reset-failures` are operator controls (admin scope); do not expose them
to an untrusted network without a key.

## Configuration

- `DATABASE_URL`: preferred standard PostgreSQL connection URL.
- `ROUTER_DATABASE_URL`: backward-compatible alias, used only when
  `DATABASE_URL` is absent. No local database is needed in production.
- `ROUTER_STATE_DIR`: writable state/cache directory (default `/data` in Docker).
- `ROUTER_CONFIG_DIR`: alternate directory containing `catalog.yaml` and `.env`,
  optional; environment variables are preferred in Dokploy.
- `ROUTER_HOST`: bind address; Docker defaults to `0.0.0.0`.
- `PORT`: HTTP port, default `4141`.
- `ROUTER_TITLES_CMD`: leave empty in containers without the OpenCode CLI.

If no database URL is set, routing and today's JSON aggregates still work, but
history endpoints return `503` and the live page clearly reports that durable
tracking is disabled.

## 4. Work tracker: single-app (recommended)

The same image runs the router **and** the work tracker in one process. This is
the default (`APP_MODE=all`) and the simplest Dokploy topology: one application,
one volume, one database.

```dotenv
APP_MODE=all
TRACKER_DATABASE_URL=postgresql://router:REPLACE_ME@postgres:5432/router
TRACKER_ADMIN_TOKEN=change-me-admin
TRACKER_EDITOR_KEY=change-me-editor
TRACKER_HOOK_TOKEN=change-me-hook
TRACKER_READ_TOKEN=change-me-read
TRACKER_ATTRIBUTION_MODE=warn
# Optional email alerts (or set them in Settings → Alerts):
TRACKER_SMTP_HOST=smtp.example.com
TRACKER_SMTP_PORT=587
TRACKER_SMTP_USERNAME=mailer
TRACKER_SMTP_PASSWORD=REPLACE_ME
TRACKER_SMTP_SENDER=tracker@example.com
TRACKER_SMTP_RECIPIENT=you@example.com
TRACKER_SMTP_SECURITY=starttls
TRACKER_SMTP_ENABLED=true
TRACKER_ALERTS_ENABLED=true
```

`TRACKER_DATABASE_URL` may equal `DATABASE_URL` (shared database) or point at a
dedicated analytics database. When it is empty the tracker is disabled and the
router still serves `/v1` normally.

Scopes are ordered `admin > editor/hook > read`. `read` may view analytics;
`editor` may also ingest summaries; `hook` may ingest hook events but cannot read
analytics; only `admin` may edit budgets, providers, keys and job profiles. An
empty token disables that scope's requirement, so set the four env tokens in
production. Administrative writes remain fail-closed when no owner/token exists.

API keys are an alternative to env tokens, created and managed in the Worktracker
UI under **API Keys** (admin-only). A key carries a single scope
(`router`, `read`, `editor`, `hook`, `admin`) and the full secret is shown once
at creation. Use a `router`-scoped key as the OpenCode plugin's
`OPENCODE_ROUTER_TOKEN` so the gateway authenticates it without env tokens.

- Dashboard: `https://<domain>/` — the first visit asks you to create the single
  owner password; after that the UI uses an HttpOnly session cookie. API tokens
  still work for scripts and can be minted under **Settings → API keys**.
  Passkeys can be added under **Settings → Security**; WebAuthn needs HTTPS and
  a `TRACKER_PUBLIC_URL` that matches the public host
- Public project summaries: `https://<domain>/share/<token>` (revocable)
- Health (includes tracker status): `https://<domain>/healthz`
- WakaTime-compatible API for the official VS Code extension: `https://<domain>/api/v1`
- Automatic PR review webhook: `https://<domain>/worktracker/api/webhooks/github`
  (configure repositories per project in the **PR review** tab). In `APP_MODE=all`
  the worker calls the local router at `http://127.0.0.1:${PORT:-4141}` by default
  and authenticates with `TRACKER_PR_REVIEW_ROUTER_TOKEN` (falling back to
  `ROUTER_API_KEY`/`ROUTER_TOKEN`). Set `TRACKER_PR_REVIEW_ROUTER_URL` and
  `TRACKER_PR_REVIEW_ROUTER_TOKEN` only to point elsewhere; the worker runs by
  default (`TRACKER_PR_REVIEW_WORKER_ENABLED=true`) and stored PR review secrets
  need the master key described in section 2.

If the domain sits behind Cloudflare, set **Caching → Browser Cache TTL** to
*Respect Existing Headers*. Cloudflare otherwise rewrites the UI asset
`max-age` to 4 hours, and a deploy can leave browsers running the previous
JavaScript for hours (assets are served `no-store`; purge the cache once after
upgrading past that change).

## 5. Work tracker: split deployment (APP_MODE=router | tracker)

Run two Dokploy applications from the same image when the router and tracker must
scale or be secured independently.

**Tracker application** (`APP_MODE=tracker`): mount `/data`, set
`TRACKER_DATABASE_URL` and the four tokens, expose port `4141`. It serves
`/worktracker`, `/api/v1` (WakaTime) and `/healthz`; it does **not** route model
requests. It also owns the PR review API, GitHub webhook and background worker,
so it needs a router URL and token and a public origin for webhook deliveries:

```dotenv
TRACKER_PUBLIC_URL=https://tracker.example.com
TRACKER_PR_REVIEW_ROUTER_URL=http://router.internal:4141
TRACKER_PR_REVIEW_ROUTER_TOKEN=<router-scoped or admin token>
```

There is no default router URL in tracker mode, and the worker leaves jobs queued
until both URL and token are configured (`TRACKER_PR_REVIEW_ROUTER_TOKEN` falls
back to `ROUTER_API_KEY`/`ROUTER_TOKEN`). Point per-project GitHub webhooks at
`https://<tracker-domain>/worktracker/api/webhooks/github`; the tracker's master
key encrypts stored PR review secrets.

**Router application** (`APP_MODE=router`): set `TRACKER_REMOTE_URL` to the
tracker's private URL and reuse one of the tracker tokens as the bearer:

```dotenv
APP_MODE=router
TRACKER_REMOTE_URL=http://worktracker.internal:4141
TRACKER_HOOK_TOKEN=change-me-hook
```

In router mode the router never opens a local analytics database. It mirrors each
usage event to `<TRACKER_REMOTE_URL>/worktracker/api/usage` and evaluates budgets
via `<TRACKER_REMOTE_URL>/worktracker/api/budget/check`. If the tracker is
unreachable the budget check **fails open** by default; set
`TRACKER_BUDGET_FAIL_CLOSED=true` to block requests instead.

In router mode the PR review worker never starts and the PR review API and
webhook routes are not mounted. Keep `TRACKER_REMOTE_URL` pointed at the same
tracker that owns PR review so the worker's `/v1/chat/completions` calls record
usage and cost there like any other routed request. The tracker should call the
router over a private address (for example `http://router.internal:4141`), and
its webhook endpoint must be publicly reachable at
`https://<tracker-domain>/worktracker/api/webhooks/github`. Multiple tracker
replicas can share the PR review queue thanks to job leases, but keep one tracker
replica unless other JSON/background state is coordinated.

Catalog editing under **Settings → Models** (presets and routers, policy,
blocklist, model overrides, providers and their budget caps) is stored in
**PostgreSQL**, not in `catalog.yaml`. The image ships that file read-only for
the unprivileged user, so the admin UI validates the sections, upserts them into
`router_settings_overrides`, and reloads the router, which layers them over the
shipped catalog. Edits therefore survive restarts and redeploys without a
writable config volume.

The stored edits record a content fingerprint of the `catalog.yaml` they were
based on. When a release ships a different catalog, the fingerprint no longer
matches and the edits stop applying, so new defaults are not masked by stale
values; re-save anything worth keeping after such an upgrade. Provider records
added by the operator survive the upgrade; edits to a provider the new catalog
ships are superseded (only its balance cap is carried forward). **Reset catalogue
edits** (`DELETE /worktracker/api/settings/router/overrides`) drops every stored
section and returns to the shipped defaults. Editing requires `APP_MODE=all`;
without a tracker store the route falls back to writing `catalog.yaml` in place,
which needs a writable `ROUTER_CONFIG_DIR`.

## 5a. Skill scanner: exact Dokploy steps

Skill uploads are scanned before activation. Without a scanner the app uses its
built-in deterministic rules; for NVIDIA SkillSpector, deploy the separate image
in `deploy/scanner` as a **second Dokploy application**. It needs no database, no
domain and no published port.

1. **Create the internal network.** Dokploy → **Networks → Create network**,
   name it `skills-internal`, enable **Internal**. Both applications below
   attach to it; containers on the same network resolve each other by
   application name.
2. **Create the scanner application.** Build type **Dockerfile** with
   `Dockerfile Path = deploy/scanner/Dockerfile` and
   `Docker Context Path = deploy/scanner` — the Dockerfile copies
   `requirements.txt` and `app.py` from that context. No build stage.
3. **Pin a stable DNS alias.** Generated container and Swarm task names change
   with every release, so never point the app at a container ID or at whatever
   name `docker ps` happens to show. On the scanner application open
   **Advanced → Swarm Settings → Network** and add an entry with
   `Target = skills-internal` and `Aliases = skills-scanner`. The alias is part
   of the service definition, so Dokploy re-applies it on every deploy and
   `http://skills-scanner:8080` stays valid across rebuilds.

   Note: an explicit Swarm network list **replaces** Dokploy's automatic one
   (`dokploy-network` plus the networks attached under
   **Advanced → Networks**). For the scanner that is what you want — it ends up
   on `skills-internal` only. On an application that serves a domain, list
   `dokploy-network` in the same table, or Traefik can no longer reach it.
4. **Scanner environment:**

   ```dotenv
   SCANNER_TOKEN=<openssl rand -hex 32>
   SKILLSPECTOR_VERSION=2.13.8
   SCAN_TIMEOUT_SECONDS=110
   # Optional analyzer budgets, in seconds. Raise SCAN_TIMEOUT_SECONDS above
   # SKILLSPECTOR_MAX_STATIC_ANALYSIS_SECONDS_PER_ARTIFACT before changing it.
   # SKILLSPECTOR_MAX_STATIC_ANALYSIS_SECONDS_PER_ARTIFACT=300
   # SKILLSPECTOR_MAX_WORKFLOW_SECONDS=1080
   ```

   These cover per-file and whole-workflow time. Two limits are compiled into
   2.13.8 and cannot be raised by environment: `RUNTIME_LIMIT` (the 0.25 s
   per-pattern regex allowance) and `static_parse_limit` (the bounded static
   parser giving up on a command boundary). A partial report names which one
   fired in its Reason column; `reference_missing` is usually benign (the skill
   writes the file at runtime).

   Do not attach a domain and do not publish ports. Under **Advanced →
   Networks** attach only `skills-internal` (detach `dokploy-network`). Where
   your Dokploy version exposes resource limits, cap memory at 1 GB / 1 CPU;
   the image runs as uid 10001 and only writes under `/tmp`, so mount a small
   volume at `/tmp` if you want the rest read-only.
5. **Deploy the scanner** and confirm clean `uvicorn` startup in its logs.
6. **Wire the app.** On the router/tracker application set:

   ```dotenv
   SKILLS_SCANNER_URL=http://skills-scanner:8080
   SKILLS_SCANNER_TOKEN=<same value as SCANNER_TOKEN>
   SKILLS_SCANNER_TIMEOUT=120
   ```

   Keep the app timeout slightly above the scanner's `SCAN_TIMEOUT_SECONDS`;
   otherwise the app gives up while the scanner is still working.

   `skills-scanner` is the alias from step 3, not an application or container
   name, and never `localhost` (loopback points at the app container itself).
   Attach that application to `skills-internal` under **Advanced → Networks**
   and keep it on `dokploy-network` for its public domain, then redeploy. If you
   instead declare the networks through **Swarm Settings → Network** here, keep
   both rows (`dokploy-network` and `skills-internal`) so the public domain
   keeps working.
6. **Verify.** From the app container terminal:
   `curl -s http://skills-scanner:8080/healthz` must return
   `{"ok":true,"engine":"skillspector",...}`. Upload a test skill and check that
   its scan report shows engine `skillspector`. A configured scanner is
   authoritative: if it is down, uploads are stored as `failed` and cannot be
   activated; the app does not silently fall back to the built-in rules, and
   already-active skills keep serving.

If name resolution still breaks after a redeploy, check the alias rather than
changing `SKILLS_SCANNER_URL`: `docker service inspect <service>` should list
`skills-scanner` under `Networks → Aliases`, and the app logs show
`scanner request failed: ... Name or service not known` when it is missing.

The two-application setup above is the production shape. `deploy/compose.yaml` is
an optional single-node reference for local or plain-Docker hosts (app, scanner,
PostgreSQL, with `read_only`, `cap_drop: [ALL]`, memory/CPU limits and an
internal scanner network); it is not needed on Dokploy.

The catalog itself is served by the router app at
`https://<domain>/skills/<token>/`; clients only need that URL. In a split
deployment the router proxies catalog reads to `TRACKER_REMOTE_URL`, where the
skills are stored and edited.

## 6. Schema migrations and backfill

Opening the tracker (or running any command) applies the idempotent schema, so a
fresh deploy migrates itself on first request. To migrate explicitly, backfill
project rows for pre-existing usage, or re-derive commit attribution, run the
bundled CLI inside the container:

```bash
python -m worktracker migrate      # create/upgrade every tracker table
python -m worktracker backfill     # project rows for legacy usage events
python -m worktracker recompute --days 90   # re-derive commit -> AI attribution
python -m worktracker status       # connectivity check + row counts (JSON)
```

## 7. Track OpenCode, git commits, WakaTime and VS Code

The `worktracker-setup` skill ships in the registry by default (seeded and
activated at startup) and automates the steps below; open `/worktracker/skills`
or ask OpenCode to run it.

1. **OpenCode plugin** — install `integrations/opencode/plugins/router-tags`
   (see its README). It adds session, project, worktree and job headers to every
   routed request, so usage is attributed to the right project automatically.
2. **Git hook (optional)** — install the stdlib `post-commit` hook with an
   interactive wizard that pre-fills saved values, validates the tracker URL and
   token before writing, and stores the token in `.git/worktracker.env`
   (mode `0600`):

   ```bash
   python3 .opencode/skills/worktracker-setup/scripts/onboard.py \
     --url https://<domain> --project /path/to/repo
   ```

   The helper copies the plugin, merges the provider config, installs the local
   hook from the pinned checkout, and sends a zero-cost presence event. It never
   downloads an unpinned reporter with `curl | sh`.

   See `integrations/git/README.md` for `--interactive`, `--no-prompt`, and the
   non-interactive `--url` / `--token` flags.
3. **OpenCode WakaTime** — the setup helper registers the pinned
   `opencode-wakatime@1.4.0` plugin in the OpenCode config when it is absent and
   writes `~/.wakatime.cfg`:

   ```ini
   [settings]
   api_key = <editor or hook token>
   api_url = https://<domain>/api/v1
   ```

   Restart OpenCode afterwards. A config that already reports to another
   WakaTime server is left untouched, so nothing is redirected silently; pass
   `--no-wakatime` to skip the step. Verify with
   `curl -H "Authorization: Bearer <token>" https://<domain>/api/v1/users/current`.
4. **VS Code** — point the official WakaTime extension at `https://<domain>/api/v1`
   with a tracker token. Heartbeats feed presence, heatmaps and time accounting.

## 8. Budgets and job profiles

Budgets are per project or branch, in USD, tokens or requests, for daily, weekly,
monthly or total periods. A budget warns at `warn_pct`, then hard-blocks when
`hard_block` is set (the router returns an actionable `budget_exceeded` error and
`/v1` calls fail with `429`). Job profiles (score floors, context/cost limits,
latency p95 and success-rate gates) are edited in the UI and stored in
PostgreSQL, overriding the YAML defaults in `jobs.yaml`.
