import { api, apiPath } from "../api.js";
import {
  card, pageHead, stat, pill, dot, table, bindTable, empty, modal, toast, field,
  select, kv, confirmDialog, openInspector, errorBox,
} from "../ui.js";
import {
  esc, attr, html as htmlTag, raw, usd, integer, pct, dateTime, dateShort, ago, qs, compact,
  projectPath, rangeDays, sharePath, dur,
} from "../lib.js";
import { navigate } from "../router.js";
import * as passkeys from "../passkeys.js";

const BACKUP_CHUNK_BYTES = 512 * 1024;
const MAX_BACKUP_BYTES = 100 * 1024 * 1024;

const TABS = [
  { key: "general", label: "General" },
  { key: "security", label: "Security" },
  { key: "alerts", label: "Alerts" },
  { key: "sharing", label: "Sharing" },
  { key: "backup", label: "Backup" },
  { key: "keys", label: "API keys" },
  { key: "jobs", label: "Jobs" },
  { key: "attribution", label: "Attribution" },
  { key: "runtime", label: "Runtime" },
];

function tabHref(tab) {
  return `/settings${qs({ tab })}`;
}

async function renderGeneral(host) {
  const config = await api.get("/config");
  host.innerHTML = `
  <div class="grid g2">
    ${card({ title: "Deployment", body: kv([
      ["App mode", config.app_mode], ["Timezone", config.timezone],
      ["Public URL", config.public_url || "—"], ["Auth enabled", config.auth_enabled ? "yes" : "open mode"],
      ["Router auth", config.router_auth_enabled ? "enabled" : "open"],
      ["Retention", config.retention_days ? `${config.retention_days} days` : "keep forever"],
    ]) })}
    ${card({ title: "Appearance", body: `<div class="stack" style="gap:12px">
      ${field("Theme", `<div class="seg" id="theme-seg">
        <button data-theme-value="dark">Dark</button>
        <button data-theme-value="light">Light</button>
        <button data-theme-value="auto">Auto</button></div>`)}
      <div class="muted" style="font-size:12px">The choice is stored in this browser. Dark is the default.</div>
      <div class="row"><button class="btn" id="sign-out">Sign out</button>
        <button class="btn" id="reload-app">Reload app</button></div>
    </div>` })}
  </div>
  <div style="margin-top:16px">${card({ title: "How NikTrack fits together", body: `
    <div class="grid g3" style="gap:12px">
      ${miniCard("Router", "OpenAI-compatible gateway. Every request carries attribution headers added by the OpenCode plugin.")}
      ${miniCard("Tracker", "Immutable usage, projects, commits, sessions, budgets and features in PostgreSQL.")}
      ${miniCard("NikTrack", "This UI: spend health first, then drill into any project, model, commit or request.")}
    </div>` })}</div>`;

  const current = localStorage.getItem("niktrack.theme") || "dark";
  host.querySelectorAll("#theme-seg button").forEach((button) => {
    button.classList.toggle("active", button.dataset.themeValue === current);
    button.addEventListener("click", () => {
      localStorage.setItem("niktrack.theme", button.dataset.themeValue);
      window.dispatchEvent(new CustomEvent("niktrack:theme"));
      host.querySelectorAll("#theme-seg button").forEach((item) =>
        item.classList.toggle("active", item === button));
    });
  });
  host.querySelector("#sign-out").addEventListener("click", async () => {
    try { await api.post("/auth/logout"); window.location.assign("/"); }
    catch (error) { toast(error.message, "err"); }
  });
  host.querySelector("#reload-app").addEventListener("click", () => window.location.reload());
}

function miniCard(title, body) {
  return `<div class="card pad"><div class="eyebrow" style="margin-bottom:6px">${esc(title)}</div>
    <div class="muted" style="font-size:12px">${esc(body)}</div></div>`;
}

