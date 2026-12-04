import { api } from "../api.js";
import {
  card, pageHead, stat, pill, table, bindTable, empty, barChart, lineChart, bindChart,
  segmented, bindSegmented, openInspector, kv, tint, dot, errorBox,
} from "../ui.js";
import {
  usd, usdCompact, compact, integer, pct, ratio, dayLabel, dateShort, dateTime,
  rangeDays, qs, projectPath, modelPath, spendPath, shortKey, ago, esc, attr,
} from "../lib.js";
import { navigate } from "../router.js";

const GROUPS = [
  { key: "project", label: "Project" },
  { key: "model", label: "Model" },
  { key: "provider", label: "Provider" },
  { key: "kind", label: "Kind" },
  { key: "device", label: "Device" },
  { key: "tool", label: "Tool" },
  { key: "branch", label: "Branch" },
  { key: "job", label: "Job" },
  { key: "day", label: "Day" },
];

function hrefForGroup(group, name, range) {
  if (group === "project" && name && name !== "(unassigned)") return projectPath(name, { range });
  if (group === "model" && name && name !== "(unknown)") return modelPath(name, { range });
  if (group === "day") return `/spend?day=${name}`;
  return "";
}

function cumulative(points, key) {
  let total = 0;
  return points.map((point) => {
    total += Number(point[key] || 0);
    return { ...point, [key]: total };
  });
}

