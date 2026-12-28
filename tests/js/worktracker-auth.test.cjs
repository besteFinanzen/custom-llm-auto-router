"use strict";

// Guards the zero-build NikTrack front end: the shell stays a real application
// shell (no inline auth token script), every module parses, and the shared pure
// helpers keep their documented behaviour.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {spawnSync} = require("node:child_process");
const {pathToFileURL} = require("node:url");
const test = require("node:test");

const UI_DIR = path.join(__dirname, "../../worktracker/ui");
const JS_DIR = path.join(UI_DIR, "assets/js");
const html = fs.readFileSync(path.join(UI_DIR, "index.html"), "utf8");

function modules(dir = JS_DIR) {
  return fs.readdirSync(dir, {withFileTypes: true}).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return modules(full);
    return entry.name.endsWith(".js") ? [full] : [];
  });
}

test("the shell is the NikTrack application shell", () => {
  assert.match(html, /<title>NikTrack<\/title>/);
  assert.match(html, /id="sidebar"/);
  assert.match(html, /id="nav"/);
  assert.match(html, /id="view"/);
  assert.match(html, /id="inspector"/);
  assert.match(html, /href="\/assets\/app\.css"/);
  assert.match(html, /src="\/assets\/js\/app\.js"/);
  assert.match(html, /type="module"/);
  // Authentication now rides on an HttpOnly cookie, never browser storage.
  assert.doesNotMatch(html, /sessionStorage|localStorage|worktracker\.apiToken/);
  assert.equal([...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].length, 0);
});

test("every browser module parses as an ES module", () => {
  const files = modules();
  assert.ok(files.length >= 10, `expected the full module tree, got ${files.length}`);
  for (const file of files) {
    const result = spawnSync(process.execPath, ["--input-type=module", "--check"], {
      input: fs.readFileSync(file, "utf8"),
      encoding: "utf8",
    });
    assert.equal(result.status, 0, `${path.relative(UI_DIR, file)}\n${result.stderr}`);
  }
});

test("range controls read the URL and fall back per page", async () => {
  const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
  assert.equal(lib.readRange("", "/"), "today");
  assert.equal(lib.readRange("", "/live"), "live");
  assert.equal(lib.readRange("?range=live", "/spend"), "live");
  assert.equal(lib.readRange("?range=90d", "/spend"), "90d");
  assert.equal(lib.readRange("?range=nonsense", "/spend"), "30d");
  assert.equal(lib.readRange("", "/p"), "30d");
  assert.equal(lib.readRange("", "/projects"), "30d");
  assert.equal(lib.rangeDays("today"), 1);
  assert.equal(lib.rangeDays("live"), 1);
  assert.equal(lib.rangeDays("90d"), 90);
  assert.equal(lib.rangeDays("all"), 730);
});

test("deep links stay query-string based and carry the range", async () => {
  const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
  assert.equal(lib.projectPath("llm-auto-router", {range: "7d"}), "/p?key=llm-auto-router&range=7d");
  assert.equal(lib.spendPath({range: "today", day: "2026-12-01"}),
    "/spend?range=today&day=2026-12-01");
  assert.equal(lib.modelPath("openai/gpt-5", {range: "30d", tab: "usage"}),
    "/models?model=openai%2Fgpt-5&range=30d&tab=usage");
  assert.equal(lib.sharePath("shr_abc"), "/share/shr_abc");
});

test("money, percent and duration formatting stay compact", async () => {
  const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
  assert.equal(lib.usd(1.2345), "$1.23");
  assert.equal(lib.usd(0.0042, {precise: true}), "$0.0042");
  assert.equal(lib.usdCompact(1234), "$1.23k");
  assert.equal(lib.usdCompact(0), "$0.00");
  assert.equal(lib.pct(43, 0), "43%");
  assert.equal(lib.integer(12345), "12,345");
  assert.equal(lib.dur(3660), "1h 1m");
  assert.equal(lib.dur(90), "1m");
  assert.equal(lib.dur(90000), "25h");
  assert.equal(lib.dur(93600), "26h");
  assert.equal(lib.ratio(25, 100), 25);
});

