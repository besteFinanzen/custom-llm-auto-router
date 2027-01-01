// Pure helpers shared by every view. No DOM access: this file is imported by
// the Node test suite as well as the browser.

export const RANGES = [
  { key: "live", label: "Live", minutes: 60 },
  { key: "today", label: "Today", days: 1 },
  { key: "7d", label: "7d", days: 7 },
  { key: "30d", label: "30d", days: 30 },
  { key: "90d", label: "90d", days: 90 },
  { key: "all", label: "All", days: 730 },
];

export function rangeInfo(key) {
  return RANGES.find((range) => range.key === key) || RANGES[3];
}

export function rangeDays(key) {
  const info = rangeInfo(key);
  return info.days || 1;
}

export function readRange(search, pathname = "") {
  const params = new URLSearchParams(search || "");
  const value = params.get("range");
  if (pathname.startsWith("/live") || value === "live") return "live";
  if (RANGES.some((range) => range.key === value)) return value;
  if (pathname === "/p" || pathname.startsWith("/projects")) return "30d";
  if (pathname === "/" || pathname === "") return "today";
  return "30d";
}

export function qs(values) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values || {})) {
    if (value === undefined || value === null || value === "") continue;
    params.set(key, String(value));
  }
  const text = params.toString();
  return text ? `?${text}` : "";
}

export function parseQuery(search) {
  return Object.fromEntries(new URLSearchParams(search || "").entries());
}

export function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

export function attr(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

// A fragment that is already HTML. Only `html` templates and the explicit
// `raw()` wrapper produce one; everything else is escaped when interpolated.
export class SafeHtml {
  constructor(value) {
    this.value = String(value ?? "");
    Object.freeze(this);
  }

  toString() {
    return this.value;
  }

  valueOf() {
    return this.value;
  }

  get [Symbol.toStringTag]() {
    return "SafeHtml";
  }
}

export function isSafeHtml(value) {
  return value instanceof SafeHtml;
}

// Mark developer-authored (or already escaped) markup as trusted. Never wrap
// request data, git metadata or anything else an attacker can influence.
export function raw(value) {
  return value instanceof SafeHtml ? value : new SafeHtml(value);
}

function interpolate(value) {
  if (value === null || value === undefined || value === false) return "";
  if (value instanceof SafeHtml) return value.value;
  if (Array.isArray(value)) return value.map(interpolate).join("");
  return esc(value);
}

// Tagged template for HTML. Static template text is trusted; every dynamic
// value is escaped unless it is explicitly wrapped with `raw()` (or is itself
// the result of `html`). This makes the safe path the default.
export function html(strings, ...values) {
  if (!Array.isArray(strings) || !Array.isArray(strings.raw)) {
    return new SafeHtml(esc(strings));
  }
  let output = "";
  for (let index = 0; index < strings.length; index += 1) {
    output += strings[index];
    if (index < values.length) output += interpolate(values[index]);
  }
  return new SafeHtml(output);
}

const USD = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 2 });
const USD4 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 4 });

export function usd(value, opts = {}) {
  const number = Number(value || 0);
  if (opts.precise && Math.abs(number) < 1 && number !== 0) return USD4.format(number);
  return USD.format(number);
}

export function usdCompact(value) {
  const number = Number(value || 0);
  if (Math.abs(number) >= 1000) return `$${compact(number)}`;
  if (Math.abs(number) > 0 && Math.abs(number) < 1) return `$${number.toFixed(3)}`;
  return `$${number.toFixed(2)}`;
}

export function compact(value) {
  const number = Number(value || 0);
  const abs = Math.abs(number);
  if (abs >= 1e9) return `${(number / 1e9).toFixed(1)}B`;
  if (abs >= 1e6) return `${(number / 1e6).toFixed(1)}M`;
  if (abs >= 1e4) return `${(number / 1e3).toFixed(1)}k`;
  if (abs >= 1e3) return `${(number / 1e3).toFixed(2)}k`;
  return String(Math.round(number));
}

export function integer(value) {
  return new Intl.NumberFormat("en-US").format(Number(value || 0));
}

export function pct(value, digits = 0) {
  return `${Number(value || 0).toFixed(digits)}%`;
}

export function ratio(part, total) {
  const all = Number(total || 0);
  if (!all) return 0;
  return Math.round((Number(part || 0) / all) * 1000) / 10;
}

