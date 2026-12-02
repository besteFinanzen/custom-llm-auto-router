import { api } from "../api.js";
import {
  card, pageHead, stat, pill, table, bindTable, empty, lineChart, bindChart, toast,
  modal, field, kv, openInspector, errorBox, bar, segmented, bindSegmented,
} from "../ui.js";
import {
  usd, usdCompact, compact, integer, pct, ratio, rangeDays, qs, modelPath,
  projectPath, dateTime, ago, titleCase,
} from "../lib.js";
import { navigate } from "../router.js";

const TABS = [
  { key: "usage", label: "Usage" },
  { key: "catalog", label: "Catalog & presets" },
  { key: "benchmarks", label: "Benchmarks" },
];

async function renderDetail(host, ctx) {
  const model = ctx.params.model;
  const days = rangeDays(ctx.range);
  const [data, providers] = await Promise.all([
    api.get(`/model?model=${encodeURIComponent(model)}&days=${days}`),
    api.get(`/providers?days=${days}`).catch(() => ({ providers: [] })),
  ]);
  const totals = data.totals || {};
  const observed = data.observed || {};
  const provider = (providers.providers || []).find((item) =>
    (item.models || []).some((entry) => entry.model === model));
  const chart = lineChart((data.daily || []).map((row) => ({
    date: row.date, cost: row.cost, tokens: row.tokens, requests: row.requests,
  })), { height: 220, yFormat: usdCompact, series: [{ key: "cost", color: "#7c8cff", label: "Cost", fill: true }] });

  const groupTable = (title, rows, destination = null) => card({
    title,
    body: table({
      columns: [{ label: title }, { label: "Requests", num: true }, { label: "Tokens", num: true }, { label: "Cost", num: true }],
      rows: (rows || []).slice(0, 10).map((row) => [
        destination ? `<a class="link" href="${destination(row)}" data-link>${row.name || "—"}</a>` : (row.name || "—"),
        `<span class="num">${integer(row.requests)}</span>`,
        `<span class="num">${compact(row.tokens)}</span>`,
        `<span class="num">${usd(row.cost)}</span>`,
      ]),
      compact: true,
      empty: empty({ title: "No usage" }),
    }).html,
    flush: true,
  });

  host.innerHTML = pageHead({
    eyebrow: "Model",
    title: model,
    subtitle: `${provider ? provider.provider : "provider unknown"} · last ${days} days`,
    actions: `<a class="btn sm" href="/models?range=${ctx.range}" data-link>← All models</a>
      <a class="btn sm" href="/spend?range=${ctx.range}&by=model" data-link>Open in spend</a>`,
  }) + `
  <div class="stat-grid">
    ${stat({ label: "Cost", value: usd(totals.cost), sub: `${pct(provider ? (provider.models.find((item) => item.model === model) || {}).share || 0 : 0)} of all spend` })}
    ${stat({ label: "Requests", value: integer(totals.requests), sub: `${compact(totals.tokens)} tokens` })}
    ${stat({ label: "p95 latency", value: totals.latency_p95_ms != null ? `${integer(totals.latency_p95_ms)} ms` : "—", sub: totals.latency_p50_ms != null ? `p50 ${integer(totals.latency_p50_ms)} ms` : "" })}
    ${stat({ label: "Success", value: pct(totals.success_rate), sub: observed.rt_requests ? `${integer(observed.rt_requests)} router samples` : "no router samples" })}
    ${stat({ label: "TTFT p50", value: totals.ttft_p50_ms != null ? `${integer(totals.ttft_p50_ms)} ms` : "—", sub: "time to first token" })}
  </div>
  <div class="grid" style="margin-top:16px">${card({ title: "Cost over time", body: chart })}</div>
  <div class="grid g2" style="margin-top:16px">
    ${groupTable("Projects", data.projects, (row) => projectPath(row.name, { range: ctx.range }))}
    ${groupTable("Kinds", data.kinds)}
  </div>
  <div class="grid g3" style="margin-top:16px">
    ${groupTable("Devices", data.devices)}
    ${groupTable("Tools", data.tools)}
    ${groupTable("Jobs", data.jobs)}
  </div>`;
  bindChart(host);
}