test("calendar buckets group Monday weeks and calendar months", async () => {
  const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
  const cells = [
    {date: "2026-11-29", cost: 1, requests: 1, tokens: 10, active_s: 60, commits: 0},
    {date: "2026-11-30", cost: 2, requests: 2, tokens: 20, active_s: 120, commits: 1},
    {date: "2026-12-01", cost: 3, requests: 3, tokens: 30, active_s: 180, commits: 2},
  ];
  const weeks = lib.bucketCells(cells, "week");
  assert.equal(weeks.length, 2);
  assert.equal(weeks[0].date, "2026-11-23");
  assert.equal(weeks[0].cost, 1);
  assert.equal(weeks[1].date, "2026-11-30");
  assert.equal(weeks[1].cost, 5);
  assert.equal(weeks[1].requests, 5);
  assert.equal(weeks[1].commits, 3);
  const months = lib.bucketCells(cells, "month");
  assert.deepEqual(months.map((bucket) => bucket.date), ["2026-11-01", "2026-12-01"]);
  assert.equal(months[0].cost, 3);
  assert.equal(months[1].cost, 3);
});

test("form selects expose ids so forms can read their values", async () => {
  const ui = await import(pathToFileURL(path.join(JS_DIR, "ui.js")).href);
  const markup = ui.select("share-project", [{value: "docs-site", label: "Docs site"}], "");
  assert.match(markup, /id="share-project"/);
  assert.match(markup, /<option value="docs-site" >Docs site<\/option>/);
  const explicit = ui.select("key-scope", ["read"], "read", 'id="scope-own" disabled');
  assert.match(explicit, /id="scope-own"/);
  assert.doesNotMatch(explicit, /id="key-scope"/);
  assert.match(explicit, /selected/);
});

test("feature slugs and budget labels mirror the server", async () => {
  const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
  assert.equal(lib.featureSlug("Sharing Links"), "sharing-links");
  assert.equal(lib.featureSlug("feature/sharing-links"), "feature-sharing-links");
  assert.equal(lib.titleCase("sharing-links"), "Sharing Links");
  assert.equal(lib.budgetLabel("over"), "over budget");
  assert.equal(lib.budgetLabel(undefined), "no budget");
  assert.equal(lib.budgetTone(101), "bad");
  assert.equal(lib.budgetTone(85, 80), "warn");
  assert.equal(lib.budgetTone(5, 80), "good");
});

test("PR review view helpers parse repositories and branches", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/project.js")).href);
  assert.deepEqual(view.githubRepoParts("https://github.com/Owner/Repo.git"),
    {owner: "Owner", repo: "Repo"});
  assert.deepEqual(view.githubRepoParts("git@github.com:owner/repo.git"),
    {owner: "owner", repo: "repo"});
  assert.deepEqual(view.githubRepoParts("github.com/owner/repo/"),
    {owner: "owner", repo: "repo"});
  assert.equal(view.githubRepoParts("https://gitlab.com/owner/repo"), null);
  assert.equal(view.githubRepoParts("https://github.com/owner"), null);
  assert.equal(view.githubRepoParts(""), null);
  assert.deepEqual(view.parseBranchList(" main, release/*  main\nhotfix "),
    ["main", "release/*", "hotfix"]);
  assert.deepEqual(view.parseBranchList(""), []);
  const lib = await import(pathToFileURL(path.join(JS_DIR, "lib.js")).href);
  assert.equal(lib.projectPath("team/alpha", {tab: "review", range: "30d"}),
    "/p?key=team%2Falpha&tab=review&range=30d");
});

test("PR review secret fields stay write-only and expose source state", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/project.js")).href);
  const env = view.reviewSecretState({
    source: "env", has: true, locked: false,
  }, {envName: "TRACKER_PR_REVIEW_GITHUB_TOKEN", fallback: "ghp_..."});
  assert.equal(env.label, "Environment");
  assert.equal(env.placeholder, "Using environment token (TRACKER_PR_REVIEW_GITHUB_TOKEN)");
  assert.equal(env.canClear, false);
  assert.equal(env.stored, false);

  const envStored = view.reviewSecretState({
    source: "env", has: true, locked: false, stored: true,
  }, {envName: "TRACKER_PR_REVIEW_GITHUB_TOKEN", fallback: "ghp_..."});
  assert.equal(envStored.label, "Environment");
  assert.equal(envStored.placeholder,
    "Using environment token (TRACKER_PR_REVIEW_GITHUB_TOKEN)");
  assert.equal(envStored.stored, true);
  assert.equal(envStored.canClear, true);

  const saved = view.reviewSecretState({
    source: "db", has: true, locked: false,
  }, {fallback: "ghp_..."});
  assert.equal(saved.label, "Database");
  assert.equal(saved.placeholder, "Saved — leave blank to keep");
  assert.equal(saved.stored, true);
  assert.equal(saved.canClear, true);

  const storedCleared = view.reviewSecretState({
    source: "none", has: false, locked: false, stored: false,
  }, {fallback: "ghp_..."});
  assert.equal(storedCleared.stored, false);
  assert.equal(storedCleared.canClear, false);

  const locked = view.reviewSecretState({
    source: "db", has: true, locked: true,
  }, {fallback: "ghp_..."});
  assert.equal(locked.placeholder, "Stored secret locked — re-enter to replace");

  const unset = view.reviewSecretState({
    source: "", has: false, locked: false,
  }, {fallback: "ghp_..."});
  assert.equal(unset.label, "Not set");
  assert.equal(unset.placeholder, "ghp_...");
  assert.equal(unset.canClear, false);
});

