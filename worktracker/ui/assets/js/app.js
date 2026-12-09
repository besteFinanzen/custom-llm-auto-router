import { api } from "./api.js";
import { startRouter, onRoute, navigate, currentLocation } from "./router.js";
import {
  parseQuery, readRange, shortKey, qs, usd, pct, projectPath, esc, html as htmlTag,
} from "./lib.js";
import { empty, errorBox, pageHead, toast } from "./ui.js";
import * as home from "./views/home.js";
import * as live from "./views/live.js";
import * as health from "./views/health.js";
import * as spend from "./views/spend.js";
import * as projects from "./views/projects.js";
import * as project from "./views/project.js";
import * as models from "./views/models.js";
import * as settings from "./views/settings.js";
import * as skills from "./views/skills.js";
import * as share from "./views/share.js";
import * as passkeys from "./passkeys.js";

const ICONS = {
  home: '<path d="M3 9.5 10 3l7 6.5V17a1 1 0 0 1-1 1h-4v-5H8v5H4a1 1 0 0 1-1-1V9.5Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>',
  live: '<path d="M2 10h4l2.2-5 3.6 10L14 10h4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>',
  health: '<path d="M2 10h3l2-5 3 10 2.5-8 2 3H18" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>',
  spend: '<path d="M3 16V9M8 16V4M13 16v-5M18 16v-3" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>',
  projects: '<path d="M3 6.5A1.5 1.5 0 0 1 4.5 5h3l1.6 2H16a1.5 1.5 0 0 1 1.5 1.5v6A1.5 1.5 0 0 1 16 16H4.5A1.5 1.5 0 0 1 3 14.5v-8Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>',
  models: '<rect x="5" y="5" width="10" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M8 2.5v2M12 2.5v2M8 15.5v2M12 15.5v2M2.5 8h2M2.5 12h2M15.5 8h2M15.5 12h2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
  settings: '<circle cx="10" cy="10" r="2.6" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M10 2.8v2M10 15.2v2M2.8 10h2M15.2 10h2M4.9 4.9l1.4 1.4M13.7 13.7l1.4 1.4M15.1 4.9l-1.4 1.4M6.3 13.7l-1.4 1.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
  skills: '<path d="M4 3.5h5.5v5H4zM10.5 3.5H16v5h-5.5zM4 11.5h5.5v5H4z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M13.2 11.4v5M10.7 13.9h5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
};

const NAV = [
  { label: "Overview", items: [
    { key: "home", label: "Home", href: "/", icon: "home" },
    { key: "live", label: "Live", href: "/live", icon: "live" },
    { key: "health", label: "Health", href: "/health", icon: "health" },
  ] },
  { label: "Analyze", items: [
    { key: "spend", label: "Spend", href: "/spend", icon: "spend" },
    { key: "projects", label: "Projects", href: "/projects", icon: "projects" },
    { key: "models", label: "Models", href: "/models", icon: "models" },
  ] },
  { label: "Admin", items: [
    { key: "skills", label: "Skills", href: "/skills", icon: "skills" },
    { key: "settings", label: "Settings", href: "/settings", icon: "settings" },
  ] },
];

const RANGE_OPTIONS = [
  { key: "live", label: "Live" }, { key: "today", label: "Today" },
  { key: "7d", label: "7d" }, { key: "30d", label: "30d" },
  { key: "90d", label: "90d" }, { key: "all", label: "All" },
];

let authState = null;
let activeView = null;
let currentKey = "";
let sidebarTimer = null;
let passkeyCount = 0;

// ------------------------------------------------------------------ theme
function themeValue() {
  return localStorage.getItem("niktrack.theme") || "dark";
}

