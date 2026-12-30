const $ = s => document.querySelector(s);
const PRESET_COLORS = {low:'#3fb950', medium:'#58a6ff', high:'#d29922', orchestrator:'#bc8cff', coder:'#f778ba', direct:'#8b949e'};
let paused = false;

const money = v => { v = +v || 0;
  if (v === 0) return '$0.00';
  if (v >= 1) return '$' + v.toFixed(2);
  if (v >= 0.01) return '$' + v.toFixed(4);
  return '$' + v.toFixed(6);
};
const tok = n => { n = +n || 0;
  return n >= 1e6 ? (n/1e6).toFixed(2) + 'M' : n >= 1e3 ? (n/1e3).toFixed(1) + 'k' : String(n);
};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const clock = ts => {
  if (ts == null || ts === '') return '—';
  const numeric = typeof ts === 'number' || (typeof ts === 'string' && /^\d+(\.\d+)?$/.test(ts.trim()));
  const date = new Date(numeric ? Number(ts) * 1000 : ts);
  return isNaN(date.getTime()) ? '—' : date.toLocaleTimeString([], {hour12:false});
};
const shortSession = s => (!s || s === '(unknown)') ? '(unknown)' : (s.length > 14 ? s.slice(0, 14) + '…' : s);
let sessionFilter = null;
let lastData = null;
let apiToken = sessionStorage.getItem('dashboard.apiToken') || '';

function applyToken() {
  const el = $('#token-prompt');
  if (el) el.style.display = apiToken ? 'none' : 'flex';
  const input = $('#api-token');
  if (input) input.value = '';
}

function barRow(label, sub, value, max, color, right) {
  const pct = max > 0 ? Math.max(2, Math.round(value / max * 100)) : 0;
  return `<div class="bar-row">
    <span class="lbl" title="${esc(label)}">${esc(label)} <span class="muted">${esc(sub)}</span></span>
    <span class="bar"><i style="width:${pct}%;background:${color}"></i></span>
    <span class="val">${right}</span>
  </div>`;
}

function renderProviders(d) {
  $('#providers').innerHTML = Object.entries(d.providers).map(([pid, p]) => {
    const t = p.today || {};
    const bal = p.balance || {};
    let balTxt = '';
    if (bal.type === 'openrouter' && bal.limit_remaining != null) balTxt = 'credits ' + money(bal.limit_remaining);
    else if (bal.type === 'deepseek' && bal.total_balance != null) balTxt = 'balance ' + money(bal.total_balance);
    else if (bal.type === 'budget' && bal.cap) balTxt = 'budget ' + tok(bal.used) + '/' + tok(bal.cap);
    else if (bal.type === 'rate_only' && bal.cap) balTxt = 'reqs ' + bal.used + '/' + bal.cap;
    else if (bal.assumed) balTxt = 'balance assumed';
    const total = p.total || {};
    return `<div class="card">
      <div class="top"><span class="name">${esc(pid)}</span>
        <span class="pill ${p.enabled ? 'ok' : 'off'}">${p.enabled ? 'on' : 'off'}</span></div>
      <div class="cost ${t.cost > 0 ? 'warn' : 'ok'}">${money(t.cost)}</div>
      <div class="row"><span>${t.reqs || 0} reqs · ${tok((t.in || 0) + (t.out || 0))} tok</span><span>${esc(balTxt)}</span></div>
      <div class="row"><span class="muted">lifetime ${money(total.cost)} · ${total.reqs || 0} reqs</span><span class="muted">${tok((total.in || 0) + (total.out || 0))} tok</span></div>
    </div>`;
  }).join('');
}

function renderPresets(d) {
  const entries = Object.entries(d.presets_today || {}).sort((a, b) => b[1].cost - a[1].cost);
  if (!entries.length) { $('#presets').innerHTML = '<div class="muted">no requests yet today</div>'; return; }
  const max = Math.max(...entries.map(e => e[1].cost));
  $('#presets').innerHTML = entries.map(([name, v]) =>
    barRow(name, `· ${v.reqs} reqs`, v.cost, max, PRESET_COLORS[name] || '#8b949e', money(v.cost))
  ).join('');
}

function renderModels(d) {
  const entries = Object.entries(d.models_today || {})
    .sort((a, b) => (b[1].cost - a[1].cost) || (b[1].reqs - a[1].reqs)).slice(0, 12);
  if (!entries.length) { $('#models').innerHTML = '<div class="muted">no requests yet today</div>'; return; }
  const max = Math.max(...entries.map(e => e[1].cost || 0)) || 1;
  $('#models').innerHTML = entries.map(([name, v]) =>
    barRow(name, `· ${v.reqs} reqs`, v.cost, max, '#39d2c0', money(v.cost))
  ).join('');
}