async function renderSecurity(host) {
  const [sessions, , passkeyData] = await Promise.all([
    api.get("/auth/sessions").catch(() => ({ sessions: [] })),
    api.get("/auth/status").catch(() => ({})),
    api.get("/auth/passkeys").catch(() => ({ passkeys: [] })),
  ]);
  const registered = passkeyData.passkeys || [];
  const supportsPasskeys = passkeys.supported();
  const rows = (sessions.sessions || []).map((session) => [
    session.current
      ? `${pill("this device", "good")} <span class="mono">${esc(session.ip || "")}</span>`
      : `<span class="mono">${esc(session.ip || "—")}</span>`,
    `<span class="truncate muted" style="display:block;max-width:320px">${esc(session.user_agent || "—")}</span>`,
    dateTime(session.created_at),
    ago(session.last_seen_at),
    dateTime(session.expires_at),
    session.current ? "" : `<button class="btn sm danger" data-revoke="${attr(session.id)}">Revoke</button>`,
  ]);
  const sessionTable = table({
    columns: [{ label: "Device" }, { label: "User agent" }, { label: "Created" }, { label: "Last seen" },
      { label: "Expires" }, { label: "" }],
    rows, compact: true,
    empty: empty({ title: "No active sessions" }),
  });
  const passkeyItems = registered.map((item) => `<div class="list-item" style="padding:10px 0">
    <div class="li-main">
      <div class="li-title">${esc(item.label || "Passkey")} ${item.backed_up ? pill("synced", "good") : ""}</div>
      <div class="li-sub">${esc(passkeySummary(item))}</div>
    </div>
    <button class="btn sm danger" data-passkey-del="${attr(item.id)}">Remove</button>
  </div>`).join("");
  host.innerHTML = `
  <div class="grid g2">
    ${card({ title: "Password", body: `<div class="stack" style="gap:10px">
      ${field("Current password", `<input id="pw-current" type="password" autocomplete="current-password">`)}
      ${field("New password", `<input id="pw-new" type="password" autocomplete="new-password">`, "At least 10 characters.")}
      ${field("Confirm new password", `<input id="pw-confirm" type="password" autocomplete="new-password">`)}
      <div class="row"><button class="btn primary" id="pw-save">Change password</button>
        <span class="muted" style="font-size:11px">Changing it signs out every other device.</span></div>
    </div>` })}
    ${card({ title: "Stronger sign-in", body: `<div class="stack" style="gap:14px">
      <div class="stack" style="gap:8px">
        <div class="li-title">Passkeys <span class="muted" style="font-weight:400">· ${registered.length} registered</span></div>
        <div class="muted" style="font-size:12px">Touch ID, Windows Hello, or a phone. The private key stays on the device; only the public key is stored.</div>
        ${registered.length ? `<div>${passkeyItems}</div>`
          : `<div class="muted" style="font-size:12px">No passkeys yet — add one to sign in without the password.</div>`}
        ${supportsPasskeys ? `<div class="row" style="gap:8px;align-items:flex-end">
          <div class="field" style="flex:1;margin:0"><label>Device name</label>
            <input id="passkey-label" maxlength="80" placeholder="Laptop"></div>
          <button class="btn primary" id="passkey-add">Add passkey</button></div>`
          : `<div class="muted" style="font-size:12px">This browser cannot use passkeys. Open the site over HTTPS in a browser with WebAuthn support.</div>`}
      </div>
      <div style="border-top:1px solid var(--line);padding-top:10px">
        ${stagedMethod("GitHub", "Link one GitHub account. Useful when you lose the password.", "Stage 3")}
      </div>
    </div>` })}
  </div>
  <div style="margin-top:16px">${card({ title: "Active sessions", meta: `${rows.length} device${rows.length === 1 ? "" : "s"}`,
    body: sessionTable.html, flush: true })}</div>`;
  bindTable(host, sessionTable);
  host.querySelectorAll("[data-revoke]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!(await confirmDialog({ title: "Revoke this session?", body: "That device has to sign in again.", confirmLabel: "Revoke", danger: true }))) return;
      try { await api.del(`/auth/sessions/${button.dataset.revoke}`); toast("Session revoked"); window.dispatchEvent(new CustomEvent("niktrack:reload")); }
      catch (error) { toast(error.message, "err"); }
    });
  });
  const addPasskey = host.querySelector("#passkey-add");
  if (addPasskey) addPasskey.addEventListener("click", async () => {
    const label = host.querySelector("#passkey-label").value.trim() || "Passkey";
    addPasskey.disabled = true;
    try {
      const started = await api.post("/auth/passkeys/register/options", {});
      const credential = await passkeys.create(started.options);
      await api.post("/auth/passkeys/register/verify", {
        credential, challenge_id: started.challenge_id, label,
      });
      toast("Passkey added", "good");
      window.dispatchEvent(new CustomEvent("niktrack:reload"));
    } catch (error) {
      toast(error && error.name && error.name !== "ApiError"
        ? passkeys.errorText(error) : (error.message || "Could not add the passkey."), "err");
      addPasskey.disabled = false;
    }
  });
  host.querySelectorAll("[data-passkey-del]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!(await confirmDialog({ title: "Remove this passkey?", body: "That device can no longer sign in with it.", confirmLabel: "Remove", danger: true }))) return;
      try { await api.del(`/auth/passkeys/${button.dataset.passkeyDel}`); toast("Passkey removed"); window.dispatchEvent(new CustomEvent("niktrack:reload")); }
      catch (error) { toast(error.message, "err"); }
    });
  });
  host.querySelector("#pw-save").addEventListener("click", async () => {
    const current = host.querySelector("#pw-current").value;
    const next = host.querySelector("#pw-new").value;
    const confirm = host.querySelector("#pw-confirm").value;
    if (next !== confirm) { toast("New passwords do not match", "err"); return; }
    try {
      await api.post("/auth/password", { current, new: next });
      toast("Password changed", "good");
      host.querySelectorAll("input[type=password]").forEach((input) => { input.value = ""; });
    } catch (error) { toast(error.message, "err"); }
  });
}

function passkeySummary(item) {
  const bits = [];
  if (item.device_type) {
    bits.push(item.device_type === "multi_device"
      ? "multi-device" : String(item.device_type).replace(/_/g, " "));
  }
  if (item.transports) bits.push(String(item.transports).split(",").filter(Boolean).join(" / "));
  bits.push(`added ${dateShort(item.created_at)}`);
  bits.push(item.last_used_at ? `last used ${ago(item.last_used_at)}` : "never used");
  return bits.join(" · ");
}

function stagedMethod(title, body, stage) {
  return `<div class="list-item" style="padding:12px 0">
    <div class="li-main"><div class="li-title">${esc(title)} ${pill(stage, "warn")}</div>
      <div class="li-sub">${esc(body)}</div></div>
  </div>`;
}

