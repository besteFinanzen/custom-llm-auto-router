const $ = s => document.querySelector(s);
const money = v => { v = +v || 0;
  if (v === 0) return '$0.00';
  if (v >= 1) return '$' + v.toFixed(2);
  if (v >= 0.01) return '$' + v.toFixed(4);
  return '$' + v.toFixed(6);
};
const tok = n => { n = +n || 0;
  return n >= 1e9 ? (n/1e9).toFixed(2) + 'B' : n >= 1e6 ? (n/1e6).toFixed(2) + 'M' : n >= 1e3 ? (n/1e3).toFixed(1) + 'k' : String(n);
};
const secs = n => { n = +n || 0;
  const h = Math.floor(n / 3600), m = Math.round((n % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m}m`;
};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Only accept a plain hex colour: escapes alone do not stop CSS injection.
const cssColor = s => /^#[0-9a-fA-F]{3,8}$/.test(String(s ?? '')) ? String(s) : 'transparent';
const dt = s => { if (!s) return '—'; const d = new Date(s.length === 10 ? s + 'T00:00:00' : s); return isNaN(d) ? s : d.toLocaleString([], {dateStyle:'medium', timeStyle:s.length === 10 ? undefined : 'short'}); };
const metricValue = (row, metric) => {
  if (metric === 'cost') return +row.cost || 0;
  if (metric === 'requests') return +row.reqs || 0;
  if (metric === 'input') return +row.in || 0;
  if (metric === 'output') return +row.out || 0;
  return +row.tokens || ((+row.in || 0) + (+row.out || 0));
};
const metricText = (v, metric) => metric === 'cost' ? money(v) : metric === 'requests' ? String(+v || 0) : tok(v);
const metricLabel = {tokens:'tokens/day', input:'input tokens/day', output:'output tokens/day', cost:'spend/day', requests:'requests/day'};
const metricColor = {tokens:'#58a6ff', input:'#58a6ff', output:'#3fb950', cost:'#d29922', requests:'#bc8cff'};
let days = 90, metric = 'tokens', lastData = null, loading = false;
let project = new URLSearchParams(location.search).get('project') || '';
let apiToken = sessionStorage.getItem('history.apiToken') || '';

function syncUrl() {
  const url = new URL(location.href);
  if (project) url.searchParams.set('project', project);
  else url.searchParams.delete('project');
  history.replaceState(null, '', url);
}

function applyToken() {
  const el = $('#token-prompt');
  if (el) el.style.display = apiToken ? 'none' : 'flex';
  const input = $('#api-token');
  if (input) input.value = '';
}

function barRow(label, sub, value, max, color, right) {
  const pct = max > 0 ? Math.max(value > 0 ? 2 : 0, Math.round(value / max * 100)) : 0;
  return `<div class="bar-row" title="${esc(label)} · ${esc(sub)}">
    <span class="lbl">${esc(label)} <span class="muted">${esc(sub)}</span></span>
    <span class="bar"><i style="width:${pct}%;background:${color}"></i></span>
    <span class="val">${esc(right)}</span>
  </div>`;
}

function renderBreakdown(el, rows, color) {
  const entries = [...(rows || [])].sort((a, b) => metricValue(b, metric) - metricValue(a, metric));
  if (!entries.length) { el.innerHTML = '<div class="empty">no usage in this range</div>'; return; }
  const max = Math.max(...entries.map(row => metricValue(row, metric)), 0) || 1;
  el.innerHTML = entries.slice(0, 30).map(row =>
    barRow(row.key, `· ${row.reqs} reqs`, metricValue(row, metric), max, color, metricText(metricValue(row, metric), metric))
  ).join('');
}

function renderSummary(s, label) {
  const rows = [
    ['spend', money(s.cost)],
    ['tokens', tok(s.tokens || (s.in + s.out))],
    ['input', tok(s.in)],
    ['output', tok(s.out)],
    ['requests', String(s.reqs || 0)],
  ];
  $('#range-summary').innerHTML = `<div class="muted" style="font-size:11px;text-transform:uppercase;letter-spacing:.08em;margin-bottom:5px">${esc(label)}</div>` +
    rows.map(([k, v]) => `<div class="row" style="margin-bottom:5px"><span class="muted">${k}</span><b>${v}</b></div>`).join('');
}

function renderWork(work) {
  const w = work || {};
  const items = [['human', w.human], ['ai', w.ai], ['mixed', w.mixed]];
  $('#work').innerHTML = items.map(([name, item]) => {
    item = item || {};
    return `<div><label class="muted" style="font-size:11px;text-transform:uppercase">${name}</label><b>${secs(item.seconds)}</b><span class="muted">${item.events || 0} events</span></div>`;
  }).join('');
}

function renderChart(d) {
  const el = $('#daily-chart');
  const rows = d.daily || [];
  if (!rows.length) { el.innerHTML = '<div class="empty">no usage history yet</div>'; $('#daily-meta').textContent = ''; return; }
  const vals = rows.map(row => metricValue(row, metric));
  const max = Math.max(...vals, 0) || 1;
  const total = vals.reduce((a, b) => a + b, 0);
  const W = 1000, H = 230, pad = 18, usable = W - pad * 2;
  const bw = usable / rows.length;
  let bars = '', cum = 0, pts = [];
  rows.forEach((row, i) => {
    const v = vals[i], x = pad + i * bw;
    const h = total > 0 ? (v / max) * (H - 34) : 0;
    const y = H - 22 - h;
    bars += `<rect x="${x.toFixed(2)}" y="${y.toFixed(2)}" width="${Math.max(1, bw - 1).toFixed(2)}" height="${h.toFixed(2)}" fill="${v > 0 ? metricColor[metric] : '#1b2431'}"><title>${esc(row.date)} · ${esc(metricText(v, metric))} · ${row.reqs || 0} reqs</title></rect>`;
    cum += v;
    if (total > 0) pts.push(`${(x + bw / 2).toFixed(2)},${(H - 22 - (cum / total) * (H - 34)).toFixed(2)}`);
  });
  const line = pts.length ? `<polyline fill="none" stroke="#39d2c0" stroke-width="1.6" points="${pts.join(' ')}"/>` : '';
  const start = rows[0].date.slice(5), end = rows[rows.length - 1].date.slice(5);
  el.innerHTML = `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <text x="${pad}" y="${H - 5}" fill="#8b949e" font-size="10">${esc(start)}</text>
    <text x="${W - pad}" y="${H - 5}" text-anchor="end" fill="#8b949e" font-size="10">${esc(end)}</text>
    ${bars}${line}
  </svg>`;
  $('#daily-meta').textContent = `${metricText(total, metric)} total · peak ${metricText(max, metric)} · ${rows.length} days`;
}

function renderDaily(d) {
  const rows = [...(d.daily || [])].reverse();
  $('#daily').innerHTML = rows.length ? rows.map(row => `<tr>
    <td>${esc(row.date)}</td><td>${row.reqs || 0}</td><td>${tok(row.in)}</td><td>${tok(row.out)}</td>
    <td>${tok(row.tokens || (row.in + row.out))}</td><td class="${row.cost > 0 ? 'warn' : ''}">${money(row.cost)}</td>
  </tr>`).join('') : '<tr><td colspan="6" class="empty">no daily rows yet</td></tr>';
  $('#detail-meta').textContent = rows.length ? `${rows.length} days · newest first` : '';
}

function renderProjects(d) {
  const entries = d.projects || [];
  const sel = $('#project');
  const current = project;
  sel.innerHTML = '<option value="">all projects</option>' + entries.map(p => {
    const label = p.name || p.id;
    const suffix = p.name && p.name !== p.id ? ` · ${p.id}` : '';
    return `<option value="${esc(p.id)}" title="${esc(p.root || p.id)}">${esc(label + suffix)} · ${money(p.cost)}</option>`;
  }).join('');
  sel.value = current;
  const rows = entries.map(p => {
    const active = current && (current === p.id || current === p.root);
    const label = p.name || p.id;
    const key = p.name && p.name !== p.id ? `<div class="muted" style="font-size:11px">${esc(p.id)}</div>` : '';
    const dot = p.color
      ? `<i aria-hidden="true" style="display:inline-block;width:7px;height:7px;border-radius:50%;background:${cssColor(p.color)};margin-right:6px"></i>`
      : '';
    const href = `/worktracker/#project/${encodeURIComponent(p.id)}`;
    return `<tr class="srow${active ? ' sel' : ''}" data-project="${esc(p.id)}">
      <td class="model">${dot}<a class="wt" href="${href}" title="Open ${esc(label)} in the worktracker">${esc(label)}</a>${key}</td>
      <td class="model muted" title="${esc(p.root || '')}">${esc(p.root || '—')}</td>
      <td>${p.reqs || 0}</td><td>${tok(p.tokens)}</td><td class="${p.cost > 0 ? 'warn' : ''}">${money(p.cost)}</td>
      <td class="muted">${esc(dt(p.last_ts))}</td>
    </tr>`;
  }).join('');
  $('#projects').innerHTML = rows || '<tr><td colspan="6" class="empty">no project-attributed requests yet — upgrade the OpenCode plugin</td></tr>';
  $('#projects').querySelectorAll('.srow').forEach(tr => {
    tr.onclick = () => {
      project = project === tr.dataset.project ? '' : tr.dataset.project;
      syncUrl();
      load();
    };
    tr.querySelectorAll('a.wt').forEach(a => { a.onclick = e => e.stopPropagation(); });
  });
  $('#projects-meta').textContent = entries.length
    ? `${entries.length} projects · click to filter · names synced from the worktracker`
    : 'click to filter all statistics';
}