export async function render(host, ctx) {
  const { range, params } = ctx;
  if (range === "live") {
    navigate("/live", { replace: true });
    return;
  }
  const days = rangeDays(range);
  const metric = ["cost", "tokens", "requests"].includes(params.metric) ? params.metric : "cost";
  const group = GROUPS.some((item) => item.key === params.by) ? params.by : "project";
  const cum = params.cum === "1";
  const day = params.day || "";

  const requests = [
    api.get(`/overview?days=${days}`),
    api.get(`/stats?days=${days}`),
    api.get(`/matrix?days=${days}`),
    api.get("/attention").catch(() => ({ outliers: [] })),
  ];
  if (day) requests.push(api.get(`/day?date=${day}`));
  if (range === "today" && !day) requests.push(api.get("/window?minutes=1440&bucket_minutes=30"));

  const [overview, stats, matrix, attention, dayData, windowData] = await Promise.all(requests);
  const totals = overview.totals || {};
  const sources = {
    project: stats.projects || [],
    model: overview.models || [],
    provider: (overview.breakdowns || {}).providers || [],
    kind: stats.kinds || [],
    device: stats.devices || [],
    tool: stats.tools || [],
    branch: stats.branches || [],
    job: stats.jobs || [],
    day: (overview.daily || []).map((item) => ({ ...item, name: item.date })),
  };
  const rows = sources[group] || [];

  let chart = "";
  if (dayData) {
    chart = barChart((dayData.cells || []).filter((cell) => cell.requests || cell.cost).map((cell) => ({
      t: cell.start, cost: cell.cost, requests: cell.requests, tokens: 0,
    })), {
      key: metric === "tokens" ? "requests" : metric, height: 210,
      xFormat: (value) => new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }),
    });
  } else if (windowData) {
    chart = barChart((windowData.buckets || []).map((bucket) => ({
      date: bucket.t, cost: bucket.cost, requests: bucket.requests, tokens: bucket.tokens,
    })), {
      key: metric, height: 210,
      xFormat: (value) => new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }),
    });
  } else {
    const series = cum ? cumulative(overview.daily || [], metric) : (overview.daily || []);
    chart = lineChart(series, {
      series: [{ key: metric, color: "#7c8cff", label: metric, fill: !cum }],
      height: 230,
      yFormat: metric === "cost" ? usdCompact : compact,
      hrefFor: (row) => `/spend?day=${row.date}`,
    });
  }

  const maxCost = Math.max(1, ...rows.map((row) => Number(row.cost || 0)));
  const tableRows = rows.map((row) => {
    const href = hrefForGroup(group, row.name, range);
    return {
      href,
      cells: [
        href
          ? `<a class="link" href="${attr(href)}" data-link>${esc(row.name ?? "—")}</a>`
          : `<span>${esc(row.name ?? "—")}</span>`,
        `<span class="num">${integer(row.requests)}</span>`,
        `<span class="num">${compact(row.tokens)}</span>`,
        `<span class="num">${usd(row.cost)}</span>`,
        `<span class="num">${usd(Number(row.cost || 0) / Math.max(1, Number(row.requests || 0)), { precise: true })}</span>`,
        `<div class="row" style="justify-content:flex-end;gap:8px">
          <span class="num">${pct(ratio(row.cost, maxCost) * (maxCost ? 1 : 0))}</span>
          <div class="bar" style="width:60px"><i style="width:${Math.max(2, ratio(row.cost, maxCost))}%"></i></div>
        </div>`,
      ],
    };
  });
  const breakdown = table({
    columns: [{ label: GROUPS.find((item) => item.key === group).label }, { label: "Requests", num: true },
      { label: "Tokens", num: true }, { label: "Cost", num: true }, { label: "$/req", num: true },
      { label: "Share", num: true }],
    rows: tableRows,
    empty: empty({ title: "Nothing in this range", sub: "Try a wider range or a different grouping." }),
  });

  // project × model matrix
  const projectTotals = new Map();
  const modelTotals = new Map();
  for (const cell of matrix.cells || []) {
    projectTotals.set(cell.project, (projectTotals.get(cell.project) || 0) + cell.cost);
    modelTotals.set(cell.model, (modelTotals.get(cell.model) || 0) + cell.cost);
  }
  const topProjects = [...projectTotals.entries()].sort((a, b) => b[1] - a[1]).slice(0, 10);
  const topModels = [...modelTotals.entries()].sort((a, b) => b[1] - a[1]).slice(0, 8);
  const cellMap = new Map((matrix.cells || []).map((cell) => [`${cell.project}\u0000${cell.model}`, cell]));
  const matrixMax = Math.max(1, ...[...cellMap.values()].map((cell) => cell.cost));
  const matrixRows = topProjects.map(([project]) => [
    `<a class="link" href="${attr(projectPath(project, { range }))}" data-link>${esc(project)}</a>`,
    ...topModels.map(([model]) => {
      const cell = cellMap.get(`${project}\u0000${model}`);
      if (!cell) return `<span class="faint">—</span>`;
      return `<a class="link" href="${attr(modelPath(model, { range }))}" data-link
        style="display:inline-block;min-width:56px;padding:2px 5px;border-radius:5px;background:${tint(cell.cost, matrixMax)};font-variant-numeric:tabular-nums"
        title="${attr(`${project} · ${model} · ${usd(cell.cost)} · ${cell.requests} requests`)}">${usdCompact(cell.cost)}</a>`;
    }),
  ]);
  const matrixTable = table({
    columns: [{ label: "Project" }, ...topModels.map(([model]) => ({ label: model.split("/").pop(), num: true }))],
    rows: matrixRows,
    compact: true,
    empty: empty({ title: "No cross-tab data" }),
  });

  const groupSeg = segmented(GROUPS, group, (value) => {
    navigate(spendPath({ range, metric, by: value, day: day || undefined, sort: params.sort }));
  });

  const outlierRows = (attention.outliers || []).slice(0, 12).map((outlier) => {
    const href = outlier.project_id ? projectPath(outlier.project_id, { range: "today" }) : "";
    return {
      href,
      cells: [
        href
          ? `<a class="link" href="${attr(href)}" data-link>${esc(outlier.project_id)}</a>`
          : `<span class="faint">—</span>`,
        outlier.model
          ? `<a class="link mono" href="${attr(modelPath(outlier.model, { range: "today" }))}" data-link>${esc(outlier.model)}</a>`
          : "—",
        esc(outlier.branch || "—"),
        `<span class="num">${usd(outlier.cost)}</span>`,
        `<span class="num">${integer(outlier.tokens_in + outlier.tokens_out)}</span>`,
        `<span class="muted">${dateTime(outlier.ts)}</span>`,
      ],
    };
  });
  const outlierTable = table({
    columns: [{ label: "Project" }, { label: "Model" }, { label: "Branch" }, { label: "Cost", num: true },
      { label: "Tokens", num: true }, { label: "When" }],
    rows: outlierRows,
    compact: true,
    empty: empty({ title: "No outliers in the last 24h" }),
  });

  const services = [
    ["Total cost", usd(totals.cost), `${integer(totals.requests)} requests`],
    ["Tokens", compact(totals.tokens), `${compact(totals.tokens_in || 0)} in · ${compact(totals.tokens_out || 0)} out`],
    ["Average request", usd(Number(totals.cost || 0) / Math.max(1, Number(totals.requests || 0)), { precise: true }), "cost per request"],
    ["Active time", "—", "loaded with the day view"],
  ];

  const heading = day
    ? `${new Date(`${day}T12:00:00`).toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric", year: "numeric" })}`
    : "Spend";

  host.innerHTML = pageHead({
    eyebrow: day ? "Day detail" : "Analyze",
    title: heading,
    subtitle: day ? "Ten-minute buckets for one local day." : `${GROUPS.find((item) => item.key === group).label} breakdown · last ${days === 730 ? "two years" : `${days} day${days === 1 ? "" : "s"}`}`,
    actions: day
      ? `<a class="btn sm" href="${spendPath({ range, by: group })}" data-link>← Back to range</a>`
      : `<div class="row">${groupSeg.html}
         <button class="chip ${cum ? "active" : ""}" id="cum">${cum ? "Cumulative" : "Daily"}</button>
         <a class="btn sm ${params.sort === "cost" ? "primary" : ""}" href="${spendPath({ range, by: group, sort: params.sort === "cost" ? undefined : "cost" })}" data-link>Outliers</a></div>`,
  }) + `
  <div class="stat-grid">
    ${stat({ label: "Cost", value: services[0][1], sub: services[0][2] })}
    ${stat({ label: "Tokens", value: services[1][1], sub: services[1][2] })}
    ${stat({ label: "Average request", value: services[2][1], sub: services[2][2] })}
    ${stat({ label: "Requests", value: integer(totals.requests), sub: `${(overview.daily || []).length} days with data` })}
    ${stat({ label: "Projects", value: integer((stats.projects || []).length), sub: "attributed in this range" })}
  </div>

  <div class="grid" style="margin-top:16px">
    ${card({ title: day ? "Ten-minute buckets" : metric === "cost" ? "Cost over time" : `${metric} over time`,
      actions: `<div class="seg" id="metric-seg">
        ${["cost", "tokens", "requests"].map((key) =>
          `<button data-value="${key}" class="${metric === key ? "active" : ""}">${key}</button>`).join("")}</div>`,
      body: chart })}
  </div>

  ${params.sort === "cost" ? `<div style="margin-top:16px">${card({
    title: "Outlier requests", meta: `p99 ${usd(attention.percentile_p99 || 0, { precise: true })} · cap ${usd(attention.outlier_cap || 0)}`,
    body: outlierTable.html, flush: true })}</div>` : ""}

  <div class="grid g-side" style="margin-top:16px">
    ${card({ title: `Spend by ${GROUPS.find((item) => item.key === group).label.toLowerCase()}`,
      meta: `${rows.length} rows`, body: breakdown.html, flush: true })}
    <div class="stack" style="gap:14px">
      ${card({ title: "Project × model", meta: "top 10 × top 8", body: matrixTable.html, flush: true })}
      ${card({ title: "Time split", body: `<div class="grid g2" style="gap:10px">
        ${timeCell("Human", stats.time ? stats.time.human_s : 0, "var(--human)")}
        ${timeCell("AI", stats.time ? stats.time.ai_s : 0, "var(--ai)")}
        ${timeCell("Mixed", stats.time ? stats.time.mixed_s : 0, "var(--warn)")}
        ${timeCell("Total active", stats.time ? stats.time.active_s : 0, "var(--accent)")}
      </div>` })}
    </div>
  </div>`;

  bindTable(host, breakdown);
  bindTable(host, matrixTable);
  bindTable(host, outlierTable);
  bindChart(host);
  groupSeg.bind(host);

  const cumButton = host.querySelector("#cum");
  if (cumButton) {
    cumButton.addEventListener("click", () => {
      navigate(spendPath({ range, metric, by: group, cum: cum ? undefined : "1", day: day || undefined }));
    });
  }
  host.querySelectorAll("#metric-seg button").forEach((button) => {
    button.addEventListener("click", () => {
      navigate(spendPath({ range, metric: button.dataset.value, by: group, day: day || undefined, cum: cum ? "1" : undefined }));
    });
  });
}

function timeCell(label, seconds, color) {
  return `<div class="stat" style="padding:10px 12px">
    <div class="label"><span class="dot" style="background:${color}"></span>${label}</div>
    <div class="value" style="font-size:17px">${compact(seconds / 60)}m</div>
  </div>`;
}
