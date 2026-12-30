import { api } from "../api.js";
import {
  card, pageHead, stat, pill, table, bindTable, empty, lineChart, bindChart, toast,
  modal, field, kv, openInspector, errorBox, bar, segmented, bindSegmented, confirmDialog,
  el,
} from "../ui.js";
import {
  usd, usdCompact, compact, integer, pct, ratio, rangeDays, qs, modelPath,
  projectPath, dateTime, ago, titleCase, esc, attr,
} from "../lib.js";

const TABS = [
  { key: "usage", label: "Usage" },
  { key: "models", label: "Models" },
  { key: "providers", label: "Providers" },
  { key: "presets", label: "Presets & policy" },
  { key: "catalog", label: "Curated catalog" },
  { key: "benchmarks", label: "Benchmarks" },
];

const EFFORT_LEVELS = ["minimal", "low", "medium", "high", "xhigh"];

function effortSelect(preset) {
  const value = preset.effort || "";
  return `<select data-preset-field="effort">
    <option value="">Model default</option>
    ${EFFORT_LEVELS.map((level) => `<option value="${level}" ${value === level ? "selected" : ""}>${level}</option>`).join("")}
  </select>`;
}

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
        destination
          ? `<a class="link" href="${attr(destination(row))}" data-link>${esc(row.name || "—")}</a>`
          : esc(row.name || "—"),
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
    subtitle: `${esc(provider ? provider.provider : "provider unknown")} · last ${days} days`,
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
        `<a class="link" href="${attr(modelPath(model.model, { range: ctx.range }))}" data-link><span class="mono">${esc(model.model)}</span></a>`,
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
      ${stat({ label: "Top model", value: esc((observedData.models || [])[0]?.name || "—"), sub: (observedData.models || [])[0] ? usd((observedData.models || [])[0].cost) : "" })}
      ${stat({ label: "Router samples", value: integer(Object.values(observed).reduce((total, item) => total + Number(item.rt_requests || 0), 0)), sub: "latency observations" })}
    </div>
    <div class="grid g2" style="margin-top:16px">${sections.join("") || empty({ title: "No model usage", sub: "Route a request first." })}</div>`;
}

function catalogEditor(models, presets) {
  const rows = models.map((model, index) => `<tr data-row="${index}">
    <td><input data-field="id" value="${attr(model.id || "")}"></td>
    <td><input data-field="provider" value="${attr(model.provider || "")}"></td>
    <td><input data-field="cost_in" type="number" step="0.001" value="${attr(model.cost_in ?? 0)}"></td>
    <td><input data-field="cost_out" type="number" step="0.001" value="${attr(model.cost_out ?? 0)}"></td>
    <td><input data-field="context" type="number" value="${attr(model.context ?? "")}"></td>
    <td><input data-field="tools" type="checkbox" ${model.tools ? "checked" : ""}></td>
    <td><button class="btn sm danger" data-remove="${index}">Remove</button></td>
  </tr>`).join("");
  const presetCards = Object.entries(presets || {}).map(([name, preset]) => `
    <div class="card pad" data-preset="${attr(name)}">
      <div class="row" style="margin-bottom:10px"><h2 class="mono">${esc(name)}</h2></div>
      <div class="field-row">
        ${field("Max cost", `<input data-preset-field="max_cost" type="number" step="0.01" value="${attr(preset.max_cost ?? "")}">`)}
        ${field("Min context", `<input data-preset-field="min_context" type="number" value="${attr(preset.min_context ?? "")}">`)}
        ${field("Require tools", `<input data-preset-field="require_tools" type="checkbox" ${preset.require_tools ? "checked" : ""}>`)}
        ${field("Reasoning effort", effortSelect(preset), "Nearest supported level is used per model.")}
      </div>
      ${field("Weights (JSON)", `<textarea data-preset-field="weights" style="min-height:60px">${esc(JSON.stringify(preset.weights || {}, null, 0))}</textarea>`)}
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
        } else if (key === "effort") {
          if (input.value) preset[key] = input.value;
          else delete preset[key];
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

function routerMeta(item) {
  return (item && item.router) || {};
}

function clone(value) {
  return JSON.parse(JSON.stringify(value ?? null));
}

function freeState(item) {
  const meta = routerMeta(item);
  const override = item.override || {};
  const freeOverride = override.cost_override !== undefined
    && override.cost_override !== null && Number(override.cost_override) === 0;
  const nativeFree = Number(meta.cost_in ?? 0) <= 0 && Number(meta.cost_out ?? 0) <= 0;
  return { freeOverride, nativeFree, free: freeOverride || nativeFree };
}

async function toggleFree(item, ctx) {
  const overrides = { ...(ctx.routerOverrides || {}) };
  const output = { ...(item.override || overrides[item.id] || {}) };
  const makingFree = Number(output.cost_override) !== 0;
  if (makingFree) output.cost_override = 0;
  else delete output.cost_override;
  if (Object.keys(output).length) overrides[item.id] = output;
  else delete overrides[item.id];
  try {
    await api.put("/settings/router/settings", { model_overrides: overrides });
    toast(makingFree ? "Model marked free for routing" : "Catalog pricing restored", "good");
    ctx.reload();
  } catch (error) {
    toast(error.message, "err");
  }
}

function providerLabel(item) {
  const meta = routerMeta(item);
  return meta.provider ? `${meta.provider}${meta.upstream ? ` / ${meta.upstream}` : ""}` : "—";
}

function keyTone(provider) {
  if (provider.key_locked) return "bad";
  if (provider.has_key) return "good";
  return "warn";
}

function keyLabel(provider) {
  if (provider.key_locked) return "key locked";
  if (provider.key_source === "env") return "env key";
  if (provider.key_source === "secret") return "encrypted key";
  if (provider.key_source === "inline") return "inline key";
  return "no key";
}

function fieldNode(label, control, hint = "") {
  return el("div", { class: "field" },
    el("label", { text: label }), control,
    hint ? el("span", { class: "hint", text: hint }) : null);
}

async function renderRouterModels(host, ctx) {
  const [router, inventory] = await Promise.all([
    api.get("/settings/router"),
    api.get("/settings/router/models"),
  ]);
  const all = inventory.models || [];
  const providers = (router.providers || []).map((item) => item.id);
  const writable = Boolean(router.writable);
  ctx.routerOverrides = router.model_overrides || {};
  const presetCounts = all.filter((item) => routerMeta(item).kind === "canonical").length;
  const aliasCounts = all.filter((item) => routerMeta(item).kind === "alias").length;
  host.innerHTML = `
    <div class="stat-grid">
      ${stat({ label: "Exposed models", value: integer(all.length), sub: `${presetCounts} canonical · ${aliasCounts} aliases` })}
      ${stat({ label: "Providers", value: integer(providers.length), sub: `${integer((router.providers || []).filter((item) => item.has_key).length)} with a key` })}
      ${stat({ label: "Discovered", value: integer(router.models ? router.models.discovered : 0), sub: router.discovery?.fetched_at ? `refreshed ${ago(router.discovery.fetched_at)}` : "not refreshed yet" })}
      ${stat({ label: "Encryption", value: router.encryption?.configured ? "ready" : "locked", sub: router.encryption?.configured ? "write-only provider keys" : (router.encryption?.error || "mount the master key to save keys") })}
    </div>
    ${card({
      title: "Model inventory",
      meta: `${all.length} entries`,
      actions: `<button class="btn sm" id="refresh-discovery" ${writable ? "" : "disabled"}>Refresh discovery</button>`,
      body: `<div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:10px">
          <input id="model-search" placeholder="Search model, provider or upstream" style="min-width:240px;flex:1">
          <select id="model-kind"><option value="">All kinds</option><option value="canonical">Canonical</option><option value="alias">Provider alias</option><option value="preset">Preset</option></select>
          <select id="model-provider"><option value="">All providers</option>${providers.map((id) => `<option value="${attr(id)}">${esc(id)}</option>`).join("")}</select>
        </div><div id="model-rows"></div>`,
      flush: true,
      note: "Canonical IDs route to the cheapest healthy provider. Aliases pin one provider and never silently fall back.",
    })}`;

  const body = host.querySelector("#model-rows");
  let sortKey = "id";
  let sortDir = "asc";
  const columns = [
    { key: "id", label: "Model" },
    { key: "provider", label: "Provider" },
    { key: "cost", label: "Blended $/1M", num: true },
    { key: "context", label: "Context", num: true },
    { key: "status", label: "Status" },
    { key: null, label: "" },
  ];
  const sortMark = (key) => (sortKey === key ? (sortDir === "asc" ? " ↑" : " ↓") : "");
  const sortValue = (entry, key) => {
    if (key === "id") return entry.item.id.toLowerCase();
    if (key === "provider") return entry.provider.toLowerCase();
    if (key === "cost") return entry.meta.blended_cost ?? null;
    if (key === "context") return entry.meta.context ?? null;
    return entry.status;
  };
  const draw = () => {
    const needle = host.querySelector("#model-search").value.trim().toLowerCase();
    const kind = host.querySelector("#model-kind").value;
    const provider = host.querySelector("#model-provider").value;
    const entries = all.filter((item) => {
      const meta = routerMeta(item);
      if (kind && meta.kind !== kind) return false;
      if (provider && meta.provider !== provider) return false;
      const hay = `${item.id} ${meta.canonical || ""} ${meta.provider || ""} ${meta.upstream || ""}`.toLowerCase();
      return !needle || hay.includes(needle);
    }).map((item) => {
      const meta = routerMeta(item);
      return {
        item,
        meta,
        provider: providerLabel(item),
        status: item.blocked ? 2 : (meta.available ? 0 : 1),
      };
    });
    const direction = sortDir === "asc" ? 1 : -1;
    entries.sort((left, right) => {
      const a = sortValue(left, sortKey);
      const b = sortValue(right, sortKey);
      if (a == null && b == null) return 0;
      if (a == null) return 1;
      if (b == null) return -1;
      if (typeof a === "number" && typeof b === "number") return (a - b) * direction;
      return String(a).localeCompare(String(b), undefined, { numeric: true }) * direction;
    });
    const rows = entries.map(({ item, meta, provider: providerName }) => {
      const blocked = item.blocked;
      const tone = blocked ? "bad" : (meta.available ? (meta.cooling ? "warn" : "good") : "warn");
      const free = freeState(item);
      let actions = "";
      if (meta.kind === "alias") {
        const freeButton = free.freeOverride
          ? `<button class="btn sm" data-free="${attr(item.id)}" ${writable ? "" : "disabled"}>Use catalog price</button>`
          : (free.nativeFree ? "" : `<button class="btn sm" data-free="${attr(item.id)}" ${writable ? "" : "disabled"}>Mark free</button>`);
        actions = `<button class="btn sm" data-edit="${attr(item.id)}" ${writable ? "" : "disabled"}>Edit</button>
           ${freeButton}
           <button class="btn sm ${blocked ? "" : "danger"}" data-block="${attr(item.id)}" ${writable ? "" : "disabled"}>${blocked ? "Unblock" : "Block"}</button>`;
      } else if (meta.kind === "canonical") {
        actions = `<button class="btn sm" data-edit-group="${attr(item.id)}" ${writable ? "" : "disabled"}>Models</button>`;
      } else {
        actions = `<span class="muted">preset</span>`;
      }
      return [
        `<span class="mono">${esc(item.id)}</span>
         <div class="row" style="gap:6px;margin-top:4px">
           ${pill(meta.kind || "model", meta.kind === "canonical" ? "good" : "")}
           ${free.free ? pill("free", "good") : ""}
           <span class="muted">${esc(item.override && Object.keys(item.override).length ? "override" : "")}</span>
         </div>`,
        esc(providerName),
        meta.blended_cost != null ? `<span class="num">${usd(meta.blended_cost)}</span>` : "—",
        meta.context ? `<span class="num">${compact(meta.context)}</span>` : "—",
        `<span class="pill ${tone}">${blocked
          ? "blocked"
          : (meta.cooling ? "cooling down" : (meta.available ? "available" : "unavailable"))}</span>`,
        actions,
      ];
    });
    body.innerHTML = table({
      columns: columns.map((column) => ({
        label: `${column.label}${column.key ? sortMark(column.key) : ""}`,
        num: column.num,
      })),
      rows,
      compact: true,
      empty: empty({ title: "No models match", sub: "Adjust the filters or run discovery." }),
    }).html;
    body.querySelectorAll("th").forEach((th, index) => {
      const column = columns[index];
      if (!column.key) return;
      th.classList.add("sortable");
      th.tabIndex = 0;
      th.title = `Sort by ${column.label}${sortKey === column.key ? " (toggle direction)" : ""}`;
      th.setAttribute("aria-sort", sortKey === column.key
        ? (sortDir === "asc" ? "ascending" : "descending") : "none");
      const activate = () => {
        if (sortKey === column.key) sortDir = sortDir === "asc" ? "desc" : "asc";
        else { sortKey = column.key; sortDir = "asc"; }
        draw();
      };
      th.addEventListener("click", activate);
      th.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          activate();
        }
      });
    });
    bindTable(host, { html: body.innerHTML });
  };

  host.querySelector("#model-search").addEventListener("input", draw);
  host.querySelector("#model-kind").addEventListener("change", draw);
  host.querySelector("#model-provider").addEventListener("change", draw);
  host.querySelector("#refresh-discovery").addEventListener("click", async () => {
    try {
      const result = await api.post("/settings/router/discover", {});
      toast(`Discovery refreshed: ${integer(result.models || 0)} models`, "good");
      ctx.reload();
    } catch (error) {
      toast(error.message, "err");
    }
  });
  body.addEventListener("click", async (event) => {
    const block = event.target.closest("[data-block]");
    if (block) {
      const id = block.dataset.block;
      const next = block.textContent === "Unblock"
        ? (router.blocklist || []).filter((item) => item !== id)
        : [...(router.blocklist || []), id];
      try {
        await api.put("/settings/router/settings", { blocklist: next });
        toast(block.textContent === "Unblock" ? "Unblocked" : "Blocked", "good");
        ctx.reload();
      } catch (error) {
        toast(error.message, "err");
      }
      return;
    }
    const free = event.target.closest("[data-free]");
    if (free) {
      const item = all.find((row) => row.id === free.dataset.free);
      if (item) await toggleFree(item, ctx);
      return;
    }
    const group = event.target.closest("[data-edit-group]");
    if (group) {
      const item = all.find((row) => row.id === group.dataset.editGroup);
      if (item) editCanonical(item, all, ctx);
      return;
    }
    const edit = event.target.closest("[data-edit]");
    if (!edit) return;
    const item = all.find((row) => row.id === edit.dataset.edit);
    if (!item) return;
    editOverride(item, ctx);
  });
  draw();
}