async function renderAlerts(host) {
  const data = await api.get("/settings/alerts");
  const smtp = data.smtp || {};
  const limits = data.thresholds || {};
  host.innerHTML = `
  <div class="grid g-side">
    ${card({ title: "Email delivery", meta: smtp.enabled ? "enabled" : "disabled", body: `
      <div class="stack" style="gap:10px">
        <label class="row" style="font-size:12px"><input type="checkbox" id="smtp-enabled" ${smtp.enabled ? "checked" : ""}>
          Send spend alerts by email</label>
        <div class="field-row">
          ${field("SMTP host", `<input id="smtp-host" value="${attr(smtp.host || "")}" placeholder="smtp.example.com">`)}
          ${field("Port", `<input id="smtp-port" type="number" value="${attr(smtp.port || 587)}">`)}
          ${field("Security", select("smtp-security", [
            { value: "starttls", label: "STARTTLS" }, { value: "ssl", label: "SSL/TLS" },
            { value: "none", label: "None" }], smtp.security || "starttls"))}
        </div>
        <div class="field-row">
          ${field("Username", `<input id="smtp-user" value="${attr(smtp.username || "")}" autocomplete="off">`)}
          ${field("Password", `<input id="smtp-pass" type="password" autocomplete="new-password"
            placeholder="${smtp.has_password ? "unchanged" : "app password"}">`)}
        </div>
        <div class="field-row">
          ${field("From", `<input id="smtp-sender" value="${attr(smtp.sender || "")}" placeholder="niktrack@example.com">`)}
          ${field("To", `<input id="smtp-recipient" value="${attr(smtp.recipient || "")}" placeholder="you@example.com">`)}
          ${field("Cooldown (hours)", `<input id="smtp-cooldown" type="number" value="${attr(smtp.cooldown_hours || 20)}">`)}
        </div>
        <div class="row"><button class="btn primary" id="smtp-save">Save</button>
          <button class="btn" id="smtp-test">Send test email</button>
          <button class="btn" id="smtp-send">Send pending alerts</button></div>
        <div class="muted" style="font-size:11.5px">The password is stored in the tracker database. Prefer an app-specific password.</div>
      </div>` })}
    ${card({ title: "Thresholds", body: `<div class="stack" style="gap:10px">
      ${field("Warn at % of budget", `<input id="th-warn" type="number" value="${attr(limits.warn_pct ?? 80)}">`)}
      ${field("Outlier floor ($)", `<input id="th-floor" type="number" step="0.01" value="${attr(limits.outlier_floor_usd ?? 0.25)}">`, "Requests below this are never called outliers.")}
      ${field("Hard outlier cap ($)", `<input id="th-cap" type="number" step="0.01" value="${attr(limits.outlier_cap_usd ?? 2)}">`, "Anything above this is always an outlier.")}
      ${field("p99 multiplier", `<input id="th-ratio" type="number" step="0.1" value="${attr(limits.outlier_min_ratio ?? 1)}">`)}
      ${field("Lookback (hours)", `<input id="th-hours" type="number" value="${attr(limits.outlier_hours ?? 24)}">`)}
      <button class="btn" id="th-save">Save thresholds</button>
    </div>` })}
  </div>
  <div style="margin-top:16px">${card({ title: "Delivery log", body: table({
    columns: [{ label: "When" }, { label: "Kind" }, { label: "Channel" }, { label: "Status" }, { label: "Key" }],
    rows: (data.log || []).map((entry) => [dateTime(entry.ts), esc(entry.kind), esc(entry.channel),
      entry.status === "sent" ? pill("sent", "good") : pill(entry.status, "bad"),
      `<span class="mono">${esc(entry.dedupe_key)}</span>`]),
    compact: true, empty: empty({ title: "No emails sent yet" }),
  }).html, flush: true })}</div>`;

  const collect = () => ({
    smtp: {
      enabled: host.querySelector("#smtp-enabled").checked,
      host: host.querySelector("#smtp-host").value.trim(),
      port: Number(host.querySelector("#smtp-port").value),
      security: host.querySelector("#smtp-security").value,
      username: host.querySelector("#smtp-user").value.trim(),
      password: host.querySelector("#smtp-pass").value,
      sender: host.querySelector("#smtp-sender").value.trim(),
      recipient: host.querySelector("#smtp-recipient").value.trim(),
      cooldown_hours: Number(host.querySelector("#smtp-cooldown").value),
    },
  });
  host.querySelector("#smtp-save").addEventListener("click", async () => {
    try { await api.put("/settings/alerts", collect()); toast("Email settings saved", "good"); }
    catch (error) { toast(error.message, "err"); }
  });
  host.querySelector("#smtp-test").addEventListener("click", async () => {
    try {
      await api.put("/settings/alerts", collect());
      const result = await api.post("/settings/alerts/test");
      toast(`Test email sent to ${result.recipient}`, "good");
    } catch (error) { toast(error.message, "err"); }
  });
  host.querySelector("#smtp-send").addEventListener("click", async () => {
    try {
      const result = await api.post("/settings/alerts/send");
      toast(result.sent ? `Sent ${result.sent} alert${result.sent === 1 ? "" : "s"}` : "Nothing pending", "good");
    } catch (error) { toast(error.message, "err"); }
  });
  host.querySelector("#th-save").addEventListener("click", async () => {
    try {
      await api.put("/settings/alerts", { thresholds: {
        warn_pct: Number(host.querySelector("#th-warn").value),
        outlier_floor_usd: Number(host.querySelector("#th-floor").value),
        outlier_cap_usd: Number(host.querySelector("#th-cap").value),
        outlier_min_ratio: Number(host.querySelector("#th-ratio").value),
        outlier_hours: Number(host.querySelector("#th-hours").value),
      } });
      toast("Thresholds saved", "good");
    } catch (error) { toast(error.message, "err"); }
  });
}

async function renderSharing(host) {
  const [shares, projects] = await Promise.all([
    api.get("/settings/shares"),
    api.get("/projects?days=0"),
  ]);
  const list = shares.shares || [];
  const projectOptions = (projects.projects || []).map((project) => ({ value: project.key, label: project.display_name }));
  const rows = list.map((share) => [
    `<a class="link mono" href="${attr(projectPath(share.project_key))}" data-link>${esc(share.project_key)}</a>`,
    `<span class="mono">${esc(share.prefix)}</span>`,
    esc(share.label || "—"),
    dateShort(share.created_at),
    share.expires_at ? dateShort(share.expires_at) : "never",
    share.last_viewed_at ? ago(share.last_viewed_at) : "never",
    share.revoked_at ? pill("revoked", "bad") : pill("active", "good"),
    share.revoked_at ? "" : `<button class="btn sm danger" data-revoke="${attr(share.id)}">Revoke</button>`,
  ]);
  const built = table({
    columns: [{ label: "Project" }, { label: "Prefix" }, { label: "Label" }, { label: "Created" },
      { label: "Expires" }, { label: "Last viewed" }, { label: "Status" }, { label: "" }],
    rows, compact: true,
    empty: empty({ title: "No share links", sub: "Create a read-only link for one project." }),
  });
  host.innerHTML = `
  <div class="grid g-side">
    ${card({ title: "Share links", meta: `${list.filter((item) => !item.revoked_at).length} active`,
      body: built.html, flush: true,
      note: "A link exposes one project: summary, weekly and monthly intervals, features, commits and sessions." })}
    ${card({ title: "Create a link", body: `<div class="stack" style="gap:10px">
      ${field("Project", select("share-project", projectOptions, ""))}
      ${field("Label", `<input id="share-label" placeholder="e.g. for Nik">`)}
      ${field("Expires", `<input id="share-expires" type="date">`, "Optional.")}
      <button class="btn primary" id="share-create">Create link</button>
      <div id="share-result"></div>
    </div>` })}
  </div>`;
  bindTable(host, built);
  host.querySelectorAll("[data-revoke]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!(await confirmDialog({ title: "Revoke this link?", body: "It stops working immediately.", confirmLabel: "Revoke", danger: true }))) return;
      try { await api.del(`/settings/shares/${button.dataset.revoke}`); toast("Link revoked"); window.dispatchEvent(new CustomEvent("niktrack:reload")); }
      catch (error) { toast(error.message, "err"); }
    });
  });
  host.querySelector("#share-create").addEventListener("click", async () => {
    const projectKey = host.querySelector("#share-project").value;
    if (!projectKey) { toast("Pick a project", "err"); return; }
    try {
      const result = await api.post("/settings/shares", {
        project_key: projectKey,
        label: host.querySelector("#share-label").value.trim() || undefined,
        expires_at: host.querySelector("#share-expires").value || undefined,
      });
      const url = result.share.absolute_url;
      host.querySelector("#share-result").innerHTML = `<div class="field" style="margin-top:8px">
        <label>Read-only link</label>
        <div class="row"><input readonly value="${attr(url)}" id="new-share-url">
        <button class="btn sm" id="copy-share">Copy</button></div>
        <span class="hint">The full token is only shown once.</span></div>`;
      host.querySelector("#copy-share").addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(url); toast("Copied", "good"); }
        catch { host.querySelector("#new-share-url").select(); }
      });
    } catch (error) { toast(error.message, "err"); }
  });
}

