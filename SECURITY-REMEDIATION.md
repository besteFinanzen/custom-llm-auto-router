# Security audit remediation

This branch addresses the findings from the December 2026 security audit. Each
item below names the commit that fixes it and the regression test that keeps it
fixed. The audit's rejected record (missing outbound network guard on a gateway
fetch path) is **not** a finding and required no change.

Commits (in order):

| Commit | Scope |
| --- | --- |
| `2dda9f1` | gateway body limits, direct pricing, bearer/scope hardening |
| `e3f8c57` | tracker input limits, upload isolation, fail-closed scanner and jobs |
| `c92f3a2` | dashboard CSP and benchmark fetch hardening |
| this commit | documentation and this map |

## Validated leads

| Lead | Fix | Tests |
| --- | --- | --- |
| `gateway._read_json_limited.quadratic-body-buffer` | Body accumulation uses a `bytearray` (`2dda9f1`). | `tests/test_gateway.py` |
| `gateway/direct-route-zero-cost-budget-bypass` | A known `direct/` model uses its catalog price; an unknown one reserves `policy.direct_unknown_cost_reserve_usd` (default `1.0`) and records `cost_source: estimated` (`2dda9f1`). | `tests/test_worktracker_routing.py` |
| `scanner-report:completeness-defaults-true` | A report without an explicit completeness signal is stored as failed/partial instead of clean (`e3f8c57`). | `tests/test_skills.py` |
| `tracker.py:record_work_event:non-finite-duration` | `duration_s` must be finite and within 0–86400 (`e3f8c57`). | `tests/test_worktracker_security.py` |
| `tracker:_json-unbounded-body-buffering` | Tracker JSON bodies are capped at 4 MiB with a streamed read and a `Content-Length` fast reject (`e3f8c57`). | `tests/test_worktracker_security.py` |
| `tracker:login-throttle-shared-proxy-ip` | Login is single-owner, so there is no per-username key to add. The resolved client address still comes only from a trusted proxy; startup warns when the public URL is https but `TRACKER_TRUSTED_PROXIES` is empty, and deployment docs explain the requirement (`e3f8c57`). | documented limitation |
| `tracker:session-cookie-secure-proto-downgrade` | `TRACKER_REQUIRE_HTTPS=true` forces `Secure`/`__Host-` cookies when the proxy cannot supply a trustworthy `X-Forwarded-Proto`; forwarded proto is still honoured only from a trusted peer (`e3f8c57`). | `tests/test_worktracker_security.py` |
| `worktracker/api.py/niktrack-uploads-shared-tmp-symlink` | Chunk uploads use a private uid-owned root (`ROUTER_STATE_DIR` or `mkdtemp`), `O_NOFOLLOW` writes, uid-checked directories and no symlink traversal (`e3f8c57`). | `tests/test_worktracker_security.py` |
| `worktracker/usage/single-assign-reassign-budget-bypass` | Assignment only updates rows with `project_id IS NULL`; a second assignment returns 409 and keeps the original project (`e3f8c57`). | `tests/test_worktracker_postgres.py` |

## Dashboard defect and hardening items

| Item | Fix | Tests |
| --- | --- | --- |
| Inline dashboard scripts blocked by the CSP | Scripts moved to `/dashboard.js` and `/history.js`; the strict `script-src 'self'` policy is unchanged (`c92f3a2`). | `tests/test_dashboard.py` |
| Project colour injected into a `style` attribute | Colours must match a hex pattern before use (`c92f3a2`). | `tests/test_dashboard.py` |
| Spend/history responses cacheable | Responses carry `Cache-Control: no-store` (`c92f3a2`). | `tests/test_dashboard.py` |
| `/v1/work/events` unbounded and leaked internals | 1 MiB cap, 413 for oversize, generic client error while the real exception is logged server-side (`2dda9f1`). | `tests/test_gateway.py` |
| WakaTime import unbounded errors | Non-finite durations rejected; error list capped at 20 (`e3f8c57`). | `tests/test_worktracker_security.py` |
| Metadata policy drift | The gateway tracker and worktracker store drop the same secret-bearing keys (`e3f8c57`). | `tests/test_worktracker_security.py` |
| Job validation accepted NaN/Inf and loose booleans | Strict finite/integral/boolean validation; all-zero weights rejected (`e3f8c57`). | `tests/test_workjobs.py` |
| Job PUT replaced whole profiles | PUT merges the stored profile before validation (`e3f8c57`). | `tests/test_workjobs.py` |
| Benchmark refresh unbounded, followed redirects blindly, no lock | Serialized refresh, at most three netguard-validated redirects, 8 MiB per source (`c92f3a2`). | `tests/test_workrefresh.py` |
| Non-ASCII bearer tokens raised `TypeError` | Comparisons encode both sides as UTF-8 bytes (`2dda9f1`). | `tests/test_gateway.py` |
| Usage mirror ignored non-2xx responses | Non-2xx is treated as a failure and logged (`2dda9f1`). | `tests/test_gateway.py` |
| Dual-role token scope overwritten by the router key | `_env_token_scopes` uses `setdefault`, so a shared token keeps its tracker scope (`2dda9f1`). | `tests/test_gateway.py` |

## Verification

Run from the repository root:

```bash
.venv/bin/ruff check .
.venv/bin/mypy
TEST_ROUTER_DATABASE_URL='postgresql://router@127.0.0.1:55433/router' \
  .venv/bin/python -m pytest --cov
```

All three pass on this branch; coverage over `worktracker/` and
`integrations/git/` stays above the 85% gate. The Docker image build and
`/healthz` + `/worktracker` smoke test could not be run in the audit
environment because Docker was unavailable; CI runs them on the pull request.