function editCanonical(group, all, ctx) {
  const members = all.filter((row) => routerMeta(row).kind === "alias"
    && routerMeta(row).canonical === group.id);
  const body = el("div");
  if (!members.length) {
    body.append(el("p", { class: "muted", text: "No provider aliases belong to this group yet." }));
  }
  let dialog = null;
  for (const member of members) {
    const free = freeState(member);
    const row = el("div", {
      class: "row",
      style: "gap:8px;padding:8px 0;border-bottom:1px solid var(--line);align-items:center",
    },
      el("div", { style: "flex:1;min-width:0" },
        el("div", { class: "mono", text: member.id }),
        el("div", { class: "muted", text: providerLabel(member) })),
      free.free ? el("span", { class: "pill good", text: "free" }) : null,
      el("button", {
        class: "btn sm",
        text: "Edit",
        onclick: () => { dialog.close(); editOverride(member, ctx); },
      }),
      free.nativeFree && !free.freeOverride ? null : el("button", {
        class: "btn sm",
        text: free.freeOverride ? "Use catalog price" : "Mark free",
        onclick: async () => { await toggleFree(member, ctx); dialog.close(); },
      }),
    );
    body.append(row);
  }
  dialog = modal({
    title: group.id,
    subtitle: "Concrete provider models behind this canonical group",
    body,
    actions: [{ label: "Close" }],
  });
}

