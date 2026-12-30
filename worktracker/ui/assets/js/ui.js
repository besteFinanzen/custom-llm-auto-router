import {
  esc, attr, html as htmlTag, isSafeHtml, usdCompact, compact, dayLabel, weekLabel,
  monthLabel, pct, isoDay,
} from "./lib.js";

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "html") {
      if (isSafeHtml(value)) node.innerHTML = value.toString();
      else if (value instanceof Node) node.append(value);
      else node.textContent = String(value);
    } else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "value") node.value = value;
    else if (key === "checked") node.checked = Boolean(value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function frag(html) {
  const template = document.createElement("template");
  template.innerHTML = String(html || "").trim();
  return template.content;
}

export function mount(host, html) {
  host.replaceChildren();
  if (html instanceof Node) host.append(html);
  else host.append(frag(html));
  return host;
}

export function clear(host) {
  host.replaceChildren();
}

export function on(host, selector, event, handler) {
  host.addEventListener(event, (native) => {
    const target = native.target.closest(selector);
    if (target && host.contains(target)) handler(native, target);
  });
}

// ------------------------------------------------------------------ feedback
export function toast(message, tone = "") {
  const host = document.getElementById("toasts");
  if (!host) return;
  const node = el("div", { class: `toast ${tone}`.trim(), role: "status" }, message);
  host.append(node);
  window.setTimeout(() => node.remove(), 4200);
}

export function errorText(error) {
  if (!error) return "Something went wrong";
  return error.message || String(error);
}

export function modal({ title, subtitle = "", body = "", actions = [], onClose } = {}) {
  const root = document.getElementById("modals");
  let closed = false;
  const onKey = (event) => {
    if (event.key === "Escape") {
      event.preventDefault?.();
      close();
    }
  };
  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey);
    // An action may have opened a replacement modal in the same root. Only
    // clear the root when this modal is still the one mounted there.
    if (root.contains(backdrop)) root.replaceChildren();
    if (onClose) onClose();
  };
  const backdrop = el("div", { class: "modal-backdrop", role: "presentation" });
  backdrop.addEventListener("click", (event) => { if (event.target === backdrop) close(); });
  const dialog = el("div", { class: "modal", role: "dialog", "aria-modal": "true" });
  const head = el("div", { class: "modal-head" },
    el("div", { class: "row", style: "flex:1;min-width:0" },
      el("div", { style: "min-width:0" },
        el("h2", { text: title || "" }),
        subtitle ? el("div", { class: "sub", text: subtitle }) : null)),
    el("button", { class: "icon-btn", "aria-label": "Close", onclick: close }, "✕"));
  dialog.append(head);
  const bodyNode = el("div", { class: "modal-body" });
  if (body instanceof Node) bodyNode.append(body);
  else if (isSafeHtml(body)) bodyNode.innerHTML = body.toString();
  else if (body !== null && body !== undefined && body !== "") bodyNode.textContent = String(body);
  dialog.append(bodyNode);
  if (actions.length) {
    const foot = el("div", { class: "modal-foot" });
    for (const action of actions) {
      foot.append(el("button", {
        class: `btn ${action.class || ""}`.trim(),
        onclick: async () => {
          const result = action.onClick ? await action.onClick(dialog, close) : undefined;
          if (result !== false) close();
        },
      }, action.label));
    }
    dialog.append(foot);
  }
  backdrop.append(dialog);
  root.replaceChildren(backdrop);
  document.addEventListener("keydown", onKey);
  return { root: dialog, close };
}

export function confirmDialog({ title, body = "", confirmLabel = "Confirm", danger = false } = {}) {
  return new Promise((resolve) => {
    modal({
      title,
      body: htmlTag`<p class="muted">${body}</p>`,
      actions: [
        { label: "Cancel", onClick: () => resolve(false) },
        { label: confirmLabel, class: danger ? "danger" : "primary", onClick: () => resolve(true) },
      ],
      onClose: () => resolve(false),
    });
  });
}