async function renderBackup(host) {
  const projects = await api.get("/projects?days=0").catch(() => ({ projects: [] }));
  const projectOptions = [{ value: "", label: "All projects" },
    ...(projects.projects || []).map((project) => ({
      value: project.key, label: project.display_name || project.key,
    }))];
  host.innerHTML = `
  <div class="grid g2">
    ${card({ title: "Export a backup", meta: "WakaTime heartbeats",
      body: `<div class="stack" style="gap:10px">
        ${field("Range", select("backup-range", [
          { value: "0", label: "All time" }, { value: "365", label: "Last 12 months" },
          { value: "90", label: "Last 90 days" }, { value: "30", label: "Last 30 days" },
        ], "0"))}
        ${field("Project", select("backup-project", projectOptions, ""))}
        <div class="row"><button class="btn primary" id="backup-json">Download JSON</button>
          <button class="btn" id="backup-csv">Download CSV</button></div>
        <span class="hint">JSON keeps project keys and metadata for an exact round trip. CSV is the portable WakaTime-style column set. The download includes file, language, branch, editor and duration.</span>
      </div>` })}
    ${card({ title: "Import existing data", meta: "JSON or CSV",
      body: `<div class="stack" style="gap:10px">
        <input id="backup-file" type="file" accept=".json,.csv,application/json,text/csv">
        <div class="row"><button class="btn" id="backup-preview">Preview</button>
          <button class="btn primary" id="backup-import">Import heartbeats</button></div>
        <div id="backup-result"></div>
        <span class="hint">Upload a NikTrack export, a WakaTime heartbeat array, a <span class="mono">{"data": […]}</span> response or a CSV with a <span class="mono">time</span> column. Duplicate heartbeats are skipped, so importing the same file twice is safe. Large backups are uploaded in 512 KB slices; maximum 100 MB.</span>
      </div>` })}
    ${card({ title: "Repair active time", meta: "heartbeat gaps",
      body: `<div class="stack" style="gap:10px">
        <p class="muted" style="margin:0;font-size:12px">WakaTime exports contain heartbeat timestamps but no duration. This recalculates coding time from the gap to the next heartbeat in each project, capped at the heartbeat interval. Useful after importing a large history.</p>
        <div><button class="btn" id="backup-recompute">Recompute active time</button></div>
        <span class="hint">Idempotent. It changes heartbeat durations only; LLM spend, projects and commits stay untouched.</span>
      </div>` })}
  </div>
  <div style="margin-top:16px">${card({ title: "What gets restored", body: `
    <div class="grid g3" style="gap:12px">
      ${miniCard("Coding time", "Heartbeats drive human time, project activity, heatmaps and the calendar.")}
      ${miniCard("Projects", "Unknown project names are created automatically; existing keys and aliases are reused. Merge duplicates under Projects → Merge projects.")}
      ${miniCard("Not model spend", "WakaTime backups contain editor activity, not LLM requests. Router usage stays untouched.")}
    </div>` })}</div>`;

  const download = (format) => {
    const params = qs({
      format,
      days: host.querySelector("#backup-range").value,
      project_key: host.querySelector("#backup-project").value,
    });
    const anchor = document.createElement("a");
    anchor.href = apiPath(`/settings/backups/wakatime${params}`);
    anchor.download = "";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
  };
  host.querySelector("#backup-json").addEventListener("click", () => download("json"));
  host.querySelector("#backup-csv").addEventListener("click", () => download("csv"));

  const resultHost = host.querySelector("#backup-result");
  const showResult = (result) => {
    const heading = result.dry_run ? "Preview only — nothing written" : "Import complete";
    const errors = result.errors || [];
    const errorTable = errors.length ? table({
      columns: [{ label: "Row", num: true }, { label: "Problem" }],
      rows: errors.map((item) => [item.row ? integer(item.row) : "—",
        `<span class="mono">${esc(item.error)}</span>`]),
      compact: true,
    }).html : "";
    resultHost.innerHTML = `<div class="card pad" style="margin-top:2px">
      <div class="eyebrow">${heading}</div>
      <div class="row" style="gap:6px;margin:8px 0">
        ${pill(`${integer(result.parsed)} parsed`)}
        ${pill(`${integer(result.valid)} valid`, "good")}
        ${pill(result.dry_run
          ? `${integer(result.would_import)} would import`
          : `${integer(result.imported)} imported`, "good")}
        ${pill(`${integer(result.skipped)} skipped`, result.skipped ? "warn" : "")}
        ${result.duplicates ? pill(`${integer(result.duplicates)} duplicates`) : ""}
      </div>
      ${(result.projects || []).length ? `<div class="muted" style="font-size:12px;margin-bottom:8px">Projects: <span class="mono">${result.projects.map((key) => esc(key)).join(", ")}</span></div>` : ""}
      ${errorTable}
    </div>`;
  };
  const uploadBackup = async (file, dryRun, progress) => {
    const uploadId = crypto.randomUUID();
    const total = Math.max(1, Math.ceil(file.size / BACKUP_CHUNK_BYTES));
    let result = null;
    for (let index = 0; index < total; index += 1) {
      const start = index * BACKUP_CHUNK_BYTES;
      const slice = file.slice(start, Math.min(start + BACKUP_CHUNK_BYTES, file.size));
      const params = qs({
        upload_id: uploadId, index, total, dry_run: dryRun ? 1 : undefined,
      });
      result = await api.upload(
        `/settings/backups/wakatime/chunk${params}`,
        slice, "application/octet-stream");
      progress(index + 1, total);
    }
    return result;
  };
  const runImport = async (dryRun) => {
    const file = host.querySelector("#backup-file").files[0];
    if (!file) { toast("Choose a backup file first", "err"); return; }
    if (file.size > MAX_BACKUP_BYTES) { toast("Backup is larger than 100 MB", "err"); return; }
    const preview = host.querySelector("#backup-preview");
    const submit = host.querySelector("#backup-import");
    preview.disabled = true;
    submit.disabled = true;
    resultHost.innerHTML = `<div class="card pad" style="margin-top:2px">
      <div class="eyebrow">Uploading ${dryRun ? "preview" : "backup"}</div>
      <div class="muted" id="backup-progress" style="font-size:12px;margin-top:6px">Starting…</div>
    </div>`;
    const progress = host.querySelector("#backup-progress");
    try {
      const result = await uploadBackup(file, dryRun, (done, total) => {
        if (progress) progress.textContent = `Slice ${done} of ${total} sent…`;
      });
      showResult(result);
      if (!dryRun) {
        toast(result.imported
          ? `Imported ${integer(result.imported)} heartbeats`
          : "No new heartbeats to import",
        result.imported ? "good" : "");
      }
    } catch (error) {
      resultHost.innerHTML = errorBox(error, "Nothing was imported. Retry, or upload a smaller slice.");
      toast(error.message, "err");
    } finally {
      preview.disabled = false;
      submit.disabled = false;
    }
  };
  host.querySelector("#backup-preview").addEventListener("click", () => runImport(true));
  host.querySelector("#backup-import").addEventListener("click", () => runImport(false));
  host.querySelector("#backup-recompute").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const confirmed = await confirmDialog({
      title: "Recompute active time?",
      body: "Heartbeat durations will be recalculated from the gaps between heartbeats. Imported WakaTime history usually becomes more accurate; this can change existing active-time totals.",
      confirmLabel: "Recompute",
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api.post("/settings/backups/wakatime/recompute");
      resultHost.innerHTML = `<div class="card pad" style="margin-top:2px">
        <div class="eyebrow">Recompute complete</div>
        <div class="row" style="gap:6px;margin-top:8px">
          ${pill(`${integer(result.heartbeats)} heartbeats`)}
          ${pill(`${integer(result.projects)} projects`, "good")}
          ${pill(`${dur(result.active_s)} active`, "good")}
        </div>
        <div class="hint" style="margin-top:6px">${integer(result.updated)} heartbeat duration${result.updated === 1 ? "" : "s"} changed.</div>
      </div>`;
      toast(`Recomputed ${integer(result.heartbeats)} heartbeats`, "good");
    } catch (error) {
      resultHost.innerHTML = errorBox(error, "Active time was not changed.");
      toast(error.message, "err");
    } finally {
      button.disabled = false;
    }
  });
}

