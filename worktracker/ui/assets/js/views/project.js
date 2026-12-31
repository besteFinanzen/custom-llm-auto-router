import { api } from "../api.js";
import {
  card, pageHead, stat, pill, dot, ring, bar, table, bindTable, empty, modal, toast,
  openInspector, kv, field, select, segmented, lineChart, bindChart, heatmap, errorBox,
  confirmDialog,
} from "../ui.js";
import {
  usd, compact, dur, ago, pct, integer, budgetTone, budgetLabel, projectPath,
  rangeDays, dayLabel, weekLabel, monthLabel, dateTime, dateShort, shortKey, qs,
  sharePath, addDays, isoDay, bucketCells, esc, attr, html as htmlTag, raw,
} from "../lib.js";
import { navigate } from "../router.js";

const TABS = [
  { key: "overview", label: "Overview" },
  { key: "requests", label: "Requests" },
  { key: "commits", label: "Commits" },
  { key: "features", label: "Features" },
  { key: "sessions", label: "Sessions" },
  { key: "budgets", label: "Budgets" },
  { key: "review", label: "PR review" },
];

const BUCKETS = [
  { key: "day", label: "Daily" },
  { key: "week", label: "Weekly" },
  { key: "month", label: "Monthly" },
];

const REVIEW_ACTIONS = [
  { key: "opened", label: "Opened" },
  { key: "reopened", label: "Reopened" },
  { key: "synchronize", label: "Synchronize" },
  { key: "ready_for_review", label: "Ready for review" },
];

const REVIEW_STATUS_TONE = {
  queued: "warn",
  running: "accent",
  succeeded: "good",
  failed: "bad",
  skipped: "",
  superseded: "",
};

const BUCKET_DATA = { day: "daily", week: "weekly", month: "monthly" };
const BUCKET_X = { day: dayLabel, week: weekLabel, month: monthLabel };

function tabHref(key, tab, range, bucket = "day") {
  return projectPath(key, { tab, range, bucket: bucket === "day" ? undefined : bucket });
}

async function openCommit(key, sha, reload) {
  try {
    const detail = await api.get(`/commit?key=${encodeURIComponent(key)}&sha=${encodeURIComponent(sha)}`);
    const usageRows = (detail.usage || []).map((item) => [
      `<span class="mono">${esc(item.model || "—")}</span>`,
      `<span class="num">${compact((item.tokens_in || 0) + (item.tokens_out || 0))}</span>`,
      `<span class="num">${usd(item.cost_usd)}</span>`,
      `<span class="muted">${dateTime(item.ts)}</span>`,
    ]);
    const usage = table({
      columns: [{ label: "Model" }, { label: "Tokens", num: true }, { label: "Cost", num: true }, { label: "When" }],
      rows: usageRows, compact: true,
      empty: empty({ title: "No attributed requests", sub: "Commit attribution found no matching usage." }),
    });
    openInspector({
      title: (detail.message || detail.sha || "Commit").split("\n")[0],
      subtitle: `<span class="mono">${esc((detail.sha || sha).slice(0, 10))}</span> · ${esc(detail.branch || "no branch")} · ${esc(dateTime(detail.committed_at))}`,
      body: `
        <div class="stat-grid" style="grid-template-columns:repeat(2,1fr)">
          ${stat({ label: "AI cost", value: usd(detail.ai_cost || 0) })}
          ${stat({ label: "Requests", value: integer(detail.ai_requests || 0) })}
          ${stat({ label: "Insertions", value: integer(detail.insertions || 0), sub: `+${integer(detail.insertions || 0)}` })}
          ${stat({ label: "Deletions", value: integer(detail.deletions || 0), sub: `−${integer(detail.deletions || 0)}` })}
        </div>
        ${kv([
          ["Author", detail.author || "—"],
          ["Branch", detail.branch || "—"],
          ["Confidence", detail.confidence != null ? `${Math.round(Number(detail.confidence) * 100)}%` : "—"],
          ["Files", integer(detail.files_changed || detail.files || 0)],
        ])}
        <div><div class="eyebrow" style="margin-bottom:8px">Attributed requests</div>${usage.html}</div>`,
      actions: `<button class="btn sm" data-recompute>Recompute attribution</button>
        <span class="muted" style="font-size:11px">Safe: usage history is immutable.</span>`,
      onMount: (panel) => {
        const button = panel.querySelector("[data-recompute]");
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            await api.post(`/commit/recompute?key=${encodeURIComponent(key)}&sha=${encodeURIComponent(sha)}`);
            toast("Commit attribution recomputed", "good");
            reload();
          } catch (error) {
            toast(error.message, "err");
          } finally {
            button.disabled = false;
          }
        });
      },
    });
  } catch (error) {
    toast(error.message, "err");
  }
}

async function openFeature(featureId, days, bucket = "day") {
  try {
    const data = await api.get(`/features/${featureId}?days=${days}`);
    const feature = data.feature;
    const rows = data[BUCKET_DATA[bucket]] || data.daily || [];
    const label = BUCKETS.find((item) => item.key === bucket)?.label || "Daily";
    const bucketTable = table({
      columns: [{ label: "Period" }, { label: "Requests", num: true }, { label: "Tokens", num: true }, { label: "Cost", num: true }],
      rows: rows.slice(-12).map((row) => [BUCKET_X[bucket](row.bucket),
        `<span class="num">${integer(row.requests)}</span>`,
        `<span class="num">${compact(row.tokens)}</span>`, `<span class="num">${usd(row.cost)}</span>`]),
      compact: true,
      empty: empty({ title: "No spend yet" }),
    });
    const branches = table({
      columns: [{ label: "Branch" }, { label: "Requests", num: true }, { label: "Cost", num: true }],
      rows: (data.branches || []).map((row) => [`<span class="mono">${esc(row.name)}</span>`,
        `<span class="num">${integer(row.requests)}</span>`, `<span class="num">${usd(row.cost)}</span>`]),
      compact: true,
      empty: empty({ title: "No branches linked" }),
    });
    openInspector({
      title: feature.name,
      subtitle: `${esc(feature.slug)} · ${(feature.links || []).length} link(s) · ${label.toLowerCase()} buckets`,
      body: `<div class="stat-grid" style="grid-template-columns:repeat(2,1fr)">
        ${stat({ label: "Spend", value: usd(data.totals.cost), sub: `last ${days} days` })}
        ${stat({ label: "Requests", value: integer(data.totals.requests) })}
      </div>
      ${card({ title: label, body: bucketTable.html, flush: true, class: "pad" })}
      ${card({ title: "Branches", body: branches.html, flush: true, class: "pad" })}`,
      actions: `<a class="btn sm" href="/spend?range=${days}d" data-link>Open spend</a>`,
    });
  } catch (error) {
    toast(error.message, "err");
  }
}