async function renderUsage(host, ctx, providers) {
  const days = rangeDays(ctx.range);
  const [observedData, status] = await Promise.all([
    api.get(`/models?days=${days}`).catch(() => ({ observed: {} })),
    (ctx.me && ctx.me.app_mode === "all"
      ? fetch("/v1/status").then((response) => response.ok ? response.json() : null).catch(() => null)
      : Promise.resolve(null)),
  ]);
  const observed = observedData.observed || {};
  const balances = status && status.balances ? status.balances : {};
  const totalCost = Number(providers.total_cost || 0);
  const sections = (providers.providers || []).map((provider) => {
    const rows = (provider.models || []).map((model) => {
      const metrics = model.observed || observed[model.model] || {};
      return [
        `<a class="link" href="${modelPath(model.model, { range: ctx.range })}" data-link><span class="mono">${model.model}</span></a>`,
        `<div class="row" style="justify-content:flex-end"><span class="num">${usd(model.cost)}</span>
          <div class="bar" style="width:54px"><i style="width:${Math.max(2, model.share || 0)}%"></i></div>
          <span class="num muted" style="width:44px">${pct(model.share || 0)}</span></div>`,
        `<span class="num">${integer(model.requests)}</span>`,
        `<span class="num">${compact(model.tokens)}</span>`,
        `<span class="num">${metrics.rt_latency_p95_ms != null ? `${integer(metrics.rt_latency_p95_ms)} ms` : "—"}</span>`,
        `<span class="num">${metrics.rt_success_rate != null ? pct(metrics.rt_success_rate) : "—"}</span>`,
      ];
    });
    const balance = balances[provider.provider];
    const balanceText = balance && balance.remaining != null
      ? `${usd(balance.remaining)} left`
      : `${usd(provider.cost)} in range`;
    return card({
      title: provider.provider,
      meta: `${integer(provider.requests)} requests · ${compact(provider.tokens)} tokens`,
      actions: `<span class="pill">${balanceText}</span>`,
      body: table({
        columns: [{ label: "Model" }, { label: "Cost", num: true }, { label: "Requests", num: true },
          { label: "Tokens", num: true }, { label: "p95", num: true }, { label: "Success", num: true }],
        rows,
        empty: empty({ title: "No models used" }),
      }).html,
      flush: true,
    });
  });
  host.innerHTML = `
    <div class="stat-grid">
      ${stat({ label: "Providers", value: integer((providers.providers || []).length), sub: `${integer((observedData.models || []).length)} models used` })}
      ${stat({ label: "Spend", value: usd(totalCost), sub: `last ${days} days` })}
      ${stat({ label: "Top model", value: (observedData.models || [])[0]?.name || "—", sub: (observedData.models || [])[0] ? usd((observedData.models || [])[0].cost) : "" })}
      ${stat({ label: "Router samples", value: integer(Object.values(observed).reduce((total, item) => total + Number(item.rt_requests || 0), 0)), sub: "latency observations" })}
    </div>
    <div class="grid g2" style="margin-top:16px">${sections.join("") || empty({ title: "No model usage", sub: "Route a request first." })}</div>`;
}

function catalogEditor(models, presets) {
  const rows = models.map((model, index) => `<tr data-row="${index}">
    <td><input data-field="id" value="${String(model.id || "").replace(/"/g, "&quot;")}"></td>
    <td><input data-field="provider" value="${String(model.provider || "").replace(/"/g, "&quot;")}"></td>
    <td><input data-field="cost_in" type="number" step="0.001" value="${model.cost_in ?? 0}"></td>
    <td><input data-field="cost_out" type="number" step="0.001" value="${model.cost_out ?? 0}"></td>
    <td><input data-field="context" type="number" value="${model.context ?? ""}"></td>
    <td><input data-field="tools" type="checkbox" ${model.tools ? "checked" : ""}></td>
    <td><button class="btn sm danger" data-remove="${index}">Remove</button></td>
  </tr>`).join("");
  const presetCards = Object.entries(presets || {}).map(([name, preset]) => `
    <div class="card pad" data-preset="${name}">
      <div class="row" style="margin-bottom:10px"><h2 class="mono">${name}</h2></div>
      <div class="field-row">
        ${field("Max cost", `<input data-preset-field="max_cost" type="number" step="0.01" value="${preset.max_cost ?? ""}">`)}
        ${field("Min context", `<input data-preset-field="min_context" type="number" value="${preset.min_context ?? ""}">`)}
        ${field("Require tools", `<input data-preset-field="require_tools" type="checkbox" ${preset.require_tools ? "checked" : ""}>`)}
      </div>
      ${field("Weights (JSON)", `<textarea data-preset-field="weights" style="min-height:60px">${JSON.stringify(preset.weights || {}, null, 0)}</textarea>`)}
    </div>`).join("");
  return { rows, presetCards };
}