async function renderKeys(host) {
  let data;
  try { data = await api.get("/keys"); }
  catch (error) {
    host.innerHTML = card({ title: "API keys", body: errorBox(error, `<a class="btn" href="/settings?tab=security" data-link>Check security</a>`) });
    return;
  }
  const keys = data.keys || [];
  const rows = keys.map((key) => [
    `<div class="stack" style="gap:1px"><span class="primary">${esc(key.name)}</span>
      <span class="sub mono">${esc(key.prefix)}</span></div>`,
    `<span class="mono">${esc(key.scope)}</span>`,
    dateShort(key.created_at),
    key.last_used_at ? ago(key.last_used_at) : "never",
    key.revoked_at ? pill("revoked", "bad") : key.expires_at && new Date(key.expires_at) < new Date() ? pill("expired", "bad") : pill("active", "good"),
    key.revoked_at ? "" : `<button class="btn sm danger" data-revoke="${attr(key.id)}">Revoke</button>`,
  ]);
  const built = table({
    columns: [{ label: "Name" }, { label: "Scope" }, { label: "Created" }, { label: "Last used" },
      { label: "Status" }, { label: "" }],
    rows, compact: true, empty: empty({ title: "No keys yet", sub: "Create one for the OpenCode plugin, git hook or editor." }),
  });
  host.innerHTML = card({ title: "Keys", meta: `${keys.length} keys`,
    actions: `<button class="btn sm primary" id="new-key">Create key</button>`,
    body: built.html, flush: true,
    note: "Long-lived credentials for automation. Browsers use the owner password instead. The full secret is shown only once." });
  bindTable(host, built);
  host.querySelectorAll("[data-revoke]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!(await confirmDialog({ title: "Revoke this key?", body: "Any client using it stops working now.", confirmLabel: "Revoke", danger: true }))) return;
      try { await api.del(`/keys/${button.dataset.revoke}`); toast("Key revoked"); window.dispatchEvent(new CustomEvent("niktrack:reload")); }
      catch (error) { toast(error.message, "err"); }
    });
  });
  host.querySelector("#new-key").addEventListener("click", () => {
    modal({
      title: "Create API key",
      body: htmlTag`<div class="stack" style="gap:12px">
        ${raw(field("Name", `<input id="key-name" placeholder="OpenCode on laptop">`))}
        ${raw(field("Scope", select("key-scope", [
          { value: "hook", label: "hook — commits and snapshots" },
          { value: "editor", label: "editor — heartbeats and writes" },
          { value: "read", label: "read — dashboards only" },
          { value: "router", label: "router — inference only" },
          { value: "admin", label: "admin — everything" }], "hook")))}
        ${raw(field("Expires", `<input id="key-expires" type="date">`, "Optional."))}
      </div>`,
      actions: [{ label: "Cancel" }, { label: "Create", class: "primary", onClick: async (root) => {
        try {
          const result = await api.post("/keys", {
            name: root.querySelector("#key-name").value.trim(),
            scope: root.querySelector("#key-scope").value,
            expires_at: root.querySelector("#key-expires").value || undefined,
          });
          modal({
            title: "Copy your key now",
            subtitle: "It will not be shown again.",
            body: htmlTag`<div class="field"><label>API key</label>
              <div class="row"><input readonly value="${result.key}">
              <button class="btn sm" id="copy-key">Copy</button></div></div>`,
            actions: [{ label: "Done" }],
            onClose: () => window.dispatchEvent(new CustomEvent("niktrack:reload")),
          });
          const copy = document.getElementById("modals").querySelector("#copy-key");
          copy.addEventListener("click", async () => {
            try { await navigator.clipboard.writeText(result.key); toast("Copied", "good"); }
            catch { document.getElementById("modals").querySelector("input").select(); }
          });
        } catch (error) { toast(error.message, "err"); return false; }
      } }],
    });
  });
}

// Jobs preview: maps the editor form to the backend payload and renders the
// server's `eligible` rows (nullable `score` and `cost_blended` as em-dashes).
export function jobPreviewPayload(fields) {
  return {
    name: fields.name || null,
    prompt: fields.prompt,
    base_preset: fields.base,
    min_scores: fields.scores,
  };
}

export function eligibleRows(eligible) {
  return (eligible || []).map((item) => [
    `<span class="mono">${esc(item.id)}</span>`,
    `<span class="num">${item.score != null ? Number(item.score).toFixed(2) : "—"}</span>`,
    `<span class="num">${item.cost_blended != null ? usd(item.cost_blended, { precise: true }) : "—"}</span>`,
  ]);
}