function renderOverview(project, budgetCheck, days, bucket = "day", range = `${days}d`) {
  const budgets = (budgetCheck.budgets || []);
  const cells = (project.calendar || {}).cells || [];
  const buckets = bucketCells(cells, bucket);
  const label = BUCKETS.find((item) => item.key === bucket)?.label || "Daily";
  const chart = lineChart(buckets.map((cell) => ({ date: cell.date, cost: cell.cost, tokens: cell.tokens, requests: cell.requests })),
    { hrefFor: bucket === "day" ? (row) => `/spend?day=${row.date}` : null,
      xFormat: BUCKET_X[bucket], height: 220 });
  const models = table({
    columns: [{ label: "Model" }, { label: "Requests", num: true }, { label: "Tokens", num: true }, { label: "Cost", num: true }],
    rows: (project.models || []).map((row) => [
      `<a class="link" href="${attr(`/models?model=${encodeURIComponent(row.model)}`)}" data-link><span class="mono">${esc(row.model || "—")}</span></a>`,
      `<span class="num">${integer(row.requests)}</span>`, `<span class="num">${compact(row.tokens)}</span>`,
      `<span class="num">${usd(row.cost)}</span>`]),
    empty: empty({ title: "No models used" }),
  });
  const branches = table({
    columns: [{ label: "Branch" }, { label: "Requests", num: true }, { label: "Tokens", num: true },
      { label: "Cost", num: true }, { label: "Last seen" }],
    rows: (project.branches || []).map((row) => [`<span class="mono">${esc(row.branch || "—")}</span>`,
      `<span class="num">${integer(row.requests)}</span>`, `<span class="num">${compact(row.tokens)}</span>`,
      `<span class="num">${usd(row.cost)}</span>`, `<span class="muted">${ago(row.last_seen)}</span>`]),
    empty: empty({ title: "No branches" }),
  });
  const files = table({
    columns: [{ label: "File" }, { label: "Touches", num: true }, { label: "+", num: true }, { label: "−", num: true }],
    rows: (project.files || []).slice(0, 12).map((row) => [`<span class="mono">${esc(row.path)}</span>`,
      `<span class="num">${integer(row.touches)}</span>`, `<span class="num" style="color:var(--good)">${integer(row.additions)}</span>`,
      `<span class="num" style="color:var(--bad)">${integer(row.deletions)}</span>`]),
    compact: true,
    empty: empty({ title: "No file churn", sub: "Install the git hook to record changed files." }),
  });
  const budgetRings = budgets.length ? `<div class="list">${budgets.map((budget) => {
    const tone = budgetTone(budget.pct, budget.warn_pct);
    return `<div class="list-item">
      <div class="li-main"><div class="li-title">${esc(budget.metric)} · ${esc(budget.period)}
        ${budget.branch ? `<span class="pill">${esc(budget.branch)}</span>` : ""}
        ${budget.free_only ? `<span class="pill">free models only</span>` : ""}</div>
        <div class="li-sub">${usd(budget.used)} of ${budget.metric === "cost" ? usd(budget.limit) : integer(budget.limit)}
          ${budget.free_only ? "· paid models blocked" : `· projected ${pct(budget.projected_pct)}`}</div></div>
      ${ring(budget.pct, tone)}
    </div>`;
  }).join("")}</div>` : empty({ title: "No budget set", sub: "Add one in the Budgets tab to get alerts before you overspend.",
    action: `<a class="btn sm" href="${attr(tabHref(project.project.key, "budgets", range))}" data-link>Add a budget</a>` });

  const uncommitted = (project.uncommitted || {}).branches || [];
  const uncommittedCost = uncommitted.reduce((total, row) => total + Number(row.cost || 0), 0);
  const active = Number(project.totals.active_s || 0);
  const activeTotal = Number(project.totals.active_s_total ?? active);

  return `
  <div class="stat-grid">
    ${stat({ label: "Spend", value: usd(project.totals.cost), sub: `${integer(project.totals.requests)} requests` })}
    ${stat({ label: "Active time", value: dur(active),
      sub: active < 1 && activeTotal > active ? `${dur(activeTotal)} all time` : "human + AI" })}
    ${stat({ label: "Commits", value: integer(project.totals.commits), sub: `${(project.commits || []).length} loaded` })}
    ${stat({ label: "Uncommitted", value: usd(uncommittedCost), sub: `${uncommitted.length} branch${uncommitted.length === 1 ? "" : "es"} with unattributed work` })}
    ${stat({ label: "Budget", value: budgets.length ? budgetLabel((budgetCheck.budgets.some((b) => b.pct >= 100) ? "over" : budgetCheck.budgets.some((b) => b.pct >= b.warn_pct) ? "warning" : "ok")) : "not set",
      sub: budgets.length ? `${budgets.length} budget${budgets.length === 1 ? "" : "s"}` : "open the Budgets tab" })}
  </div>
  <div class="grid g-side" style="margin-top:16px">
    ${card({ title: "Spend over time", meta: `${label.toLowerCase()} · last ${days} days`, body: chart })}
    ${card({ title: "Budgets", body: budgetRings, flush: true })}
  </div>
  <div class="grid g2" style="margin-top:16px">
    ${card({ title: "Models", body: models.html, flush: true })}
    ${card({ title: "Branches", body: branches.html, flush: true })}
  </div>
  <div class="grid g2" style="margin-top:16px">
    ${card({ title: "Work rhythm", meta: "last 28 days", body: heatmap((project.heatmap || {}).cells || []) })}
    ${card({ title: "Files touched", meta: "by churn", body: files.html, flush: true })}
  </div>`;
}

function renderCommits(project) {
  const built = table({
    columns: [{ label: "Commit" }, { label: "Branch" }, { label: "AI cost", num: true },
      { label: "Tokens", num: true }, { label: "Committed" }],
    rows: (project.commits || []).map((commit) => [
      `<div class="stack" style="gap:1px"><span class="primary">${esc((commit.message || "").split("\n")[0] || "(no message)")}</span>
        <span class="sub mono">${esc((commit.sha || "").slice(0, 10))}</span></div>`,
      `<span class="mono">${esc(commit.branch || "—")}</span>`,
      `<span class="num">${usd((commit.ai || {}).cost || 0)}</span>`,
      `<span class="num">${compact((commit.ai || {}).tokens || 0)}</span>`,
      `<span class="muted">${dateTime(commit.committed_at)}</span>`,
    ]),
    onRow: (row, event) => {
      const index = [...event.currentTarget.parentElement.children].indexOf(event.currentTarget);
      const commit = (project.commits || [])[index];
      if (commit) openCommit(project.project.key, commit.sha, () => window.dispatchEvent(new PopStateEvent("popstate")));
    },
    empty: empty({ title: "No commits in this range", sub: "Install the git post-commit hook, or widen the range." }),
  });
  return card({ title: "Commits", meta: `${(project.commits || []).length} in range`,
    body: built.html, flush: true });
}

function openRequest(event) {
  openInspector({
    title: event.model || "Request",
    subtitle: `${dateTime(event.ts)} · ${esc(event.provider || "provider")}`,
    body: kv([
      ["Provider", event.provider || "—"], ["Model", event.model || "—"],
      ["Branch", event.branch || "—"], ["Session", event.session_id || "—"],
      ["Kind", event.kind || "—"], ["Job", event.job || "—"],
      ["Input tokens", integer(event.tokens_in)], ["Output tokens", integer(event.tokens_out)],
      ["Cost", usd(event.cost_usd, { precise: true })],
      ["Latency", Number.isFinite(Number(event.latency_ms)) ? `${integer(event.latency_ms)} ms` : "—"],
      ["Time to first token", Number.isFinite(Number(event.ttft_ms)) ? `${integer(event.ttft_ms)} ms` : "—"],
      ["Device", event.device || "—"], ["Tool", event.tool || "—"],
      ["Outcome", event.outcome || "—"], ["Event ID", event.id || "—"],
    ]),
  });
}

function renderRequests(requests) {
  const built = table({
    columns: [{ label: "When" }, { label: "Model" }, { label: "Branch" },
      { label: "Tokens", num: true }, { label: "Cost", num: true },
      { label: "Latency", num: true }, { label: "Outcome" }],
    rows: requests.map((event) => [
      `<span class="muted">${dateTime(event.ts)}</span>`,
      `<div class="stack" style="gap:1px"><span class="mono">${esc(event.model || "—")}</span>
        <span class="sub">${esc(event.provider || "—")}</span></div>`,
      `<span class="mono truncate">${esc(event.branch || "—")}</span>`,
      `<span class="num">${compact(event.tokens ?? ((event.tokens_in || 0) + (event.tokens_out || 0)))}</span>`,
      `<span class="num">${usd(event.cost_usd)}</span>`,
      `<span class="num">${event.latency_ms == null ? "—" : `${integer(event.latency_ms)} ms`}</span>`,
      pill(event.outcome || "unknown", event.outcome === "success" ? "good" : "warn"),
    ]),
    compact: true,
    empty: empty({ title: "No requests in this range", sub: "Widen the range or route a request with this project’s attribution headers." }),
  });
  return card({ title: "Requests", meta: `${requests.length} most recent`, body: built.html, flush: true,
    note: "Recorded gateway usage for this project only. Select a row for token, latency and session details." });
}