// ------------------------------------------------------------------ blocks
// Text fields (`title`, `eyebrow`) are escaped here. `subtitle` and `actions`
// are trusted markup: build them with `html`/`raw`, and call `esc()`/`attr()`
// on any request, git or catalog value before interpolating it.
export function pageHead({ title, subtitle = "", actions = "", eyebrow = "" }) {
  return `<div class="page-head">
    <div class="titles">
      ${eyebrow ? `<span class="eyebrow">${esc(eyebrow)}</span>` : ""}
      <h1>${esc(title)}</h1>
      ${subtitle ? `<div class="sub">${subtitle}</div>` : ""}
    </div>
    ${actions ? `<div class="page-actions">${actions}</div>` : ""}
  </div>`;
}

// `title` and `meta` are escaped text. `actions`, `body` and `note` are trusted
// markup, so callers must escape server data (or use the `html` template).
export function card({ title = "", meta = "", actions = "", body = "", flush = false,
  href = "", note = "", class: klass = "" } = {}) {
  const head = title || meta || actions
    ? `<div class="card-head"><h2>${esc(title)}</h2>${meta ? `<span class="meta">${esc(meta)}</span>` : ""}
       ${actions ? `<div class="actions">${actions}</div>` : ""}</div>`
    : "";
  const inner = `<div class="card-body${flush ? " flush" : ""}">${body}</div>`;
  if (href) {
    return `<a class="card card-link ${klass}" href="${attr(href)}" data-link>${head}${inner}${note ? `<div class="card-note">${note}</div>` : ""}</a>`;
  }
  return `<div class="card ${klass}">${head}${inner}${note ? `<div class="card-note">${note}</div>` : ""}</div>`;
}

// `label` and the tooltip `title` are escaped. `value`, `sub` and `spark` may
// contain markup, so escape dynamic text before passing it in.
export function stat({ label, value, sub = "", href = "", tone = "", spark = "", title = "" }) {
  const body = `<div class="label">${esc(label)}</div>
    <div class="value">${value}</div>
    ${sub ? `<div class="sub">${sub}</div>` : ""}
    ${spark || ""}`;
  const klass = `stat ${tone ? `accent` : ""}`.trim();
  if (href) {
    return `<a class="${klass}" href="${attr(href)}" data-link title="${attr(title)}">${body}</a>`;
  }
  return `<div class="${klass}" title="${attr(title)}">${body}</div>`;
}

export function pill(text, tone = "") {
  return `<span class="pill ${tone}">${esc(text)}</span>`;
}

export function dot(tone = "") {
  return `<span class="dot ${tone}"></span>`;
}

export function bar(value, tone = "") {
  const width = Math.max(0, Math.min(100, Number(value || 0)));
  return `<div class="bar ${tone}"><i style="width:${width}%"></i></div>`;
}

export function ring(value, tone = "", size = "") {
  const width = Math.max(0, Math.min(100, Number(value || 0)));
  return `<span class="ring ${tone} ${size}" style="--pct:${width}" role="img" aria-label="${pct(width)}"></span>`;
}

// `sub` and `action` are trusted markup; escape any request or git value first.
export function empty({ title = "Nothing here yet", sub = "", action = "", icon = "∅" } = {}) {
  return `<div class="empty">
    <div class="e-mark">${esc(icon)}</div>
    <div class="e-title">${esc(title)}</div>
    ${sub ? `<div class="e-sub">${sub}</div>` : ""}
    ${action ? `<div style="margin-top:6px">${action}</div>` : ""}
  </div>`;
}

export function skeleton(lines = 3) {
  return `<div class="stack">${Array.from({ length: lines }, (_item, index) =>
    `<div class="skeleton" style="width:${92 - index * 12}%"></div>`).join("")}</div>`;
}

export function errorBox(error, retry = "") {
  return `<div class="error-box">
    <h3>Could not load this view</h3>
    <p>${esc(errorText(error))}</p>
    ${retry ? `<div style="margin-top:10px">${retry}</div>` : ""}
  </div>`;
}