function minuteSlots(tl, span) {
  const toMin = s => { const [h, m] = s.split(':').map(Number); return h * 60 + m; };
  if (!tl || !tl.length) return [];
  const last = toMin(tl[tl.length - 1].t);
  const start = Math.max(toMin(tl[0].t), last - (span - 1));
  const byMin = new Map(tl.map(p => [toMin(p.t), p]));
  const slots = [];
  for (let m = start; m <= last; m++) {
    const key = String(Math.floor(m / 60)).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0');
    const p = byMin.get(m);
    slots.push({
      t: key,
      cost: p ? (p.cost || 0) : 0,
      reqs: p ? (p.reqs || 0) : 0,
      in: p ? (p.in || 0) : 0,
      out: p ? (p.out || 0) : 0,
      tok: p ? !!p.tok : false
    });
  }
  return slots;
}

function renderChart(d) {
  const slots = minuteSlots(d.timeline || [], 120);
  const el = $('#chart');
  if (!slots.length) { el.innerHTML = '<div class="muted">no requests yet today</div>'; $('#chart-meta').textContent = ''; return; }
  const maxC = Math.max(...slots.map(s => s.cost), 1e-6);
  const grand = slots.reduce((a, s) => a + s.cost, 0);
  const W = 1000, H = 150, bw = W / slots.length;
  let bars = '', cum = 0;
  const pts = [];
  slots.forEach((s, i) => {
    const h = Math.round((s.cost / maxC) * (H - 24));
    const x = i * bw, y = H - 16 - h;
    bars += `<rect x="${x.toFixed(1)}" y="${y}" width="${Math.max(1, bw - 1).toFixed(1)}" height="${h}"
      fill="${s.cost > 0 ? '#d29922' : '#1b2431'}"><title>${s.t} · ${money(s.cost)} · ${s.reqs} reqs</title></rect>`;
    cum += s.cost;
    if (grand > 0) {
      pts.push(`${(x + bw / 2).toFixed(1)},${(H - 16 - (cum / grand) * (H - 24)).toFixed(1)}`);
    }
  });
  const line = grand > 0
    ? `<polyline fill="none" stroke="#39d2c0" stroke-width="1.6" points="${pts.join(' ')}"/>`
    : '';
  const axis = `<text x="2" y="${H - 3}" fill="#8b949e" font-size="10">${slots[0].t}</text>
    <text x="${W - 2}" y="${H - 3}" text-anchor="end" fill="#8b949e" font-size="10">${slots[slots.length - 1].t}</text>`;
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:150px;display:block">${bars}${line}${axis}</svg>`;
  const total = slots.reduce((a, s) => a + s.reqs, 0);
  $('#chart-meta').textContent = `peak ${money(maxC)}/min · ${total} reqs in window · bars = per minute, line = cumulative`;
}

function renderTokenChart(d) {
  const el = $('#token-chart');
  const meta = $('#tok-chart-meta');
  const slots = minuteSlots(d.timeline || [], 120).filter(s => s.tok);
  if (!slots.length) {
    el.innerHTML = '<div class="muted">no token data in the last 2 hours yet</div>';
    meta.textContent = '';
    return;
  }
  const totalOf = s => s.in + s.out;
  const maxT = Math.max(...slots.map(totalOf), 1);
  const grand = slots.reduce((a, s) => a + totalOf(s), 0);
  const W = 1000, H = 150, bw = W / slots.length;
  let bars = '', cum = 0;
  const pts = [];
  slots.forEach((s, i) => {
    const total = totalOf(s);
    const x = i * bw;
    const hIn = Math.round((s.in / maxT) * (H - 24));
    const hOut = Math.round((s.out / maxT) * (H - 24));
    const yOut = H - 16 - hOut;
    const yIn = yOut + hOut;
    const w = Math.max(1, bw - 1).toFixed(1);
    bars += `<rect x="${x.toFixed(1)}" y="${yIn}" width="${w}" height="${hIn}" fill="#58a6ff"><title>${s.t} · in ${s.in} tok</title></rect>`;
    bars += `<rect x="${x.toFixed(1)}" y="${yOut}" width="${w}" height="${hOut}" fill="#3fb950"><title>${s.t} · out ${s.out} tok</title></rect>`;
    cum += total;
    if (grand > 0) {
      pts.push(`${(x + bw / 2).toFixed(1)},${(H - 16 - (cum / grand) * (H - 24)).toFixed(1)}`);
    }
  });
  const line = grand > 0
    ? `<polyline fill="none" stroke="#39d2c0" stroke-width="1.6" points="${pts.join(' ')}"/>`
    : '';
  const axis = `<text x="2" y="${H - 3}" fill="#8b949e" font-size="10">${slots[0].t}</text>
    <text x="${W - 2}" y="${H - 3}" text-anchor="end" fill="#8b949e" font-size="10">${slots[slots.length - 1].t}</text>`;
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:150px;display:block">${bars}${line}${axis}</svg>`;
  const inTok = slots.reduce((a, s) => a + s.in, 0);
  const outTok = slots.reduce((a, s) => a + s.out, 0);
  meta.textContent = `peak ${tok(maxT)} tok/min · ${tok(grand)} tok in window (${tok(inTok)} in · ${tok(outTok)} out) · bars = per minute, line = cumulative`;
}