function renderSessions(sessions, project) {
  const built = table({
    columns: [{ label: "Session" }, { label: "Branch" }, { label: "Model" }, { label: "Device" },
      { label: "Requests", num: true }, { label: "Tokens", num: true }, { label: "Cost", num: true }, { label: "Last seen" }],
    rows: sessions.map((session) => [
      `<span class="mono">${esc((session.session_id || "—").slice(0, 12))}</span>`,
      `<span class="mono">${esc(session.branch || "—")}</span>`,
      `<span class="mono">${esc(session.model || "—")}</span>`,
      esc(session.device || "—"),
      `<span class="num">${integer(session.requests)}</span>`,
      `<span class="num">${compact(session.tokens)}</span>`,
      `<span class="num">${usd(session.cost)}</span>`,
      `<span class="muted">${ago(session.last_seen)}</span>`,
    ]),
    onRow: (row, event) => {
      const index = [...event.currentTarget.parentElement.children].indexOf(event.currentTarget);
      const session = sessions[index];
      if (!session) return;
      openInspector({
        title: session.session_id || "Session",
        subtitle: `${esc(project.project.display_name)} · ${ago(session.last_seen)}`,
        body: kv([
          ["Branch", session.branch || "—"], ["Model", session.model || "—"],
          ["Device", session.device || "—"], ["Tool", session.tool || "—"],
          ["Job", session.job || "—"], ["Requests", integer(session.requests)],
          ["Tokens", compact(session.tokens)], ["Cost", usd(session.cost, { precise: true })],
          ["First seen", dateTime(session.first_seen)], ["Last seen", dateTime(session.last_seen)],
        ]),
      });
    },
    empty: empty({ title: "No sessions in this range" }),
  });
  return card({ title: "Sessions", meta: `${sessions.length} in range`, body: built.html, flush: true });
}

function renderFeatures(project, features, suggestions, days, bucket = "day", range = `${days}d`) {
  const total = features.reduce((sum, feature) => sum + Number((feature.totals || {}).cost || 0), 0);
  const built = table({
    columns: [{ label: "Feature" }, { label: "Branches", num: true }, { label: "Requests", num: true },
      { label: "Spend", num: true }, { label: "Share", num: true }, { label: "" }],
    rows: features.map((feature) => ({
      href: projectPath(project.project.key, { tab: "features", range, bucket: bucket === "day" ? undefined : bucket, feature: feature.slug }),
      cells: [
        `<div class="stack" style="gap:1px"><span class="primary">${esc(feature.name)}</span>
          <span class="sub mono">${esc(feature.slug)}</span></div>`,
        `<span class="num">${integer((feature.links || []).filter((link) => link.kind === "branch").length)}</span>`,
        `<span class="num">${integer((feature.totals || {}).requests || 0)}</span>`,
        `<span class="num">${usd((feature.totals || {}).cost || 0)}</span>`,
        `<div class="row" style="justify-content:flex-end"><span class="num">${pct(total ? ((feature.totals || {}).cost / total) * 100 : 0)}</span>
          <div class="bar" style="width:56px"><i style="width:${Math.max(2, total ? ((feature.totals || {}).cost / total) * 100 : 0)}%"></i></div></div>`,
        `<button class="btn sm danger" data-delete-feature="${attr(feature.id)}"
          aria-label="Delete ${attr(feature.name)}">Delete</button>`,
      ],
    })),
    empty: empty({ title: "No features yet", sub: "Create one below, or accept a suggestion built from your branch names." }),
  });
  const suggestionRows = suggestions.map((suggestion) => [
    `<div class="stack" style="gap:1px"><span class="primary">${esc(suggestion.name)}</span>
      <span class="sub mono">${esc(suggestion.branches.join(", "))}</span></div>`,
    `<span class="num">${usd(suggestion.cost)}</span>`,
    `<button class="btn sm" data-suggest="${attr(suggestion.slug)}">Create</button>`,
  ]);
  const suggestionTable = table({
    columns: [{ label: "Suggested feature" }, { label: "Spend", num: true }, { label: "" }],
    rows: suggestionRows,
    compact: true,
    empty: empty({ title: "No suggestions", sub: "Branches are either already linked or do not look like feature branches." }),
  });
  return `
  <div class="grid g2">
    ${card({ title: "Features", meta: `${usd(total)} grouped`,
      actions: `<button class="btn sm primary" id="new-feature">New feature</button>`,
      body: `<div id="features-known">${built.html}</div>`, flush: true,
      note: "Spend is resolved commit → session → branch, so a request belongs to one feature." })}
    ${card({ title: "From your branch names", meta: "auto-suggested",
      body: `<div id="features-suggest">${suggestionTable.html}</div>`, flush: true,
      note: "Creating a suggestion links every listed branch to the new feature." })}
  </div>`;
}

function renderBudgets(project, check, features, days) {
  const budgets = check.budgets || [];
  const featureNames = new Map(features.map((feature) => [feature.id, feature.name]));
  const now = Date.now();
  const projectedOf = (budget) => {
    if (Number.isFinite(Number(budget.projected_pct))) return Number(budget.projected_pct);
    const start = new Date(budget.period_start).getTime();
    const end = new Date(budget.period_end).getTime();
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return 100;
    const fraction = Math.min(1, Math.max(0.01, (now - start) / (end - start)));
    return (Number(budget.used || 0) / fraction / Math.max(1e-9, Number(budget.limit || 0))) * 100;
  };
  const built = table({
    columns: [{ label: "Scope" }, { label: "Metric" }, { label: "Period" }, { label: "Used", num: true },
      { label: "Limit", num: true }, { label: "Burn", num: true }, { label: "Projected", num: true },
      { label: "Enforcement" }, { label: "" }],
    rows: budgets.map((budget) => [
      budget.feature_id
        ? pill(featureNames.get(budget.feature_id) || "feature scope", "good")
        : budget.branch ? `<span class="mono">${esc(budget.branch)}</span>` : `<span class="muted">project-wide</span>`,
      esc(budget.metric), esc(budget.period),
      `<span class="num">${budget.metric === "cost" ? usd(budget.used) : integer(budget.used)}</span>`,
      `<span class="num">${budget.metric === "cost" ? usd(budget.limit) : integer(budget.limit)}</span>`,
      `<div class="row" style="justify-content:flex-end">${pct(budget.pct)} ${ring(budget.pct, budgetTone(budget.pct, budget.warn_pct))}</div>`,
      `<span class="num">${pct(projectedOf(budget))}</span>`,
      budget.free_only ? pill("free models only", "good")
        : (budget.hard_block ? pill("hard block", "warn") : pill("warn only")),
      `<button class="btn sm danger" data-delete="${attr(budget.id)}">Delete</button>`,
    ]),
    compact: true,
    empty: empty({ title: "No budgets", sub: "Budgets warn at the threshold and block new requests at 100%." }),
  });
  const featureOptions = [{ value: "", label: "Whole project" },
    ...features.map((feature) => ({ value: feature.id, label: feature.name }))];
  return `
  <div class="grid g-side">
    ${card({ title: "Budgets", body: built.html, flush: true })}
    ${card({ title: "Add or replace a budget", body: `
      <div class="stack" style="gap:10px">
        <div class="field-row">
          ${field("Branch", `<input id="budget-branch" placeholder="optional, e.g. feat/checkout">`)}
          ${field("Feature", select("budget-feature", featureOptions, ""))}
        </div>
        <div class="field-row">
          ${field("Metric", select("budget-metric", [
            { value: "cost", label: "USD cost" }, { value: "tokens", label: "Tokens" },
            { value: "requests", label: "Requests" }], "cost"))}
          ${field("Period", select("budget-period", [
            { value: "daily", label: "Daily" }, { value: "weekly", label: "Weekly" },
            { value: "monthly", label: "Monthly" }, { value: "total", label: "Total" }], "monthly"))}
        </div>
        <div class="field-row">
          ${field("Limit", `<input id="budget-limit" type="number" step="0.01" min="0" placeholder="25.00">`,
            "A $0 cost limit allows free models only.")}
          ${field("Warn at %", `<input id="budget-warn" type="number" min="1" max="100" value="80">`)}
        </div>
        <label class="row" style="font-size:12px;color:var(--muted)">
          <input type="checkbox" id="budget-block" checked> Hard-block new requests at 100%
        </label>
        <div class="row"><button class="btn primary" id="budget-save">Save budget</button>
          <span class="muted" style="font-size:11px">Project budgets cover all branches; branch budgets only that branch.</span></div>
      </div>`,
      note: "Budgets are checked on every router request and cached for a few seconds. Set a $0 cost limit to allow only free models." })}
  </div>`;
}