async function renderJobs(host) {
  const data = await api.get("/jobs");
  const jobs = data.jobs || [];
  const rows = jobs.map((job) => [
    `<span class="mono">${esc(job.name)}</span>`,
    esc(job.base_preset || "—"),
    `<span class="mono">${esc(JSON.stringify(job.min_scores || {}))}</span>`,
    job.max_latency_p95_ms ? `${integer(job.max_latency_p95_ms)} ms` : "—",
    job.min_success_rate != null ? pct(job.min_success_rate * 100) : "—",
    esc(job.on_no_match || "error"),
    job.source === "yaml" ? pill("default") : pill("override", "good"),
  ]);
  const built = table({
    columns: [{ label: "Job" }, { label: "Base preset" }, { label: "Min scores" },
      { label: "p95 limit", num: true }, { label: "Success floor", num: true }, { label: "No match" }, { label: "Source" }],
    rows, compact: true, empty: empty({ title: "No job profiles", sub: "Jobs map an x-oc-job header to routing constraints." }),
  });
  host.innerHTML = card({ title: "Job profiles", meta: `${jobs.length} profiles`,
    actions: `<button class="btn sm" id="job-export">Export</button>
      <button class="btn sm" id="job-import">Import</button>
      <button class="btn sm primary" id="job-new">New job</button>`,
    body: built.html, flush: true,
    note: "Jobs are kept for compatibility with orchestrators; the routing design is being revised." })
    + `<div style="margin-top:16px" id="job-editor"></div>`;
  const editor = host.querySelector("#job-editor");
  const openEditor = (job = {}) => {
    editor.innerHTML = card({ title: job.name ? `Edit ${job.name}` : "New job", body: `<div class="stack" style="gap:10px">
      <div class="field-row">
        ${field("Job name", `<input id="job-name" value="${attr(job.name || "")}" placeholder="x-oc-job value">`)}
        ${field("Base preset", `<input id="job-base" value="${attr(job.base_preset || "medium")}">`)}
        ${field("No match", select("job-nomatch", [
          { value: "error", label: "error" }, { value: "fallback", label: "fallback" },
          { value: "cheapest", label: "cheapest" }], job.on_no_match || "error"))}
      </div>
      <div class="field-row">
        ${field("Min scores (JSON)", `<input id="job-scores" value='${attr(JSON.stringify(job.min_scores || {}))}'>`)}
        ${field("Max p95 ms", `<input id="job-latency" type="number" value="${attr(job.max_latency_p95_ms || "")}">`)}
        ${field("Min success 0-1", `<input id="job-success" type="number" step="0.01" value="${attr(job.min_success_rate ?? "")}">`)}
      </div>
      <div class="row"><button class="btn primary" id="job-save">Save</button>
        <button class="btn" id="job-preview">Preview routing</button></div>
      <textarea id="job-prompt" placeholder="Prompt to test routing"></textarea>
      <div id="job-result"></div>
    </div>` });
    editor.querySelector("#job-save").addEventListener("click", async () => {
      let scores = {};
      try { scores = JSON.parse(editor.querySelector("#job-scores").value || "{}"); }
      catch { toast("Min scores must be JSON", "err"); return; }
      const name = editor.querySelector("#job-name").value.trim();
      if (!name) { toast("Name the job", "err"); return; }
      try {
        await api.put(`/jobs/${encodeURIComponent(name)}`, {
          name, base_preset: editor.querySelector("#job-base").value.trim() || "medium",
          min_scores: scores,
          max_latency_p95_ms: editor.querySelector("#job-latency").value ? Number(editor.querySelector("#job-latency").value) : null,
          min_success_rate: editor.querySelector("#job-success").value ? Number(editor.querySelector("#job-success").value) : null,
          on_no_match: editor.querySelector("#job-nomatch").value,
        });
        toast("Job saved", "good");
        window.dispatchEvent(new CustomEvent("niktrack:reload"));
      } catch (error) { toast(error.message, "err"); }
    });
    editor.querySelector("#job-preview").addEventListener("click", async () => {
      try {
        const result = await api.post("/jobs/preview", jobPreviewPayload({
          name: editor.querySelector("#job-name").value.trim(),
          prompt: editor.querySelector("#job-prompt").value,
          base: editor.querySelector("#job-base").value.trim() || "medium",
          scores: JSON.parse(editor.querySelector("#job-scores").value || "{}"),
        }));
        editor.querySelector("#job-result").innerHTML = `<div class="card pad" style="margin-top:8px">
          <div class="eyebrow">Would route to</div>
          <div class="mono" style="margin:4px 0 10px">${esc(result.would_route || "(none)")}</div>
          ${table({ columns: [{ label: "Candidate" }, { label: "Score", num: true }, { label: "$/1M", num: true }],
            rows: eligibleRows(result.eligible), compact: true }).html}
        </div>`;
      } catch (error) { toast(error.message, "err"); }
    });
  };
  bindTable(host, built, (row) => {
    const index = [...row.parentElement.children].indexOf(row);
    if (jobs[index]) openEditor(jobs[index]);
  });
  host.querySelector("#job-new").addEventListener("click", () => openEditor());
  host.querySelector("#job-export").addEventListener("click", async () => {
    try {
      const result = await api.get("/jobs/export");
      const blob = new Blob([JSON.stringify(result, null, 2)], { type: "application/json" });
      const anchor = document.createElement("a");
      anchor.href = URL.createObjectURL(blob);
      anchor.download = "niktrack-jobs.json";
      anchor.click();
    } catch (error) { toast(error.message, "err"); }
  });
  host.querySelector("#job-import").addEventListener("click", () => {
    modal({
      title: "Import jobs",
      body: htmlTag`<textarea id="jobs-json" placeholder="Paste exported JSON" style="min-height:160px"></textarea>`,
      actions: [{ label: "Cancel" }, { label: "Import", class: "primary", onClick: async (root) => {
        try {
          await api.post("/jobs/import", root.querySelector("#jobs-json").value);
          toast("Jobs imported", "good");
          window.dispatchEvent(new CustomEvent("niktrack:reload"));
        } catch (error) { toast(error.message, "err"); return false; }
      } }],
    });
  });
}