// ------------------------------------------------------------------ tables
// Column labels, hrefs and row keys are escaped. Cell contents are trusted
// markup, so a caller rendering a project, branch, model or commit must pass
// `esc(value)` (or a `SafeHtml` fragment) rather than a raw string.
export function table({ columns = [], rows = [], empty: emptyState = "", compact = false,
  onRow = null, rowKey = null } = {}) {
  if (!rows.length) {
    return { html: emptyState || empty({ title: "No rows", sub: "Nothing matched this range." }),
      onRow: null };
  }
  const head = columns.map((column) =>
    `<th class="${column.num ? "num" : ""} ${column.tight ? "tight" : ""}">${esc(column.label ?? "")}</th>`).join("");
  const body = rows.map((row, index) => {
    const cells = Array.isArray(row) ? row : row.cells;
    const clickable = Boolean((row && row.href) || onRow);
    const tds = cells.map((cell, cellIndex) => {
      const column = columns[cellIndex] || {};
      return `<td class="${column.num ? "num" : ""} ${column.tight ? "tight" : ""}"
        data-label="${attr(column.label ?? "")}">${cell ?? "—"}</td>`;
    }).join("");
    const attrs = [
      clickable ? 'class="click"' : "",
      row && row.href ? `data-href="${attr(row.href)}"` : "",
      rowKey ? `data-key="${attr(rowKey(row, index))}"` : "",
    ].filter(Boolean).join(" ");
    return `<tr ${attrs}>${tds}</tr>`;
  }).join("");
  const html = `<div class="tbl-wrap"><table class="tbl ${compact ? "compact" : ""} responsive">
    <thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
  return { html, onRow };
}

export function bindTable(host, built, onRow = null) {
  const handler = onRow || built.onRow;
  host.querySelectorAll("tbody tr").forEach((row) => {
    row.addEventListener("click", (event) => {
      if (event.target.closest("button, a, input, select")) return;
      if (row.dataset.href) {
        window.history.pushState({}, "", row.dataset.href);
        window.dispatchEvent(new PopStateEvent("popstate"));
      } else if (handler) {
        handler(row, event);
      }
    });
  });
}

export function htmlTable(host, built, onRow = null) {
  mount(host, built.html);
  bindTable(host, built, onRow);
}

// ------------------------------------------------------------------ controls
export function segmented(options, active, onPick) {
  const html = `<div class="seg" role="tablist">${options.map((option) =>
    `<button role="tab" data-value="${attr(option.key)}" class="${option.key === active ? "active" : ""}"
      aria-selected="${option.key === active}">${esc(option.label)}</button>`).join("")}</div>`;
  return { html, bind(host) { bindSegmented(host, onPick); } };
}

export function bindSegmented(host, onPick) {
  host.querySelectorAll(".seg button").forEach((button) => {
    button.addEventListener("click", () => onPick(button.dataset.value, button));
  });
}

// `control` and `hint` are trusted markup; callers escape dynamic values.
// `options.forId` and `options.labelId` let callers associate labels with controls.
export function field(label, control, hint = "", { forId = "", labelId = "" } = {}) {
  const labelAttrs = `${labelId ? ` id="${attr(labelId)}"` : ""}` +
    `${forId ? ` for="${attr(forId)}"` : ""}`;
  return `<div class="field"><label${labelAttrs}>${esc(label)}</label>${control}
    ${hint ? `<span class="hint">${hint}</span>` : ""}</div>`;
}

export function select(name, options, value, attrs = "") {
  const id = /\bid=/.test(attrs) ? "" : ` id="${attr(name)}"`;
  return `<select name="${attr(name)}"${id} ${attrs}>${options.map((option) => {
    const item = typeof option === "string" ? { value: option, label: option } : option;
    return `<option value="${attr(item.value)}" ${String(item.value) === String(value) ? "selected" : ""}>${esc(item.label)}</option>`;
  }).join("")}</select>`;
}

// ------------------------------------------------------------------ charts
const ACCENT = "#7c8cff";

function scale(value, min, max, size) {
  if (max === min) return size / 2;
  return size - ((value - min) / (max - min)) * size;
}

export function sparkline(values, { color = ACCENT, height = 30, width = 120 } = {}) {
  const numbers = (values || []).map((value) => Number(value || 0));
  if (!numbers.length) return "";
  const max = Math.max(...numbers, 1);
  const step = numbers.length > 1 ? width / (numbers.length - 1) : width;
  const points = numbers.map((value, index) =>
    `${(index * step).toFixed(1)},${(height - (value / max) * (height - 4) - 2).toFixed(1)}`);
  return `<svg class="spark" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}"
    preserveAspectRatio="none" aria-hidden="true">
    <path d="M${points.join(" L")}" fill="none" stroke="${color}" stroke-width="1.5"
      stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}