export function githubRepoParts(value) {
  const text = String(value || "").trim();
  if (!text) return null;
  let path;
  const scp = text.match(/^git@github\.com:(.+)$/i);
  if (scp) {
    path = scp[1];
  } else {
    const rest = text
      .replace(/^ssh:\/\/git@github\.com\//i, "github.com/")
      .replace(/^https?:\/\//i, "")
      .replace(/^www\./i, "");
    const prefixed = rest.match(/^github\.com\/(.*)$/i);
    if (prefixed) {
      path = prefixed[1];
    } else if (/^[^/]+\.[^/]+\//.test(rest)) {
      return null;
    } else {
      path = rest;
    }
  }
  path = path.replace(/\/+$/, "");
  const match = path.match(/^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/);
  if (!match) return null;
  const owner = match[1];
  const repo = match[2].replace(/\.git$/i, "");
  if (!owner || !repo || owner === "." || owner === ".." || repo === "." || repo === "..") {
    return null;
  }
  return { owner, repo };
}

export function reviewSecretState(
  { source, has, locked, stored },
  { envName = "", fallback },
) {
  const normalized = source === "db" || source === "env" ? source : has ? "db" : "none";
  const hasStored = stored == null ? source === "db" : Boolean(stored);
  const label = normalized === "db" ? "Database"
    : normalized === "env" ? "Environment" : "Not set";
  const tone = normalized === "db" ? "good" : normalized === "env" ? "accent" : "";
  let placeholder = fallback;
  if (normalized === "env") {
    placeholder = envName ? `Using environment token (${envName})` : "Using environment secret";
  } else if (locked) {
    placeholder = "Stored secret locked — re-enter to replace";
  } else if (has || hasStored) {
    placeholder = "Saved — leave blank to keep";
  }
  return {
    source: normalized,
    label,
    tone,
    placeholder,
    stored: hasStored,
    canClear: hasStored,
  };
}

export function parseBranchList(value) {
  const seen = new Set();
  const branches = [];
  for (const item of String(value || "").split(/[\s,]+/)) {
    const branch = item.trim();
    if (!branch || seen.has(branch)) continue;
    seen.add(branch);
    branches.push(branch);
  }
  return branches;
}

export function buildPrReviewPayload(values) {
  const selectionKind = values.selection_kind === "job" ? "job" : "model";
  const payload = {
    enabled: Boolean(values.enabled),
    repo_remote: String(values.repo_remote || "").trim(),
    trigger_actions: [...(values.trigger_actions || [])],
    base_branches: [...(values.base_branches || [])],
    selection_kind: selectionKind,
    model: selectionKind === "model" ? (String(values.model || "").trim() || null) : null,
    job_profile: selectionKind === "job"
      ? (String(values.job_profile || "").trim() || null) : null,
  };
  const token = String(values.github_token || "").trim();
  if (token) payload.github_token = token;
  else if (values.clear_github_token) payload.clear_github_token = true;
  const secret = String(values.webhook_secret || "").trim();
  if (secret) payload.webhook_secret = secret;
  else if (values.clear_webhook_secret) payload.clear_webhook_secret = true;
  return payload;
}

export function reviewStatusHtml(ok, message) {
  return `${pill(ok ? "ok" : "failed", ok ? "good" : "bad")} ${esc(message ?? "")}`;
}

function reviewModeHtml(selectionKind) {
  const options = [{ key: "job", label: "Job profile" }, { key: "model", label: "Model" }];
  return `<div id="review-mode-seg" class="seg" role="group"
    aria-labelledby="review-mode-label">${options.map((option) => {
      const active = option.key === selectionKind;
      return `<button type="button" data-value="${attr(option.key)}"
        class="${active ? "active" : ""}" aria-pressed="${active}">${esc(option.label)}</button>`;
    }).join("")}</div>`;
}

async function fetchReview(key) {
  const query = `key=${encodeURIComponent(key)}`;
  const configPromise = api.get(`/pr-review?${query}`);
  const jobsPromise = api.get(`/pr-review/jobs?${query}&limit=25`)
    .then((data) => ({ jobs: data.jobs || [] }))
    .catch((error) => ({ jobs: null, error }));
  const [config, jobsResult] = await Promise.all([configPromise, jobsPromise]);
  const jobs = jobsResult.jobs != null ? jobsResult.jobs : (config.recent_jobs || []);
  return { config, jobs, jobsError: jobsResult.error || null };
}

function secretFieldHtml({ id, label, clearId, clearLabel, state, locked, note }) {
  const clear = state.canClear
    ? `<label class="row" style="font-size:12px"><input type="checkbox" id="${attr(clearId)}">
      ${esc(clearLabel)}</label>`
    : "";
  const lockedPill = locked ? ` ${pill("locked", "warn")}` : "";
  const storedPill = state.stored && state.source === "env"
    ? ` ${pill("stored in database", "good")}` : "";
  const pills = `<div class="row" style="flex-wrap:wrap;gap:6px">
    ${pill(state.label, state.tone)}${storedPill}${lockedPill}
  </div>`;
  return field(label, `<div class="stack" style="gap:6px">
    <input id="${attr(id)}" type="password" autocomplete="new-password" spellcheck="false"
      placeholder="${attr(state.placeholder)}">
    ${pills}
    ${clear}
  </div>`, `${esc(note)} Write-only: the saved value is never shown again.`, { forId: id });
}

export function renderReviewConfig(project, config) {
  const archived = Boolean(project.project.archived);
  const selectedActions = new Set(
    Array.isArray(config.trigger_actions) ? config.trigger_actions : [],
  );
  const baseBranches = Array.isArray(config.base_branches) ? config.base_branches : [];
  const selectionKind = config.selection_kind === "job" ? "job" : "model";
  const presets = Array.isArray(config.presets) ? config.presets.filter(Boolean) : [];
  const profiles = Array.isArray(config.jobs) ? config.jobs.filter(Boolean) : [];
  const selectedProfile = config.job_profile || "";
  const profileOptions = profiles.map((item) => ({ value: item, label: item }));
  if (selectedProfile && !profileOptions.some((item) => item.value === selectedProfile)) {
    profileOptions.unshift({ value: selectedProfile, label: selectedProfile });
  }
  const profileSelectOptions = [
    {
      value: "",
      label: profileOptions.length ? "Select a job profile" : "No job profiles configured",
    },
    ...profileOptions,
  ];
  const selectedModel = config.model || "";
  const tokenState = reviewSecretState({
    source: config.github_token_source,
    has: config.has_github_token,
    locked: config.github_token_locked,
    stored: config.github_token_stored,
  }, { envName: "TRACKER_PR_REVIEW_GITHUB_TOKEN", fallback: "ghp_..." });
  const secretState = reviewSecretState({
    source: config.webhook_secret_source,
    has: config.has_webhook_secret,
    locked: config.webhook_secret_locked,
    stored: config.webhook_secret_stored,
  }, { fallback: "Webhook secret" });
  const tokenNote = tokenState.source === "env"
    ? (tokenState.stored
      ? "Environment token is active. Clearing removes only the stored database copy; " +
        "the environment token still applies."
      : "Environment token takes precedence over any stored database value.")
    : tokenState.source === "db" ? "Stored in the tracker database."
      : "No GitHub token configured yet.";
  const secretNote = secretState.source === "env"
    ? (secretState.stored
      ? "Environment webhook secret is active. Clearing removes only the stored database copy; " +
        "the environment secret still applies."
      : "Environment webhook secret takes precedence over any stored database value.")
    : secretState.source === "db" ? "Stored in the tracker database."
      : "No webhook secret configured yet.";
  const readiness = `<div class="row" style="flex-wrap:wrap;gap:6px">
    ${pill(config.router_configured ? "router configured" : "router not configured",
      config.router_configured ? "good" : "warn")}
    ${pill(config.worker_enabled ? "worker enabled" : "worker disabled",
      config.worker_enabled ? "good" : "warn")}
    ${pill(config.enabled ? "review enabled" : "review disabled", config.enabled ? "good" : "")}
  </div>`;
  const archivedNote = archived ? `<div class="alert notice" style="cursor:default">
    <div class="a-main">
      <div class="a-title">Archived project</div>
      <div class="a-detail">Restore this project before enabling automatic PR review.</div>
    </div>
  </div>` : "";
  const disabledNote = config.enabled ? "" : `<div class="muted" style="font-size:11.5px">
    Automatic review is disabled; webhook deliveries are ignored until you enable it and save.
  </div>`;
  const readinessNote = config.router_configured && config.worker_enabled ? ""
    : `A configured router and enabled worker are required before queued jobs can run.`;
  const body = `<div class="stack" style="gap:12px">
    <div class="muted" style="font-size:12px">When enabled, GitHub pull_request webhooks queue
      an AI review and post the result back to the pull request.</div>
    ${readiness}
    ${archivedNote}
    ${disabledNote}
    ${field("Webhook URL", `<div class="row">
      <input id="review-webhook-url" readonly value="${attr(config.webhook_url || "")}"
        placeholder="Not available yet">
      <button class="btn sm" id="review-copy-webhook" type="button"
        ${config.webhook_url ? "" : "disabled"}>Copy</button></div>`,
      "Add this URL as a GitHub repository webhook with content type application/json.",
      { forId: "review-webhook-url" })}
    <label class="row" style="font-size:12px">
      <input type="checkbox" id="review-enabled" ${config.enabled ? "checked" : ""}>
      Enable automatic PR review</label>
    ${field("Repository", `<input id="review-repo" autocomplete="off"
      value="${attr(config.repo_remote || project.project.repo_remote || "")}"
      placeholder="github.com/owner/repo">`,
      `Accepts github.com/owner/repo, full URLs or git@github.com:owner/repo.git. ` +
      `Stored normalized as github.com/owner/repo.`, { forId: "review-repo" })}
    ${field("Trigger actions", `<div class="row" role="group"
      aria-labelledby="review-actions-label"
      style="flex-wrap:wrap;gap:12px;font-size:12px">
      ${REVIEW_ACTIONS.map((action) => `<label class="row" style="gap:5px">
        <input type="checkbox" data-review-action="${attr(action.key)}"
          value="${attr(action.key)}" ${selectedActions.has(action.key) ? "checked" : ""}>
        ${esc(action.label)}</label>`).join("")}
    </div>`, "GitHub pull_request actions that enqueue a review.",
      { labelId: "review-actions-label" })}
    ${field("Base branches", `<textarea id="review-base-branches" rows="2"
      style="min-height:54px"
      placeholder="main, release/*">${esc(baseBranches.join(", "))}</textarea>`,
      "Comma, space or newline separated. Leave empty to review PRs targeting any branch.",
      { forId: "review-base-branches" })}
    <div class="field-row">
      ${field("Selection mode", reviewModeHtml(selectionKind),
        "How the worker chooses which model reviews the pull request.",
        { labelId: "review-mode-label" })}
      <div id="review-job-wrap">${field("Job profile",
        select("review-job-profile", profileSelectOptions, selectedProfile),
        "Uses the job profile's base preset attribution and reasoning settings.",
        { forId: "review-job-profile" })}</div>
      <div id="review-model-wrap">${field("Model",
        `<input id="review-model" list="review-presets" autocomplete="off"
          value="${attr(selectedModel)}" placeholder="provider/model">
        <datalist id="review-presets">${presets.map((preset) =>
          `<option value="${attr(preset)}"></option>`).join("")}</datalist>`,
        "Choose a router preset or type any model id.", { forId: "review-model" })}</div>
    </div>
    <div class="field-row">
      ${secretFieldHtml({
        id: "review-github-token",
        label: "GitHub token",
        clearId: "review-clear-token",
        clearLabel: "Clear stored token",
        state: tokenState,
        locked: config.github_token_locked,
        note: tokenNote,
      })}
      ${secretFieldHtml({
        id: "review-webhook-secret",
        label: "Webhook secret",
        clearId: "review-clear-secret",
        clearLabel: "Clear stored secret",
        state: secretState,
        locked: config.webhook_secret_locked,
        note: secretNote,
      })}
    </div>
    <div class="row" style="flex-wrap:wrap;gap:8px;align-items:center">
      <button class="btn primary" id="review-save" type="button">Save PR review</button>
      <button class="btn" id="review-test" type="button">Test connection</button>
      <span class="muted" id="review-test-status" role="status" aria-live="polite"
        aria-atomic="true" style="font-size:11.5px"></span>
    </div>
    <div class="muted" style="font-size:11px">Secrets are write-only. Test connection uses
      the saved configuration; save changes first.</div>
  </div>`;
  const note = "GitHub sends pull_request webhooks to the URL above; only selected actions and " +
    `base branches are queued.${readinessNote ? ` ${readinessNote}` : ""}`;
  return card({
    title: "Automatic PR review",
    meta: config.enabled ? "enabled" : "disabled",
    body,
    note,
  });
}

export function reviewPrUrl(repoRemote, prNumber) {
  const parts = githubRepoParts(repoRemote);
  const hasPr = prNumber != null && prNumber !== "";
  return parts && hasPr
    ? `https://github.com/${encodeURIComponent(parts.owner)}/${encodeURIComponent(parts.repo)}`
      + `/pull/${encodeURIComponent(String(prNumber))}`
    : "";
}

export function renderReviewJobCells(job) {
  const prNumber = job.pr_number;
  const hasPr = prNumber != null && prNumber !== "";
  const prText = hasPr ? `#${prNumber}` : "—";
  const prUrl = reviewPrUrl(job.repo_remote, prNumber);
  const prCell = prUrl
    ? `<a class="link mono" href="${attr(prUrl)}" target="_blank"
        rel="noopener noreferrer">${esc(prText)}</a>`
    : `<span class="mono">${esc(prText)}</span>`;
  const refsCell = job.base_ref || job.head_ref
    ? `<div class="stack" style="gap:1px">
        <span class="mono truncate" style="max-width:150px">${esc(job.base_ref || "—")}</span>
        <span class="sub mono truncate" style="max-width:150px">← ${esc(job.head_ref || "—")}</span>
      </div>`
    : `<span class="muted">—</span>`;
  const headSha = String(job.head_sha || "");
  const headCell = headSha
    ? `<span class="mono" title="${attr(headSha)}">${esc(headSha.slice(0, 8))}</span>`
    : `<span class="muted">—</span>`;
  const action = REVIEW_ACTIONS.find((item) => item.key === job.trigger_action);
  const triggerCell = job.trigger_action
    ? pill(action ? action.label : job.trigger_action)
    : `<span class="muted">—</span>`;
  const status = job.status || "queued";
  const statusCell = pill(status, REVIEW_STATUS_TONE[status] || "");
  const attempts = job.attempts == null ? 0 : job.attempts;
  const maxAttempts = job.max_attempts == null ? 0 : job.max_attempts;
  const attemptsCell = `<span class="num">${esc(`${attempts}/${maxAttempts}`)}</span>`;
  const requestedLabel = job.model
    ? `<span class="mono">${esc(job.model)}</span>`
    : job.job_profile
      ? `<span class="mono">job: ${esc(job.job_profile)}</span>`
      : `<span class="muted">—</span>`;
  const servedLabel = job.served_model
    ? `<span class="sub mono">served ${esc(job.served_model)}</span>` : "";
  const modelCell = `<div class="stack" style="gap:1px">${requestedLabel}${servedLabel}</div>`;
  const hasTokens = job.tokens_in != null || job.tokens_out != null;
  const tokenCount = Number(job.tokens_in || 0) + Number(job.tokens_out || 0);
  const tokenTitle = `in ${integer(job.tokens_in)} · out ${integer(job.tokens_out)}`;
  const usageParts = [];
  if (hasTokens) {
    usageParts.push(
      `<span class="num" title="${attr(tokenTitle)}">${esc(compact(tokenCount))} tok</span>`,
    );
  }
  if (job.cost_usd != null && job.cost_usd !== "") {
    usageParts.push(`<span class="sub num">${esc(usd(job.cost_usd, { precise: true }))}</span>`);
  }
  const usageCell = usageParts.length
    ? `<div class="stack" style="gap:1px">${usageParts.join("")}</div>`
    : `<span class="muted">—</span>`;
  const createdCell = `<span class="muted"
    title="${attr(dateTime(job.created_at))}">${esc(ago(job.created_at))}</span>`;
  const errorCode = job.error_code
    ? `<span class="mono truncate" style="display:block;max-width:220px"
        title="${attr(job.error_code)}">${esc(job.error_code)}</span>` : "";
  const errorMessage = job.error
    ? `<span class="sub truncate" style="display:block;max-width:220px"
        title="${attr(job.error)}">${esc(job.error)}</span>` : "";
  const errorCell = errorCode || errorMessage
    ? `<div class="stack" style="gap:1px">${errorCode}${errorMessage}</div>`
    : `<span class="muted">—</span>`;
  const retryCell = job.status === "failed" && job.id
    ? `<button class="btn sm" type="button" data-retry="${attr(job.id)}">Retry</button>`
    : "";
  return [
    prCell, refsCell, triggerCell, headCell, statusCell, attemptsCell,
    modelCell, usageCell, createdCell, errorCell, retryCell,
  ];
}

function renderReviewJobsCard(jobs, jobsError = "") {
  const list = Array.isArray(jobs) ? jobs : [];
  const built = table({
    columns: [
      { label: "PR" }, { label: "Refs" }, { label: "Trigger" }, { label: "Head" },
      { label: "Status" }, { label: "Attempts", num: true }, { label: "Model" },
      { label: "Usage" }, { label: "Created" }, { label: "Error" }, { label: "" },
    ],
    rows: list.map((job) => ({
      cells: renderReviewJobCells(job),
      href: reviewPrUrl(job.repo_remote, job.pr_number),
    })),
    compact: true,
    empty: empty({
      title: "No PR review jobs yet",
      sub: "Point a GitHub webhook at this project's webhook URL to queue reviews.",
    }),
  });
  const errorNote = jobsError ? `<div class="muted" style="padding:10px 12px;font-size:11.5px">
    Could not refresh jobs: ${esc(jobsError.message || String(jobsError))}
  </div>` : "";
  return card({
    title: "Recent PR review jobs",
    meta: `${list.length} job${list.length === 1 ? "" : "s"}`,
    actions: `<button class="btn sm" id="review-refresh-jobs" type="button">Refresh</button>`,
    body: errorNote + built.html,
    flush: true,
    note: "Retry requeues failed jobs. Usage and cost are never rewritten.",
  });
}

function renderReview(project, config, jobs, jobsError = "") {
  return `<div class="stack" style="gap:16px">
    ${renderReviewConfig(project, config)}
    <div id="review-jobs">${renderReviewJobsCard(jobs, jobsError)}</div>
  </div>`;
}

function applyReviewMode(root, mode) {
  const isJob = mode === "job";
  const jobWrap = root.querySelector("#review-job-wrap");
  const modelWrap = root.querySelector("#review-model-wrap");
  const jobSelect = root.querySelector("#review-job-profile");
  const modelInput = root.querySelector("#review-model");
  if (jobWrap) jobWrap.style.display = isJob ? "" : "none";
  if (modelWrap) modelWrap.style.display = isJob ? "none" : "";
  if (jobSelect) jobSelect.disabled = !isJob;
  if (modelInput) modelInput.disabled = isJob;
}

function wireReview(host, key, project, initialConfig, initialJobs, initialJobsError) {
  let config = initialConfig;
  let jobs = initialJobs || [];
  let jobsError = initialJobsError || null;
  const root = host.querySelector("#review-root");
  const query = () => `key=${encodeURIComponent(key)}`;

  const reloadJobs = async ({ quiet = false } = {}) => {
    try {
      const data = await api.get(`/pr-review/jobs?${query()}&limit=25`);
      jobs = data.jobs || [];
      jobsError = null;
    } catch (error) {
      jobsError = error;
      if (!quiet) toast(error.message, "err");
    }
    const container = root.querySelector("#review-jobs");
    if (container) container.innerHTML = renderReviewJobsCard(jobs, jobsError);
    bindJobs();
  };

  const reloadReview = async () => {
    const data = await fetchReview(key);
    config = data.config;
    jobs = data.jobs;
    jobsError = data.jobsError;
    root.innerHTML = renderReview(project, config, jobs, jobsError);
    bind();
  };

  const bindJobs = () => {
    root.querySelectorAll("#review-jobs tbody tr[data-href]").forEach((row) => {
      row.addEventListener("click", (event) => {
        if (event.target.closest("button, a, input, select")) return;
        window.open(row.dataset.href, "_blank", "noopener,noreferrer");
      });
    });
    root.querySelectorAll("[data-retry]").forEach((button) => {
      button.addEventListener("click", async (event) => {
        event.stopPropagation();
        const jobId = button.dataset.retry;
        button.disabled = true;
        try {
          await api.post(`/pr-review/jobs/${encodeURIComponent(jobId)}/retry?${query()}`);
          toast("PR review job requeued", "good");
          await reloadJobs({ quiet: true });
        } catch (error) {
          toast(error.message, "err");
          button.disabled = false;
        }
      });
    });
    const refresh = root.querySelector("#review-refresh-jobs");
    if (refresh) {
      refresh.addEventListener("click", async () => {
        refresh.disabled = true;
        try {
          await reloadJobs();
        } catch (error) {
          toast(error.message, "err");
        } finally {
          refresh.disabled = false;
        }
      });
    }
  };

  const bind = () => {
    let mode = config.selection_kind === "job" ? "job" : "model";
    applyReviewMode(root, mode);
    const modeSeg = root.querySelector("#review-mode-seg");
    if (modeSeg) {
      modeSeg.querySelectorAll("button").forEach((button) => {
        button.addEventListener("click", () => {
          mode = button.dataset.value === "job" ? "job" : "model";
          modeSeg.querySelectorAll("button").forEach((item) => {
            const active = item === button;
            item.classList.toggle("active", active);
            item.setAttribute("aria-pressed", String(active));
          });
          applyReviewMode(root, mode);
        });
      });
    }
    root.querySelector("#review-copy-webhook")?.addEventListener("click", async () => {
      const input = root.querySelector("#review-webhook-url");
      const url = input ? input.value : "";
      if (!url) {
        toast("No webhook URL available", "err");
        return;
      }
      try {
        await navigator.clipboard.writeText(url);
        toast("Webhook URL copied", "good");
      } catch {
        if (input) {
          input.select();
          if (typeof input.setSelectionRange === "function") {
            input.setSelectionRange(0, url.length);
          }
        }
        toast("Select the URL and copy it manually", "err");
      }
    });
    root.querySelector("#review-save")?.addEventListener("click", async () => {
      const saveButton = root.querySelector("#review-save");
      const status = root.querySelector("#review-test-status");
      const tokenInput = root.querySelector("#review-github-token");
      const secretInput = root.querySelector("#review-webhook-secret");
      const clearToken = root.querySelector("#review-clear-token");
      const clearSecret = root.querySelector("#review-clear-secret");
      const payload = buildPrReviewPayload({
        enabled: Boolean(root.querySelector("#review-enabled")?.checked),
        repo_remote: root.querySelector("#review-repo")?.value || "",
        trigger_actions: [...root.querySelectorAll("[data-review-action]:checked")]
          .map((input) => input.value),
        base_branches: parseBranchList(root.querySelector("#review-base-branches")?.value),
        selection_kind: mode,
        model: root.querySelector("#review-model")?.value || "",
        job_profile: root.querySelector("#review-job-profile")?.value || "",
        github_token: tokenInput ? tokenInput.value : "",
        webhook_secret: secretInput ? secretInput.value : "",
        clear_github_token: Boolean(clearToken && clearToken.checked),
        clear_webhook_secret: Boolean(clearSecret && clearSecret.checked),
      });
      saveButton.disabled = true;
      if (status) status.textContent = "Saving…";
      try {
        const updated = await api.put(`/pr-review?${query()}`, payload);
        if (updated && typeof updated === "object") config = { ...config, ...updated };
        toast("PR review settings saved", "good");
        try {
          await reloadReview();
        } catch (error) {
          root.innerHTML = renderReview(project, config, jobs, jobsError);
          bind();
          toast(`Saved, but could not reload: ${error.message}`, "err");
        }
      } catch (error) {
        if (status) status.innerHTML = reviewStatusHtml(false, error.message);
        toast(error.message, "err");
      } finally {
        saveButton.disabled = false;
      }
    });
    root.querySelector("#review-test")?.addEventListener("click", async () => {
      const testButton = root.querySelector("#review-test");
      const status = root.querySelector("#review-test-status");
      testButton.disabled = true;
      if (status) status.textContent = "Testing…";
      try {
        const result = await api.post(`/pr-review/test?${query()}`);
        const ok = Boolean(result && result.ok);
        const message = (result && (result.message || result.error))
          || (ok ? "GitHub connection ok" : "GitHub connection failed");
        if (status) status.innerHTML = reviewStatusHtml(ok, message);
        toast(message, ok ? "good" : "err");
      } catch (error) {
        if (status) status.innerHTML = reviewStatusHtml(false, error.message);
        toast(error.message, "err");
      } finally {
        testButton.disabled = false;
      }
    });
    bindJobs();
  };

  bind();
}

function shareDialog(project, reload) {
  modal({
    title: "Share this project",
    subtitle: "A read-only link with weekly and monthly intervals. No settings, no other projects.",
    body: htmlTag`<div class="stack" style="gap:12px" id="share-body">
      ${raw(field("Label", `<input id="share-label" placeholder="e.g. for Nik">`))}
      ${raw(field("Expires", `<input id="share-expires" type="date">`, "Leave empty for no expiry."))}
      <div class="row"><button class="btn primary" id="share-create">Create link</button></div>
      <div id="share-result"></div>
      <div id="share-list" class="muted">Loading existing links…</div>
    </div>`,
    actions: [{ label: "Close" }],
    onClose: reload,
  });
  const root = document.getElementById("modals");
  root.querySelector("#share-create").addEventListener("click", async () => {
    const label = root.querySelector("#share-label").value.trim();
    const expires = root.querySelector("#share-expires").value;
    try {
      const result = await api.post("/settings/shares", {
        project_key: project.project.key, label: label || undefined,
        expires_at: expires || undefined,
      });
      const url = result.share.absolute_url;
      root.querySelector("#share-result").innerHTML = `<div class="field">
        <label>Read-only link</label>
        <div class="row"><input id="share-url" readonly value="${attr(url)}">
        <button class="btn sm" id="share-copy">Copy</button></div>
        <span class="hint">Anyone with this link can see this project's summary, spend, commits and sessions.</span></div>`;
      root.querySelector("#share-copy").addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(url); toast("Link copied", "good"); }
        catch { root.querySelector("#share-url").select(); }
      });
      loadShares();
    } catch (error) {
      toast(error.message, "err");
    }
  });
  const loadShares = async () => {
    try {
      const data = await api.get(`/settings/shares?project_key=${encodeURIComponent(project.project.key)}`);
      const shares = data.shares || [];
      const host = root.querySelector("#share-list");
      host.innerHTML = shares.length ? `<div class="eyebrow" style="margin:14px 0 6px">Existing links</div>
        <div class="list">${shares.map((share) => `<div class="list-item">
          <div class="li-main"><div class="li-title mono">${esc(share.prefix)}</div>
          <div class="li-sub">${esc(share.label || "no label")} · created ${dateShort(share.created_at)}
            ${share.expires_at ? `· expires ${dateShort(share.expires_at)}` : ""}</div></div>
          <button class="btn sm danger" data-revoke="${attr(share.id)}">Revoke</button></div>`).join("")}</div>` : "";
      host.querySelectorAll("[data-revoke]").forEach((button) => {
        button.addEventListener("click", async () => {
          if (!(await confirmDialog({ title: "Revoke this link?", body: "The URL stops working immediately.", confirmLabel: "Revoke", danger: true }))) return;
          try { await api.del(`/settings/shares/${button.dataset.revoke}`); toast("Link revoked"); loadShares(); }
          catch (error) { toast(error.message, "err"); }
        });
      });
    } catch (error) {
      root.querySelector("#share-list").textContent = error.message;
    }
  };
  loadShares();
}