async function renderAttribution(host, ctx) {
  const [config, rejected, unassigned, projects] = await Promise.all([
    api.get("/config"),
    api.get("/rejected?limit=50").catch(() => ({ rejected: [] })),
    api.get("/usage/unassigned?days=30&limit=50").catch(() => ({ usage: [] })),
    api.get("/projects?days=0").catch(() => ({ projects: [] })),
  ]);
  const assignableProjects = (projects.projects || []).filter((project) => !project.archived);
  const projectOptions = `<option value="">Choose a project…</option>${assignableProjects.map((project) =>
    `<option value="${attr(project.key)}">${esc(project.display_name || project.key)}</option>`).join("")}`;
  const headers = [
    ["x-oc-kind", "primary, compaction, title, generate"], ["x-oc-session", "OpenCode session id"],
    ["x-oc-project", "stable project id"], ["x-oc-project-root", "canonical project directory"],
    ["x-oc-session-directory", "per-session working directory"], ["x-oc-device", "hostname"],
    ["x-oc-tool", "opencode, vscode, cursor, cli"], ["x-oc-branch", "current branch"],
    ["x-oc-no-git", "set to 1 when not in git"], ["x-oc-git-head", "current commit SHA"],
    ["x-oc-job / x-oc-agent", "job profile and agent"],
  ];
  const rejectedTable = table({
    columns: [{ label: "When" }, { label: "Session" }, { label: "Project" }, { label: "Missing" }],
    rows: (rejected.rejected || []).map((row) => [dateTime(row.ts),
      `<span class="mono">${esc((row.session_id || "—").slice(0, 12))}</span>`,
      esc(row.project_key || "—"),
      `<span class="mono">${esc((row.missing || []).join(", "))}</span>`]),
    compact: true, empty: empty({ title: "No rejected requests", sub: "Attribution is complete." }),
  });
  const unassignedRows = unassigned.usage || [];
  const unassignedTable = table({
    columns: [{ label: "Pick" }, { label: "When" }, { label: "Model" }, { label: "Tokens", num: true },
      { label: "Cost", num: true }, { label: "Correct project" }, { label: "" }],
    rows: unassignedRows.map((row) => [
      `<input type="checkbox" class="unassigned-pick" value="${attr(row.id)}" aria-label="Select this request">`,
      `<span class="muted">${dateTime(row.ts)}</span>`,
      `<div class="stack" style="gap:1px"><span class="mono">${esc(row.model || "—")}</span>
        <span class="sub">${esc(row.provider || "—")}</span></div>`,
      `<span class="num">${compact(row.tokens ?? ((row.tokens_in || 0) + (row.tokens_out || 0)))}</span>`,
      `<span class="num">${usd(row.cost_usd)}</span>`,
      `<select data-project-for="${attr(row.id)}" ${assignableProjects.length ? "" : "disabled"}>${projectOptions}</select>`,
      `<button class="btn sm primary" data-assign-id="${attr(row.id)}" ${assignableProjects.length ? "" : "disabled"}>Assign</button>`,
    ]),
    compact: true,
    empty: empty({ title: "Every request has a project", sub: "Stored usage from the last 30 days is fully attributed." }),
  });
  // Bulk correction: one project picker for every ticked row. Storing the same
  // attribution per row would mean one click per request, which is hopeless
  // after a client was configured without headers for a week.
  const bulkBar = unassignedRows.length ? `
    <div class="row" style="gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px">
      <label class="row" style="gap:6px">
        <input type="checkbox" id="unassigned-all" aria-label="Select all unassigned requests">
        <span class="muted">Select all ${integer(unassignedRows.length)}</span>
      </label>
      <select id="unassigned-project" aria-label="Project for selected requests"
        ${assignableProjects.length ? "" : "disabled"}>${projectOptions}</select>
      <button class="btn sm primary" id="assign-selected" disabled
        ${assignableProjects.length ? "" : "disabled"}>Assign selected</button>
      <span class="muted" id="assign-selected-count">Nothing selected</span>
    </div>` : "";
  host.innerHTML = `
  <div class="stat-grid">
    ${stat({ label: "Mode", value: esc(config.attribution_mode), sub: config.attribution_mode === "enforce" ? "missing headers are rejected" : "missing headers are recorded" })}
    ${stat({ label: "Rejected", value: integer((rejected.rejected || []).length), sub: "most recent 50" })}
    ${stat({ label: "Unassigned", value: integer(unassignedRows.length), sub: "stored requests in the last 30 days" })}
    ${stat({ label: "Timezone", value: esc(config.timezone), sub: "day boundaries" })}
  </div>
  <div class="grid g2" style="margin-top:16px">
    ${card({ title: "Required headers", body: table({
      columns: [{ label: "Header" }, { label: "Meaning" }],
      rows: headers.map(([header, meaning]) => [`<span class="mono">${header}</span>`, meaning]),
      compact: true,
    }).html, flush: true })}
    ${card({ title: "Install the client", body: `<div class="stack" style="gap:12px">
      ${installStep("OpenCode", "Install the router-tags plugin from <span class=\"mono\">integrations/opencode</span>. It adds every header and snapshots git state automatically.")}
      ${installStep("Git hook", `Run <span class="mono">curl -fsSL …/integrations/git/install-hook.sh | sh</span> inside a repository. Commits are queued offline and retried.`)}
      ${installStep("VS Code", `Install the official WakaTime extension, point its API URL at <span class="mono">${esc(config.public_url || location.origin)}</span>, and use an editor key.`)}
    </div>` })}
  </div>
  <div style="margin-top:16px">${card({ title: "Unassigned requests",
    meta: `${unassignedRows.length} awaiting correction`,
    body: `${bulkBar}${unassignedTable.html}`, flush: true,
    note: assignableProjects.length
      ? "Assigning a request changes only its project attribution; tokens, cost, latency and the original event remain unchanged. Tick several rows to assign them all at once. A link to Live’s request inspector offers the same control."
      : "Create a project first, then return here to assign its missing requests." })}</div>
  <div style="margin-top:16px">${card({ title: "Missing attribution",
    actions: (rejected.rejected || []).length
      ? `<button class="btn sm danger" id="clear-rejected">Clear list</button>` : "",
    body: rejectedTable.html, flush: true })}</div>`;
  // --- bulk assignment -----------------------------------------------------
  const picks = [...host.querySelectorAll(".unassigned-pick")];
  const bulkButton = host.querySelector("#assign-selected");
  const bulkProject = host.querySelector("#unassigned-project");
  const bulkCount = host.querySelector("#assign-selected-count");
  const bulkAll = host.querySelector("#unassigned-all");
  const refreshBulk = () => {
    const chosen = picks.filter((input) => input.checked);
    if (bulkButton) bulkButton.disabled = !chosen.length || !bulkProject?.value;
    if (bulkCount) {
      bulkCount.textContent = chosen.length
        ? `${chosen.length} selected`
        : "Nothing selected";
    }
    if (bulkAll) {
      bulkAll.checked = picks.length > 0 && chosen.length === picks.length;
      bulkAll.indeterminate = chosen.length > 0 && chosen.length < picks.length;
    }
  };
  picks.forEach((input) => input.addEventListener("change", refreshBulk));
  bulkAll?.addEventListener("change", () => {
    picks.forEach((input) => { input.checked = bulkAll.checked; });
    refreshBulk();
  });
  bulkProject?.addEventListener("change", () => {
    // A chosen bulk target also fills the rows left on the table, so a second
    // pass over the same batch never needs the picker again.
    if (!bulkProject.value) return;
    host.querySelectorAll("[data-project-for]").forEach((picker) => {
      if (!picker.value) picker.value = bulkProject.value;
    });
    refreshBulk();
  });
  bulkButton?.addEventListener("click", async () => {
    const eventIds = picks.filter((input) => input.checked).map((input) => input.value);
    if (!eventIds.length) { toast("Select at least one request", "err"); return; }
    if (!bulkProject?.value) { toast("Choose a project first", "err"); return; }
    bulkButton.disabled = true;
    picks.forEach((input) => { input.disabled = true; });
    try {
      const result = await api.post("/usage/assign", {
        event_ids: eventIds,
        project_key: bulkProject.value,
      });
      const skipped = integer(result.skipped || 0);
      toast(`Assigned ${integer(result.assigned)} request${result.assigned === 1 ? "" : "s"}`
        + (result.skipped ? ` · ${skipped} already had a project` : ""), "good");
      if (ctx?.reload) ctx.reload(); else await renderAttribution(host, ctx);
    } catch (error) {
      toast(error.message, "err");
      picks.forEach((input) => { input.disabled = false; });
      refreshBulk();
    }
  });
  refreshBulk();

  host.querySelectorAll("[data-assign-id]").forEach((button) => {
    button.addEventListener("click", async () => {
      const eventId = button.dataset.assignId;
      const picker = host.querySelector(`[data-project-for="${CSS.escape(eventId)}"]`);
      if (!picker || !picker.value) { toast("Choose a project first", "err"); return; }
      button.disabled = true;
      picker.disabled = true;
      try {
        await api.patch(`/usage/${encodeURIComponent(eventId)}`, { project_key: picker.value });
        toast("Request project corrected", "good");
        if (ctx?.reload) ctx.reload(); else await renderAttribution(host, ctx);
      } catch (error) {
        toast(error.message, "err");
        button.disabled = false;
        picker.disabled = false;
      }
    });
  });
  host.querySelector("#clear-rejected")?.addEventListener("click", async () => {
    const confirmed = await confirmDialog({
      title: "Clear missing-attribution records?",
      body: "This clears the operational warning list only. Usage and spend history are not changed.",
      confirmLabel: "Clear list", danger: true,
    });
    if (!confirmed) return;
    try {
      const result = await api.del("/rejected");
      toast(`Cleared ${integer(result.deleted)} missing-attribution record${result.deleted === 1 ? "" : "s"}`);
      if (ctx?.reload) ctx.reload(); else await renderAttribution(host, ctx);
    } catch (error) { toast(error.message, "err"); }
  });
}