export function lineChart(points, options = {}) {
  const {
    series = [{ key: "cost", color: ACCENT, label: "Cost", fill: true }],
    height = 190, yFormat = usdCompact, xFormat = dayLabel, hrefFor = null,
    yTicks = 3, unit = "cost",
  } = options;
  const rows = (points || []).filter(Boolean);
  if (!rows.length) return `<div class="chart-empty">No data in this range</div>`;
  const width = 820;
  const pad = { left: 48, right: 12, top: 12, bottom: 24 };
  const plotWidth = width - pad.left - pad.right;
  const plotHeight = height - pad.top - pad.bottom;
  const max = Math.max(1, ...rows.flatMap((row) => series.map((item) => Number(row[item.key] || 0))));
  const step = rows.length > 1 ? plotWidth / (rows.length - 1) : plotWidth;
  const x = (index) => pad.left + index * step;
  const y = (value) => pad.top + scale(Number(value || 0), 0, max, plotHeight);
  const grid = Array.from({ length: yTicks }, (_item, index) => {
    const value = (max / (yTicks - 1)) * index;
    const yPos = y(value);
    return `<line class="grid-line" x1="${pad.left}" x2="${width - pad.right}" y1="${yPos}" y2="${yPos}"/>
      <text class="axis" x="${pad.left - 7}" y="${yPos + 3}" text-anchor="end">${yFormat(value)}</text>`;
  }).join("");
  const paths = series.map((item) => {
    const coords = rows.map((row, index) => `${x(index).toFixed(1)},${y(row[item.key]).toFixed(1)}`);
    const line = `M${coords.join(" L")}`;
    const area = item.fill
      ? `<path class="series-area" d="${line} L${x(rows.length - 1)},${pad.top + plotHeight} L${pad.left},${pad.top + plotHeight} Z" fill="${item.color}"/>`
      : "";
    return `${area}<path class="series-line" d="${line}" stroke="${item.color}"/>`;
  }).join("");
  const ticks = [0, Math.floor((rows.length - 1) / 2), rows.length - 1]
    .filter((value, index, list) => list.indexOf(value) === index && value >= 0);
  const xLabels = ticks.map((index) =>
    `<text class="axis" x="${x(index)}" y="${height - 6}"
      text-anchor="${index === 0 ? "start" : index === rows.length - 1 ? "end" : "middle"}">${esc(xFormat(rows[index].date || rows[index].t || ""))}</text>`).join("");
  const hits = hrefFor ? rows.map((row, index) =>
    `<rect class="hit" x="${x(index) - step / 2}" y="${pad.top}" width="${Math.max(step, 2)}"
      height="${plotHeight}" data-href="${attr(hrefFor(row))}"></rect>`).join("") : "";
  return `<div class="chart-wrap"><svg class="chart" viewBox="0 0 ${width} ${height}"
    preserveAspectRatio="xMidYMid meet" role="img" aria-label="usage chart">
    ${grid}${paths}${xLabels}${hits}</svg>
    ${series.length > 1 ? `<div class="legend" style="margin-top:8px">${series.map((item) =>
      `<span><i style="background:${item.color}"></i>${esc(item.label)}</span>`).join("")}</div>` : ""}
  </div>`;
}