function applyTheme() {
  const value = themeValue();
  const resolved = value === "auto"
    ? (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")
    : value;
  document.documentElement.dataset.theme = resolved;
}

// ------------------------------------------------------------------ routes
function resolve(location) {
  const path = (location.pathname || "/").replace(/\/+$/, "") || "/";
  if (path === "/") return { view: "home", key: "home" };
  if (path === "/live") return { view: "live", key: "live" };
  if (path === "/health") return { view: "health", key: "health" };
  if (path === "/spend") return { view: "spend", key: "spend" };
  if (path === "/projects") return { view: "projects", key: "projects" };
  if (path === "/p") return { view: "project", key: "project" };
  if (path === "/models") return { view: "models", key: "models" };
  if (path === "/skills") return { view: "skills", key: "skills" };
  if (path === "/settings") return { view: "settings", key: "settings" };
  if (path.startsWith("/share/")) {
    return { view: "share", key: "share", token: decodeURIComponent(path.slice(7)) };
  }
  return { view: "home", key: "home", redirect: true };
}

const VIEWS = { home, live, health, spend, projects, project, models, skills, settings, share };

// ------------------------------------------------------------------ chrome
function renderNav(path) {
  const nav = document.getElementById("nav");
  nav.innerHTML = NAV.map((group) => `<div class="nav-group">
    <div class="nav-label eyebrow">${group.label}</div>
    ${group.items.map((item) => `<a class="nav-item ${item.key === currentKey ? "active" : ""}"
      href="${item.href}" data-link>${icon(item.icon)}<span>${item.label}</span></a>`).join("")}
  </div>`).join("");
  document.querySelectorAll(".nav-item").forEach((item) => {
    item.addEventListener("click", () => {
      document.getElementById("sidebar").classList.remove("open");
    });
  });
}

function icon(name) {
  return `<svg viewBox="0 0 20 20" aria-hidden="true">${ICONS[name] || ""}</svg>`;
}

function renderCrumbs(route, params) {
  const crumbs = document.getElementById("crumbs");
  let path = `<a href="/" data-link>NikTrack</a><span class="sep">/</span>`;
  let title = "Home";
  if (route.key === "home") title = "Home";
  if (route.key === "live") title = "Live";
  if (route.key === "health") title = "Health";
  if (route.key === "spend") title = params.day ? "Spend · day" : "Spend";
  if (route.key === "projects") title = "Projects";
  if (route.key === "project") title = `Projects <span class="sep">/</span> <strong>${esc(shortKey(params.key || ""))}</strong>`;
  if (route.key === "models") title = params.model
    ? `Models <span class="sep">/</span> <strong>${esc(params.model)}</strong>`
    : "Models";
  if (route.key === "skills") title = "Skills";
  if (route.key === "settings") title = "Settings";
  crumbs.innerHTML = route.key === "home" ? `<strong>Home</strong>` : `${path}${title}`;
}

function renderRange(route, ctx) {
  const host = document.getElementById("range-host");
  if (route.key === "home" || route.key === "health" || route.key === "skills"
      || route.key === "settings" || route.key === "share") {
    host.innerHTML = "";
    return;
  }
  host.innerHTML = `<div class="seg" role="tablist" aria-label="Time range">${RANGE_OPTIONS.map((option) =>
    `<button role="tab" data-range="${option.key}" class="${option.key === ctx.range ? "active" : ""}"
      aria-selected="${option.key === ctx.range}">${option.label}</button>`).join("")}</div>`;
  host.querySelectorAll("[data-range]").forEach((button) => {
    button.addEventListener("click", () => {
      const value = button.dataset.range;
      if (value === "live") { navigate("/live"); return; }
      if (route.key === "live") { navigate(`/spend?range=${value}`); return; }
      const params = new URLSearchParams(window.location.search);
      params.set("range", value);
      params.delete("day");
      const path = window.location.pathname;
      navigate(`${path}${params.toString() ? `?${params}` : ""}`);
    });
  });
}

function renderAccount(me) {
  const host = document.getElementById("account");
  host.innerHTML = `<button class="btn sm ghost" id="account-button" title="Account">
    <span class="dot good"></span><span class="who">${me && me.source === "open" ? "Open mode" : "Owner"}</span></button>`;
  host.querySelector("#account-button").addEventListener("click", () => {
    import("./ui.js").then(({ modal }) => {
      modal({
        title: "Signed in",
        subtitle: `${esc(authState && authState.app_mode ? authState.app_mode : "all")} mode · ${esc(me ? me.scope : "read")}`,
        body: htmlTag`<div class="stack" style="gap:10px">
          <div class="muted" style="font-size:12px">${me && me.source === "open"
            ? "This deployment has no password and no tokens configured, so anyone who can reach it can read it."
            : "Authenticated with the owner session cookie."}</div>
          <a class="btn" href="/settings?tab=security" data-link>Security settings</a>
          <a class="btn" href="/settings?tab=general" data-link>Appearance &amp; deployment</a>
          <button class="btn danger" id="account-signout">Sign out</button>
        </div>`,
        actions: [{ label: "Close" }],
      });
      document.getElementById("account-signout").addEventListener("click", async () => {
        try { await api.post("/auth/logout"); window.location.reload(); }
        catch (error) { toast(error.message, "err"); }
      });
    });
  });
}

async function loadSidebar() {
  const foot = document.getElementById("sidebar-foot");
  try {
    const report = await api.get("/attention");
    const daily = (report.budgets || []).filter((budget) => budget.period === "daily")
      .reduce((total, budget) => total + Number(budget.limit || 0), 0);
    const monthly = (report.budgets || []).filter((budget) => budget.period === "monthly")
      .reduce((total, budget) => total + Number(budget.limit || 0), 0);
    const dayPct = daily ? (report.today.cost / daily) * 100 : null;
    const monthPct = monthly ? (report.month.cost / monthly) * 100 : null;
    const tone = (value) => value == null ? "" : value >= 100 ? "bad" : value >= 80 ? "warn" : "good";
    foot.innerHTML = `<a class="side-card" href="/" data-link>
      <div class="row"><span class="eyebrow">Today</span>
        <span class="right mono">${usd(report.today.cost)}</span></div>
      <div class="mini-bar ${tone(dayPct)}" style="margin:7px 0"><i style="width:${Math.min(100, dayPct || 12)}%"></i></div>
      <div class="row faint" style="font-size:10.5px">
        <span>month ${usd(report.month.cost)}</span>
        <span class="right">${monthPct != null ? `${pct(monthPct)} of budget` : "no budget"}</span>
      </div>
    </a>`;
    const badge = document.querySelector(".nav-item.active .nav-count");
    if (badge) badge.remove();
    if (report.items && report.items.length) {
      const liveItem = document.querySelector('.nav-item[href="/live"]');
      if (liveItem) liveItem.insertAdjacentHTML("beforeend", `<span class="nav-count">${report.items.length}</span>`);
    }
  } catch {
    foot.innerHTML = "";
  }
}

// ------------------------------------------------------------------ auth screen
function showAuth(mode, message = "") {
  document.getElementById("shell").hidden = true;
  const setup = mode === "setup";
  const canPasskey = !setup && passkeyCount > 0 && passkeys.supported();
  let root = document.getElementById("auth-root");
  if (!root) {
    root = document.createElement("div");
    root.id = "auth-root";
    document.body.append(root);
  }
  root.innerHTML = `<div class="auth-screen">
    <div class="auth-art">
      <div class="brand"><span class="brand-mark"><svg viewBox="0 0 32 32" width="30" height="30">
        <rect width="32" height="32" rx="9" fill="currentColor"/>
        <path d="M9 22V10h3.2l7.6 8.1V10H23v12h-3.1l-7.7-8.2V22H9Z" fill="var(--brand-ink)"/></svg></span>
        <span class="brand-text"><b>NikTrack</b><small>AI work &amp; spend</small></span></div>
      <div class="stack" style="gap:18px">
        <h1>Your AI work,<br>tracked.</h1>
        <p>One screen answers “am I spending too much?”. Every number opens the
          project, model, commit or request behind it.</p>
        <div class="auth-bullets">
          <span><i></i>Budget health first, live seconds after it happens</span>
          <span><i></i>Projects, features, commits and sessions, linked end to end</span>
          <span><i></i>Read-only share links with weekly and monthly intervals</span>
        </div>
      </div>
      <div class="faint" style="font-size:11px">Self-hosted · no prompt or response storage</div>
    </div>
    <div class="auth-panel">
      <div class="auth-card">
        <h2>${setup ? "Set up NikTrack" : "Welcome back"}</h2>
        <div class="sub">${setup
          ? "Choose the password for the single owner account. It is stored with scrypt; there is no reset link."
          : "Sign in with the owner password. API tokens still work for automation."}</div>
        <form id="auth-form" autocomplete="on">
          <div class="field"><label>${setup ? "Password" : "Owner password"}</label>
            <input id="auth-password" type="password" autocomplete="${setup ? "new-password" : "current-password"}"
              autofocus required minlength="${setup ? 10 : 1}"></div>
          ${setup ? `<div class="field"><label>Confirm password</label>
            <input id="auth-confirm" type="password" autocomplete="new-password" required minlength="10"></div>` : ""}
          ${setup ? "" : `<label class="auth-toggle"><input type="checkbox" id="auth-remember" checked>
            Keep me signed in for 30 days</label>`}
          <div class="auth-error" id="auth-error">${esc(message)}</div>
          <button class="btn primary" type="submit" style="height:38px">${setup ? "Create owner account" : "Sign in"}</button>
        </form>
        ${setup ? "" : `<div class="auth-methods">
          ${canPasskey ? `<button class="btn" type="button" id="auth-passkey">Sign in with a passkey</button>` : ""}
          <button class="btn" disabled>GitHub (stage 3)</button></div>`}
        ${!setup && passkeyCount > 0 && !canPasskey
          ? `<div class="auth-note">This browser cannot use passkeys; enter the owner password instead.</div>` : ""}
        <div class="auth-note">${setup
          ? "At least 10 characters. The password cannot be recovered from the database."
          : "Forgot it? Reset with <span class=\"mono\">python -m worktracker password</span> on the host."}</div>
      </div>
    </div>
  </div>`;
  const form = root.querySelector("#auth-form");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = root.querySelector("#auth-error");
    error.textContent = "";
    const password = root.querySelector("#auth-password").value;
    if (setup) {
      const confirm = root.querySelector("#auth-confirm").value;
      if (password !== confirm) { error.textContent = "Passwords do not match."; return; }
    }
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      if (setup) await api.post("/auth/setup", { password });
      else await api.post("/auth/login", {
        password, remember: root.querySelector("#auth-remember").checked,
      });
      window.location.reload();
    } catch (failure) {
      error.textContent = failure.message;
      button.disabled = false;
    }
  });
  const passkeyButton = root.querySelector("#auth-passkey");
  if (passkeyButton) {
    passkeyButton.addEventListener("click", async () => {
      const error = root.querySelector("#auth-error");
      error.textContent = "";
      passkeyButton.disabled = true;
      try {
        const started = await api.post("/auth/passkeys/login/options", {});
        const credential = await passkeys.get(started.options);
        await api.post("/auth/passkeys/login/verify", {
          credential,
          challenge_id: started.challenge_id,
          remember: root.querySelector("#auth-remember").checked,
        });
        window.location.reload();
      } catch (failure) {
        error.textContent = failure && failure.name && failure.name !== "ApiError"
          ? passkeys.errorText(failure) : (failure.message || "Passkey sign-in failed.");
        passkeyButton.disabled = false;
      }
    });
  }
  root.querySelector("#auth-password").focus();
}