test("PR review payload sends only the selected mode and explicit secrets", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/project.js")).href);
  const base = {
    enabled: true,
    repo_remote: " github.com/owner/repo ",
    trigger_actions: ["opened", "synchronize"],
    base_branches: ["main"],
    github_token: " ",
    webhook_secret: "",
    clear_github_token: false,
    clear_webhook_secret: false,
  };
  assert.deepEqual(view.buildPrReviewPayload({
    ...base, selection_kind: "model", model: " openai/gpt-5 ", job_profile: "review",
  }), {
    enabled: true,
    repo_remote: "github.com/owner/repo",
    trigger_actions: ["opened", "synchronize"],
    base_branches: ["main"],
    selection_kind: "model",
    model: "openai/gpt-5",
    job_profile: null,
  });
  assert.deepEqual(view.buildPrReviewPayload({
    ...base, selection_kind: "job", model: "openai/gpt-5", job_profile: " review ",
    github_token: "ghp_secret", clear_github_token: true, clear_webhook_secret: true,
  }), {
    enabled: true,
    repo_remote: "github.com/owner/repo",
    trigger_actions: ["opened", "synchronize"],
    base_branches: ["main"],
    selection_kind: "job",
    model: null,
    job_profile: "review",
    github_token: "ghp_secret",
    clear_webhook_secret: true,
  });
});

function reviewConfig(overrides = {}) {
  return {
    enabled: true,
    repo_remote: "github.com/owner/repo",
    trigger_actions: ["opened", "synchronize"],
    base_branches: ["main", "release/*"],
    selection_kind: "model",
    model: "openai/gpt-5",
    job_profile: null,
    presets: ["openai/gpt-5", "fast"],
    jobs: ["review", "background"],
    github_token_source: "db",
    has_github_token: true,
    github_token_locked: false,
    github_token_stored: true,
    webhook_secret_source: "none",
    has_webhook_secret: false,
    webhook_secret_locked: false,
    webhook_secret_stored: false,
    webhook_url: "https://router.example/worktracker/api/webhooks/github",
    router_configured: true,
    worker_enabled: true,
    recent_jobs: [],
    ...overrides,
  };
}

const reviewProject = {
  project: {repo_remote: "github.com/owner/repo", archived: false},
};

test("PR review clear control follows stored ciphertext, not env source", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/project.js")).href);
  const envStored = view.renderReviewConfig(reviewProject, reviewConfig({
    github_token_source: "env",
    has_github_token: true,
    github_token_stored: true,
    webhook_secret_source: "env",
    has_webhook_secret: true,
    webhook_secret_stored: true,
  }));
  assert.match(envStored, /Environment/);
  assert.match(envStored, /stored in database/);
  const tokenPlaceholder = 'placeholder="Using environment token ' +
    '(TRACKER_PR_REVIEW_GITHUB_TOKEN)"';
  assert.ok(envStored.includes(tokenPlaceholder));
  assert.match(envStored, /id="review-clear-token"/);
  assert.match(envStored, /id="review-clear-secret"/);
  assert.match(envStored, /Clearing removes only the stored database copy/);

  const envOnly = view.renderReviewConfig(reviewProject, reviewConfig({
    github_token_source: "env",
    has_github_token: true,
    github_token_stored: false,
    webhook_secret_source: "env",
    has_webhook_secret: true,
    webhook_secret_stored: false,
  }));
  assert.match(envOnly, /Environment/);
  assert.doesNotMatch(envOnly, /stored in database/);
  assert.doesNotMatch(envOnly, /id="review-clear-token"/);
  assert.doesNotMatch(envOnly, /id="review-clear-secret"/);

  const legacy = reviewConfig({github_token_source: "db", has_github_token: true});
  delete legacy.github_token_stored;
  const legacyMarkup = view.renderReviewConfig(reviewProject, legacy);
  assert.match(legacyMarkup, /id="review-clear-token"/);
});