async function renderCatalog(host, ctx) {
  const catalog = await api.get("/settings/catalog");
  if (!catalog.available) {
    host.innerHTML = card({ title: "Router catalog", body: empty({
      title: "catalog.yaml is not available here",
      sub: `The tracker is running in ${catalog.path ? "a read-only" : "router-only"} mode. Catalog editing needs APP_MODE=all.`,
    }) });
    return;
  }
  const models = JSON.parse(JSON.stringify(catalog.models || []));
  const presets = JSON.parse(JSON.stringify(catalog.presets || {}));
  const { rows, presetCards } = catalogEditor(models, presets);
  host.innerHTML = `
    <div class="grid g2">
      ${card({ title: "Catalog models", meta: `${models.length} models · ${catalog.path}`,
        actions: `<span class="pill ${catalog.writable ? "good" : "warn"}">${catalog.writable ? "editable" : "read-only"}</span>
          <button class="btn sm" id="add-model">Add model</button>
          <button class="btn sm primary" id="save-catalog">Save &amp; reload</button>`,
        body: `<div class="tbl-wrap"><table class="tbl compact" id="catalog-table">
          <thead><tr><th>Model id</th><th>Provider</th><th>$/1M in</th><th>$/1M out</th><th>Context</th><th>Tools</th><th></th></tr></thead>
          <tbody>${rows}</tbody></table></div>`,
        flush: true,
        note: "Structured edits are validated before writing catalog.yaml, then the router reloads." })}
      ${card({ title: "Presets", meta: "routing rules", body: `<div class="grid" style="gap:12px">${presetCards}</div>` })}
    </div>`;
  let counter = models.length;
  host.querySelector("#add-model").addEventListener("click", () => {
    const body = host.querySelector("#catalog-table tbody");
    const index = counter++;
    body.insertAdjacentHTML("beforeend", `<tr data-row="${index}">
      <td><input data-field="id" placeholder="provider/model"></td>
      <td><input data-field="provider" placeholder="provider"></td>
      <td><input data-field="cost_in" type="number" step="0.001" value="0"></td>
      <td><input data-field="cost_out" type="number" step="0.001" value="0"></td>
      <td><input data-field="context" type="number" placeholder="200000"></td>
      <td><input data-field="tools" type="checkbox"></td>
      <td><button class="btn sm danger" data-remove="${index}">Remove</button></td></tr>`);
  });
  host.addEventListener("click", (event) => {
    const remove = event.target.closest("[data-remove]");
    if (!remove) return;
    const row = remove.closest("tr");
    if (row) row.remove();
  });
  const save = host.querySelector("#save-catalog");
  if (!catalog.writable) save.disabled = true;
  save.addEventListener("click", async () => {
    const output = [];
    host.querySelectorAll("#catalog-table tbody tr").forEach((row) => {
      const original = models.find((model) => String(model.id) === row.querySelector('[data-field="id"]').value);
      const model = { ...(original || {}) };
      row.querySelectorAll("[data-field]").forEach((input) => {
        const key = input.dataset.field;
        if (key === "tools") model[key] = input.checked;
        else if (["cost_in", "cost_out", "context"].includes(key)) {
          const number = Number(input.value);
          if (input.value !== "" && Number.isFinite(number)) model[key] = number;
          else delete model[key];
        } else model[key] = input.value.trim();
      });
      if (model.id) output.push(model);
    });
    const presetOutput = {};
    host.querySelectorAll("[data-preset]").forEach((node) => {
      const name = node.dataset.preset;
      const preset = {};
      node.querySelectorAll("[data-preset-field]").forEach((input) => {
        const key = input.dataset.presetField;
        if (key === "require_tools") preset[key] = input.checked;
        else if (key === "weights") {
          try { preset[key] = JSON.parse(input.value || "{}"); }
          catch { throw new Error(`Weights for ${name} must be valid JSON`); }
        } else {
          const number = Number(input.value);
          if (input.value !== "" && Number.isFinite(number)) preset[key] = number;
        }
      });
      presetOutput[name] = preset;
    });
    try {
      const result = await api.put("/settings/catalog", { models: output, presets: presetOutput });
      toast(`Catalog saved${result.reloaded ? " and reloaded" : ""}`, "good");
      ctx.reload();
    } catch (error) {
      toast(error.message, "err");
    }
  });
}