// ------------------------------------------------------------------ render
function skeletonPage() {
  return `<div class="stack" style="gap:16px">
    <div class="skeleton" style="width:220px;height:24px"></div>
    <div class="skeleton" style="width:340px"></div>
    <div class="stat-grid" style="margin-top:10px">${Array.from({ length: 5 }, () =>
      `<div class="stat"><div class="skeleton" style="width:60px"></div>
        <div class="skeleton" style="width:110px;height:22px;margin-top:8px"></div></div>`).join("")}</div>
    <div class="skeleton" style="height:220px"></div>
  </div>`;
}

async function renderRoute() {
  const location = currentLocation();
  const route = resolve(location);
  if (route.redirect) { navigate("/", { replace: true }); return; }
  const params = parseQuery(location.search);
  const range = readRange(location.search, location.pathname);
  document.body.classList.toggle("share-mode", route.view === "share");

  if (route.view === "share") {
    document.getElementById("shell").hidden = false;
    document.title = "Shared project · NikTrack";
    const host = document.getElementById("view");
    host.innerHTML = `<div class="share-shell">${skeletonPage()}</div>`;
    try {
      await share.render(host, { token: route.token, params, range, reload: renderRoute });
    } catch (error) {
      host.innerHTML = `<div class="share-shell">${pageHead({ title: "Shared project" })}${errorBox(error)}</div>`;
    }
    return;
  }

  if (!authState) return;
  if (activeView && activeView.destroy) activeView.destroy();
  activeView = VIEWS[route.view] || home;
  currentKey = route.key;
  renderNav(location.pathname);
  renderCrumbs(route, params);
  renderAccount(authState.me);
  renderRange(route, { range });
  document.title = `${route.key === "project" ? shortKey(params.key || "Project") : route.key[0].toUpperCase() + route.key.slice(1)} · NikTrack`;
  const host = document.getElementById("view");
  host.innerHTML = skeletonPage();
  const ctx = {
    params, range, reload: renderRoute, me: authState.me, location,
  };
  try {
    await activeView.render(host, ctx);
  } catch (error) {
    if (error && error.status === 401) { showAuth("login", "Your session expired."); return; }
    host.innerHTML = pageHead({ title: "Something went wrong" }) + errorBox(error,
      `<button class="btn" id="reload-page">Reload</button>`);
    const retry = host.querySelector("#reload-page");
    if (retry) retry.addEventListener("click", () => window.location.reload());
  }
  window.scrollTo({ top: 0, behavior: "instant" in document.documentElement.style ? "instant" : "auto" });
}