test("PR review fields are labelled and status regions are accessible", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/project.js")).href);
  const markup = view.renderReviewConfig(reviewProject, reviewConfig());
  const ids = [
    "review-webhook-url", "review-repo", "review-base-branches",
    "review-job-profile", "review-model", "review-github-token", "review-webhook-secret",
  ];
  for (const id of ids) {
    assert.match(markup, new RegExp(`for="${id}"`));
  }
  assert.match(markup, /id="review-actions-label">Trigger actions<\/label>/);
  assert.match(markup, /aria-labelledby="review-actions-label"/);
  assert.match(markup, /id="review-mode-label">Selection mode<\/label>/);
  assert.match(markup, /aria-labelledby="review-mode-label"/);
  assert.match(markup, /aria-pressed="true"/);
  assert.match(markup, /aria-pressed="false"/);
  assert.match(markup,
    /id="review-test-status" role="status" aria-live="polite"/);

  const ui = await import(pathToFileURL(path.join(JS_DIR, "ui.js")).href);
  const field = ui.field("Name", '<input id="field-name">', "Hint", {forId: "field-name"});
  assert.match(field, /<label for="field-name">Name<\/label>/);
  assert.match(field, /<span class="hint">Hint<\/span>/);
  assert.match(ui.field("Name", "<input>"), /<label>Name<\/label>/);
});

test("PR review render helpers escape dynamic values and secrets", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/project.js")).href);
  const payload = '"><img src=x onerror="alert(1)">';
  const config = reviewConfig({
    repo_remote: payload,
    webhook_url: payload,
    model: payload,
    job_profile: payload,
    presets: [payload],
    jobs: [payload],
    base_branches: [payload],
    github_token_enc: "CIPHERTEXT_SHOULD_NOT_RENDER",
  });
  const markup = view.renderReviewConfig(reviewProject, config);
  assert.ok(markup.includes("&lt;img src=x"));
  assert.ok(!markup.includes("<img src=x"));
  assert.ok(!markup.includes("CIPHERTEXT_SHOULD_NOT_RENDER"));

  const status = view.reviewStatusHtml(false, payload);
  assert.match(status, /pill bad/);
  assert.ok(status.includes("&lt;img src=x"));
  assert.ok(!status.includes("<img src=x"));
  const ok = view.reviewStatusHtml(true, "Connected <ok>");
  assert.match(ok, /pill good/);
  assert.ok(ok.includes("Connected &lt;ok&gt;"));

  const job = {
    id: 'job"><img src=x onerror="alert(2)">',
    repo_remote: "github.com/owner/repo",
    pr_number: 12,
    base_ref: payload,
    head_ref: payload,
    head_sha: payload,
    trigger_action: payload,
    status: payload,
    attempts: 1,
    max_attempts: 3,
    model: payload,
    job_profile: payload,
    served_model: payload,
    tokens_in: 10,
    tokens_out: 5,
    cost_usd: 0.01,
    created_at: "2026-01-01T00:00:00Z",
    error_code: payload,
    error: payload,
  };
  const cells = view.renderReviewJobCells(job).join("");
  assert.match(cells, /href="https:\/\/github\.com\/owner\/repo\/pull\/12"/);
  assert.match(cells, /target="_blank"/);
  assert.match(cells, /rel="noopener noreferrer"/);
  assert.ok(cells.includes("&lt;img src=x"));
  assert.ok(!cells.includes("<img src=x"));
});

test("jobs preview uses the backend contract and renders missing scores as em-dashes", async () => {
  const view = await import(pathToFileURL(path.join(JS_DIR, "views/settings.js")).href);

  const payload = view.jobPreviewPayload({
    name: "review", prompt: "hello", base: "free-coding-router", scores: {aa_intelligence: 40},
  });
  assert.deepEqual(payload, {
    name: "review", prompt: "hello",
    base_preset: "free-coding-router", min_scores: {aa_intelligence: 40},
  });
  assert.equal("job" in payload, false, "preview must post `name`, not the old `job` key");
  assert.equal(view.jobPreviewPayload({name: "", prompt: "", base: "medium", scores: {}}).name,
    null, "a blank job name is sent as null, not an empty string");

  const rows = view.eligibleRows([
    {id: 'openai/<script>alert(1)</script>', score: 0, cost_blended: 0.5},
    {id: "free/one", score: null, cost_blended: null},
    {id: "free/two"},
  ]);
  assert.equal(rows[0][0], '<span class="mono">openai/&lt;script&gt;alert(1)&lt;/script&gt;</span>');
  assert.match(rows[0][1], />0\.00<\/span>/);
  assert.match(rows[0][2], /\$0\.50<\/span>/);
  assert.equal(rows[1][1], '<span class="num">—</span>');
  assert.equal(rows[1][2], '<span class="num">—</span>');
  assert.equal(rows[2][1], '<span class="num">—</span>');
  assert.equal(rows[2][2], '<span class="num">—</span>');
});