function renameDialog(project, reload) {
  modal({
    title: "Rename project",
    body: htmlTag`<div class="stack" style="gap:12px">
      ${raw(field("Display name", `<input id="rename-name" value="${attr(project.project.display_name || "")}">`))}
      ${raw(field("Colour", `<input id="rename-color" value="${attr(project.project.color || "")}" placeholder="#7c8cff">`))}
    </div>`,
    actions: [{ label: "Cancel" }, { label: "Save", class: "primary", onClick: async (root) => {
      try {
        await api.patch(`/project?key=${encodeURIComponent(project.project.key)}`, {
          display_name: root.querySelector("#rename-name").value.trim(),
          color: root.querySelector("#rename-color").value.trim() || null,
        });
        toast("Project updated", "good");
        reload();
      } catch (error) { toast(error.message, "err"); return false; }
    } }],
  });
}

async function archiveProject(project) {
  const ok = await confirmDialog({
    title: "Hide this project?",
    body: "It disappears from the Projects list and attention checks. Requests, coding time, budgets and commits are kept, and you can restore it later from Projects → Show archived.",
    confirmLabel: "Hide project",
    danger: true,
  });
  if (!ok) return;
  try {
    await api.del(`/project?key=${encodeURIComponent(project.project.key)}`);
    toast("Project archived", "good");
    navigate("/projects");
  } catch (error) { toast(error.message, "err"); }
}