export function barChart(points, options = {}) {
  const {
    key = "requests", color = ACCENT, height = 160, yFormat = compact,
    xFormat = dayLabel, hrefFor = null,
  } = options;
  const rows = (points || []).filter(Boolean);
  if (!rows.length) return `<div class="chart-empty">No data in this range</div>`;
  const width = 820;
  const pad = { left: 44, right: 10, top: 10, bottom: 22 };
  const plotWidth = width - pad.left - pad.right;
  const plotHeight = height - pad.top - pad.bottom;
  const max = Math.max(1, ...rows.map((row) => Number(row[key] || 0)));
  const step = plotWidth / rows.length;
  const barWidth = Math.max(2, step * 0.66);
  const bars = rows.map((row, index) => {
    const barHeight = (Number(row[key] || 0) / max) * plotHeight;
    const x = pad.left + index * step + (step - barWidth) / 2;
    const y = pad.top + plotHeight - barHeight;
    return `<rect class="bar" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barWidth.toFixed(1)}"
      height="${Math.max(1, barHeight).toFixed(1)}" rx="2" fill="${color}"
      ${hrefFor ? `data-href="${attr(hrefFor(row))}"` : ""}>
      <title>${esc(xFormat(row.date || row.t || ""))} · ${yFormat(row[key])}</title></rect>`;
  }).join("");
  const grid = [0, 0.5, 1].map((fraction) => {
    const yPos = pad.top + plotHeight * fraction;
    return `<line class="grid-line" x1="${pad.left}" x2="${width - pad.right}" y1="${yPos}" y2="${yPos}"/>
      <text class="axis" x="${pad.left - 6}" y="${yPos + 3}" text-anchor="end">${yFormat(max * (1 - fraction))}</text>`;
  }).join("");
  const first = rows[0] ? xFormat(rows[0].date || rows[0].t || "") : "";
  const last = rows.at(-1) ? xFormat(rows.at(-1).date || rows.at(-1).t || "") : "";
  return `<svg class="chart" viewBox="0 0 ${width} ${height}" preserveAspectRatio="xMidYMid meet"
    role="img" aria-label="bar chart">
    ${grid}${bars}
    <text class="axis" x="${pad.left}" y="${height - 6}" text-anchor="start">${esc(first)}</text>
    <text class="axis" x="${width - pad.right}" y="${height - 6}" text-anchor="end">${esc(last)}</text>
  </svg>`;
}

