import { api } from "../api.js";
import {
  card, pageHead, stat, pill, dot, ring, table, bindTable, empty, modal, toast,
  errorBox, bar, field, select,
} from "../ui.js";
import {
  usd, compact, dur, ago, pct, integer, budgetTone, projectPath, shortKey,
  rangeDays, spendPath, dateShort, esc, attr, html as htmlTag, raw,
} from "../lib.js";
import { navigate } from "../router.js";

function newProjectDialog(reload) {
  const dialog = modal({
    title: "New project",
    subtitle: "Create a project before its first request, or rename one that already exists.",
    body: htmlTag`<div class="stack" style="gap:12px">
      ${raw(field("Project key", `<input name="key" placeholder="path:/repo/demo or github.com/me/demo">`,
        "The stable id used by attribution. Existing keys are renamed, not duplicated."))}
      ${raw(field("Display name", `<input name="display_name" placeholder="Demo app">`))}
      ${raw(field("Colour", `<input name="color" placeholder="#7c8cff">`, "Optional. Used for markers and charts."))}
    </div>`,
    actions: [
      { label: "Cancel" },
      { label: "Create project", class: "primary", onClick: async (dialogRoot) => {
        const key = dialogRoot.querySelector('[name="key"]').value.trim();
        const displayName = dialogRoot.querySelector('[name="display_name"]').value.trim();
        if (!key) { toast("A project key is required", "err"); return false; }
        try {
          await api.post("/projects", { key, display_name: displayName || undefined,
            color: dialogRoot.querySelector('[name="color"]').value.trim() || undefined });
          toast("Project saved", "good");
          reload();
        } catch (error) {
          toast(error.message, "err");
          return false;
        }
      } },
    ],
  });
  return dialog;
}

function mergeProjectsDialog(projects, reload) {
  const options = projects.map((project) => ({
    value: project.key,
    label: `${project.display_name || project.key} · ${shortKey(project.key)} · ${usd(project.cost)}`,
  }));
  const dialog = modal({
    title: "Merge projects",
    subtitle: "Fold several projects into one and keep their requests, commits, budgets and features.",
    body: htmlTag`<div class="stack" style="gap:14px">
      ${raw(field("Keep this project", select("merge-target", options, projects[0].key),
        "Everything selected below is moved into this project."))}
      <div class="field">
        <label>Projects to merge</label>
        <div id="merge-list" class="merge-list"></div>
        <span class="hint">Source projects are deleted. Their keys, roots and remotes keep resolving here, so late requests cannot recreate them. This cannot be undone.</span>
      </div>
    </div>`,
    actions: [
      { label: "Cancel" },
      { label: "Merge projects", class: "danger", onClick: async (dialogRoot) => {
        const target = dialogRoot.querySelector('[name="merge-target"]').value;
        const sources = [...dialogRoot.querySelectorAll('[name="merge-source"]:checked')]
          .map((input) => input.value);
        if (!sources.length) {
          toast("Select at least one project to merge", "err");
          return false;
        }
        try {
          const result = await api.post("/projects/merge", { sources, target });
          const count = result.sources?.length || sources.length;
          toast(`Merged ${count} project${count === 1 ? "" : "s"}`, "good");
          reload();
        } catch (error) {
          toast(error.message, "err");
          return false;
        }
      } },
    ],
  });
  const target = dialog.root.querySelector('[name="merge-target"]');
  const list = dialog.root.querySelector("#merge-list");
  const paint = () => {
    const keep = target.value;
    const checked = new Set([...dialog.root.querySelectorAll('[name="merge-source"]:checked')]
      .map((input) => input.value));
    list.innerHTML = projects.filter((project) => project.key !== keep).map((project) => `
      <label class="merge-option">
        <input type="checkbox" name="merge-source" value="${attr(project.key)}"
          ${checked.has(project.key) ? "checked" : ""}>
        <span class="merge-name">
          <strong>${esc(project.display_name || project.key)}</strong>
          <span class="mono">${esc(shortKey(project.key))}</span>
        </span>
        <span class="merge-meta">
          <span class="num">${usd(project.cost)}</span>
          <div class="sub">${integer(project.commits)} commits</div>
        </span>
      </label>`).join("");
  };
  target.addEventListener("change", paint);
  paint();
}