// ------------------------------------------------------------------ boot
function wireChrome() {
  document.getElementById("theme-btn").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    localStorage.setItem("niktrack.theme", next);
    applyTheme();
  });
  document.getElementById("refresh-btn").addEventListener("click", () => {
    renderRoute();
    loadSidebar();
    toast("Reloaded");
  });
  document.getElementById("menu-btn").addEventListener("click", () => {
    const sidebar = document.getElementById("sidebar");
    const open = sidebar.classList.toggle("open");
    document.getElementById("menu-btn").setAttribute("aria-expanded", String(open));
  });
  document.getElementById("scrim").addEventListener("click", () => {
    document.getElementById("sidebar").classList.remove("open");
  });
  window.addEventListener("niktrack:unauthorized", () => {
    if (!document.getElementById("auth-root")) showAuth("login", "Please sign in again.");
  });
  window.addEventListener("niktrack:reload", () => { renderRoute(); loadSidebar(); });
  window.addEventListener("niktrack:theme", applyTheme);
  window.addEventListener("resize", () => {
    if (window.innerWidth > 980) {
      document.getElementById("sidebar").classList.remove("open");
    }
  });
}

async function boot() {
  applyTheme();
  startRouter();
  wireChrome();
  onRoute(renderRoute);

  const location = currentLocation();
  if (location.pathname.startsWith("/share/")) {
    renderRoute();
    return;
  }
  let status;
  try { status = await api.get("/auth/status"); }
  catch (error) {
    document.getElementById("view").innerHTML = pageHead({ title: "NikTrack is unavailable" }) + errorBox(error);
    return;
  }
  if (status.setup_required) { showAuth("setup"); return; }
  passkeyCount = Number(status.passkey_count || 0);
  if (!status.authenticated && !status.open) { showAuth("login"); return; }
  try { authState = { me: await api.get("/whoami"), status }; }
  catch { showAuth("login", "Sign in to continue."); return; }
  authState.me.status = status;
  document.getElementById("shell").hidden = false;
  renderRoute();
  loadSidebar();
  sidebarTimer = window.setInterval(loadSidebar, 60_000);
}

window.addEventListener("DOMContentLoaded", boot);
