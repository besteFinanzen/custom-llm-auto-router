# Security Policy

## Reporting a vulnerability

Please **do not** open a public issue for security problems. Instead, report them
privately — e.g. via GitHub's "Report a vulnerability" (Security → Advisories) if
the repository is on GitHub, or by contacting the maintainer directly. Include:

- what the issue is and where (file, endpoint, version/commit);
- how to reproduce it;
- the impact you think it has.

You can expect an initial response within a few days. Please give a reasonable
window to fix and release before any public disclosure.

## Scope

llm-auto-router is a self-hosted gateway and work tracker. `/v1/*` can require a
router-scoped bearer key, and the tracker UI uses an owner password or a WebAuthn
passkey plus scoped API keys. Passkey registration stores only the public key;
the private key never leaves the device. A fresh deployment is fail-closed for administrative writes: it does
not expose catalog/provider changes until an owner or token is configured. The
gateway still binds `127.0.0.1:4141` by default; put it behind TLS and a reverse
proxy before exposing it.

Open mode (`TRACKER_ALLOW_OPEN=1`) exists only for local development and tests.
Never enable it on an internet-facing deployment.

In scope: credential leakage, authentication/authorization bypass, cross-site
scripting, path traversal, injection, SSRF through provider configuration,
denial of service, unsafe handling of upstream responses, and public share-link
privacy.

Out of scope: vulnerabilities in third-party providers or models; deliberately
exposing the gateway without authentication; losing the master key without a
backup.

## Handling secrets

- Prefer the tracker UI for provider keys. They are encrypted at rest with
  AES-256-GCM and are write-only: the API returns only `has_key`/`key_source`.
- Automatic PR review GitHub tokens and webhook secrets are also write-only and
  encrypted with the same master key (env overrides
  `TRACKER_PR_REVIEW_GITHUB_TOKEN` and `TRACKER_PR_REVIEW_WEBHOOK_SECRET` take
  precedence and need no master key). Stored envelopes are origin-bound; the
  GitHub token envelope is always bound to `https://api.github.com` even if
  `TRACKER_PR_REVIEW_GITHUB_API_URL`/`GITHUB_API_URL` redirects API calls, so
  GitHub Enterprise at another origin must use the env token override (which
  bypasses stored-envelope decryption). The API exposes only presence, source,
  locked and stored-copy flags; clearing removes only the stored database copy,
  so an active environment override still applies. Without the master key,
  stored secrets are reported locked and must be re-entered; the API never
  returns plaintext or ciphertext.
- The encryption master key must live **outside** `/data`, PostgreSQL and the
  repository — for example a Docker secret at `/run/secrets/router_master_key`, a
  systemd credential named `router_master_key`, or a mode-`0400` file at
  `/etc/llm-auto-router/master.key`. Generate one with:
  `python -m worktracker.secrets_cli generate --path ./router_master_key`.
- Back up the master key in a password manager. Losing it makes stored provider
  and SMTP passwords and PR review secrets unrecoverable; re-enter them after
  mounting a new key.
- Environment values such as `OPENROUTER_API_KEY` still work and take precedence
  over stored keys. `.env` is gitignored and should be `chmod 600`; never put real
  values in `.env.example`.
- If you believe a key has been committed or leaked, **rotate it at the provider
  immediately**.
- Runtime state under `state/` is gitignored and contains usage metadata,
  provider-key ciphertext, discovery caches and decision logs. Treat the volume
  as private and keep it out of public backups when possible.
- Public share links use high-entropy tokens and expose a strict allowlist:
  display name, totals, calendar and aggregated features. They never expose raw
  project keys, filesystem paths, git remotes, aliases or session identities.
- Skill catalog tokens (`skc_…`) are path secrets: OpenCode's catalog fetcher
  sends no authorization header. Treat the catalog URL like a password, rotate it
  from **Admin → Skills**, and keep it off public mirrors. Only the SHA-256 hash
  is stored and the token segment is masked in uvicorn access logs.
