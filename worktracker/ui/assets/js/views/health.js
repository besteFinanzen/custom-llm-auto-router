import { api } from "../api.js";
import {
  card, pageHead, stat, table, empty, errorBox, pill,
} from "../ui.js";
import { usd, dur, ago, integer, esc, attr } from "../lib.js";

let timer = null;

export function destroy() {
  if (timer) window.clearInterval(timer);
  timer = null;
}

const STATUS_TONE = {
  available: "good",
  cooling: "warn",
  blocked: "bad",
  disabled: "bad",
  unavailable: "bad",
};

function statusPill(status) {
  return pill(status || "unknown", STATUS_TONE[status] || "");
}

function effortLabel(efforts) {
  if (efforts === null || efforts === undefined) return "unknown";
  if (!efforts.length) return "unsupported";
  return efforts.join(", ");
}

function modelRows(models) {
  return (models || []).map((model) => [
    `<span class="mono">${esc(model.id)}</span>`,
    esc(model.provider || "—"),
    statusPill(model.status),
    model.cooldown_remaining > 0 ? dur(model.cooldown_remaining) : "—",
    model.failures ? `<span class="num">${integer(model.failures)}</span>` : "—",
    `<span class="truncate" title="${attr(model.reason || "")}">${esc(model.reason || "—")}</span>`,
    `<span class="num">${usd(model.cost_in)} / ${usd(model.cost_out)}</span>`,
    `<span class="num">${integer(model.context)}</span>`,
    model.tools ? "yes" : "no",
    `<span class="truncate">${esc(effortLabel(model.efforts))}</span>`,
  ]);
}

function providerRows(providers) {
  return (providers || []).map((provider) => {
    const balance = provider.balance || {};
    const b = balance.type || "none";
    let balanceLabel = b;
    if (b === "budget" && balance.daily_cost_usd != null) {
      balanceLabel += ` · $${balance.daily_cost_usd}/day`;
    } else if (b === "rate_only") {
      const parts = [];
      if (balance.daily_requests != null) parts.push(`${integer(balance.daily_requests)}/day`);
      if (balance.hourly_requests != null) parts.push(`${integer(balance.hourly_requests)}/h`);
      if (parts.length) balanceLabel += ` (${parts.join(" · ")})`;
    }
    return [
      `<span class="mono">${esc(provider.id)}</span>`,
      statusPill(provider.status),
      esc(balanceLabel),
      provider.failures ? `<span class="num">${integer(provider.failures)}</span>` : "—",
      `<span class="num">${integer(provider.models)}</span>`,
      `<span class="truncate" title="${attr(provider.last_error || "")}">${esc(provider.reason || "—")}</span>`,
    ];
  });
}

function routerRows(routers) {
  return (routers || []).map((router) => [
    `<span class="mono">${esc(router.id)}</span>`,
    router.available
      ? (router.cooling ? pill("cooling", "warn") : pill("available", "good"))
      : pill("unavailable", "bad"),
    `<span class="num">${integer(router.candidates)}</span>`,
    esc(router.effort || "model default"),
    `<span class="truncate">${esc(router.top_model || "—")}</span>`,
    router.approx_cost_per_1m == null ? "—" : `<span class="num">${usd(router.approx_cost_per_1m)}</span>`,
    `<span class="truncate">${esc(router.reason || "—")}</span>`,
  ]);
}

function errorRows(errors) {
  return (errors || []).map((error) => {
    const tried = (error.tried || []).map((item) => {
      if (typeof item === "string") return item;
      const status = item.status ? ` (${item.status})` : "";
      return `${item.id || "?"}${status}`;
    }).join(", ");
    const rejected = (error.rejected || []).map((item) => {
      if (typeof item === "string") return item;
      return `${item.id || "?"}: ${item.reason || "rejected"}`;
    }).join("; ");
    return [
      `<span title="${attr(error.ts || "")}">${esc(ago(error.ts))}</span>`,
      `<span class="mono truncate">${esc(error.requested || "—")}</span>`,
      esc(error.preset || error.chosen || "—"),
      `<span class="truncate" title="${attr(error.error || "")}">${esc(error.error || "—")}</span>`,
      `<span class="truncate" title="${attr(rejected)}">${esc(tried || "—")}</span>`,
    ];
  });
}