function editOverride(item, ctx) {
  const meta = routerMeta(item);
  const override = item.override || {};
  const value = (key, fallback = "") => attr(override[key] ?? fallback);
  openInspector({
    title: item.id,
    subtitle: esc(`${meta.provider || "provider"} / ${meta.upstream || "upstream"}`),
    body: `<div class="field-row">
        ${field("Input $/1M", `<input id="ov-cost-in" type="number" step="0.001" value="${value("cost_in", meta.cost_in ?? "")}">`)}
        ${field("Output $/1M", `<input id="ov-cost-out" type="number" step="0.001" value="${value("cost_out", meta.cost_out ?? "")}">`)}
      </div>
      <div class="field-row">
        ${field("Context", `<input id="ov-context" type="number" value="${value("context", meta.context ?? "")}">`)}
        ${field("Output tokens", `<input id="ov-output" type="number" value="${value("output", meta.output ?? "")}">`)}
      </div>
      <div class="field-row">
        ${field("Canonical group", `<input id="ov-canonical" value="${value("canonical", meta.canonical || "")}" placeholder="optional">`)}
        ${field("Rank override", `<input id="ov-rank" type="number" step="0.1" value="${value("rank_override")}" placeholder="score">`)}
      </div>
      <div class="field-row">
        ${field("Cost override $/1M", `<input id="ov-cost" type="number" step="0.001" value="${value("cost_override")}" placeholder="blended">`)}
        ${field("Enabled", `<input id="ov-enabled" type="checkbox" ${override.enabled === false ? "" : "checked"}>`)}
      </div>
      <div class="field-row">
        ${field("Tools", `<input id="ov-tools" type="checkbox" ${(override.tools ?? meta.tools) === false ? "" : "checked"}>`)}
        ${field("Image input", `<input id="ov-image" type="checkbox" ${(override.image ?? meta.image) === false ? "" : "checked"}>`)}
        ${field("Alias only", `<input id="ov-alias-only" type="checkbox" ${(override.alias_only ?? meta.alias_only ?? false) ? "checked" : ""}>`, "keep this provider alias out of canonical routing")}
      </div>
      ${kv([
        ["Effective input", `$${Number(meta.cost_in ?? 0).toFixed(4)} / 1M`],
        ["Effective output", `$${Number(meta.cost_out ?? 0).toFixed(4)} / 1M`],
        ["Routing free", freeState(item).free ? "yes — qualifies for free-only budgets" : "no"],
        ["Source", meta.source || "—"],
      ])}
      <p class="muted">Overrides are written to <span class="mono">model_overrides</span> in catalog.yaml. They do not change provider or upstream. Set the cost override to 0 to make a paid model free for routing.</p>`,
    actions: `<button class="btn" data-close-inspector>Cancel</button>
      <button class="btn primary" id="save-model-override">Save override</button>`,
    onMount(panel) {
      panel.querySelector("#save-model-override").addEventListener("click", async () => {
        const output = { ...(item.override || {}) };
        const numeric = { cost_in: "ov-cost-in", cost_out: "ov-cost-out", context: "ov-context",
          output: "ov-output", rank_override: "ov-rank", cost_override: "ov-cost" };
        for (const [key, id] of Object.entries(numeric)) {
          const input = panel.querySelector(`#${id}`);
          if (!input.value.trim()) delete output[key];
          else output[key] = Number(input.value);
        }
        const canonical = panel.querySelector("#ov-canonical").value.trim();
        if (canonical) output.canonical = canonical; else delete output.canonical;
        output.enabled = panel.querySelector("#ov-enabled").checked;
        output.tools = panel.querySelector("#ov-tools").checked;
        output.image = panel.querySelector("#ov-image").checked;
        output.alias_only = panel.querySelector("#ov-alias-only").checked;
        try {
          const overrides = { ...(ctx.routerOverrides || {}) };
          overrides[item.id] = output;
          await api.put("/settings/router/settings", { model_overrides: overrides });
          toast("Model override saved", "good");
          ctx.reload();
        } catch (error) {
          toast(error.message, "err");
        }
      });
    },
  });
}

function providerForm(provider, prefill) {
  const base = { ...(prefill || {}), ...(provider || {}) };
  const id = provider ? provider.id : (base.id || "");
  const input = (key, extra = {}) => el("input", {
    value: base[key] ?? "", "data-provider-field": key, ...extra,
  });
  const checkbox = (key, label, defaultValue = false) => fieldNode(label, el("input", {
    type: "checkbox",
    checked: base[key] === undefined ? defaultValue : Boolean(base[key]),
    "data-provider-check": key,
  }));
  const dataPolicy = el("select", { "data-provider-field": "trains_on_data" },
    [["no", "No — never trains on prompts"],
     ["yes", "Yes — may train on prompts"],
     ["unknown", "Unknown — excluded by the no-training switch"]]
      .map(([value, label]) => el("option", {
        value, text: label, selected: (base.trains_on_data || "unknown") === value,
      })));
  const body = el("div", {},
    fieldNode("Provider id", el("input", {
      value: id, "data-provider-field": "id", disabled: Boolean(provider),
      placeholder: "my-provider",
    }), "lowercase letters, digits, dot, underscore or dash"),
    fieldNode("Display name", input("name")),
    fieldNode("Base URL", input("base_url"), "OpenAI-compatible /v1 endpoint"),
    fieldNode("Models URL", input("models_url"), "optional; defaults to base URL + /models"),
    fieldNode("API key env", input("api_key_env"), "optional; you can store the key encrypted below"),
    fieldNode("models.dev provider", input("mdev_provider"), "used for model prices/canonical names"),
    fieldNode("Trains on prompts", dataPolicy, "only 'no' passes the no-training policy"),
    fieldNode("Priority", input("priority", { type: "number" }), "higher wins cost ties"),
    checkbox("enabled", "Enabled"),
    checkbox("allow_private", "Allow private network (SSRF risk)"),
    checkbox("trust_reported_cost",
      "Trust provider-reported cost (usage.cost)", true),
  );
  return {
    body,
    payload: () => {
      const out = { id: body.querySelector('[data-provider-field="id"]').value.trim() };
      body.querySelectorAll("[data-provider-field]").forEach((node) => {
        if (node.dataset.providerField === "id") return;
        const key = node.dataset.providerField;
        if (node.value.trim()) out[key] = node.type === "number" ? Number(node.value) : node.value.trim();
        else if (["models_url", "api_key_env", "mdev_provider"].includes(key)) out[key] = "";
      });
      body.querySelectorAll("[data-provider-check]").forEach((node) => {
        out[node.dataset.providerCheck] = node.checked;
      });
      return out;
    },
  };
}

function balanceLabel(balance) {
  const b = balance && typeof balance === "object" ? balance : { type: "none" };
  const type = b.type || "none";
  const million = (value) => `${(Number(value) / 1e6).toLocaleString(undefined, { maximumFractionDigits: 1 })}M`;
  if (type === "budget") {
    const parts = [];
    if (b.daily_tokens !== undefined && b.daily_tokens !== null) parts.push(`${million(b.daily_tokens)} tok/day`);
    if (b.daily_cost_usd !== undefined && b.daily_cost_usd !== null) parts.push(`$${b.daily_cost_usd}/day`);
    return parts.length ? parts.join(" · ") : "budget (no cap)";
  }
  if (type === "rate_only") {
    const parts = [];
    if (b.daily_requests !== undefined && b.daily_requests !== null) parts.push(`${integer(b.daily_requests)} req/day`);
    if (b.hourly_requests !== undefined && b.hourly_requests !== null) parts.push(`${integer(b.hourly_requests)} req/h`);
    return parts.length ? parts.join(" · ") : "rate only (no cap)";
  }
  if (type === "deepseek") {
    return b.min_balance !== undefined && b.min_balance !== null
      ? `min $${b.min_balance}` : "deepseek balance";
  }
  if (type === "openrouter") return "openrouter credits";
  return "no cap";
}

