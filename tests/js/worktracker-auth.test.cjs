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