- Uploaded skills are stored as text and are **never executed** by the app. They
  are instructions for the client, so a clean scan is not a guarantee of safe
  behaviour; review the rendered files before activating. The setup injection
  contains only the public router URL — never a catalog token, API key or
  database credential.

## Deployment hardening

- Set `TRACKER_PUBLIC_URL` so share links, CSRF checks and the PR review webhook
  URL use a fixed origin.
- The GitHub webhook route (`/worktracker/api/webhooks/github`) is
  unauthenticated by API token, so treat its HMAC signature as the boundary: each
  delivery must carry a valid `X-Hub-Signature-256` for the project's webhook
  secret and a delivery ID, and the raw body is capped by
  `TRACKER_PR_REVIEW_WEBHOOK_MAX_BYTES` (default 5 MiB). Missing/locked secrets,
  unknown/unparseable/oversized repositories (owner or repo segment over 100
  characters), and missing/malformed/non-ASCII/invalid signatures all return the
  same `401` response, so unknown repositories are no longer an enumeration
  oracle; the specific reason is logged server-side, with malformed/oversized
  names logged by length only and unknown valid repositories logged as
  normalized names bounded by the 100-character segment caps. Keep the
  reverse-proxy body limit at least that high,
  terminate TLS at the proxy, and restrict the route to GitHub where practical.
  Archived projects, forks, drafts and non-configured actions are ignored; the
  worker only posts HTML-escaped `COMMENT` reviews (never approvals), preserves a
  hidden job marker for idempotency, truncates without splitting HTML entities,
  and never stores prompts, diffs or review bodies.
- Set `TRACKER_ALLOWED_HOSTS` and `TRACKER_TRUSTED_PROXIES` when running behind a
  reverse proxy. Forwarded headers from untrusted peers are ignored. The login
  throttle keys on the resolved client address, so a misconfigured deployment
  without trusted proxies treats every user as the proxy itself; the server logs
  a startup warning when `TRACKER_PUBLIC_URL` is https but no proxies are listed.
- When TLS terminates at a proxy that cannot supply a trustworthy
  `X-Forwarded-Proto`, set `TRACKER_REQUIRE_HTTPS=true` so session cookies stay
  `Secure`/`__Host-` instead of downgrading to plain HTTP.
- Set `TRACKER_SETUP_TOKEN` (or create `state/setup_token` with mode `0600`) on a
  remote first boot; without it, owner setup is loopback-only.
- Use TLS at the proxy. The app sends CSP, HSTS (when HTTPS), nosniff,
  frame-deny and no-referrer headers.
- Run a single replica unless the JSON routing state is shared, and keep the
  master-key file outside the state volume.
- Keep `/v1` key-protected and set a request rate/body policy in `catalog.yaml` if
  the gateway is reachable by less-trusted clients. `direct_unknown_cost_reserve_usd`
  (default `1.0`) reserves that amount against cost budgets for `direct/` requests
  whose model is not in the catalog, so an unpriced route cannot bypass a hard cap.
- Run skill scanning in the separate `deploy/scanner` container: non-root,
  read-only root filesystem, `/tmp` tmpfs, `cap_drop: [ALL]`, no published port
  and no network beyond the internal scanner network. It receives uploaded file
  contents, so keep it patched and pinned. With no egress, SkillSpector's live
  OSV lookups cannot run; grant internet access deliberately if you need those
  supply-chain checks, and never mount the Docker socket or the app's data
  volume into it. A configured scanner fails closed, so an outage blocks new
  activations rather than degrading to the built-in rules.
- Activating a `blocked` version (`force` plus a typed reason), overriding a
  `quarantined` one, and force-activating a `failed` version whose scan ran but
  reported partial coverage are the only bypasses, all recorded in the skill
  audit log with actor and reason. A scan that never completed (unreachable,
  timeout, crashed engine) stays unactivatable. Review that log before promising
  a version to clients; static scanners produce false positives on documentation
  that merely mentions credential paths or shell patterns, so check the rule,
  file and line first.
