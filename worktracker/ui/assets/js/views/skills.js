import { api } from "../api.js";
import {
  card, pageHead, stat, pill, table, bindTable, empty, toast, modal, confirmDialog,
  errorBox,
} from "../ui.js";
import { esc, attr, html as htmlTag, raw, dateTime, ago, integer } from "../lib.js";

const SKILL_TONE = { active: "good", draft: "", archived: "" };
const SCAN_TONE = { clean: "good", quarantined: "warn", blocked: "bad", failed: "bad", pending: "" };

function short(version) {
  return version ? String(version).slice(0, 12) : "—";
}

function scanPill(status) {
  const value = status || "pending";
  return pill(value, SCAN_TONE[value] || "");
}

function skillLink(id) {
  return `/skills?skill=${encodeURIComponent(id)}`;
}

function go(path, ctx) {
  if (ctx && ctx.location && ctx.location.pathname + ctx.location.search === path) {
    ctx.reload();
    return;
  }
  window.history.pushState({}, "", path);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

function busy(button, label) {
  if (!button) return () => {};
  const previous = button.textContent;
  button.disabled = true;
  button.textContent = label;
  return () => {
    button.disabled = false;
    button.textContent = previous;
  };
}

function sourceHelp() {
  return `<div class="muted" style="font-size:12px;line-height:1.5">
    Folder uploads keep relative paths. Zip is handy for CI. The editor creates a single
    <code>SKILL.md</code>; its frontmatter <code>name</code> must match the skill ID.
  </div>`;
}

function openUpload(ctx, data) {
  const limits = data.limits || {};
  modal({
    title: "Upload skill",
    subtitle: `${limits.max_files || 200} files · ${Math.round((limits.max_file_bytes || 1048576) / 1024)} KiB each · ${Math.round((limits.max_total_bytes || 5242880) / 1048576)} MiB total`,
    body: htmlTag`<div class="stack">
      <label class="field"><span class="label">Skill ID</span>
        <input id="skill-id" class="input" placeholder="git-release" autocomplete="off">
        <span class="hint">Lowercase letters, digits, dot, dash or underscore.</span></label>
      <label class="field"><span class="label">Display name <span class="muted">(optional)</span></span>
        <input id="skill-name" class="input" placeholder="Git release"></label>
      <label class="field"><span class="label">Folder</span>
        <input id="skill-folder" type="file" webkitdirectory multiple></label>
      <label class="field"><span class="label">Zip archive</span>
        <input id="skill-archive" type="file" accept=".zip,application/zip"></label>
      <label class="field"><span class="label">Or edit SKILL.md</span>
        <textarea id="skill-markdown" class="input" rows="10" spellcheck="false"
          placeholder="---&#10;name: my-skill&#10;description: What this skill does.&#10;---&#10;&#10;Instructions…"></textarea></label>
      ${sourceHelp()}
    </div>`,
    actions: [
      { label: "Cancel" },
      {
        label: "Upload",
        class: "primary",
        onClick: async (dialog, close) => {
          const id = (dialog.querySelector("#skill-id").value || "").trim().toLowerCase();
          const displayName = (dialog.querySelector("#skill-name").value || "").trim();
          const folder = dialog.querySelector("#skill-folder");
          const archive = dialog.querySelector("#skill-archive");
          const markdown = dialog.querySelector("#skill-markdown").value || "";
          if (!id) { toast("Skill ID is required", "bad"); return false; }
          const restore = busy(dialog.querySelector(".modal-foot .btn.primary"),
            "Uploading…");
          toast("Uploading and scanning — this can take up to a minute", "");
          let result = null;
          try {
            if (!folder.files.length && !archive.files.length && markdown.trim()) {
              result = await api.post("/skills", { id, display_name: displayName, markdown });
            } else {
              const form = new FormData();
              form.append("id", id);
              if (displayName) form.append("display_name", displayName);
              if (folder.files.length) {
                for (const file of folder.files) {
                  form.append("files", file, file.webkitRelativePath || file.name);
                }
              } else if (archive.files.length) {
                form.append("archive", archive.files[0]);
              } else {
                toast("Choose a folder, a zip, or paste SKILL.md", "bad");
                return false;
              }
              result = await api.uploadForm("/skills", form);
            }
            toast("Uploaded — review the scan before activating", "good");
            close();
            await ctx.reload();
            if (result && result.version) openReport(result.version);
          } catch (error) {
            toast(error.message || "Upload failed", "bad");
            return false;
          } finally {
            restore();
          }
          return true;
        },
      },
    ],
  });
}

function openTokenDialog() {
  modal({
    title: "New catalog token",
    body: htmlTag`<label class="field"><span class="label">Label</span>
      <input id="token-label" class="input" placeholder="laptop / CI"></label>
      <div class="muted" style="margin-top:8px">The token is shown once and is stored only as a hash.</div>`,
    actions: [
      { label: "Cancel" },
      {
        label: "Create",
        class: "primary",
        onClick: async (dialog, close) => {
          const label = (dialog.querySelector("#token-label").value || "").trim();
          try {
            const created = await api.post("/skills/catalog/tokens", { label });
            close();
            showToken(created);
          } catch (error) {
            toast(error.message || "Could not create token", "bad");
            return false;
          }
          return true;
        },
      },
    ],
  });
}

function showToken(created) {
  modal({
    title: "Catalog URL",
    subtitle: "Add this to the OpenCode config on each device.",
    body: htmlTag`<p class="muted">Anyone with this URL can read active skill files. Treat it like a password.</p>
      <pre style="white-space:pre-wrap;word-break:break-all" class="code">${created.url}</pre>
      <pre style="white-space:pre-wrap" class="code">{
  "$schema": "https://opencode.ai/config.json",
  "skills": ["${created.url}"]
}</pre>`,
    actions: [
      {
        label: "Copy URL",
        onClick: async () => {
          try {
            await navigator.clipboard.writeText(created.url);
            toast("Copied", "good");
          } catch {
            toast("Copy failed — select the URL manually", "bad");
          }
          return false;
        },
      },
      { label: "Done", class: "primary" },
    ],
  });
}

async function previewBootstrap() {
  try {
    const preview = await api.get("/skills/bootstrap/preview");
    modal({
      title: "Setup skill preview",
      subtitle: `${preview.skill_id}@${short(preview.version)} · ${preview.source}`,
      body: htmlTag`<pre style="white-space:pre-wrap" class="code">${preview.text}</pre>`,
      actions: [{ label: "Close", class: "primary" }],
    });
  } catch (error) {
    toast(error.message || "Preview failed", "bad");
  }
}

function tokenRows(tokens, ctx) {
  return (tokens || []).map((token) => [
    `<strong>${esc(token.label || "—")}</strong>`,
    `<code>${esc(String(token.id).slice(0, 8))}</code>`,
    esc(dateTime(token.created_at)),
    token.last_used_at ? esc(ago(token.last_used_at)) : "never",
    token.revoked_at
      ? pill("revoked", "bad")
      : `<button class="btn sm danger" data-revoke="${attr(token.id)}">Revoke</button>`,
  ]);
}

function bindTokens(host, ctx) {
  host.querySelectorAll("[data-revoke]").forEach((button) => {
    button.addEventListener("click", async () => {
      const ok = await confirmDialog({
        title: "Revoke catalog token?",
        body: "Every device using this URL stops receiving skill updates.",
        confirmLabel: "Revoke",
        danger: true,
      });
      if (!ok) return;
      try {
        await api.del(`/skills/catalog/tokens/${encodeURIComponent(button.dataset.revoke)}`);
        toast("Token revoked", "good");
        ctx.reload();
      } catch (error) {
        toast(error.message || "Revoke failed", "bad");
      }
    });
  });
}

export async function render(host, ctx) {
  if (ctx.params.skill) {
    await renderDetail(host, ctx, ctx.params.skill);
    return;
  }
  let data;
  try {
    data = await api.get("/skills");
  } catch (error) {
    host.innerHTML = pageHead({ title: "Skills" }) + errorBox(error, "Reload");
    return;
  }
  const skills = data.skills || [];
  const tokens = data.tokens || [];
  const bootstrap = data.bootstrap;
  const scanner = data.scanner || {};
  const active = skills.filter((row) => row.status === "active").length;
  const drafts = skills.filter((row) => row.status === "draft").length;

  const rows = skills.map((row) => [
    `<a class="link" href="${attr(skillLink(row.id))}" data-link><strong>${esc(row.id)}</strong></a>
      <div class="muted" style="font-size:12px">${esc(row.description || row.display_name || "")}</div>`,
    pill(row.status || "draft", SKILL_TONE[row.status] || ""),
    row.active_version
      ? `<code>${esc(short(row.active_version))}</code>`
      : `<span class="muted">none</span>`,
    scanPill(row.active_scan_status),
    `<span class="num">${integer(row.version_count)}</span>`,
    row.bootstrap ? pill("bootstrap", "good") : "",
    `<span class="muted">${esc(ago(row.updated_at))}</span>`,
  ]);
  const skillsTable = table({
    columns: [
      { label: "Skill" }, { label: "Status" }, { label: "Active" }, { label: "Scan" },
      { label: "Versions", num: true }, { label: "Setup" }, { label: "Updated" },
    ],
    rows,
    empty: empty({
      title: "No skills yet",
      sub: "Upload a folder, a zip, or a single SKILL.md.",
      action: `<button class="btn primary" data-upload>Upload skill</button>`,
    }),
  });

  host.innerHTML = pageHead({
    eyebrow: "Admin",
    title: "Skills",
    subtitle: "Versioned instruction packs served to OpenCode over an HTTP catalog.",
    actions: `<button class="btn" data-preview>Setup preview</button>
      <button class="btn primary" data-upload>Upload skill</button>`,
  }) + `<div class="grid stats">
    ${stat({ label: "Skills", value: integer(skills.length), sub: `${drafts} draft` })}
    ${stat({ label: "Active", value: integer(active) })}
    ${stat({ label: "Catalog tokens", value: integer(tokens.filter((t) => !t.revoked_at).length) })}
    ${stat({
      label: "Scanner",
      value: scanner.configured ? "External" : "Built-in",
      sub: scanner.configured ? `${scanner.timeout_seconds}s timeout` : "no scanner configured",
    })}
  </div>
  ${card({ title: "Registry", body: skillsTable.html, flush: true })}
  <div class="grid two">
    ${card({
      title: "Bootstrap skill",
      meta: bootstrap ? `${bootstrap.id}@${short(bootstrap.version)}` : "built-in fallback",
      actions: `<button class="btn sm" data-preview>Preview</button>`,
      body: `<p class="muted">Injected once per session when a request is missing attribution.
        ${bootstrap ? `Currently served from the registry.` : "Currently using the built-in text."}</p>
        <p class="muted">Set it from a skill detail page; it must have an active version.</p>`,
    })}
    ${card({
      title: "Catalog tokens",
      actions: `<button class="btn sm primary" data-token-new>New token</button>`,
      body: table({
        columns: [{ label: "Label" }, { label: "ID" }, { label: "Created" },
          { label: "Last used" }, { label: "Actions" }],
        rows: tokenRows(tokens, ctx),
        compact: true,
        empty: empty({ title: "No tokens", sub: "Create one to publish the catalog." }),
      }).html,
      flush: true,
    })}
  </div>
  ${card({
    title: "Client configuration",
    body: `<p class="muted">Point each device at the catalog URL. OpenCode refreshes a skill when
      its <code>version</code> changes.</p>
      <pre class="code" style="white-space:pre-wrap">{
  "$schema": "https://opencode.ai/config.json",
  "skills": ["https://router.example.com/skills/skc_…/"]
}</pre>`,
  })}`;

  bindTable(host, skillsTable, (row) => {
    const anchor = row.querySelector("a[data-link]");
    if (anchor) go(anchor.getAttribute("href"), ctx);
  });
  host.querySelectorAll("[data-upload]").forEach((button) =>
    button.addEventListener("click", () => openUpload(ctx, data)));
  host.querySelectorAll("[data-token-new]").forEach((button) =>
    button.addEventListener("click", openTokenDialog));
  host.querySelectorAll("[data-preview]").forEach((button) =>
    button.addEventListener("click", previewBootstrap));
  bindTokens(host, ctx);
}

function limitText(limits) {
  if (!limits || typeof limits !== "object") return "—";
  const parts = Object.entries(limits).map(([key, value]) => `${key}=${value}`);
  return parts.length ? parts.join(", ") : "—";
}

function lineText(lines, more) {
  if (!Array.isArray(lines) || !lines.length) return "";
  const parts = lines.map((pair) => {
    const [start, end] = Array.isArray(pair) ? pair : [pair, pair];
    return end && end !== start ? `${start}–${end}` : `${start}`;
  });
  return `:${parts.join(", ")}${more ? ", …" : ""}`;
}

function exceptionTableRows(exceptions) {
  return exceptions.map((row) => {
    const limits = limitText(row.limits);
    const detail = [
      row.message ? esc(row.message) : "",
      limits !== "—" ? `<span class="muted">${esc(limits)}</span>` : "",
    ].filter(Boolean).join("<br>");
    return [
      `${esc(row.reason || "—")}${row.count > 1 ? ` <span class="muted">×${integer(row.count)}</span>` : ""}`,
      esc(`${row.path || "—"}${lineText(row.lines, row.lines_more)}`),
      esc((row.analyzers || []).join(", ") || "—"),
      detail || "—",
    ];
  });
}

function scanReport(version) {
  const report = version.scan_report || {};
  const issues = Array.isArray(report.issues) ? report.issues : [];
  const analyzers = Array.isArray(report.analyzers) ? report.analyzers : [];
  const degraded = analyzers.filter((row) =>
    ["degraded", "failed", "skipped", "partial"].includes(row.status));
  const exceptions = Array.isArray(report.exceptions) ? report.exceptions : [];
  const exceptionRows = exceptionTableRows(exceptions);
  const issueRows = issues.map((issue) => [
    esc(issue.severity || "—"),
    `${esc(issue.id || "—")}${issue.count > 1 ? ` ×${issue.count}` : ""}`,
    `${esc(issue.message || "—")}${issue.snippet ? `<br><code>${esc(issue.snippet)}</code>` : ""}`,
    esc([issue.path, issue.line].filter((value) => value !== null && value !== undefined
      && value !== "").join(":") || "—"),
  ]);
  return `<div class="row" style="gap:8px;flex-wrap:wrap">
      ${scanPill(version.scan_status)}
      ${pill(report.engine || version.scan_engine || "unknown", "")}
      ${report.risk_score !== undefined ? pill(`risk ${report.risk_score}`, "") : ""}
    </div>
    ${version.scan_error ? `<p class="muted">${esc(version.scan_error)}</p>` : ""}
    <p class="muted">complete: ${report.complete === undefined ? "unknown" : String(report.complete)}
      ${report.completeness_status ? ` · status: ${esc(report.completeness_status)}` : ""}
      ${report.coverage_percent !== null && report.coverage_percent !== undefined
        ? ` · coverage: ${report.coverage_percent}%` : ""}
      · safe_to_install: ${report.safe_to_install === undefined ? "unknown" : String(report.safe_to_install)}</p>
    ${report.completeness_status === "partial"
      ? `<p class="muted">Partial coverage: the scan ran but did not inspect every artifact.
        Review the reasons below, then <strong>Force activate</strong> to accept the incomplete result.</p>`
      : ""}
    ${report.completeness_status === "partial" && !exceptionRows.length && !degraded.length
      ? `<p class="muted">This report has no analyzer details. <strong>Rescan</strong> the
        version with the current scanner to see which limit fired.</p>`
      : ""}
    ${Array.isArray(report.limitations) && report.limitations.length
      ? `<ul class="muted">${report.limitations.map((item) => `<li>${esc(item)}</li>`).join("")}</ul>`
      : ""}
    ${degraded.length
      ? `<p class="muted">Degraded analyzers: ${degraded.map((row) =>
        `${esc(row.id || "?")} (${esc(row.status)}${row.partial
          ? `, ${integer(row.partial)} of ${integer(row.planned)} partial` : ""})`
      ).join(" · ")}</p>`
      : ""}
    ${exceptionRows.length ? table({
      columns: [{ label: "Reason" }, { label: "Where" }, { label: "Analyzer" }, { label: "Detail" }],
      rows: exceptionRows,
      compact: true,
    }).html : ""}
    ${issueRows.length ? table({
      columns: [{ label: "Severity" }, { label: "Rule" }, { label: "Message" }, { label: "File" }],
      rows: issueRows,
      compact: true,
    }).html : `<p class="muted">No issues reported.</p>`}`;
}

function openReport(version) {
  modal({
    title: `Scan · ${short(version.version)}`,
    body: htmlTag`${raw(scanReport(version))}`,
    actions: [{ label: "Close", class: "primary" }],
  });
}

async function openFiles(id, version) {
  try {
    const detail = await api.get(
      `/skills/${encodeURIComponent(id)}/versions/${encodeURIComponent(version)}`);
    const files = detail.files || [];
    const list = files.length
      ? `<div class="row wrap" style="gap:6px">${files.map((file) =>
        `<button class="btn sm" data-file="${attr(file.path)}">${esc(file.path)}</button>`).join("")}</div>`
      : `<p class="muted">No files.</p>`;
    const media = modal({
      title: `Files · ${short(version)}`,
      subtitle: `${files.length} files`,
      body: htmlTag`${raw(list)}<pre id="skill-file-preview" class="code"
        style="white-space:pre-wrap;margin-top:12px"></pre>`,
      actions: [{ label: "Close", class: "primary" }],
    });
    media.root.querySelectorAll("[data-file]").forEach((button) => {
      button.addEventListener("click", async () => {
        try {
          const file = await api.get(
            `/skills/${encodeURIComponent(id)}/versions/${encodeURIComponent(version)}/file`
            + `?path=${encodeURIComponent(button.dataset.file)}`);
          const preview = media.root.querySelector("#skill-file-preview");
          preview.textContent = file.content;
        } catch (error) {
          toast(error.message || "Could not load file", "bad");
        }
      });
    });
  } catch (error) {
    toast(error.message || "Could not load files", "bad");
  }
}

async function activate(id, version, ctx) {
  if (version.status === "quarantined") {
    const reason = await new Promise((resolve) => {
      modal({
        title: "Override quarantine",
        subtitle: `Activate ${short(version.version)} anyway?`,
        body: htmlTag`<p class="muted">This is recorded in the audit log.</p>
          <label class="field"><span class="label">Reason</span>
            <textarea id="override-reason" class="input" rows="3"></textarea></label>`,
        actions: [
          { label: "Cancel", onClick: () => resolve("") },
          {
            label: "Activate",
            class: "danger",
            onClick: (dialog) => resolve(
              (dialog.querySelector("#override-reason").value || "").trim()),
          },
        ],
        onClose: () => resolve(""),
      });
    });
    if (!reason) return;
    await sendActivate(id, version.version, reason, ctx);
    return;
  }
  const ok = await confirmDialog({
    title: "Activate version?",
    body: `${short(version.version)} becomes the version served by the catalog.`,
    confirmLabel: "Activate",
  });
  if (ok) await sendActivate(id, version.version, "", ctx);
}

function partialCoverage(version) {
  const report = version.scan_report || {};
  if ((report.completeness_status || "") === "partial") return true;
  return report.complete === false && report.execution_successful === true;
}

async function forceActivate(id, version, ctx) {
  const report = version.scan_report || {};
  const partial = version.status === "failed";
  const reason = await new Promise((resolve) => {
    modal({
      title: partial ? "Force activate partially scanned version"
        : "Force activate blocked version",
      subtitle: `${short(version.version)} · risk ${report.risk_score ?? "?"} · ${report.engine || "scanner"}`,
      body: htmlTag`<p class="muted">${partial
        ? "The scan finished but did not inspect every referenced artifact, so the risk score is incomplete."
        : "The scanner blocked this version."} Activating it serves
        this content to every client that reads the catalog. The reason is written to the
        audit log.</p>
        <label class="field"><span class="label">Reason (required)</span>
          <textarea id="force-reason" class="input" rows="3"
            placeholder="Reviewed the findings; they are documentation examples"></textarea></label>`,
      actions: [
        { label: "Cancel", onClick: () => resolve("") },
        {
          label: "Force activate",
          class: "danger",
          onClick: (dialog) => resolve(
            (dialog.querySelector("#force-reason").value || "").trim()),
        },
      ],
      onClose: () => resolve(""),
    });
  });
  if (!reason) return;
  await sendActivate(id, version.version, reason, ctx, true);
}

async function sendActivate(id, version, reason, ctx, force = false) {
  try {
    await api.post(`/skills/${encodeURIComponent(id)}/activate`, { version, reason, force });
    toast("Version activated", "good");
    ctx.reload();
  } catch (error) {
    toast(error.message || "Activation failed", "bad");
  }
}

async function rescan(id, version, ctx, button) {
  const restore = busy(button, "Scanning…");
  toast("Scan started — this can take up to a minute", "");
  try {
    const result = await api.post(
      `/skills/${encodeURIComponent(id)}/versions/${encodeURIComponent(version)}/scan`, {});
    toast("Rescan finished", "good");
    await ctx.reload();
    if (result && result.version) openReport(result.version);
  } catch (error) {
    toast(error.message || "Rescan failed", "bad");
  } finally {
    restore();
  }
}

async function renderDetail(host, ctx, id) {
  let data;
  try {
    data = await api.get(`/skills/${encodeURIComponent(id)}`);
  } catch (error) {
    host.innerHTML = pageHead({
      title: id,
      actions: `<a class="btn sm" href="/skills" data-link>← All skills</a>`,
    }) + errorBox(error, "Reload");
    return;
  }
  const versions = data.versions || [];
  const versionRows = versions.map((version) => {
    const active = version.version === data.active_version;
    const forceable = version.status === "blocked"
      || (version.status === "failed" && partialCoverage(version));
    const blocked = version.status === "blocked" || version.status === "failed";
    return [
      `<code>${esc(short(version.version))}</code>${active ? ` ${pill("active", "good")}` : ""}`,
      scanPill(version.status),
      `<span class="num">${integer(version.file_count)}</span>`,
      `<span class="num">${integer(version.size_bytes)} B</span>`,
      esc(dateTime(version.created_at)),
      `<div class="row" style="gap:4px;flex-wrap:wrap">
        <button class="btn sm" data-action="files" data-version="${attr(version.version)}">Files</button>
        <button class="btn sm" data-action="report" data-version="${attr(version.version)}">Report</button>
        <button class="btn sm" data-action="rescan" data-version="${attr(version.version)}">Rescan</button>
        ${active ? "" : (forceable
          ? `<button class="btn sm danger" data-action="force"
            data-version="${attr(version.version)}">Force activate</button>`
          : `<button class="btn sm primary" data-action="activate"
            data-version="${attr(version.version)}" ${blocked ? "disabled" : ""}>Activate</button>`)}
      </div>`,
    ];
  });
  const versionsTable = table({
    columns: [{ label: "Version" }, { label: "Scan" }, { label: "Files", num: true },
      { label: "Size", num: true }, { label: "Created" }, { label: "Actions" }],
    rows: versionRows,
    empty: empty({ title: "No versions" }),
  });
  const auditRows = (data.audit || []).map((event) => [
    esc(dateTime(event.ts)),
    esc(event.actor || "—"),
    esc(event.action || "—"),
    esc(event.skill_id || "—"),
    `<code style="font-size:11px">${esc(JSON.stringify(event.detail || {}).slice(0, 160))}</code>`,
  ]);
  const auditTable = table({
    columns: [{ label: "When" }, { label: "Actor" }, { label: "Action" },
      { label: "Skill" }, { label: "Detail" }],
    rows: auditRows,
    compact: true,
    empty: empty({ title: "No audit events" }),
  });

  host.innerHTML = pageHead({
    eyebrow: "Skill",
    title: data.display_name || data.id,
    subtitle: `<code>${esc(data.id)}</code> · ${esc(data.description || "no description")}`,
    actions: `<a class="btn sm" href="/skills" data-link>← All skills</a>
      <button class="btn sm" data-bootstrap>${data.bootstrap ? "Stop using for setup" : "Use for setup"}</button>
      <button class="btn sm danger" data-archive>Archive</button>`,
  }) + `<div class="grid stats">
    ${stat({ label: "Status", value: data.status || "draft" })}
    ${stat({ label: "Versions", value: integer(versions.length) })}
    ${stat({ label: "Active", value: short(data.active_version), sub: scanPill(data.active_scan_status) })}
    ${stat({ label: "Bootstrap", value: data.bootstrap ? "yes" : "no" })}
  </div>
  ${card({ title: "Versions", body: versionsTable.html, flush: true })}
  ${card({ title: "Audit", body: auditTable.html, flush: true })}`;

  host.querySelectorAll("[data-action]").forEach((button) => {
    button.addEventListener("click", () => {
      const version = versions.find((row) => row.version === button.dataset.version);
      if (!version) return;
      if (button.dataset.action === "files") openFiles(data.id, version.version);
      if (button.dataset.action === "report") openReport(version);
      if (button.dataset.action === "rescan") rescan(data.id, version.version, ctx, button);
      if (button.dataset.action === "activate") activate(data.id, version, ctx);
      if (button.dataset.action === "force") forceActivate(data.id, version, ctx);
    });
  });
  host.querySelector("[data-bootstrap]").addEventListener("click", async () => {
    try {
      await api.post(`/skills/${encodeURIComponent(data.id)}/bootstrap`,
        { enabled: !data.bootstrap });
      toast(data.bootstrap ? "Bootstrap disabled" : "Bootstrap enabled", "good");
      ctx.reload();
    } catch (error) {
      toast(error.message || "Could not update bootstrap", "bad");
    }
  });
  host.querySelector("[data-archive]").addEventListener("click", async () => {
    const ok = await confirmDialog({
      title: "Archive skill?",
      body: "The skill leaves the catalog and cannot be activated until restored.",
      confirmLabel: "Archive",
      danger: true,
    });
    if (!ok) return;
    try {
      await api.post(`/skills/${encodeURIComponent(data.id)}/archive`, {});
      toast("Skill archived", "good");
      go("/skills", ctx);
    } catch (error) {
      toast(error.message || "Archive failed", "bad");
    }
  });
}