export function bindChart(host) {
  host.querySelectorAll(".chart [data-href]").forEach((node) => {
    node.addEventListener("click", () => {
      window.history.pushState({}, "", node.dataset.href);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
  });
}

export function intensity(value, max) {
  const ratio = max > 0 ? Math.min(1, Number(value || 0) / max) : 0;
  return Math.max(0, ratio);
}

export function tint(value, max) {
  const alpha = 0.08 + intensity(value, max) * 0.82;
  return `rgba(124,140,255,${alpha.toFixed(3)})`;
}

export function heatmap(cells, options = {}) {
  const { valueKey = "active_s", format = (value) => `${Math.round(value / 60)}m` } = options;
  const rows = cells || [];
  if (!rows.length) return empty({ title: "No activity yet", sub: "The heatmap fills in as heartbeats arrive." });
  const max = Math.max(1, ...rows.map((cell) => Number(cell[valueKey] || 0)));
  const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const header = ["", ...Array.from({ length: 24 }, (_item, hour) => hour % 6 === 0 ? `${hour}` : "")]
    .map((label) => `<div class="h">${label}</div>`).join("");
  const body = [0, 1, 2, 3, 4, 5, 6].map((weekday) => {
    const label = days[weekday];
    const cellsForDay = rows.filter((cell) => Number(cell.weekday) === weekday).sort((a, b) => a.hour - b.hour);
    const cols = Array.from({ length: 24 }, (_item, hour) => {
      const cell = cellsForDay.find((item) => Number(item.hour) === hour) || {};
      const value = Number(cell[valueKey] || 0);
      return `<div class="c" style="background:${value ? tint(value, max) : "var(--raised)"}"
        title="${attr(`${label} ${hour}:00 · ${format(value)} · ${usdCompact(cell.cost)} · ${cell.requests || 0} req`)}"></div>`;
    }).join("");
    return `<div class="d">${label[0]}</div>${cols}`;
  }).join("");
  return `<div class="heat">${header}${body}</div>`;
}

export function calendarGrid(cells, { hrefFor = null } = {}) {
  const rows = (cells || []).filter((cell) => cell && cell.date);
  if (!rows.length) return empty({ title: "No calendar data" });
  const max = Math.max(1, ...rows.map((cell) => Number(cell.cost || 0)));
  const byDate = new Map(rows.map((cell) => [cell.date, cell]));
  const first = new Date(`${rows[0].date}T12:00:00`);
  const start = new Date(first);
  start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
  const end = new Date(`${rows.at(-1).date}T12:00:00`);
  const weeks = [];
  const cursor = new Date(start);
  while (cursor <= end) {
    const column = [];
    for (let day = 0; day < 7; day += 1) {
      const date = new Date(cursor);
      date.setDate(date.getDate() + day);
      const key = isoDay(date);
      const cell = byDate.get(key);
      const value = cell ? Number(cell.cost || 0) : 0;
      const bg = cell ? (value ? tint(value, max) : "var(--raised)") : "transparent";
      const href = hrefFor && cell ? hrefFor(cell) : "";
      column.push(`<div class="c" style="background:${bg}" ${href ? `data-href="${attr(href)}"` : ""}
        title="${attr(`${key}${cell ? ` · ${usdCompact(cell.cost)} · ${cell.requests || 0} req · ${compact(cell.tokens)} tok` : " · no activity"}`)}"></div>`);
    }
    weeks.push(`<div class="col">${column.join("")}</div>`);
    cursor.setDate(cursor.getDate() + 7);
  }
  return `<div class="cal">${weeks.join("")}</div>
    <div class="cal-legend" style="margin-top:8px;justify-content:flex-end">less
      ${[0.1, 0.3, 0.55, 0.8].map((alpha) =>
        `<span class="c" style="background:rgba(124,140,255,${alpha})"></span>`).join("")}
      more</div>`;
}

// ------------------------------------------------------------------ inspector
let inspectorReturnFocus = null;

// `title` is escaped here. `subtitle`, `body` and `actions` are trusted markup:
// callers must escape request, commit, session and attribution data first.
export function openInspector({ title, subtitle = "", body = "", actions = "", onMount } = {}) {
  const panel = document.getElementById("inspector");
  const scrim = document.getElementById("scrim");
  inspectorReturnFocus = document.activeElement;
  panel.innerHTML = `<div class="inspector-head">
      <div class="titles"><h2>${esc(title)}</h2>${subtitle ? `<div class="sub">${subtitle}</div>` : ""}</div>
      <button class="icon-btn" data-close aria-label="Close details">✕</button>
    </div>
    <div class="inspector-body">${body}</div>
    ${actions ? `<div class="inspector-foot">${actions}</div>` : ""}`;
  panel.hidden = false;
  scrim.hidden = false;
  document.body.style.overflow = "hidden";
  panel.querySelector("[data-close]").addEventListener("click", closeInspector);
  scrim.addEventListener("click", closeInspector, { once: true });
  panel.querySelectorAll("[data-href]").forEach((node) => {
    node.addEventListener("click", () => {
      closeInspector();
      window.history.pushState({}, "", node.dataset.href);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
  });
  panel.querySelectorAll("[data-close-inspector]").forEach((node) =>
    node.addEventListener("click", closeInspector));
  if (onMount) onMount(panel);
  panel.focus();
}

export function closeInspector() {
  const panel = document.getElementById("inspector");
  const scrim = document.getElementById("scrim");
  if (!panel || panel.hidden) return;
  panel.hidden = true;
  panel.innerHTML = "";
  scrim.hidden = true;
  scrim.replaceWith(scrim.cloneNode(true));
  document.body.style.overflow = "";
  if (inspectorReturnFocus && inspectorReturnFocus.focus) inspectorReturnFocus.focus();
}

// Values are escaped by default. Pass a `SafeHtml` fragment for developer
// markup, or set `trusted` only for markup that is already known safe.
export function kv(pairs, { trusted = false } = {}) {
  return `<dl class="kv">${pairs.map(([key, value]) => {
    let cell = "—";
    if (value !== null && value !== undefined && value !== "") {
      if (trusted) cell = String(value);
      else if (isSafeHtml(value)) cell = value.toString();
      else cell = esc(value);
    }
    return `<dt>${esc(key)}</dt><dd>${cell}</dd>`;
  }).join("")}</dl>`;
}

export function toneFor(status) {
  return ({ blocked: "bad", over: "bad", warning: "warn", ok: "good" }[status]) || "";
}

export { weekLabel, monthLabel };