function body(data) {
  const counts = data.counts || {};
  const unavailable = (counts.blocked || 0) + (counts.disabled || 0)
    + (counts.unavailable || 0);
  const errors = data.errors || [];
  const providersDown = (data.providers || []).filter(
    (provider) => provider.status !== "available").length;

  const summary = `<div class="grid g4" style="margin-bottom:16px">
    ${stat({ label: "Available models", value: integer(counts.available || 0),
      sub: "ready to route", tone: "good" })}
    ${stat({ label: "Cooling down", value: integer(counts.cooling || 0),
      sub: "recover automatically", tone: (counts.cooling || 0) ? "warn" : "" })}
    ${stat({ label: "Unavailable", value: integer(unavailable),
      sub: "blocked or failing", tone: unavailable ? "bad" : "" })}
    ${stat({ label: "Providers down", value: integer(providersDown),
      sub: `${(data.routers || []).length} routers configured`,
      tone: providersDown ? "bad" : "good" })}
  </div>`;

  const modelsTable = table({
    columns: [
      { label: "Model" }, { label: "Provider" }, { label: "Status" },
      { label: "Cooldown", num: true }, { label: "Failures", num: true },
      { label: "Reason" }, { label: "$ in / out", num: true },
      { label: "Context", num: true }, { label: "Tools" }, { label: "Efforts" },
    ],
    rows: modelRows(data.models),
    compact: true,
    empty: empty({ title: "No models discovered",
      sub: "Check provider keys and the discovery policy." }),
  }).html;

  const providersTable = table({
    columns: [
      { label: "Provider" }, { label: "Status" }, { label: "Balance" },
      { label: "Failures", num: true }, { label: "Models", num: true },
      { label: "Reason" },
    ],
    rows: providerRows(data.providers),
    compact: true,
    empty: empty({ title: "No providers" }),
  }).html;

  const routersTable = table({
    columns: [
      { label: "Router" }, { label: "Status" }, { label: "Candidates", num: true },
      { label: "Effort" }, { label: "Top model" }, { label: "~ $/1M", num: true },
      { label: "Reason" },
    ],
    rows: routerRows(data.routers),
    compact: true,
    empty: empty({ title: "No routers" }),
  }).html;

  const errorsTable = table({
    columns: [
      { label: "When" }, { label: "Requested" }, { label: "Router" },
      { label: "Error" }, { label: "Tried" },
    ],
    rows: errorRows(errors),
    compact: true,
    empty: empty({ title: "No recent failures",
      sub: "The router has not recorded an error in this decision log." }),
  }).html;

  return `${summary}
    ${card({ title: "Recent router errors", meta: `${errors.length} shown`,
      body: errorsTable, flush: true })}
    ${card({ title: "Models", meta: `${(data.models || []).length} known`,
      body: modelsTable, flush: true })}
    <div class="grid g2" style="margin-top:16px">
      ${card({ title: "Providers", body: providersTable, flush: true })}
      ${card({ title: "Routers", body: routersTable, flush: true })}
    </div>`;
}

export async function render(host) {
  let loading = false;
  const load = async () => {
    if (loading) return;
    loading = true;
    const target = host.querySelector("#health-body");
    try {
      const data = await api.get("/settings/router/health?limit=20");
      if (target) target.innerHTML = body(data);
      const stamp = host.querySelector("#health-stamp");
      if (stamp) stamp.textContent = `checked ${ago(data.checked_at)}`;
    } catch (error) {
      if (target) target.innerHTML = errorBox(error);
    } finally {
      loading = false;
    }
  };

  host.innerHTML = pageHead({
    eyebrow: "Router",
    title: "Health",
    subtitle: "Which models, providers and routers can serve a request right now.",
    actions: `<span class="muted" id="health-stamp">checking…</span>
      <button class="btn sm" id="health-refresh">Refresh</button>`,
  }) + `<div id="health-body">${empty({ title: "Loading health…" })}</div>`;

  host.querySelector("#health-refresh").addEventListener("click", load);
  await load();
  if (timer) window.clearInterval(timer);
  timer = window.setInterval(load, 10000);
}
