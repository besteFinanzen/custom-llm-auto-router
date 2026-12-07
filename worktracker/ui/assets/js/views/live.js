import { api, apiPath } from "../api.js";
import {
  card, pageHead, stat, dot, table, bindTable, empty, errorBox, sparkline, lineChart,
  bindChart, openInspector, closeInspector, kv, pill, field, toast,
} from "../ui.js";
import { usd, compact, dur, ago, dateTime, pct, integer, esc, attr } from "../lib.js";

let source = null;
let timer = null;
let paused = false;

export function destroy() {
  if (source) source.close();
  if (timer) window.clearInterval(timer);
  source = null;
  timer = null;
  paused = false;
}

function eventRow(event) {
  const when = new Date(event.ts);
  return [
    `<span class="t">${when.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}</span>`,
    `<span class="truncate">${esc(event.project_id || "—")}</span>`,
    `<span class="branch truncate">${esc(event.branch || "—")}</span>`,
    `<span class="model truncate">${esc(event.model || "—")}</span>`,
    `<span class="right">${compact(event.tokens)}</span>`,
    `<span class="right">${usd(event.cost)}</span>`,
  ];
}

function requestInspector(event, { onAssigned } = {}) {
  openInspector({
    title: event.model || "Request",
    subtitle: `${esc(event.project_id || "unassigned")} · ${esc(dateTime(event.ts))}`,
    body: kv([
      ["Project", event.project_id || "—"],
      ["Branch", event.branch || "—"],
      ["Session", event.session_id || "—"],
      ["Kind", event.kind || "primary"],
      ["Job", event.job || "—"],
      ["Provider", event.provider || "—"],
      ["Tokens in", compact(event.tokens_in)],
      ["Tokens out", compact(event.tokens_out)],
      ["Cost", usd(event.cost, { precise: true })],
      ["Latency", event.latency_ms != null ? `${integer(event.latency_ms)} ms` : "—"],
      ["TTFT", event.ttft_ms != null ? `${integer(event.ttft_ms)} ms` : "—"],
      ["Device", event.device || "—"],
      ["Tool", event.tool || "—"],
      ["Outcome", event.outcome || "success"],
    ]),
    onMount: (panel) => {
      if (!event.id || event.project_id) return;
      const controls = document.createElement("div");
      controls.className = "stack";
      controls.style.gap = "10px";
      controls.innerHTML = field("Assign project", `<select id="assign-project" disabled>
        <option value="">Loading projects…</option></select>`,
      "This request was stored without a project. Pick one to correct its attribution.");
      const body = panel.querySelector(".inspector-body");
      body.append(controls);
      mountAssign(controls, event.id, () => {
        closeInspector();
        if (onAssigned) onAssigned();
      });
    },
  });
}

// Shared by the live inspector and Settings → Attribution. Fills `host` with a
// project picker plus an Assign button, then PATCHes the stored usage row.
export async function mountAssign(host, eventId, onAssigned) {
  const picker = host.querySelector("select");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "btn primary";
  button.textContent = "Assign";
  button.disabled = true;
  host.append(button);
  let projects = [];
  try {
    const data = await api.get("/projects?days=0");
    projects = (data.projects || []).filter((project) => !project.archived);
    picker.innerHTML = `<option value="">Choose a project…</option>${projects.map((project) =>
      `<option value="${attr(project.key)}">${esc(project.display_name || project.key)}</option>`)
      .join("")}`;
    picker.disabled = false;
  } catch (error) {
    picker.innerHTML = `<option value="">Could not load projects</option>`;
    toast(error.message, "err");
    return;
  }
  picker.addEventListener("change", () => { button.disabled = !picker.value; });
  button.addEventListener("click", async () => {
    const key = picker.value;
    if (!key) return;
    picker.disabled = true;
    button.disabled = true;
    try {
      const result = await api.patch(`/usage/${encodeURIComponent(eventId)}`, { project_key: key });
      const name = (result.project || {}).display_name || key;
      toast(`Request assigned to ${name}`, "good");
      if (onAssigned) onAssigned(result);
    } catch (error) {
      toast(error.message, "err");
      picker.disabled = false;
      button.disabled = false;
    }
  });
}