function render(d) {
  lastData = d;
  if (d.project && d.project !== project) {
    project = d.project;
    syncUrl();
  }
  const at = d.all_time || {}, range = d.range || {}, tracked = d.tracked || {};
  $('#at-cost').textContent = money(at.cost);
  $('#at-cost-meta').textContent = tracked.since ? `since ${tracked.since}` : 'no tracking data';
  $('#at-tokens').textContent = tok(at.tokens || ((at.in || 0) + (at.out || 0)));
  $('#at-token-meta').textContent = `${tok(at.in)} in · ${tok(at.out)} out`;
  $('#at-reqs').textContent = String(at.reqs || 0);
  $('#at-req-meta').textContent = d.migrated && !project ? 'includes migrated totals' : 'live event store';
  $('#range-cost').textContent = money(range.cost);
  $('#range-cost-label').textContent = days ? `spend · last ${days} days` : 'spend · all time';
  $('#range-cost-meta').textContent = `${range.reqs || 0} reqs`;
  const w = d.work || {};
  $('#human-time').textContent = secs((w.human || {}).seconds);
  $('#human-meta').textContent = `${(w.human || {}).events || 0} events`;
  $('#ai-time').textContent = secs((w.ai || {}).seconds);
  $('#ai-meta').textContent = `${(w.ai || {}).events || 0} events`;
  const scope = project ? `project ${project}` : 'all projects';
  const open = project
    ? ` · <a href="/worktracker/#project/${encodeURIComponent(project)}">open in worktracker →</a>`
    : '';
  $('#range-note').innerHTML =
    `${esc(scope)} · ${days ? `last ${days} days` : 'all time'} · ${tracked.events || 0} tracked calls${open}`;
  renderChart(d);
  renderSummary(range, `${days ? `last ${days} days` : 'all time'} · ${scope}`);
  renderWork(d.work);
  renderBreakdown($('#providers'), d.providers, '#58a6ff');
  renderBreakdown($('#presets'), d.presets, '#bc8cff');
  renderBreakdown($('#models'), d.models, '#39d2c0');
  renderProjects(d);
  renderDaily(d);
  const workEvents = Object.values(d.work || {}).reduce((sum, actor) => sum + (actor.events || 0), 0);
  $('#store-meta').textContent = `${tracked.events || 0} usage events · ${workEvents} work events`;
  document.title = `${money(at.cost)} all time · llm-auto-router history`;
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const q = new URLSearchParams({days: String(days), metric, project});
    const headers = {};
    if (apiToken) headers['Authorization'] = 'Bearer ' + apiToken;
    const r = await fetch('/v1/history?' + q.toString(), {headers});
    if (r.status === 401) {
      apiToken = '';
      sessionStorage.removeItem('history.apiToken');
      applyToken();
      throw new Error('unauthorized');
    }
    if (!r.ok) {
      let detail = r.status;
      try { detail = (await r.json()).detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    render(await r.json());
    $('#dot').classList.add('on');
    $('#updated').textContent = 'updated ' + new Date().toLocaleTimeString([], {hour12:false});
  } catch (e) {
    $('#dot').classList.remove('on');
    $('#updated').textContent = 'history unavailable: ' + e.message;
  } finally { loading = false; }
}

$('#days').value = String(days);
$('#days').onchange = e => { days = +e.target.value; load(); };
$('#metric').value = metric;
$('#metric').onchange = e => {
  metric = e.target.value;
  $('#metric-swatch').style.background = metricColor[metric];
  $('#metric-legend').textContent = metricLabel[metric];
  if (lastData) render(lastData);
  load();
};
$('#project').onchange = e => { project = e.target.value; syncUrl(); load(); };
$('#refresh').onclick = load;
load();
setInterval(load, 15000);

$('#token-save').onclick = () => {
  const input = $('#api-token');
  apiToken = (input.value || '').trim();
  if (apiToken) {
    sessionStorage.setItem('history.apiToken', apiToken);
    input.value = '';
    applyToken();
    load();
  }
};
applyToken();