function openBudgetForm(ctx, provider) {
  const current = provider.balance && typeof provider.balance === "object" ? provider.balance : { type: "none" };
  const numberInput = (key, value, step = "1") => el("input", {
    type: "number", min: "0", step, value: value ?? "", "data-budget-field": key,
  });
  const tokenInput = numberInput("daily_tokens", current.daily_tokens);
  const costInput = numberInput("daily_cost_usd", current.daily_cost_usd, "0.01");
  const requestInput = numberInput("daily_requests", current.daily_requests);
  const hourlyRequestInput = numberInput("hourly_requests", current.hourly_requests);
  const minBalanceInput = numberInput("min_balance", current.min_balance, "0.01");
  const tokenField = fieldNode("Daily token cap", tokenInput,
    "input + output tokens per UTC day across this provider (e.g. 50000000)");
  const costField = fieldNode("Daily cost cap (USD)", costInput, "optional; leave blank for none");
  const requestField = fieldNode("Daily request cap", requestInput,
    "requests per UTC day (input + output tokens are not counted)");
  const hourlyRequestField = fieldNode("Hourly request cap", hourlyRequestInput,
    "optional; requests over a rolling 60-minute window (e.g. 400 for a 400/h limit)");
  const minBalanceField = fieldNode("Minimum balance (USD)", minBalanceInput,
    "route only while the provider's reported balance is at least this");
  const setVisible = (node, show) => { node.style.display = show ? "" : "none"; };
  const applyType = (type) => {
    setVisible(tokenField, type === "budget");
    setVisible(costField, type === "budget");
    setVisible(requestField, type === "rate_only");
    setVisible(hourlyRequestField, type === "rate_only");
    setVisible(minBalanceField, type === "deepseek");
  };
  const typeSelect = el("select", { "data-budget-type": "" },
    [["budget", "Budget — count tokens/cost against a daily cap"],
     ["rate_only", "Rate only — count requests against daily and/or hourly caps"],
     ["deepseek", "DeepSeek balance — query the provider's credit balance"],
     ["openrouter", "OpenRouter credits — query the provider's credit balance"],
     ["none", "No cap"]]
      .map(([value, label]) => el("option", { value, text: label, selected: (current.type || "none") === value })));
  typeSelect.addEventListener("change", () => applyType(typeSelect.value));
  const body = el("div", {},
    el("p", { class: "muted", text: `This is the gateway's own cap for ${provider.id}, enforced from its usage accounting where the provider exposes no balance API. Daily caps reset at 00:00 UTC; hourly caps use a rolling 60-minute window.` }),
    fieldNode("Balance source", typeSelect, "how availability is decided for this provider"),
    tokenField, costField, requestField, hourlyRequestField, minBalanceField,
  );
  applyType(current.type || "none");
  const collect = () => {
    const type = typeSelect.value;
    const pick = (node, key, whole) => {
      const raw = node.querySelector(`[data-budget-field="${key}"]`).value.trim();
      if (raw === "") return undefined;
      return whole ? Math.trunc(Number(raw)) : Number(raw);
    };
    const balance = { type };
    if (type === "budget") {
      balance.daily_tokens = pick(tokenField, "daily_tokens", true);
      balance.daily_cost_usd = pick(costField, "daily_cost_usd", false);
    } else if (type === "rate_only") {
      balance.daily_requests = pick(requestField, "daily_requests", true);
      balance.hourly_requests = pick(hourlyRequestField, "hourly_requests", true);
    } else if (type === "deepseek") {
      balance.min_balance = pick(minBalanceField, "min_balance", false);
    }
    Object.keys(balance).forEach((key) => balance[key] === undefined && delete balance[key]);
    return balance;
  };
  modal({
    title: `Budget cap for ${provider.id}`,
    subtitle: balanceLabel(current),
    body,
    actions: [
      { label: "Cancel" },
      {
        label: "Save cap",
        class: "primary",
        onClick: async () => {
          try {
            await api.put(`/settings/router/providers/${encodeURIComponent(provider.id)}/balance`, { balance: collect() });
            toast("Budget cap saved", "good");
            ctx.reload();
          } catch (error) {
            toast(error.message, "err");
            return false;
          }
        },
      },
    ],
  });
}

function pickModelsDev(onPick) {
  const search = el("input", { placeholder: "Search models.dev providers" });
  const results = el("div", { class: "stack", style: "margin-top:10px" });
  const dialog = modal({
    title: "Add from models.dev",
    subtitle: "OpenAI-compatible providers only. Native SDKs are not supported by this gateway.",
    body: el("div", {}, fieldNode("Provider", search), results),
    actions: [{ label: "Close" }],
  });
  const draw = async () => {
    results.replaceChildren(el("div", { class: "muted", text: "Loading…" }));
    try {
      const data = await api.get(`/settings/router/catalog?q=${encodeURIComponent(search.value)}&compatible=true`);
      results.replaceChildren();
      if (!(data.providers || []).length) {
        results.append(el("div", { class: "muted", text: "No compatible provider found." }));
        return;
      }
      for (const item of data.providers.slice(0, 40)) {
        results.append(el("button", {
          class: "btn sm", style: "justify-content:space-between;width:100%",
          onclick: async () => {
            try {
              const prefill = await api.get(`/settings/router/catalog/${encodeURIComponent(item.id)}`);
              dialog.close();
              onPick(prefill);
            } catch (error) {
              toast(error.message, "err");
            }
          },
        }, `${item.name} · ${item.models} models`));
      }
    } catch (error) {
      results.replaceChildren(el("div", { class: "muted", text: error.message }));
    }
  };
  search.addEventListener("input", draw);
  draw();
}

function openProviderForm(ctx, provider = null, prefill = null) {
  const form = providerForm(provider, prefill);
  modal({
    title: provider ? `Edit ${provider.id}` : "Add provider",
    subtitle: provider ? "Changing the base URL origin removes the stored key." : "Keys are write-only and encrypted with the master key.",
    body: form.body,
    actions: [
      { label: "Cancel" },
      {
        label: provider ? "Save provider" : "Add provider",
        class: "primary",
        onClick: async () => {
          const payload = form.payload();
          try {
            if (provider) await api.put(`/settings/router/providers/${encodeURIComponent(provider.id)}`, payload);
            else await api.post("/settings/router/providers", payload);
            toast(provider ? "Provider updated" : "Provider added", "good");
            ctx.reload();
          } catch (error) {
            toast(error.message, "err");
            return false;
          }
        },
      },
    ],
  });
}

function openKeyForm(ctx, provider) {
  const input = el("input", { type: "password", autocomplete: "new-password", placeholder: "Paste provider API key" });
  const body = el("div", {},
    el("p", { class: "muted", text: "The key is encrypted at rest and never returned by the API. Only its configured/locked status is visible." }),
    fieldNode("API key", input, "Writing a new key replaces the old one."),
    provider.key_locked ? el("p", { class: "warn", text: provider.key_error || "The master key is missing; this provider key cannot be decrypted." }) : null,
  );
  modal({
    title: `Key for ${provider.id}`,
    subtitle: keyLabel(provider),
    body,
    actions: [
      { label: "Cancel" },
      {
        label: "Save key",
        class: "primary",
        onClick: async () => {
          if (!input.value.trim()) { toast("Enter a key first", "err"); return false; }
          try {
            await api.put(`/settings/router/providers/${encodeURIComponent(provider.id)}/key`, { key: input.value });
            toast("Key encrypted and saved", "good");
            ctx.reload();
          } catch (error) {
            toast(error.message, "err");
            return false;
          }
        },
      },
    ],
  });
}