export async function render(host) {
  destroy();
  // Re-render the live view (and sidebar totals) after a request is assigned.
  const onAssigned = () => window.dispatchEvent(new CustomEvent("niktrack:reload"));
  const [windowData, presence, sessionsData] = await Promise.all([
    api.get("/window?minutes=60&bucket_minutes=1"),
    api.get("/presence"),
    api.get("/sessions?days=1&limit=100"),
  ]);
  const sessions = sessionsData.sessions || [];
  const totals = windowData.totals || {};
  const live = presence.presence || [];
  const events = windowData.recent || [];
  const sessionRows = sessions.map((session) => [
    `<span class="mono">${esc((session.session_id || "—").slice(0, 12))}</span>`,
    `<span class="truncate">${esc(session.project || "—")}</span>`,
    `<span class="truncate">${esc(session.branch || "—")}</span>`,
    `<span class="mono truncate">${esc(session.model || "—")}</span>`,
    `<span class="num">${integer(session.requests)}</span>`,
    `<span class="num">${compact(session.tokens)}</span>`,
    `<span class="num">${usd(session.cost)}</span>`,
    `<span class="muted">${ago(session.last_seen)}</span>`,
  ]);
  const sessionTable = table({
    columns: [{ label: "Session" }, { label: "Project" }, { label: "Branch" }, { label: "Model" },
      { label: "Requests", num: true }, { label: "Tokens", num: true },
      { label: "Cost", num: true }, { label: "Last seen" }],
    rows: sessionRows,
    empty: empty({ title: "No sessions today", sub: "Start coding with the router plugin installed." }),
  });

  host.innerHTML = pageHead({
    eyebrow: "Overview",
    title: "Live",
    subtitle: `Requests arriving in the last ${esc(windowData.minutes)} minutes · updates every 5 seconds`,
    actions: `<button class="btn sm" id="pause">${paused ? "Resume" : "Pause"}</button>
      <span class="pill good">${dot("live")} streaming</span>`,
  }) + `
  <div class="stat-grid">
    ${stat({ label: "Last hour", value: usd(totals.cost), sub: `${integer(totals.requests)} requests · ${compact(totals.tokens)} tokens` })}
    ${stat({ label: "Errors", value: integer(totals.errors), sub: totals.errors ? "check the request outcomes" : "all requests succeeded" })}
    ${stat({ label: "Active sessions", value: integer(live.length), sub: live.length ? `last ${ago(live[0].last_seen)}` : "idle" })}
    ${stat({ label: "Today", value: usd((presence.today || {}).cost || 0), sub: `${integer((presence.today || {}).requests || 0)} requests` })}
    ${stat({ label: "Burn rate", value: `${usd(totals.cost)}/h`, sub: "based on the last hour" })}
  </div>

  <div class="grid g-side" style="margin-top:16px">
    ${card({ title: "Request stream", meta: `${events.length} most recent`,
      body: `<div class="feed" id="event-feed">
        <div class="feed-row feed-head"><span>Time</span><span>Project</span><span>Branch</span><span>Model</span><span class="right">Tokens</span><span class="right">Cost</span></div>
        ${events.length ? events.map((event) => `<div class="feed-row" data-id="${attr(event.id)}">${eventRow(event).join("")}</div>`).join("")
          : `<div class="muted" style="padding:16px">No requests in the last hour.</div>`}
      </div>` })}
    <div class="stack" style="gap:14px">
      ${card({ title: "Sessions that are active", body: live.length ? `<div class="list">${live.map((item) => `
        <div class="list-item"><span class="dot live"></span>
          <div class="li-main"><div class="li-title">${esc(item.project_key || "unassigned")}
            <span class="muted mono">${esc((item.session_id || "").slice(0, 10))}</span></div>
            <div class="li-sub">${esc(item.branch || "no branch")} · ${esc(item.device || "unknown device")} · ${esc(item.tool || "tool")}</div></div>
          <div class="right mono">${usd((item.today || {}).cost || 0)}</div>
        </div>`).join("")}</div>` : empty({ title: "Nothing active", sub: "Presence appears when a client sends heartbeats." }) })}
      ${card({ title: "Last hour", body: lineChart(windowData.buckets.map((bucket) => ({
        date: bucket.t, cost: bucket.cost, requests: bucket.requests, tokens: bucket.tokens,
      })), { xFormat: (value) => new Date(value).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) }) })}
    </div>
  </div>

  <div style="margin-top:16px">
    ${card({ title: "Today's sessions", meta: "click a session for details",
      body: sessionTable.html, flush: true })}
  </div>`;

  bindTable(host, sessionTable, (_row, event) => {
    const index = [...host.querySelectorAll("tbody tr")].indexOf(event.currentTarget);
    const session = sessions[index];
    if (!session) return;
    openInspector({
      title: session.session_id || "Session",
      subtitle: `${esc(session.project || "—")} · ${ago(session.last_seen)}`,
      body: kv([
        ["Project", session.project || "—"],
        ["Branch", session.branch || "—"],
        ["Device", session.device || "—"],
        ["Tool", session.tool || "—"],
        ["Job", session.job || "—"],
        ["Model", session.model || "—"],
        ["Requests", integer(session.requests)],
        ["Tokens", compact(session.tokens)],
        ["Cost", usd(session.cost, { precise: true })],
        ["First seen", dateTime(session.first_seen)],
        ["Last seen", dateTime(session.last_seen)],
      ]),
      actions: `<a class="btn sm" href="/spend?range=30d" data-link>Related spend</a>`,
    });
  });
  host.querySelectorAll("#event-feed .feed-row[data-id]").forEach((row) => {
    row.addEventListener("click", () => {
      const event = events.find((item) => item.id === row.dataset.id);
      if (event) requestInspector(event, { onAssigned });
    });
  });
  bindChart(host);

  const pauseButton = host.querySelector("#pause");
  if (pauseButton) {
    pauseButton.addEventListener("click", () => {
      paused = !paused;
      pauseButton.textContent = paused ? "Resume" : "Pause";
      const badge = host.querySelector(".page-head .pill");
      if (badge) badge.innerHTML = paused ? `${dot("warn")} paused` : `${dot("live")} streaming`;
    });
  }

  const refresh = async () => {
    if (paused) return;
    try {
      const next = await api.get("/window?minutes=60&bucket_minutes=1");
      const feed = host.querySelector("#event-feed");
      if (!feed) return;
      const rows = (next.recent || []).map((event) =>
        `<div class="feed-row" data-id="${attr(event.id)}">${eventRow(event).join("")}</div>`).join("");
      feed.querySelectorAll(".feed-row[data-id]").forEach((row) => row.remove());
      feed.insertAdjacentHTML("beforeend", rows);
      [...feed.querySelectorAll(".feed-row[data-id]")].slice(8).forEach((row) => row.remove());
      feed.querySelectorAll(".feed-row[data-id]").forEach((row) => {
        row.addEventListener("click", () => {
          const event = (next.recent || []).find((item) => item.id === row.dataset.id);
          if (event) requestInspector(event, { onAssigned });
        });
      });
    } catch { /* transient */ }
  };
  timer = window.setInterval(refresh, 6000);

  try {
    source = new EventSource(apiPath("/events"));
    source.addEventListener("presence", (message) => {
      const data = JSON.parse(message.data);
      const badge = host.querySelector(".page-head .pill");
      if (badge && !paused) badge.innerHTML = `${dot("live")} ${data.presence.length} live`;
    });
    source.onerror = () => { if (source) source.close(); };
  } catch { /* EventSource is optional */ }
}