function renderTokenDaily(d) {
  const el = $('#token-daily');
  const meta = $('#tok-daily-meta');
  const days = (d.tokens_daily || []).slice(-14);
  if (!days.length) {
    el.innerHTML = '<div class="muted">no token history yet</div>';
    meta.textContent = '';
    return;
  }
  const maxT = Math.max(...days.map(x => (x.in || 0) + (x.out || 0)), 1);
  const today = new Date().toISOString().slice(0, 10);
  el.innerHTML = days.map(day => {
    const t = (day.in || 0) + (day.out || 0);
    const wIn = (day.in || 0) / maxT * 100;
    const wOut = (day.out || 0) / maxT * 100;
    const label = day.date.slice(5);
    const cls = day.date === today ? 'day-row today' : 'day-row';
    return `<div class="${cls}" title="${esc(day.date)} · ${day.reqs || 0} reqs · ${money(day.cost || 0)}">
      <span class="lbl">${esc(label)}</span>
      <span class="stack"><i class="in" style="width:${wIn.toFixed(2)}%"></i><i class="out" style="width:${wOut.toFixed(2)}%"></i></span>
      <span class="val">${tok(t)} tok</span>
    </div>`;
  }).join('');
  const total = days.reduce((a, x) => a + (x.in || 0) + (x.out || 0), 0);
  meta.textContent = `last ${days.length} days · ${tok(total)} tok total`;
}

function sessionTitle(d, id) {
  const hit = (d.sessions || []).find(s => (s.session || '(unknown)') === id);
  return (hit && hit.title) || null;
}

function renderSessions(d) {
  const entries = d.sessions || [];
  const body = $('#sessions');
  if (!entries.length) { body.innerHTML = '<tr><td colspan="7" class="muted">no requests yet today</td></tr>'; return; }
  body.innerHTML = entries.map(s => {
    const kinds = Object.entries(s.kinds || {}).map(([k, n]) => `${k}:${n}`).join(' ');
    const active = sessionFilter && sessionFilter === (s.session || '(unknown)');
    const label = s.title || shortSession(s.session);
    return `<tr class="srow${active ? ' sel' : ''}" data-session="${esc(s.session || '(unknown)')}">
      <td class="model" title="${esc(s.session || '')}${s.title ? ' · id' : ''}">${esc(label)}</td>
      <td>${s.reqs || 0}</td>
      <td class="muted">${esc(kinds)}</td>
      <td class="model" title="${esc(s.last_model || '')}">${esc(s.last_model || '—')}</td>
      <td>${tok((s.in || 0) + (s.out || 0))}</td>
      <td class="${s.cost > 0 ? 'warn' : ''}">${money(s.cost)}</td>
      <td class="muted">${s.last_ts ? clock(s.last_ts) : '—'}</td>
    </tr>`;
  }).join('');
  body.querySelectorAll('.srow').forEach(tr => {
    tr.onclick = () => {
      const key = tr.dataset.session;
      sessionFilter = sessionFilter === key ? null : key;
      if (lastData) render(lastData);
    };
  });
}