async function renderProviders(host, ctx) {
  const router = await api.get("/settings/router");
  const providers = router.providers || [];
  const status = (router.status || {}).providers || {};
  const writable = Boolean(router.writable);
  const rows = providers.map((provider) => {
    const runtime = status[provider.id] || {};
    return [
      `<span class="mono">${esc(provider.id)}</span><div class="muted">${esc(provider.name || "")}</div>`,
      `<span class="mono">${esc(provider.base_url || "—")}</span>
       <div class="muted">${esc(provider.models_url || "models URL default")}</div>`,
      `<span class="pill ${keyTone(provider)}">${esc(keyLabel(provider))}</span>
       <div class="muted">${provider.api_key_env ? `env ${esc(provider.api_key_env)}` : "no env name"}</div>`,
      `<span class="num">${integer(provider.models || 0)}</span>`,
      `<span class="pill ${provider.enabled ? "good" : "warn"}">${provider.enabled ? "enabled" : "disabled"}</span>
       ${runtime.enabled === false ? `<div class="muted">runtime off</div>` : ""}`,
      `<span>${esc(balanceLabel(provider.balance))}</span>`,
      `<div class="row" style="gap:4px;justify-content:flex-end">
        <button class="btn sm" data-test="${attr(provider.id)}" ${writable ? "" : "disabled"}>Test</button>
        <button class="btn sm" data-budget="${attr(provider.id)}" ${writable ? "" : "disabled"}>Budget</button>
        <button class="btn sm" data-key="${attr(provider.id)}" ${writable ? "" : "disabled"}>Key</button>
        <button class="btn sm" data-edit-provider="${attr(provider.id)}" ${writable ? "" : "disabled"}>Edit</button>
        <button class="btn sm danger" data-delete-provider="${attr(provider.id)}" ${writable ? "" : "disabled"}>Delete</button>
      </div>`,
    ];
  });
  host.innerHTML = `
    ${!router.encryption?.configured ? card({
      title: "Master key not configured",
      body: router.encryption?.error
        ? `<p class="warn">${esc(router.encryption.error)}</p><p class="muted">The key file is present but could not be used. Check that the gateway user can read it and that it contains 32 raw bytes, base64, or hex.</p>`
        : `<p class="muted">Provider keys cannot be written until the master key file is mounted. Generate it with <span class="mono">python -m worktracker.secrets_cli generate --path ./router_master_key</span>, store it outside <span class="mono">/data</span>, and mount it at <span class="mono">/run/secrets/router_master_key</span>.</p>`,
      class: "pad",
    }) : ""}
    <div class="stat-grid">
      ${stat({ label: "Providers", value: integer(providers.length), sub: `${providers.filter((item) => item.enabled).length} enabled` })}
      ${stat({ label: "With keys", value: integer(providers.filter((item) => item.has_key).length), sub: `${providers.filter((item) => item.key_locked).length} locked` })}
      ${stat({ label: "Discovery", value: router.discovery?.enabled ? "on" : "off", sub: router.discovery?.fetched_at ? ago(router.discovery.fetched_at) : "never refreshed" })}
      ${stat({ label: "Encryption", value: router.encryption?.configured ? "ready" : "locked", sub: router.encryption?.error || "AES-256-GCM" })}
    </div>
    ${card({
      title: "Providers",
      meta: `${providers.length} configured`,
      actions: `<button class="btn sm" id="discover-now" ${router.writable ? "" : "disabled"}>Discover models</button>
        <button class="btn sm primary" id="add-provider" ${router.writable ? "" : "disabled"}>Add provider</button>`,
      body: table({
        columns: [{ label: "Provider" }, { label: "Endpoint" }, { label: "Key" }, { label: "Models", num: true },
          { label: "Status" }, { label: "Budget" }, { label: "" }],
        rows, compact: true, empty: empty({ title: "No providers", sub: "Add an OpenAI-compatible provider." }),
      }).html,
      flush: true,
      note: "Discovery uses the provider's /models endpoint. Private-network and metadata URLs are blocked unless explicitly allowed.",
    })}`;
  const byId = Object.fromEntries(providers.map((provider) => [provider.id, provider]));
  host.querySelector("#add-provider")?.addEventListener("click", () => pickModelsDev((prefill) => openProviderForm(ctx, null, prefill)));
  host.querySelector("#discover-now")?.addEventListener("click", async () => {
    try {
      const result = await api.post("/settings/router/discover", {});
      toast(`Discovered ${integer(result.models || 0)} models`, "good");
      ctx.reload();
    } catch (error) {
      toast(error.message, "err");
    }
  });
  host.addEventListener("click", async (event) => {
    const test = event.target.closest("[data-test]");
    if (test) {
      try {
        const result = await api.post(`/settings/router/providers/${encodeURIComponent(test.dataset.test)}/test`, {});
        toast(`${integer(result.models || 0)} models · ${integer(result.latency_ms || 0)} ms`, "good");
      } catch (error) {
        toast(error.message, "err");
      }
      return;
    }
    const key = event.target.closest("[data-key]");
    if (key) { openKeyForm(ctx, byId[key.dataset.key]); return; }
    const budget = event.target.closest("[data-budget]");
    if (budget) { openBudgetForm(ctx, byId[budget.dataset.budget]); return; }
    const edit = event.target.closest("[data-edit-provider]");
    if (edit) { openProviderForm(ctx, byId[edit.dataset.editProvider]); return; }
    const del = event.target.closest("[data-delete-provider]");
    if (del) {
      const provider = byId[del.dataset.deleteProvider];
      if (!(await confirmDialog({
        title: `Delete ${provider.id}?`,
        body: "This removes the provider and its encrypted key. Curated models that reference it block deletion.",
        confirmLabel: "Delete provider", danger: true,
      }))) return;
      try {
        await api.del(`/settings/router/providers/${encodeURIComponent(provider.id)}`);
        toast("Provider deleted", "good");
        ctx.reload();
      } catch (error) {
        toast(error.message, "err");
      }
    }
  });
}