async function restoreProject(project, reload) {
  try {
    await api.post(`/project/restore?key=${encodeURIComponent(project.project.key)}`);
    toast("Project restored", "good");
    reload();
  } catch (error) { toast(error.message, "err"); }
}

export async function render(host, ctx) {
  let key = ctx.params.key;
  if (!key) {
    host.innerHTML = errorBox({ message: "A project key is required: /p?key=…" });
    return;
  }
  const days = rangeDays(ctx.range);
  const tab = TABS.some((item) => item.key === ctx.params.tab) ? ctx.params.tab : "overview";
  const bucket = BUCKETS.some((item) => item.key === ctx.params.bucket) ? ctx.params.bucket : "day";
  let project;
  try {
    project = await api.get(`/project?key=${encodeURIComponent(key)}&days=${days}`);
  } catch (error) {
    host.innerHTML = pageHead({ title: "Project not found", subtitle: esc(shortKey(key)) })
      + errorBox(error, `<a class="btn" href="/projects" data-link>Back to projects</a>`);
    return;
  }
  // Old keys and roots are aliases after a merge; use the canonical key for
  // child requests, links and actions so an old bookmark still works fully.
  key = project.project.key;
  document.title = `${project.project.display_name || key} · NikTrack`;
  const crumb = document.querySelector("#crumbs strong");
  if (crumb) crumb.textContent = shortKey(key);
  const bucketSeg = segmented(BUCKETS, bucket, (value) => navigate(projectPath(key, {
    tab, range: ctx.range, bucket: value === "day" ? undefined : value,
  })));
  const reviewPromise = tab === "review"
    ? fetchReview(key).then((data) => ({ data }), (error) => ({ error }))
    : Promise.resolve(null);
  const [featuresData, suggestionsData, check, sessionsData, requestsData, reviewResult] =
    await Promise.all([
      api.get(`/features?project_key=${encodeURIComponent(key)}&days=${days}`)
        .catch(() => ({ features: [] })),
      api.get(`/features/suggest?project_key=${encodeURIComponent(key)}`)
        .catch(() => ({ suggestions: [] })),
      api.get(`/budget/check?project_key=${encodeURIComponent(key)}&include_branches=true`)
        .catch(() => ({ budgets: [] })),
      api.get(`/sessions?days=${days}&project_key=${encodeURIComponent(key)}`)
        .catch(() => ({ sessions: [] })),
      tab === "requests"
        ? api.get(`/usage?project_key=${encodeURIComponent(key)}&days=${days}&limit=200`)
          .catch(() => ({ usage: [] }))
        : Promise.resolve({ usage: [] }),
      reviewPromise,
    ]);
  const features = featuresData.features || [];
  const suggestions = suggestionsData.suggestions || [];
  const sessions = sessionsData.sessions || [];
  const requests = requestsData.usage || [];
  const review = reviewResult && reviewResult.data ? reviewResult.data : null;
  const reviewError = reviewResult && reviewResult.error ? reviewResult.error : null;
  const tabs = `<div class="tabs" role="navigation" aria-label="Project sections">${
    TABS.map((item) => {
      const active = tab === item.key;
      const href = tabHref(key, item.key, ctx.range, bucket);
      return `<a href="${href}" data-link class="${active ? "active" : ""}"${
        active ? ' aria-current="page"' : ""}>${item.label}</a>`;
    }).join("")}</div>`;

  let body = "";
  if (tab === "overview") body = renderOverview(project, check, days, bucket, ctx.range);
  if (tab === "requests") body = renderRequests(requests);
  if (tab === "commits") body = renderCommits(project);
  if (tab === "sessions") body = renderSessions(sessions, project);
  if (tab === "features") {
    body = renderFeatures(project, features, suggestions, days, bucket, ctx.range);
  }
  if (tab === "budgets") body = renderBudgets(project, check, features, days);
  if (tab === "review") {
    if (reviewError || !review) {
      body = errorBox(reviewError || new Error("Could not load PR review"),
        `<button class="btn" id="review-retry-load" type="button">Retry</button>`);
    } else {
      body = `<div id="review-root">
        ${renderReview(project, review.config, review.jobs, review.jobsError)}
      </div>`;
    }
  }

  const showBucket = tab === "overview" || tab === "features";
  const rangeActive = Number(project.totals.active_s || 0);
  const totalActive = Number(project.totals.active_s_total ?? rangeActive);
  const activeNote = rangeActive < 1 && totalActive > rangeActive
    ? `${dur(totalActive)} all time` : `${dur(rangeActive)} active`;
  const archived = Boolean(project.project.archived);
  const archivedBanner = archived ? `<div class="alert notice" style="margin-bottom:16px;cursor:default">
    <div class="a-main">
      <div class="a-title">Archived project</div>
      <div class="a-detail">Hidden from the Projects list and attention checks. All requests, coding time, budgets and commits are still here.</div>
    </div>
    <button class="btn sm primary" id="restore-project">Restore project</button>
  </div>` : "";
  host.innerHTML = pageHead({
    eyebrow: "Project",
    title: project.project.display_name || key,
    subtitle: `<span class="mono">${esc(key)}</span> · ${activeNote} · ${integer(project.totals.commits)} commits${archived ? " · archived" : ""}`,
    actions: `<div class="row">
      ${showBucket ? bucketSeg.html : ""}
      <a class="btn sm" href="/spend?range=${ctx.range}" data-link>Spend</a>
      ${archived ? "" : `<button class="btn sm" id="share-project">Share</button>
      <button class="btn sm" id="rename-project">Rename</button>
      <button class="btn sm danger" id="delete-project">Delete</button>`}</div>`,
  }) + archivedBanner + tabs + body;

  // Wire tables that need row handlers (commits, sessions) and chart links.
  host.querySelectorAll(".tbl tbody tr").forEach((row) => {
    if (!row.dataset.clickable) {
      row.dataset.clickable = "1";
    }
  });
  bindChart(host);
  if (showBucket) bucketSeg.bind(host);
  host.querySelector("#share-project")?.addEventListener("click", () => shareDialog(project, () => ctx.reload()));
  host.querySelector("#rename-project")?.addEventListener("click", () => renameDialog(project, () => ctx.reload()));
  host.querySelector("#delete-project")?.addEventListener("click", () => archiveProject(project));
  host.querySelector("#restore-project")?.addEventListener("click", () => restoreProject(project, () => ctx.reload()));

  if (tab === "review") {
    if (reviewError || !review) {
      host.querySelector("#review-retry-load")?.addEventListener("click", () => ctx.reload());
    } else {
      wireReview(host, key, project, review.config, review.jobs, review.jobsError);
    }
  }

  if (tab === "commits") {
    const rows = [...host.querySelectorAll(".tbl tbody tr")];
    rows.forEach((row, index) => {
      row.addEventListener("click", () => {
        const commit = (project.commits || [])[index];
        if (commit) openCommit(key, commit.sha, () => ctx.reload());
      });
    });
  }
  if (tab === "requests") {
    [...host.querySelectorAll(".tbl tbody tr")].forEach((row, index) => {
      const event = requests[index];
      if (event) row.addEventListener("click", () => openRequest(event));
    });
  }
  if (tab === "sessions") {
    [...host.querySelectorAll(".tbl tbody tr")].forEach((row, index) => {
      const session = sessions[index];
      if (!session) return;
      row.addEventListener("click", () => {
        openInspector({
          title: session.session_id || "Session",
          subtitle: `${esc(project.project.display_name)} · ${ago(session.last_seen)}`,
          body: kv([
            ["Branch", session.branch || "—"], ["Model", session.model || "—"],
            ["Device", session.device || "—"], ["Tool", session.tool || "—"],
            ["Job", session.job || "—"], ["Requests", integer(session.requests)],
            ["Tokens", compact(session.tokens)], ["Cost", usd(session.cost, { precise: true })],
            ["First seen", dateTime(session.first_seen)], ["Last seen", dateTime(session.last_seen)],
          ]),
        });
      });
    });
  }
  if (tab === "features") {
    [...host.querySelectorAll("#features-known tbody tr")].forEach((row, index) => {
      const feature = features[index];
      if (!feature) return;
      row.addEventListener("click", () => openFeature(feature.id, days, bucket));
    });
    host.querySelectorAll("[data-delete-feature]").forEach((button) => {
      button.addEventListener("click", async (event) => {
        event.stopPropagation();
        const feature = features.find((item) => item.id === button.dataset.deleteFeature);
        if (!feature) return;
        const confirmed = await confirmDialog({
          title: `Delete ${feature.name}?`,
          body: "Its branch, commit and session links go with it, and so do budgets scoped to this feature. Usage history stays intact — requests simply stop being grouped under it.",
          confirmLabel: "Delete",
          danger: true,
        });
        if (!confirmed) return;
        button.disabled = true;
        try {
          await api.del(`/features/${encodeURIComponent(feature.id)}`);
          toast(`Deleted ${feature.name}`, "good");
          ctx.reload();
        } catch (error) {
          toast(error.message, "err");
          button.disabled = false;
        }
      });
    });
    const newButton = host.querySelector("#new-feature");
    if (newButton) newButton.addEventListener("click", () => {
      modal({
        title: "New feature",
        subtitle: "Group branches, commits and sessions under one name.",
        body: htmlTag`<div class="stack" style="gap:12px">
          ${raw(field("Name", `<input id="feature-name" placeholder="Checkout v2">`))}
          ${raw(field("Branch", `<input id="feature-branch" placeholder="feat/checkout-v2">`, "Optional; you can link more later."))}
        </div>`,
        actions: [{ label: "Cancel" }, { label: "Create", class: "primary", onClick: async (root) => {
          const name = root.querySelector("#feature-name").value.trim();
          if (!name) { toast("Name the feature", "err"); return false; }
          try {
            await api.post("/features", { project_key: key, name,
              branch: root.querySelector("#feature-branch").value.trim() || undefined });
            toast("Feature created", "good");
            ctx.reload();
          } catch (error) { toast(error.message, "err"); return false; }
        } }],
      });
    });
    host.querySelectorAll("[data-suggest]").forEach((button) => {
      button.addEventListener("click", async (event) => {
        event.stopPropagation();
        const suggestion = suggestions.find((item) => item.slug === button.dataset.suggest);
        if (!suggestion) return;
        button.disabled = true;
        try {
          const created = await api.post("/features", { project_key: key, name: suggestion.name, slug: suggestion.slug });
          for (const branch of suggestion.branches) {
            await api.post(`/features/${created.feature.id}/links`, { kind: "branch", value: branch, source: "auto" });
          }
          toast(`Created ${suggestion.name}`, "good");
          ctx.reload();
        } catch (error) {
          toast(error.message, "err");
          button.disabled = false;
        }
      });
    });
  }
  if (tab === "budgets") {
    const save = host.querySelector("#budget-save");
    if (save) save.addEventListener("click", async () => {
      const rawLimit = host.querySelector("#budget-limit").value.trim();
      const limit = Number(rawLimit);
      if (rawLimit === "" || !Number.isFinite(limit) || limit < 0) {
        toast("Enter a limit of 0 or more", "err");
        return;
      }
      const feature = host.querySelector("#budget-feature").value;
      try {
        await api.post("/budgets", {
          project_key: key,
          branch: host.querySelector("#budget-branch").value.trim() || null,
          feature_id: feature || null,
          metric: host.querySelector("#budget-metric").value,
          period: host.querySelector("#budget-period").value,
          limit,
          warn_pct: Number(host.querySelector("#budget-warn").value || 80),
          hard_block: host.querySelector("#budget-block").checked,
        });
        toast("Budget saved", "good");
        ctx.reload();
      } catch (error) { toast(error.message, "err"); }
    });
    host.querySelectorAll("[data-delete]").forEach((button) => {
      button.addEventListener("click", async (event) => {
        event.stopPropagation();
        if (!(await confirmDialog({ title: "Delete this budget?", body: "The router stops enforcing it immediately.", confirmLabel: "Delete", danger: true }))) return;
        try { await api.del(`/budgets/${button.dataset.delete}`); toast("Budget deleted"); ctx.reload(); }
        catch (error) { toast(error.message, "err"); }
      });
    });
  }
}
