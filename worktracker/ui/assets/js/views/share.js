import { api } from "../api.js";
import {
  card, stat, table, empty, lineChart, bindChart, errorBox, pill, kv,
} from "../ui.js";
import {
  usd, usdCompact, compact, integer, dur, pct, weekLabel, monthLabel, dateTime,
  dateShort, rangeDays, esc,
} from "../lib.js";

function bucketTable(rows, formatter) {
  return table({
    columns: [{ label: "Period" }, { label: "Requests", num: true }, { label: "Tokens", num: true },
      { label: "Cost", num: true }, { label: "Active", num: true }, { label: "Commits", num: true }],
    rows: rows.slice(-14).map((row) => [formatter(row.date || row.bucket),
      `<span class="num">${integer(row.requests)}</span>`,
      `<span class="num">${compact(row.tokens)}</span>`,
      `<span class="num">${usd(row.cost)}</span>`,
      `<span class="num">${dur(row.active_s)}</span>`,
      `<span class="num">${integer(row.commits)}</span>`]),
    compact: true,
    empty: empty({ title: "No data for this project" }),
  });
}

export async function render(host, ctx) {
  let data;
  try {
    data = await api.get(`/share/${encodeURIComponent(ctx.token)}`);
  } catch (error) {
    host.innerHTML = `<div class="share-shell">
      <div class="share-head"><div class="stack"><span class="eyebrow">NikTrack</span>
        <h1>Link unavailable</h1></div></div>
      ${errorBox(error, `<a class="btn" href="/">Open NikTrack</a>`)}
    </div>`;
    return;
  }
  const project = data.project.project;
  const totals = data.project.totals || {};
  const monthlyTable = bucketTable(data.monthly, monthLabel);
  const weeklyTable = bucketTable(data.weekly, weekLabel);
  const daily = data.daily || [];
  const chart = lineChart(daily.map((row) => ({
    date: row.date, cost: row.cost, tokens: row.tokens, requests: row.requests,
  })), { height: 220 });

  const features = (data.features || []).map((feature) => card({
    title: feature.name,
    meta: `${integer(feature.totals.requests)} requests · ${usd(feature.totals.cost)}`,
    body: `<div class="grid g2" style="gap:10px">
      <div>${bucketTable(feature.weekly, weekLabel).html}</div>
      <div>${bucketTable(feature.monthly, monthLabel).html}</div>
    </div>`,
    note: `${(feature.branches || []).map((branch) => `<span class="mono">${esc(branch.name)}</span>`).join(" · ") || "No branches linked"}`,
  })).join("");

  const commits = table({
    columns: [{ label: "Commit" }, { label: "Branch" }, { label: "AI cost", num: true }, { label: "Committed" }],
    rows: (data.project.commits || []).slice(0, 40).map((commit) => [
      `<div class="stack" style="gap:1px"><span class="primary">${esc((commit.message || "").split("\n")[0] || "(no message)")}</span>
        <span class="sub mono">${esc((commit.sha || "").slice(0, 10))}</span></div>`,
      `<span class="mono">${esc(commit.branch || "—")}</span>`,
      `<span class="num">${usd((commit.ai || {}).cost || 0)}</span>`,
      `<span class="muted">${dateTime(commit.committed_at)}</span>`,
    ]),
    compact: true,
    empty: empty({ title: "No commits in the last year" }),
  });

  host.innerHTML = `<div class="share-shell">
    <div class="share-head">
      <div class="stack" style="gap:4px;min-width:0">
        <span class="eyebrow">NikTrack · read-only</span>
        <h1>${esc(project.display_name || project.key)}</h1>
        <div class="muted mono">${esc(project.key)}</div>
      </div>
      <div class="right row">
        <span class="share-badge">${pill("Read only", "accent")} weekly &amp; monthly</span>
      </div>
    </div>

    <div class="stat-grid">
      ${stat({ label: "Spend · 12 months", value: usd(totals.cost), sub: `${integer(totals.requests)} requests` })}
      ${stat({ label: "Tokens", value: compact(totals.tokens), sub: "input + output" })}
      ${stat({ label: "Active time", value: dur(totals.active_s), sub: "human + AI" })}
      ${stat({ label: "Commits", value: integer(totals.commits), sub: "attributed in range" })}
    </div>

    <div class="grid" style="margin-top:16px">${card({ title: "Spend over the last year", body: chart })}</div>

    <div class="grid g2" style="margin-top:16px">
      ${card({ title: "Weekly", meta: "time and spend", body: weeklyTable.html, flush: true })}
      ${card({ title: "Monthly", meta: "time and spend", body: monthlyTable.html, flush: true })}
    </div>

    <div style="margin-top:16px">
      ${features ? `<div class="card-head" style="border:0;padding-left:0"><h2>Features</h2>
        <span class="meta">${(data.features || []).length} grouped</span></div>
        <div class="grid" style="gap:14px">${features}</div>`
        : card({ title: "Features", body: empty({ title: "No features grouped yet", sub: "The owner can group branches into features in NikTrack." }) })}
    </div>

    <div style="margin-top:16px">${card({ title: "Commits", meta: "last 40 in the last year", body: commits.html, flush: true })}</div>

    <div class="row muted" style="margin-top:20px;justify-content:space-between;font-size:11.5px">
      <span>Shared from NikTrack${data.link.label ? ` · ${esc(data.link.label)}` : ""}</span>
      <span>${data.link.expires_at ? `Link expires ${dateShort(data.link.expires_at)}` : "No expiry"}</span>
    </div>
  </div>`;
  bindChart(host);
}