async function renderBenchmarks(host) {
  const [bench, refresh] = await Promise.all([
    api.get("/benchmarks").catch(() => ({ models: {}, sources: {} })),
    api.get("/refresh").catch(() => ({ runs: [] })),
  ]);
  const models = Object.entries(bench.models || {});
  const components = [...new Set(models.flatMap(([_model, scores]) => Object.keys(scores || {})))].slice(0, 8);
  const rows = models.slice(0, 80).map(([model, scores]) => [
    `<span class="mono">${model}</span>`,
    ...components.map((component) => `<span class="num">${scores[component] != null ? Number(scores[component]).toFixed(1) : "—"}</span>`),
  ]);
  const sources = Object.entries(bench.sources || {}).map(([name, source]) => [
    name, source.status || "—", source.url || "—", dateTime(source.fetched_at),
  ]);
  host.innerHTML = `
    <div class="grid g-side">
      ${card({ title: "Model scores", meta: `${models.length} models`, body: table({
        columns: [{ label: "Model" }, ...components.map((component) => ({ label: component, num: true }))],
        rows, compact: true, empty: empty({ title: "No benchmark data", sub: "Run a refresh to fetch public benchmarks." }),
      }).html, flush: true })}
      ${card({ title: "Sources", body: table({
        columns: [{ label: "Source" }, { label: "Status" }, { label: "URL" }, { label: "Fetched" }],
        rows: sources, compact: true, empty: empty({ title: "No refresh runs yet" }),
      }).html, flush: true })}
    </div>
    <div style="margin-top:16px">${card({ title: "Refresh history", body: table({
      columns: [{ label: "Source" }, { label: "Status" }, { label: "Started" }, { label: "Finished" }],
      rows: (refresh.runs || []).map((run) => [run.source, run.status, dateTime(run.started_at), dateTime(run.finished_at)]),
      compact: true, empty: empty({ title: "No refreshes yet" }),
    }).html, flush: true })}</div>`;
}

export async function render(host, ctx) {
  if (ctx.params.model) {
    await renderDetail(host, ctx);
    return;
  }
  const tab = TABS.some((item) => item.key === ctx.params.tab) ? ctx.params.tab : "usage";
  const days = rangeDays(ctx.range);
  const tabs = `<div class="tabs">${TABS.map((item) =>
    `<a href="/models${qs({ range: ctx.range, tab: item.key })}" data-link class="${tab === item.key ? "active" : ""}">${item.label}</a>`).join("")}</div>`;
  host.innerHTML = pageHead({
    eyebrow: "Analyze",
    title: "Models",
    subtitle: "Usage, price and routing configuration in one place.",
    actions: `<a class="btn sm" href="/spend?range=${ctx.range}&by=model" data-link>Spend by model</a>`,
  }) + tabs + `<div id="model-body"></div>`;
  const body = host.querySelector("#model-body");
  if (tab === "usage") {
    const providers = await api.get(`/providers?days=${days}`);
    await renderUsage(body, ctx, providers);
  } else if (tab === "catalog") {
    await renderCatalog(body, ctx);
  } else {
    await renderBenchmarks(body);
  }
}