export function dur(seconds) {
  const value = Math.max(0, Number(seconds || 0));
  if (value < 60) return `${Math.round(value)}s`;
  const minutes = Math.floor(value / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours}h ${rest}m` : `${hours}h`;
}

export function dateTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, { year: "numeric", month: "short", day: "2-digit",
    hour: "2-digit", minute: "2-digit" });
}

export function dateShort(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleDateString(undefined, { month: "short", day: "2-digit" });
}

export function dayLabel(value) {
  const text = String(value || "");
  const date = new Date(`${text.slice(0, 10)}T12:00:00`);
  if (Number.isNaN(date.getTime())) return text.slice(0, 10);
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function weekLabel(value) {
  const date = new Date(`${String(value).slice(0, 10)}T12:00:00`);
  if (Number.isNaN(date.getTime())) return String(value).slice(0, 10);
  return `w/c ${date.toLocaleDateString(undefined, { month: "short", day: "numeric" })}`;
}

export function monthLabel(value) {
  const date = new Date(`${String(value).slice(0, 10)}T12:00:00`);
  if (Number.isNaN(date.getTime())) return String(value).slice(0, 7);
  return date.toLocaleDateString(undefined, { month: "long", year: "numeric" });
}

export function timeShort(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

export function ago(value) {
  if (!value) return "never";
  const then = new Date(value).getTime();
  if (Number.isNaN(then)) return "never";
  const seconds = Math.max(0, (Date.now() - then) / 1000);
  if (seconds < 45) return "just now";
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  if (seconds < 86400 * 30) return `${Math.round(seconds / 86400)}d ago`;
  return dateShort(value);
}

export function isoDay(date = new Date()) {
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 10);
}

export function addDays(iso, days) {
  const date = new Date(`${String(iso).slice(0, 10)}T12:00:00`);
  date.setDate(date.getDate() + days);
  return isoDay(date);
}

export function budgetTone(pctValue, warn = 80) {
  const value = Number(pctValue || 0);
  if (value >= 100) return "bad";
  if (value >= warn) return "warn";
  if (value > 0) return "good";
  return "";
}

export function budgetLabel(status) {
  return ({ blocked: "blocked", over: "over budget", warning: "warning", ok: "within budget" }[status]) || "no budget";
}

// Group daily calendar cells into week/month buckets. Weeks start on Monday and
// buckets are keyed by the local first day (YYYY-MM-DD).
export function bucketCells(cells, granularity = "week") {
  const buckets = new Map();
  for (const cell of cells || []) {
    const text = String(cell.date || "").slice(0, 10);
    if (!text) continue;
    const date = new Date(`${text}T12:00:00`);
    if (Number.isNaN(date.getTime())) continue;
    let start = text;
    if (granularity === "week") {
      const weekday = (date.getDay() + 6) % 7;
      start = addDays(text, -weekday);
    } else if (granularity === "month") {
      start = `${text.slice(0, 7)}-01`;
    }
    const item = buckets.get(start) || { date: start, requests: 0, tokens: 0,
      cost: 0, active_s: 0, commits: 0 };
    item.requests += Number(cell.requests || 0);
    item.tokens += Number(cell.tokens || 0);
    item.cost += Number(cell.cost || 0);
    item.active_s += Number(cell.active_s || 0);
    item.commits += Number(cell.commits || 0);
    buckets.set(start, item);
  }
  return [...buckets.values()].sort((a, b) => a.date.localeCompare(b.date));
}

export function maxOf(items, key) {
  return (items || []).reduce((max, item) => Math.max(max, Number(item[key] || 0)), 0);
}

export function sumOf(items, key) {
  return (items || []).reduce((total, item) => total + Number(item[key] || 0), 0);
}

export function shortKey(key, segments = 2) {
  const text = String(key || "");
  if (text.startsWith("path:")) {
    const parts = text.slice(5).split("/").filter(Boolean);
    return parts.slice(-segments).join("/") || text;
  }
  return text;
}

export function featureSlug(name) {
  return String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "").slice(0, 80) || "feature";
}

export function titleCase(value) {
  return String(value || "").replace(/[-_]+/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function severityRank(severity) {
  return ({ critical: 0, warning: 1, notice: 2 }[severity] ?? 3);
}

export function sortRows(rows, key, direction = "desc") {
  const sign = direction === "asc" ? 1 : -1;
  return [...rows].sort((left, right) => {
    const a = left[key];
    const b = right[key];
    if (typeof a === "number" && typeof b === "number") return (a - b) * sign;
    return String(a ?? "").localeCompare(String(b ?? "")) * sign;
  });
}

export function sharePath(token) {
  return `/share/${encodeURIComponent(token)}`;
}

export function projectPath(key, extra = {}) {
  return `/p${qs({ key, ...extra })}`;
}

export function spendPath(extra = {}) {
  return `/spend${qs(extra)}`;
}

// Keep exactly one attention badge on the Live nav item. loadSidebar runs on a
// timer and after reloads, so appending blindly leaves a stack of "1"s.
export function syncNavCount(root, count) {
  const item = root && root.querySelector
    ? root.querySelector('.nav-item[href="/live"]')
    : null;
  if (!item) return;
  for (const badge of item.querySelectorAll(".nav-count")) badge.remove();
  if (count > 0) {
    item.insertAdjacentHTML("beforeend", `<span class="nav-count">${Number(count)}</span>`);
  }
}

export function modelPath(model, extra = {}) {
  return `/models${qs({ model, ...extra })}`;
}