function installStep(title, body) {
  return `<div><div class="eyebrow" style="margin-bottom:3px">${title}</div>
    <div class="muted" style="font-size:12px">${body}</div></div>`;
}

async function renderRuntime(host) {
  const [config, refresh, health] = await Promise.all([
    api.get("/config"),
    api.get("/refresh"),
    fetch("/healthz").then((response) => response.ok ? response.json() : { status: "unavailable" }).catch(() => ({ status: "unreachable" })),
  ]);
  const configRows = Object.entries(config).map(([key, value]) => [
    `<span class="mono">${esc(key)}</span>`, `<span class="mono">${esc(String(value))}</span>`,
  ]);
  host.innerHTML = `
  <div class="grid g-side">
    ${card({ title: "Runtime", meta: health.status || "unknown", body: table({
      columns: [{ label: "Setting" }, { label: "Value" }], rows: configRows, compact: true }).html, flush: true })}
    ${card({ title: "Maintenance", body: `<div class="stack" style="gap:10px">
      <button class="btn primary" id="do-refresh">Refresh models, costs &amp; benchmarks</button>
      <div class="muted" style="font-size:11.5px">Runs the refresh pipeline and records every source in the runs table.</div>
      <a class="btn" href="/models?tab=catalog" data-link>Open catalog editor</a>
      <a class="btn" href="/models?tab=benchmarks" data-link>Open benchmark scores</a>
    </div>` })}
  </div>
  <div style="margin-top:16px">${card({ title: "Refresh runs", body: table({
    columns: [{ label: "Source" }, { label: "Status" }, { label: "Started" }, { label: "Finished" }, { label: "Counts" }],
    rows: (refresh.runs || []).map((run) => [esc(run.source),
      run.status === "ok" ? pill("ok", "good") : pill(run.status, "bad"),
      dateTime(run.started_at), dateTime(run.finished_at),
      `<span class="mono">${esc(JSON.stringify(run.counts || {}))}</span>`]),
    compact: true, empty: empty({ title: "No refresh runs yet" }),
  }).html, flush: true })}</div>`;
  host.querySelector("#do-refresh").addEventListener("click", async () => {
    try { await api.post("/refresh"); toast("Refresh started", "good"); }
    catch (error) { toast(error.message, "err"); }
  });
}

export async function render(host, ctx) {
  const tab = TABS.some((item) => item.key === ctx.params.tab) ? ctx.params.tab : "general";
  const tabs = `<div class="tabs">${TABS.map((item) =>
    `<a href="${tabHref(item.key)}" data-link class="${tab === item.key ? "active" : ""}">${item.label}</a>`).join("")}</div>`;
  host.innerHTML = pageHead({
    eyebrow: "Admin",
    title: "Settings",
    subtitle: "One owner account, one place for credentials, alerts and the router catalog.",
  }) + tabs + `<div id="settings-body"></div>`;
  const body = host.querySelector("#settings-body");
  if (tab === "security" || tab === "keys") {
    // these tabs render their own page heads
  }
  if (tab === "general") await renderGeneral(body);
  if (tab === "security") await renderSecurity(body);
  if (tab === "alerts") await renderAlerts(body);
  if (tab === "sharing") await renderSharing(body);
  if (tab === "backup") await renderBackup(body);
  if (tab === "keys") await renderKeys(body);
  if (tab === "jobs") await renderJobs(body);
  if (tab === "attribution") await renderAttribution(body, ctx);
  if (tab === "runtime") await renderRuntime(body);
}