async function renderRouterPresets(host, ctx) {
  const [router, inventory] = await Promise.all([
    api.get("/settings/router"),
    api.get("/settings/router/models"),
  ]);
  const presets = clone(router.presets || {});
  const policy = clone(router.policy || {});
  const writable = Boolean(router.writable);
    const choices = (inventory.models || [])
    .filter((item) => routerMeta(item).kind === "alias")
    .map((item) => {
      const meta = routerMeta(item);
      return {
        id: item.id,
        label: providerLabel(item),
        provider: meta.provider || "",
        canonical: meta.canonical || "",
        cost: meta.blended_cost,
        context: meta.context,
        available: meta.available !== false,
        blocked: Boolean(item.blocked),
        score: meta.score || 0,
        scores: meta.scores || {},
      };
    })
    .sort((left, right) => right.score - left.score || left.id.localeCompare(right.id));
  const choiceLabel = (id) => {
    const found = choices.find((item) => item.id === id);
    return found ? found.label : "not in the current catalog";
  };
  const choiceById = new Map(choices.map((item) => [item.id, item]));
  // Individual benchmarks the operator can sort the ordered routers by. Empty
  // selection ("") keeps the shipped inventory weighting / preset ranking.
  const benchmarks = Array.isArray(inventory.benchmarks) ? inventory.benchmarks : [];
  const benchmarkSelection = {};
  const benchmarkValue = (id, component) => {
    const item = choiceById.get(id);
    if (!item) return null;
    if (component) {
      const value = (item.scores || {})[component];
      return value != null && Number.isFinite(Number(value)) ? Number(value) : null;
    }
    return Number.isFinite(Number(item.score)) ? Number(item.score) : null;
  };
  const scoreText = (id, component = "") => {
    const value = benchmarkValue(id, component);
    return value != null ? value.toFixed(1) : "—";
  };
  const contextText = (id) => {
    const item = choiceById.get(id);
    return item && item.context ? compact(item.context) : "—";
  };
  const defaultWeights = clone(presets.medium?.weights || presets.high?.weights
    || presets.coder?.weights
    || { aa_intelligence: 0.35, aa_coding: 0.35, aa_agentic: 0.15, oc_retention: 0.15 });
  // Candidate order is UI state until Save; the fields stay in the DOM so typing
  // is not interrupted by reordering.
  const candidateState = {};
  Object.entries(presets).forEach(([name, preset]) => {
    candidateState[name] = (preset.candidates || []).slice();
  });
  let dragState = null;

  const cardNode = (name) => [...host.querySelectorAll("[data-preset]")]
    .find((node) => node.dataset.preset === name);

  const candidateRows = (name) => {
    const ids = candidateState[name] || [];
    const component = benchmarkSelection[name] || "";
    if (!ids.length) {
      return `<p class="muted" style="margin:8px 0">Automatic benchmark order: every eligible model, highest benchmark score first.</p>`;
    }
    return ids.map((id, index) => `<div class="row" draggable="true" data-candidate="${attr(id)}"
        data-index="${index}" style="gap:8px;padding:6px 8px;border:1px solid var(--line);border-radius:8px;margin-bottom:6px;align-items:center;cursor:grab">
        <span class="pill">${index + 1}</span>
        <div style="flex:1;min-width:0">
          <div class="mono truncate">${esc(id)}</div>
          <div class="muted truncate">${esc(choiceLabel(id))}</div>
        </div>
        <span class="num muted" style="min-width:44px;text-align:right" title="${attr(component ? `Benchmark: ${component}` : "Benchmark score")}" aria-label="Benchmark score">${scoreText(id, component)}</span>
        <span class="num muted" style="min-width:52px;text-align:right" title="Max context window" aria-label="Max context window">${contextText(id)}</span>
        <button class="btn sm" data-move="-1" data-move-index="${index}" ${index === 0 ? "disabled" : ""} aria-label="Move up">↑</button>
        <button class="btn sm" data-move="1" data-move-index="${index}" ${index === ids.length - 1 ? "disabled" : ""} aria-label="Move down">↓</button>
        <button class="btn sm danger" data-remove-candidate="${index}" aria-label="Remove">✕</button>
      </div>`).join("");
  };

  // A searchable catalog browser, modeled on the Models inventory table, is much
  // easier than scrolling a giant <select> when a deployment has hundreds of aliases.
  const openAddModels = (name) => {
    const chosen = new Set(candidateState[name] || []);
    const component = benchmarkSelection[name] || "";
    // Selection lives outside the DOM so it survives a filter redraw.
    const picked = new Set();
    const available = choices.filter((item) => !chosen.has(item.id));
    const body = el("div");
    const search = el("input", {
      type: "search",
      placeholder: "Filter by model, provider or canonical group…",
      "aria-label": "Filter models",
      style: "min-width:200px;flex:1",
    });
    const maxCost = el("input", {
      type: "number", min: "0", step: "0.01",
      placeholder: "Max $/1M", "aria-label": "Maximum blended price per million tokens",
      style: "width:120px",
    });
    const minContext = el("input", {
      type: "text", inputmode: "numeric",
      placeholder: "Min context", "aria-label": "Minimum context window in tokens, accepts k or m",
      style: "width:130px",
    });
    const freeOnly = el("input", { type: "checkbox", "aria-label": "Only free models" });
    const selectAll = el("button", { type: "button", class: "btn sm", text: "Select all shown" });
    const status = el("span", { class: "muted" });
    const list = el("div", {
      style: "display:grid;gap:2px;max-height:52vh;overflow:auto;margin-top:10px;"
        + "border:1px solid var(--line);border-radius:8px;padding:4px",
    });
    // Accepts plain token counts as well as the compact "200k" / "1m" spellings.
    const parseCount = (value) => {
      const text = String(value || "").trim().toLowerCase().replace(/[_,\s]/g, "");
      const match = text.match(/^([0-9]*\.?[0-9]+)([km])?$/);
      if (!match) return null;
      const scale = match[2] === "m" ? 1e6 : match[2] === "k" ? 1e3 : 1;
      return Number(match[1]) * scale;
    };
    let shownCount = 0;
    const statusText = () => `${shownCount} of ${available.length} available`
      + (picked.size ? ` · ${picked.size} selected` : "");
    const rowNode = (item) => {
      const box = el("input", { type: "checkbox", "data-pick": item.id });
      box.checked = picked.has(item.id);
      box.addEventListener("change", () => {
        if (box.checked) picked.add(item.id);
        else picked.delete(item.id);
        status.textContent = statusText();
      });
      return el("label", {
        class: "row",
        style: "gap:10px;padding:7px 8px;border-radius:6px;align-items:center;cursor:pointer",
      },
        box,
        el("div", { style: "flex:1;min-width:0" },
          el("div", { class: "mono truncate", text: item.id }),
          el("div", { class: "muted truncate", text: item.label })),
        el("span", { class: "num muted", title: component ? `Benchmark: ${component}` : "Benchmark score", text: scoreText(item.id, component) }),
        item.cost != null
          ? el("span", { class: "num muted", text: `${usd(item.cost, { precise: true })}/1M` })
          : null,
        item.context ? el("span", { class: "num muted", text: compact(item.context) }) : null,
        (!item.available || item.blocked)
          ? el("span", {
              class: `pill ${item.blocked ? "bad" : "warn"}`,
              text: item.blocked ? "blocked" : "unavailable",
            })
          : null);
    };
    const draw = () => {
      const term = search.value.trim().toLowerCase();
      const costCap = maxCost.value.trim() === "" ? null : Number(maxCost.value);
      const contextFloor = parseCount(minContext.value);
      const wantFree = freeOnly.checked;
      let matches = choices.filter((item) => {
        if (chosen.has(item.id)) return false;
        if (term
          && !item.id.toLowerCase().includes(term)
          && !item.label.toLowerCase().includes(term)
          && !item.provider.toLowerCase().includes(term)
          && !item.canonical.toLowerCase().includes(term)) return false;
        if (costCap != null && Number.isFinite(costCap)
          && !(item.cost != null && item.cost <= costCap)) return false;
        if (contextFloor != null
          && !(item.context != null && item.context >= contextFloor)) return false;
        if (wantFree && !(item.cost != null && item.cost <= 0)) return false;
        return true;
      });
      if (component) {
        const value = (item) => benchmarkValue(item.id, component) ?? -Infinity;
        matches = matches.slice().sort((left, right) => value(right) - value(left));
      }
      list.replaceChildren(...(matches.length
        ? matches.map(rowNode)
        : [el("p", {
            class: "muted",
            style: "padding:8px",
            text: available.length === 0
              ? "Every catalog model is already in this router."
              : "No models match these filters.",
          })]));
      shownCount = matches.length;
      status.textContent = statusText();
    };
    selectAll.addEventListener("click", () => {
      list.querySelectorAll("[data-pick]").forEach((box) => {
        box.checked = true;
        picked.add(box.dataset.pick);
      });
      status.textContent = statusText();
    });
    [search, maxCost, minContext].forEach((node) => node.addEventListener("input", draw));
    freeOnly.addEventListener("change", draw);
    body.append(
      el("div", { class: "row", style: "gap:8px;flex-wrap:wrap" }, search),
      el("div", { class: "row", style: "gap:8px;flex-wrap:wrap;margin-top:8px" },
        maxCost, minContext,
        el("label", { class: "row", style: "gap:6px;align-items:center;cursor:pointer" },
          freeOnly, el("span", { class: "muted", text: "Free only" })),
        selectAll),
      status, list);
    draw();
    modal({
      title: `Add models to ${name}`,
      subtitle: "Pick any catalog aliases — shown best-first by benchmark score. They are appended in this order; reorder them afterwards by dragging.",
      body,
      actions: [{ label: "Cancel" }, {
        label: "Add selected", class: "primary", onClick: () => {
          const selected = [...picked];
          if (!selected.length) {
            toast("Select at least one model", "err");
            return false;
          }
          const current = candidateState[name] || [];
          candidateState[name] = [...current,
            ...selected.filter((id, index) => selected.indexOf(id) === index
              && !current.includes(id))];
          drawCandidates(name);
        },
      }],
    });
    search.focus();
  };

  const drawCandidates = (name) => {
    const node = cardNode(name);
    if (!node) return;
    const list = node.querySelector("[data-candidate-list]");
    if (list) list.innerHTML = candidateRows(name);
    const summary = node.querySelector("[data-candidate-summary]");
    if (summary) {
      const count = (candidateState[name] || []).length;
      summary.textContent = count ? `${count} listed · first available wins` : "benchmark order";
    }
    const badge = node.querySelector("[data-candidate-badge]");
    if (badge) {
      const count = (candidateState[name] || []).length;
      badge.textContent = count ? `${count} ordered` : "benchmark order";
      badge.className = `pill ${count ? "warn" : "good"}`;
    }
    if (!list) return;
    list.onclick = (event) => {
      const row = event.target.closest("[data-candidate]");
      if (!row) return;
      const index = Number(row.dataset.index);
      const remove = event.target.closest("[data-remove-candidate]");
      if (remove) {
        candidateState[name].splice(Number(remove.dataset.removeCandidate), 1);
        drawCandidates(name);
        return;
      }
      const move = event.target.closest("[data-move]");
      if (!move) return;
      const target = index + Number(move.dataset.move);
      const ids = candidateState[name];
      if (target < 0 || target >= ids.length) return;
      [ids[index], ids[target]] = [ids[target], ids[index]];
      drawCandidates(name);
    };
    list.ondragstart = (event) => {
      const row = event.target.closest("[data-candidate]");
      if (!row) return;
      dragState = { name, index: Number(row.dataset.index) };
      event.dataTransfer.effectAllowed = "move";
    };
    list.ondragover = (event) => {
      if (dragState && dragState.name === name) event.preventDefault();
    };
    list.ondrop = (event) => {
      const row = event.target.closest("[data-candidate]");
      if (!row || !dragState || dragState.name !== name) return;
      event.preventDefault();
      const target = Number(row.dataset.index);
      const ids = candidateState[name];
      const [moved] = ids.splice(dragState.index, 1);
      ids.splice(target, 0, moved);
      dragState = null;
      drawCandidates(name);
    };
  };

  const presetCard = (name, preset) => `<div class="card pad" data-preset="${attr(name)}">
      <div class="row" style="margin-bottom:10px"><h2 class="mono">${esc(name)}</h2>
        <span class="pill" data-candidate-badge>${(candidateState[name] || []).length ? `${candidateState[name].length} ordered` : "benchmark order"}</span>
        <button class="btn sm" data-rename-preset="${attr(name)}" ${writable ? "" : "disabled"}>Rename</button>
        <button class="btn sm danger" data-remove-preset="${attr(name)}" ${writable ? "" : "disabled"}>Remove</button></div>
      <div class="field-row">
        ${field("Max blended $/1M", `<input data-preset-field="max_cost" type="number" step="0.01" value="${attr(preset.max_cost ?? "")}">`)}
        ${field("Min context", `<input data-preset-field="min_context" type="number" value="${attr(preset.min_context ?? "")}">`)}
        ${field("Require tools", `<input data-preset-field="require_tools" type="checkbox" ${preset.require_tools ? "checked" : ""}>`)}
        ${field("Reasoning effort", effortSelect(preset), "Nearest supported level is used per model.")}
      </div>
      <div class="card pad" style="margin:8px 0;background:transparent">
        <label class="row" style="gap:8px;margin-bottom:8px">
          <input data-discussion-mode type="checkbox" ${preset.mode === "discussion" ? "checked" : ""}>
          <span><strong>Discussion mode</strong> — distinct models debate in rounds, then the top-ranked model judges and answers.</span>
        </label>
        <div class="field-row" data-discussion-fields style="${preset.mode === "discussion" ? "" : "display:none"}">
          ${field("Participants", `<input data-discussion-field="participants" type="number" min="2" value="${attr((preset.discussion || {}).participants ?? 3)}">`, "Distinct canonical models; min 2.")}
          ${field("Rounds", `<input data-discussion-field="rounds" type="number" min="1" value="${attr((preset.discussion || {}).rounds ?? 2)}">`)}
          ${field("Judge", `<input value="auto" disabled title="The top-ranked eligible model is reserved as judge">`)}
          ${field("Show thinking", `<input data-discussion-field="show_thinking" type="checkbox" ${(preset.discussion || {}).show_thinking !== false ? "checked" : ""}>`, "Stream the debate transcript as reasoning content.")}
        </div>
      </div>
      <div class="row" style="gap:8px;flex-wrap:wrap;margin:4px 0 8px">
        <strong>Models</strong>
        <span class="muted" data-candidate-summary></span>
        <div class="row" style="gap:6px;margin-left:auto;flex-wrap:wrap">
          <button class="btn sm primary" data-add-candidates ${writable ? "" : "disabled"}>Add models…</button>
          <select class="btn sm" data-benchmark-select ${writable ? "" : "disabled"} aria-label="Benchmark to sort by" title="Choose which benchmark to sort by">
            <option value="">Overall score</option>
            ${benchmarks.map((item) => `<option value="${attr(item)}" ${benchmarkSelection[name] === item ? "selected" : ""}>${esc(item)}</option>`).join("")}
          </select>
          <button class="btn sm" data-benchmark-order ${writable ? "" : "disabled"}>Sort by benchmark</button>
          <button class="btn sm" data-auto-order ${writable ? "" : "disabled"}>Automatic</button>
        </div>
      </div>
      <div data-candidate-list>${candidateRows(name)}</div>
      <p class="muted" style="margin:8px 0">This list is the routing order: the first available model wins.
        Drag rows or use ↑/↓ to reorder; remove any row with ✕. The cost ceiling, context minimum and tool
        requirement above still filter each model before it is tried.</p>
      <details style="margin:4px 0 8px">
        <summary class="muted" style="cursor:pointer">Benchmark weights — only used for automatic order and fallback</summary>
        <p class="muted" style="margin:8px 0">An ordered router follows the list above exactly, so these
          weights never change its order. They only rank the automatic order and the fallback when the
          list is empty (or when nothing in it is available, unless you fail closed below).
          <strong>Sort by benchmark</strong> uses the score shown on each row (overall score or one
          benchmark), so the reordered list is always sorted by the numbers you see.</p>
        ${field("Weights (JSON)", `<textarea data-preset-field="weights" style="min-height:70px">${esc(JSON.stringify(preset.weights || {}, null, 0))}</textarea>`)}
      </details>
      <label class="row" style="gap:8px">
        <input data-on-no-match type="checkbox" ${preset.on_no_match === "error" ? "checked" : ""}>
        <span>Fail when none of the listed candidates is available (instead of using benchmark order)</span>
      </label>
    </div>`;

  const cards = () => Object.entries(presets).map(([name, preset]) => presetCard(name, preset)).join("");

  const captureFields = () => {
    host.querySelectorAll("[data-preset]").forEach((node) => {
      const name = node.dataset.preset;
      const preset = { ...(presets[name] || {}) };
      node.querySelectorAll("[data-preset-field]").forEach((input) => {
        if (input.dataset.presetField === "require_tools") preset.require_tools = input.checked;
        else if (input.dataset.presetField === "weights") {
          try {
            preset.weights = JSON.parse(input.value || "{}");
          } catch {
            throw new Error(`Invalid JSON in weights for ${name}`);
          }
        } else if (input.dataset.presetField === "effort") {
          if (input.value) preset.effort = input.value;
          else delete preset.effort;
        } else if (input.value !== "") preset[input.dataset.presetField] = Number(input.value);
      });
      const discussionMode = node.querySelector("[data-discussion-mode]");
      if (discussionMode?.checked) {
        const discussion = { ...(preset.discussion || {}), judge: "auto" };
        node.querySelectorAll("[data-discussion-field]").forEach((input) => {
          if (input.dataset.discussionField === "show_thinking") {
            discussion.show_thinking = input.checked;
          } else if (input.value !== "") {
            discussion[input.dataset.discussionField] = Number(input.value);
          }
        });
        if (!discussion.participants) discussion.participants = 3;
        if (!discussion.rounds) discussion.rounds = 2;
        preset.mode = "discussion";
        preset.discussion = discussion;
      } else {
        delete preset.mode;
        delete preset.discussion;
      }
      presets[name] = preset;
    });
  };

  // Persists every router card, the policy fields and the blocklist in one
  // request. Shared by the Save button and by Rename, which stores the current
  // edits first so the rename operates on durable state rather than a draft.
  const saveRouterSettings = async ({ reload = true } = {}) => {
    const output = {};
    try {
      captureFields();
    } catch (error) {
      toast(error.message, "err");
      return false;
    }
    host.querySelectorAll("[data-preset]").forEach((node) => {
      const name = node.dataset.preset;
      const preset = { ...(presets[name] || {}) };
      const candidates = candidateState[name] || [];
      if (candidates.length) preset.candidates = candidates.slice();
      else delete preset.candidates;
      if (node.querySelector("[data-on-no-match]")?.checked) preset.on_no_match = "error";
      else delete preset.on_no_match;
      output[name] = preset;
    });
    host.querySelectorAll("[data-policy-field]").forEach((input) => {
      if (input.value === "") return;
      // Only numeric inputs are coerced; text fields such as the canonical
      // fallback preset name must stay strings (Number("medium") would be NaN).
      policy[input.dataset.policyField] = input.type === "number"
        ? Number(input.value)
        : input.value.trim();
    });
    host.querySelectorAll("[data-policy-flag]").forEach((input) => {
      policy[input.dataset.policyFlag] = input.checked;
    });
    policy.discovery = { ...(policy.discovery || {}), enabled: host.querySelector("[data-policy-discovery]").checked };
    const blocklist = host.querySelector("#blocklist-text").value.split("\n").map((line) => line.trim()).filter(Boolean);
    try {
      await api.put("/settings/router/settings", { presets: output, policy, blocklist });
    } catch (error) {
      toast(error.message, "err");
      return false;
    }
    if (reload) {
      toast("Router settings saved and reloaded", "good");
      ctx.reload();
    }
    return true;
  };

  const bindCard = (node) => {
    const name = node.dataset.preset;
    const modeToggle = node.querySelector("[data-discussion-mode]");
    modeToggle?.addEventListener("change", () => {
      const fields = node.querySelector("[data-discussion-fields]");
      if (fields) fields.style.display = modeToggle.checked ? "" : "none";
    });
    node.querySelector("[data-add-candidates]")?.addEventListener("click", () => openAddModels(name));
    node.querySelector("[data-benchmark-select]")?.addEventListener("change", (event) => {
      benchmarkSelection[name] = event.target.value;
      drawCandidates(name);
    });
    node.querySelector("[data-auto-order]")?.addEventListener("click", () => {
      candidateState[name] = [];
      drawCandidates(name);
    });
    node.querySelector("[data-benchmark-order]")?.addEventListener("click", () => {
      const current = candidateState[name] || [];
      if (!current.length) {
        toast("Add models first, then sort them by benchmark", "err");
        return;
      }
      // Sort only the models already in this router; never reintroduce the rest
      // of the catalog. Sort by the same number the row shows (the overall score
      // or the selected benchmark), highest first, so the list is visibly sorted.
      // Models missing the chosen benchmark sink to the bottom, then keep the
      // catalog order; ties also keep the catalog order.
      const component = benchmarkSelection[name] || "";
      const rank = new Map(choices.map((item, index) => [item.id, index]));
      const value = (id) => benchmarkValue(id, component) ?? -Infinity;
      candidateState[name] = current.slice().sort((left, right) =>
        value(right) - value(left)
        || (rank.get(left) ?? Number.MAX_SAFE_INTEGER) - (rank.get(right) ?? Number.MAX_SAFE_INTEGER));
      drawCandidates(name);
      toast(`Sorted ${current.length} selected models by ${component || "overall score"}`, "good");
    });
    drawCandidates(name);
  };

  const bindCards = () => {
    host.querySelectorAll("[data-preset]").forEach(bindCard);
    host.querySelectorAll("[data-rename-preset]").forEach((button) => {
      button.addEventListener("click", () => {
        const current = button.dataset.renamePreset;
        modal({
          title: `Rename ${current}`,
          subtitle: "Candidates, weights, cost ceiling and every other setting move to the new name.",
          body: (() => {
            const wrap = el("div");
            wrap.append(fieldNode("New name", el("input", { id: "rename-preset-name", value: current })));
            wrap.append(el("p", { class: "muted", text: "Job profiles that used this router are repointed to the new name as well." }));
            return wrap;
          })(),
          actions: [{ label: "Cancel" }, {
            label: "Rename", class: "primary", onClick: async (dialog) => {
              const next = dialog.querySelector("#rename-preset-name").value.trim();
              if (next === current) return true;
              if (!/^[a-z0-9][a-z0-9_-]*$/.test(next)) {
                toast("Use lowercase letters, digits, _ or -", "err");
                return false;
              }
              if (presets[next]) {
                toast("A router with that name already exists", "err");
                return false;
              }
              // Persist any draft edits first: the rename moves stored state.
              if (!(await saveRouterSettings({ reload: false }))) return false;
              try {
                await api.post(
                  `/settings/router/presets/${encodeURIComponent(current)}/rename`,
                  { name: next },
                );
              } catch (error) {
                toast(error.message, "err");
                return false;
              }
              toast(`Router renamed to ${next}`, "good");
              ctx.reload();
            },
          }],
        });
      });
    });
    host.querySelectorAll("[data-remove-preset]").forEach((button) => {
      button.addEventListener("click", () => {
        try { captureFields(); } catch { toast("Preset weights must be valid JSON", "err"); return; }
        const name = button.dataset.removePreset;
        delete presets[name];
        delete candidateState[name];
        host.querySelector("[data-preset-cards]").innerHTML = cards();
        bindCards();
      });
    });
  };

  host.innerHTML = `
    ${card({
      title: "Routers & presets",
      meta: `${Object.keys(presets).length} routing profiles`,
      actions: `<button class="btn sm" id="reset-router-settings" ${writable ? "" : "disabled"} title="Forget every saved edit and use the catalog shipped with this image">Reset edits</button>
        <button class="btn sm" id="add-preset" ${writable ? "" : "disabled"}>Add router</button>
        <button class="btn sm primary" id="save-router-settings" ${writable ? "" : "disabled"}>Save &amp; reload</button>`,
      body: `<div class="grid" style="gap:12px" data-preset-cards>${cards()}</div>`,
      note: "A router is a preset with an optional ordered candidate list. Empty lists use the benchmark ranking; listed models are tried first available in order.",
    })}
    <div class="grid g2" style="margin-top:16px">
      ${card({
        title: "Policy",
        body: `<div class="field-row">
            ${field("Max failovers", `<input data-policy-field="max_failovers" type="number" value="${attr(policy.max_failovers ?? 3)}">`)}
            ${field("Canonical fallback", `<input data-policy-field="canonical_fallback_preset" value="${attr(policy.canonical_fallback_preset ?? "medium")}">`)}
          </div>
          <div class="field-row">
            ${field("Context headroom", `<input data-policy-field="context_headroom" type="number" step="0.01" value="${attr(policy.context_headroom ?? 1.1)}">`)}
            ${field("Output reserve", `<input data-policy-field="output_reserve_tokens" type="number" value="${attr(policy.output_reserve_tokens ?? 4096)}">`)}
          </div>
          <div class="field-row">
            ${field("Discovery", `<input data-policy-discovery type="checkbox" ${(policy.discovery || {}).enabled !== false ? "checked" : ""}>`)}
            ${field("Discovery cache", `<input data-policy-field="balance_cache_seconds" type="number" value="${attr(policy.balance_cache_seconds ?? 3600)}">`)}
          </div>
          <div class="field-row">
            ${field("No-training policy", `<input data-policy-flag="only_no_train" type="checkbox" ${policy.only_no_train ? "checked" : ""}>`, "route only to providers that declare trains_on_data: no")}
          </div>`,
      })}
      ${card({
        title: "Blocklist",
        body: field("Blocked model IDs (one per line)", `<textarea id="blocklist-text" style="min-height:160px">${esc((router.blocklist || []).join("\n"))}</textarea>`),
        note: "Blocks exact provider/model aliases. Canonical groups automatically skip blocked variants.",
      })}
    </div>`;

  bindCards();
  host.querySelector("#add-preset")?.addEventListener("click", () => {
    modal({
      title: "Add router",
      subtitle: "Give it a name now; choose ordered models or leave the benchmark order.",
      body: fieldNode("Name", el("input", { id: "new-preset-name", placeholder: "fast" })),
      actions: [{ label: "Cancel" }, {
        label: "Add", class: "primary", onClick: (dialog) => {
          try { captureFields(); } catch { toast("Preset weights must be valid JSON", "err"); return false; }
          const name = dialog.querySelector("#new-preset-name").value.trim();
          if (!/^[a-z0-9][a-z0-9_-]*$/.test(name)) {
            toast("Use lowercase letters, digits, _ or -", "err");
            return false;
          }
          if (presets[name]) { toast("Preset already exists", "err"); return false; }
          presets[name] = {
            max_cost: 1, min_context: 0, require_tools: false, weights: clone(defaultWeights),
          };
          candidateState[name] = [];
          host.querySelector("[data-preset-cards]").innerHTML = cards();
          bindCards();
        },
      }],
    });
  });
  host.querySelector("#reset-router-settings")?.addEventListener("click", async () => {
    if (!window.confirm("Discard every saved router, policy, blocklist and model edit and fall back to the catalog shipped with this image?")) return;
    try {
      await api.del("/settings/router/overrides");
    } catch (error) {
      toast(`Could not reset catalogue edits: ${error.message}`, "err");
      return;
    }
    toast("Catalogue edits reset to the shipped defaults", "ok");
    ctx.reload();
  });
  host.querySelector("#save-router-settings")?.addEventListener("click", () => {
    saveRouterSettings();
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
    `<span class="mono">${esc(model)}</span>`,
    ...components.map((component) => `<span class="num">${scores[component] != null ? Number(scores[component]).toFixed(1) : "—"}</span>`),
  ]);
  const sources = Object.entries(bench.sources || {}).map(([name, source]) => [
    esc(name), esc(source.status || "—"), esc(source.url || "—"), dateTime(source.fetched_at),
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
      rows: (refresh.runs || []).map((run) => [esc(run.source), esc(run.status), dateTime(run.started_at), dateTime(run.finished_at)]),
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
  } else if (tab === "models") {
    await renderRouterModels(body, ctx);
  } else if (tab === "providers") {
    await renderProviders(body, ctx);
  } else if (tab === "presets") {
    await renderRouterPresets(body, ctx);
  } else if (tab === "catalog") {
    await renderCatalog(body, ctx);
  } else {
    await renderBenchmarks(body);
  }
}