function renderRecent(d) {
  const all = d.recent || [];
  const rows = all.filter(r => !sessionFilter || (r.session || '(unknown)') === sessionFilter);
  const note = $('#recent-filter');
  const filterLabel = sessionFilter ? (sessionTitle(d, sessionFilter) || shortSession(sessionFilter)) : null;
  note.innerHTML = sessionFilter
    ? `filtered: ${esc(filterLabel)} · <a href="#" id="clear-filter" style="color:inherit">clear</a>`
    : '';
  const cf = $('#clear-filter');
  if (cf) cf.onclick = e => { e.preventDefault(); sessionFilter = null; if (lastData) render(lastData); };
  const html = rows.map(r => {
    const tried = r.tried || [];
    const model = r.chosen || (tried.length ? tried[tried.length - 1].id : '—');
    const usage = r.usage || {};
    const est = usage.estimated ? ' <span class="muted">est</span>' : '';
    const failovers = tried.filter(t => t.status && t.status !== 'ok').length;
    const status = r.error
      ? `<span class="err">error</span>`
      : failovers > 0 ? `<span class="warn">↻${failovers}</span>` : `<span class="ok">ok</span>`;
    const kind = r.kind || 'primary';
    const preset = r.preset || 'direct';
    return `<tr>
      <td class="muted">${clock(r.ts || 0)}</td>
      <td class="muted" title="${esc(r.session || '')}">${esc(sessionTitle(d, r.session || '(unknown)') || shortSession(r.session))}</td>
      <td><span class="badge b-${esc(kind)}">${esc(kind)}</span></td>
      <td><span class="badge b-${esc(preset)}">${esc(preset)}</span></td>
      <td class="model" title="${esc(model)}">${esc(model)}</td>
      <td>${tok((usage.in || 0) + (usage.out || 0))}${est}</td>
      <td class="${r.cost_usd > 0 ? 'warn' : ''}">${money(r.cost_usd)}</td>
      <td>${r.latency_ms != null ? r.latency_ms + ' ms' : '—'}</td>
      <td>${status}</td>
    </tr>`;
  }).join('');
  $('#recent').innerHTML = html
    || `<tr><td colspan="9" class="muted">${all.length ? 'no requests for this session in the tail' : 'no requests yet'}</td></tr>`;
}

function render(d) {
  lastData = d;
  const t = d.today || {};
  $('#today-cost').textContent = money(t.cost);
  $('#today-meta').textContent = (t.reqs || 0) + ' requests';
  $('#today-reqs').textContent = String(t.reqs || 0);
  $('#reqs-meta').textContent = (d.uptime_s != null ? 'up ' + Math.floor(d.uptime_s / 60) + 'm' : '');
  $('#today-tokens').textContent = tok((t.in || 0) + (t.out || 0));
  $('#tok-meta').textContent = tok(t.in || 0) + ' in · ' + tok(t.out || 0) + ' out';
  const all = d.all_time || {};
  $('#all-cost').textContent = money(all.cost);
  $('#all-meta').textContent = d.tracking && d.tracking.since ? 'PostgreSQL · since ' + d.tracking.since : 'lifetime JSON totals';
  $('#all-reqs').textContent = String(all.reqs || 0);
  $('#all-reqs-meta').textContent = d.tracking && d.tracking.enabled ? 'durable usage events' : 'database not configured';
  $('#all-tokens').textContent = tok((all.in || 0) + (all.out || 0));
  $('#all-tokens-meta').textContent = tok(all.in || 0) + ' in · ' + tok(all.out || 0) + ' out';
  const disc = d.discovery || {};
  $('#models-count').textContent = disc.models != null ? disc.models : '—';
  $('#models-meta').textContent = disc.fetched_at ? 'discovery ' + String(disc.fetched_at).slice(0, 16).replace('T', ' ') : 'no discovery yet';
  renderProviders(d);
  renderChart(d);
  renderTokenChart(d);
  renderTokenDaily(d);
  renderPresets(d);
  renderModels(d);
  renderSessions(d);
  renderRecent(d);
  const cools = Object.keys(d.cooldowns || {}).length;
  const alerts = [];
  if (cools) alerts.push(`<span class="warn">${cools} model(s) cooling down</span>`);
  if (d.ranks && !d.ranks.fetched_at) alerts.push('<span class="warn">ranks not refreshed</span>');
  $('#alerts').innerHTML = alerts.join(' · ');
  document.title = money(t.cost) + ' · llm-auto-router';
}

function online(on) {
  $('#dot').classList.toggle('on', on);
  if (!on) $('#updated').textContent = 'gateway unreachable';
}

async function tick() {
  if (paused) return;
  try {
    const headers = {};
    if (apiToken) headers['Authorization'] = 'Bearer ' + apiToken;
    const r = await fetch('/v1/spend', {headers});
    if (r.status === 401) {
      apiToken = '';
      sessionStorage.removeItem('dashboard.apiToken');
      applyToken();
      throw new Error('unauthorized');
    }
    if (!r.ok) throw new Error(r.status);
    render(await r.json());
    online(true);
    $('#updated').textContent = 'updated ' + new Date().toLocaleTimeString([], {hour12: false});
  } catch (e) { online(false); }
}

$('#pause').onclick = () => {
  paused = !paused;
  $('#pause').textContent = paused ? 'resume' : 'pause';
  $('#updated').textContent = paused ? 'paused' : 'resuming…';
  if (!paused) tick();
};

$('#token-save').onclick = () => {
  const input = $('#api-token');
  apiToken = (input.value || '').trim();
  if (apiToken) {
    sessionStorage.setItem('dashboard.apiToken', apiToken);
    input.value = '';
    applyToken();
    tick();
  }
};

tick();
setInterval(tick, 2000);
applyToken();
