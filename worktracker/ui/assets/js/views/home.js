import { api } from "../api.js";
import {
  card, pageHead, stat, pill, dot, bar, ring, table, bindTable, empty, errorBox,
  heatmap, calendarGrid, sparkline, skeleton, toneFor, bindChart, lineChart, kv,
  openInspector,
} from "../ui.js";
import {
  usd, usdCompact, compact, integer, dur, pct, dateShort, dayLabel, ago, isoDay,
  budgetTone, projectPath, spendPath, severityRank, esc, attr,
} from "../lib.js";
import { navigate } from "../router.js";

function greeting() {
  const hour = new Date().getHours();
  if (hour < 5) return "Still working";
  if (hour < 12) return "Good morning";
  if (hour < 18) return "Good afternoon";
  return "Good evening";
}

function monthlyTarget(budgets) {
  return (budgets || []).filter((budget) => budget.period === "monthly")
    .reduce((total, budget) => total + Number(budget.limit || 0), 0);
}

function dailyTarget(budgets) {
  return (budgets || []).filter((budget) => budget.period === "daily")
    .reduce((total, budget) => total + Number(budget.limit || 0), 0);
}

export async function render(host, ctx) {
  host.innerHTML = pageHead({
    eyebrow: "Overview",
    title: `${greeting()}, Nik`,
    subtitle: new Date().toLocaleDateString(undefined, {
      weekday: "long", month: "long", day: "numeric" }),
  }) + `<div class="grid g4">${skeleton(2)}${skeleton(2)}${skeleton(2)}${skeleton(2)}</div>`;

  const [report, presence, heat, calendar, recent] = await Promise.all([
    api.get("/attention"),
    api.get("/presence").catch(() => ({ presence: [] })),
    api.get("/heatmap?days=28").catch(() => ({ cells: [] })),
    api.get("/calendar?days=365").catch(() => ({ cells: [] })),
    api.get("/window?minutes=30&bucket_minutes=5").catch(() => ({ recent: [] })),
  ]);

  const items = report.items || [];
  const monthTarget = monthlyTarget(report.budgets);
  const dayTarget = dailyTarget(report.budgets);
  const monthPct = monthTarget ? (report.month.cost / monthTarget) * 100 : null;
  const dayPct = dayTarget ? (report.today.cost / dayTarget) * 100 : null;
  const live = presence.presence || [];
  const weekCells = (calendar.cells || []).slice(-30);
  const verdict = items.find((item) => item.severity === "critical")
    ? { tone: "bad", title: "Something needs attention", sub: "A hard budget is blocking requests." }
    : items.find((item) => item.severity === "warning")
      ? { tone: "warn", title: "You are burning faster than planned", sub: "At least one budget is projected to be exceeded." }
      : { tone: "good", title: "You are on track", sub: "No budget is blocked or projected to overrun." };

  const attention = items.length
    ? `<div class="attention">${items.map((item) => `
        <a class="alert ${attr(item.severity)}" href="${attr(item.href)}" data-link>
          <div class="a-main">
            <div class="a-title">${esc(item.title)}</div>
            <div class="a-detail">${esc(item.detail)}</div>
          </div>
          <div class="a-value">${item.kind === "outlier" || item.kind === "projection"
            ? pct(item.value) : item.value && item.value <= 100 ? pct(item.value) : ""}</div>
          <span class="muted">→</span>
        </a>`).join("")}</div>`
    : `<div class="alert" style="cursor:default;border-left-color:var(--good)">
        <div class="a-main"><div class="a-title">Nothing needs attention</div>
        <div class="a-detail">Every configured budget is inside its warning line and no outlier request was seen in the last 24 hours.</div></div>
        ${dot("good")}</div>`;

  const budgetSub = monthPct == null
    ? `${usd(report.month.projected)} projected at month end`
    : `${pct(monthPct, 0)} of ${usd(monthTarget)} monthly target`;
  const todaySub = dayPct == null
    ? `${usd(report.today.burn_per_hour)}/h burn rate`
    : `${pct(dayPct, 0)} of ${usd(dayTarget)} daily target`;

  const projectRows = (report.projects || []).slice(0, 8).map((project) => {
    const href = projectPath(project.key, { tab: "budgets" });
    return {
      href,
      cells: [
        `<a class="link" href="${attr(href)}" data-link>${esc(project.name)}</a>`,
        `<span class="num">${usd(project.cost)}</span>`,
        project.budget_pct == null
          ? `<span class="faint">no budget</span>`
          : `<div class="row" style="justify-content:flex-end">${ring(project.budget_pct, budgetTone(project.budget_pct))}
             <span class="num">${pct(project.budget_pct)}</span></div>`,
        project.budget_projected_pct == null
          ? "—"
          : `<span class="num ${project.budget_projected_pct >= 100 ? "" : "muted"}">${pct(project.budget_projected_pct)}</span>`,
        `<span class="num">${integer(project.requests)}</span>`,
      ],
    };
  });
  const projectTable = table({
    columns: [{ label: "Project" }, { label: "Spend · 30d", num: true }, { label: "Budget" },
      { label: "Projected", num: true }, { label: "Requests", num: true }],
    rows: projectRows,
    empty: empty({ title: "No projects yet", sub: "Projects appear after the first attributed request." }),
  });

  const outlierRows = (report.outliers || []).slice(0, 6).map((outlier) => {
    const href = outlier.project_id ? projectPath(outlier.project_id, { range: "today" }) : "";
    return {
      href,
      cells: [
        `<span class="mono">${dateShort(outlier.ts)} ${new Date(outlier.ts).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</span>`,
        outlier.project_id ? `<a class="link" href="${attr(href)}" data-link>${esc(outlier.project_id)}</a>` : "—",
        `<span class="mono">${esc(outlier.model || "—")}</span>`,
        `<span class="num">${usd(outlier.cost)}</span>`,
      ],
    };
  });
  const outlierTable = table({
    columns: [{ label: "When" }, { label: "Project" }, { label: "Model" }, { label: "Cost", num: true }],
    rows: outlierRows,
    compact: true,
    empty: empty({ title: "No outliers", sub: "No request exceeded the p99 threshold or your hard cap." }),
  });

  const liveRows = (recent.recent || []).slice(0, 8).map((event) => [
    `<span class="t">${new Date(event.ts).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}</span>`,
    esc(event.project_id || "—"),
    `<span class="branch">${esc(event.branch || "—")}</span>`,
    `<span class="model">${esc(event.model || "—")}</span>`,
    `<span class="right">${compact(event.tokens)}</span>`,
    `<span class="right">${usd(event.cost)}</span>`,
  ]);

  host.innerHTML = pageHead({
    eyebrow: "Overview",
    title: `${greeting()}, Nik`,
    subtitle: new Date().toLocaleDateString(undefined, {
      weekday: "long", month: "long", day: "numeric" }),
    actions: `<span class="pill ${verdict.tone}">${dot(verdict.tone)}${verdict.title}</span>
      <a class="btn sm" href="/live" data-link>${dot("live")} Live</a>
      <a class="btn sm" href="${spendPath({ range: "30d" })}" data-link>Open spend</a>`,
  }) + `
  <div class="grid" style="gap:16px">
    ${card({ title: "Needs attention", meta: items.length ? `${items.length} item${items.length === 1 ? "" : "s"}` : "",
      body: attention })}
  </div>

  <div class="stat-grid" style="margin-top:16px">
    ${stat({ label: "Today", value: usd(report.today.cost), sub: todaySub,
      href: spendPath({ range: "today" }), tone: dayPct != null && dayPct >= 80 ? "warn" : "" })}
    ${stat({ label: "Month to date", value: usd(report.month.cost), sub: budgetSub,
      href: spendPath({ range: "30d" }), spark: sparkline(weekCells.map((cell) => cell.cost)) })}
    ${stat({ label: "Projected month end", value: usd(report.month.projected),
      sub: `elapsed ${pct(report.month.fraction * 100)} of the month`,
      href: "/spend?range=30d" })}
    ${stat({ label: "Requests today", value: integer(report.today.requests),
      sub: `${compact(report.today.tokens)} tokens · ${dur(report.today.active_s)} active` })}
    ${stat({ label: "Live sessions", value: integer(live.length),
      sub: live.length ? `${esc(live[0].project_key || "unassigned")} · ${ago(live[0].last_seen)}` : "nothing active now",
      href: "/live" })}
  </div>

  <div class="grid g-side" style="margin-top:16px">
    ${card({ title: "Projects by spend", meta: "last 30 days",
      actions: `<a class="btn sm ghost" href="/projects" data-link>All projects</a>`,
      body: projectTable.html, flush: true })}
    <div class="stack" style="gap:14px">
      ${card({ title: "Outliers", meta: `cap ${usd(report.outlier_cap)} · p99 ${usd(report.percentile_p99, { precise: true })}`,
        body: outlierTable.html, flush: true,
        note: `<a href="/spend?range=today&sort=cost" data-link>See all requests →</a>` })}
      ${card({ title: "Attribution", body: `<div class="row"><div class="stack" style="gap:2px">
        <span class="big num">${integer(report.attribution_gaps)}</span>
        <span class="muted">requests missing attribution in the last 24h</span></div>
        <a class="btn sm right" href="/settings?tab=attribution" data-link>Fix setup</a></div>` })}
    </div>
  </div>

  <div class="grid g2" style="margin-top:16px">
    ${card({ title: "Live now", meta: `${live.length} session${live.length === 1 ? "" : "s"}`,
      actions: `<a class="btn sm ghost" href="/live" data-link>Open live →</a>`,
      body: `<div class="feed">${(liveRows.length ? "" : `<div class="muted" style="padding:14px">No requests in the last 30 minutes.</div>`)}
        ${liveRows.length ? `<div class="feed-row feed-head"><span>Time</span><span>Project</span><span>Branch</span><span>Model</span><span class="right">Tokens</span><span class="right">Cost</span></div>` : ""}
        ${liveRows.map((row) => `<div class="feed-row" data-href="/live">${row.join("")}</div>`).join("")}
      </div>` })}
    ${card({ title: "Last 30 days", meta: `${usd(weekCells.reduce((total, cell) => total + Number(cell.cost || 0), 0))} total`,
      body: lineChart(weekCells.map((cell) => ({
        date: cell.date, cost: cell.cost, tokens: cell.tokens, requests: cell.requests,
      })), { hrefFor: (row) => `/spend?day=${row.date}` }) })}
  </div>

  <div class="grid g2" style="margin-top:16px">
    ${card({ title: "When you work", meta: "last 28 days · human + AI time",
      body: heatmap(heat.cells || [], { valueKey: "active_s" }) })}
    ${card({ title: "Year in activity", meta: "cost intensity · click a day",
      body: calendarGrid(calendar.cells || [], { hrefFor: (cell) => `/spend?day=${cell.date}` }),
      note: `Click any day to open its hourly breakdown.` })}
  </div>`;

  bindTable(host, projectTable);
  bindTable(host, outlierTable);
  bindChart(host);
  // live rows navigate to the live screen
  host.querySelectorAll(".feed-row[data-href]").forEach((row) => {
    row.addEventListener("click", () => navigate("/live"));
  });

  // The verdict pill is also the entry point to the full alert list.
  const pillNode = host.querySelector(".page-head .pill");
  if (pillNode && items.length) {
    pillNode.style.cursor = "pointer";
    pillNode.addEventListener("click", () => {
      openInspector({
        title: "Spend health",
        subtitle: `${items.length} ranked item${items.length === 1 ? "" : "s"}`,
        body: `<div class="attention">${items.sort((a, b) => severityRank(a.severity) - severityRank(b.severity))
          .map((item) => `<div class="alert ${attr(item.severity)}" data-href="${attr(item.href)}">
            <div class="a-main"><div class="a-title">${esc(item.title)}</div>
            <div class="a-detail">${esc(item.detail)}</div></div><span class="muted">→</span></div>`).join("")}</div>
          ${kv([["Today", usd(report.today.cost)], ["Month to date", usd(report.month.cost)],
                ["Projected", usd(report.month.projected)], ["Outlier cap", usd(report.outlier_cap)],
                ["p99 cost", usd(report.percentile_p99, { precise: true })]])}`,
      });
    });
  }
}