export async function render(host, ctx) {
  const { range } = ctx;
  const days = rangeDays(range);
  const archivedView = ["1", "true"].includes(String(ctx.params.archived || ""));
  const [projects, report, features] = await Promise.all([
    api.get(`/projects?days=${days}${archivedView ? "&include_archived=1" : ""}`),
    api.get("/attention").catch(() => ({ projects: [], budgets: [] })),
    api.get("/features").catch(() => ({ features: [] })),
  ]);
  const attention = new Map((report.projects || []).map((project) => [project.key, project]));
  const featureCounts = new Map();
  for (const feature of features.features || []) {
    featureCounts.set(feature.project_key, (featureCounts.get(feature.project_key) || 0) + 1);
  }
  const list = (projects.projects || []).map((project) => {
    const extra = attention.get(project.key) || {};
    // Attention evaluates budgets over its own 30-day window. Only borrow the
    // budget fields; spend/activity must stay scoped to the selected range.
    return { ...project,
      budget_pct: extra.budget_pct ?? null,
      budget_projected_pct: extra.budget_projected_pct ?? null,
      budget_status: extra.budget_status ?? null,
      budget_period: extra.budget_period ?? null,
      budget_limit: extra.budget_limit ?? null };
  });
  const filter = (ctx.params.q || "").toLowerCase();
  const viewParams = new URLSearchParams({ range });
  if (ctx.params.q) viewParams.set("q", ctx.params.q);
  if (!archivedView) viewParams.set("archived", "1");
  const archiveHref = `/projects?${viewParams.toString()}`;
  const visible = filter
    ? list.filter((project) => `${project.display_name} ${project.key}`.toLowerCase().includes(filter))
    : list;
  const totalCost = list.reduce((total, project) => total + Number(project.cost || 0), 0);
  const totalActive = list.reduce((total, project) => total + Number(project.active_s || 0), 0);
  const totalActiveAll = list.reduce((total, project) =>
    total + Number(project.active_s_total ?? project.active_s ?? 0), 0);
  const activeOutsideRange = days > 0 && totalActive === 0 && totalActiveAll > 0;
  const budgeted = list.filter((project) => project.budget_pct != null);
  const over = budgeted.filter((project) => Number(project.budget_pct) >= 100);
  const archivedCount = list.filter((project) => project.archived).length;

  const rows = visible.map((project) => {
    const tone = budgetTone(project.budget_pct, 80);
    const active = Number(project.active_s || 0);
    const allTime = Number(project.active_s_total || 0);
    const activeCell = active < 1 && allTime > active
      ? `<div class="stack" style="gap:1px;align-items:flex-end">
           <span class="num">${dur(active)}</span>
           <span class="sub">${dur(allTime)} all time</span>
         </div>`
      : `<span class="num">${dur(active)}</span>`;
    return {
      href: projectPath(project.key, { range }),
      cells: [
        `<div class="stack" style="gap:1px">
          <span class="row" style="gap:6px;justify-content:flex-start">
            <span class="primary">${esc(project.display_name || project.key)}</span>
            ${project.archived ? pill("Archived", "warn") : ""}
          </span>
          <span class="sub mono">${esc(shortKey(project.key))}</span>
        </div>`,
        `<span class="num">${usd(project.cost)}</span>`,
        project.budget_pct == null
          ? `<span class="faint">not set</span>`
          : `<div class="row" style="justify-content:flex-end">${ring(project.budget_pct, tone)}
             <div class="stack" style="gap:1px;align-items:flex-end">
               <span class="num">${pct(project.budget_pct)}</span>
               <span class="sub">${esc(project.budget_period || "")}</span>
             </div></div>`,
        project.budget_projected_pct == null
          ? "—"
          : `<span class="num">${pct(project.budget_projected_pct)}</span>`,
        activeCell,
        `<span class="num">${integer(project.commits)}</span>`,
        `<span class="num">${integer(featureCounts.get(project.key) || 0)}</span>`,
        `<span class="muted">${project.last_activity ? ago(project.last_activity) : "—"}</span>`,
      ],
    };
  });
  const built = table({
    columns: [{ label: "Project" }, { label: "Spend", num: true }, { label: "Budget" },
      { label: "Projected", num: true }, { label: "Active", num: true },
      { label: "Commits", num: true }, { label: "Features", num: true }, { label: "Last activity" }],
    rows,
    onRow: (row) => { if (row.dataset.href) navigate(row.dataset.href); },
    empty: empty({
      title: filter ? "No project matches" : archivedView ? "No archived projects" : "No projects yet",
      sub: filter ? "Try a shorter search."
        : archivedView ? "Projects you hide from the list appear here."
        : "Projects appear after the first attributed request, or you can create one now.",
    }),
  });

  host.innerHTML = pageHead({
    eyebrow: "Analyze",
    title: "Projects",
    subtitle: `${list.length} project${list.length === 1 ? "" : "s"}${archivedCount ? ` · ${archivedCount} archived` : ""} · last ${days === 730 ? "two years" : `${days} day${days === 1 ? "" : "s"}`}`,
    actions: `<div class="row">
      <input id="project-filter" placeholder="Filter projects" value="${attr(ctx.params.q || "")}" style="width:190px">
      <a class="btn sm" href="/spend?range=${range}" data-link>Spend</a>
      <a class="btn sm" href="${archiveHref}" data-link>${archivedView ? "Hide archived" : "Show archived"}</a>
      ${!archivedView && list.length > 1 ? `<button class="btn sm" id="merge-projects">Merge projects</button>` : ""}
      <button class="btn sm primary" id="new-project">New project</button></div>`,
  }) + `
  ${activeOutsideRange ? `<div class="alert notice" style="margin-bottom:16px;cursor:default">
    <div class="a-main">
      <div class="a-title">Imported coding time is outside this range</div>
      <div class="a-detail">These projects have ${dur(totalActiveAll)} of heartbeat activity all time, but none in the last ${days} day${days === 1 ? "" : "s"}.</div>
    </div>
    <a class="btn sm" href="/projects?range=all" data-link>Show all time</a>
  </div>` : ""}
  <div class="stat-grid">
    ${stat({ label: "Total spend", value: usd(totalCost), sub: `${integer(list.length)} projects` })}
    ${stat({ label: "Budgeted", value: `${budgeted.length}/${list.length}`, sub: "projects with a budget" })}
    ${stat({ label: "Over budget", value: integer(over.length), sub: over.length ? esc(over.map((item) => item.display_name).slice(0, 2).join(", ")) : "all clear" })}
    ${stat({ label: "Commits", value: integer(list.reduce((total, project) => total + Number(project.commits || 0), 0)), sub: "in this range" })}
    ${stat({ label: "Active time", value: dur(totalActive), sub: activeOutsideRange ? `${dur(totalActiveAll)} all time` : "human + AI" })}
  </div>
  <div style="margin-top:16px">${card({ title: "All projects", meta: filter ? `${visible.length} of ${list.length}` : `${list.length} rows`,
    body: built.html, flush: true })}</div>`;

  bindTable(host, built);
  host.querySelector("#new-project").addEventListener("click", () => newProjectDialog(() => ctx.reload()));
  host.querySelector("#merge-projects")?.addEventListener("click", () => mergeProjectsDialog(list, () => ctx.reload()));
  const input = host.querySelector("#project-filter");
  let debounce = null;
  input.addEventListener("input", () => {
    const query = input.value.trim().toLowerCase();
    host.querySelectorAll(".tbl tbody tr").forEach((row) => {
      row.hidden = Boolean(query) && !row.textContent.toLowerCase().includes(query);
    });
    window.clearTimeout(debounce);
    debounce = window.setTimeout(() => {
      const params = new URLSearchParams(window.location.search);
      if (query) params.set("q", input.value.trim());
      else params.delete("q");
      const text = params.toString();
      window.history.replaceState({}, "", `/projects${text ? `?${text}` : ""}`);
    }, 220);
  });
}
