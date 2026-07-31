/* CricPulse front end.
 *
 * The page never polls. One EventSource; the server pushes a snapshot on
 * connect and one event per real change. Rendering is incremental — an update
 * replaces a single match row, so a score can change without the list
 * rebuilding, flickering, or losing your scroll position.
 *
 * Matches are grouped by series rather than shown as a flat grid, because the
 * board routinely holds 250+ of them and a grid makes finding one impossible.
 */

const state = {
  matches: new Map(),
  version: 0,
  filters: { status: 'all', level: 'all', q: '', series: null },
  openId: null,
  openTab: 'overview',
  detail: null,
  lastEventAt: 0,
  source: null,
  retry: 0,
  coverage: null,
  health: null,
};

const $ = (s) => document.querySelector(s);
const list = $('#match-list');

/* ─────────────────────────────── helpers ─────────────────────────────── */
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const pct = (n) => (n == null) ? '—' : `${Number(n).toFixed(1)}%`;
const cls = (v) => String(v || 'none').toLowerCase().replace(/[^a-z]/g, '');
const isLive = (m) => m.status === 'live' || m.status === 'innings break';
const isDone = (m) => m.status === 'completed' || m.status === 'abandoned';

function confBadge(l) { return l ? `<span class="conf ${cls(l)}">${esc(l)}</span>` : ''; }

function ago(ms) {
  if (ms == null) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms / 60000)}m`;
}

function initials(name) {
  const words = String(name || '').replace(/[^A-Za-z ]/g, '').split(/\s+/).filter(Boolean);
  if (!words.length) return '??';
  if (words.length === 1) return words[0].slice(0, 3).toUpperCase();
  return words.slice(0, 3).map((w) => w[0]).join('').toUpperCase();
}

function startLabel(m) {
  if (!m.start_time) return '';
  const d = new Date(m.start_time);
  if (isNaN(d)) return '';
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  return sameDay ? `Today ${time}` : d.toLocaleDateString([], { day: 'numeric', month: 'short' }) + ` ${time}`;
}

/* ─────────────────────────────── filtering ───────────────────────────── */
function visible() {
  const { status, level, q, series } = state.filters;
  const needle = q.trim().toLowerCase();
  const out = [];
  for (const m of state.matches.values()) {
    if (status === 'live' && !isLive(m)) continue;
    if (status === 'upcoming' && m.status !== 'upcoming') continue;
    if (status === 'completed' && !isDone(m)) continue;
    if (level !== 'all' && m.level !== level) continue;
    if (series && m.competition !== series) continue;
    if (needle) {
      const hay = `${m.team1} ${m.team2} ${m.competition} ${m.venue}`.toLowerCase();
      if (!hay.includes(needle)) continue;
    }
    out.push(m);
  }
  const rank = (m) => isLive(m) ? 0 : (m.status === 'upcoming' ? 1 : 2);
  out.sort((a, b) => rank(a) - rank(b) ||
    String(a.start_time).localeCompare(String(b.start_time)));
  return out;
}

/* ───────────────────────────── match row ─────────────────────────────── */
function sideRow(m, team, short) {
  const innings = (m.scorecard || []).filter((i) => i.team === team);
  const batting = m.state && m.state.batting_team === team;
  const score = innings.length
    ? innings.map((i) => `${i.runs}/${i.wickets}<span class="ov">${i.overs ? `(${i.overs})` : ''}</span>`).join(' &amp; ')
    : '—';
  return `<div class="side ${batting ? 'batting' : ''}">
      <span class="side-flag">${esc(short || initials(team))}</span>
      <span class="side-name">${esc(team)}</span>
      <span class="side-score ${innings.length ? '' : 'none'}">${score}</span>
    </div>`;
}

function wpStrip(m) {
  const wp = m.win_probability;
  if (!wp || isDone(m)) return '';
  const a = Number(wp[m.team1] ?? 0), b = Number(wp[m.team2] ?? 0);
  const draw = Number(m.draw_probability ?? 0);
  if (!a && !b) return '';
  const label = m.win_phase === 'in-play' ? 'Win probability' : 'Pre-match projection';
  return `<div class="wp">
      <div class="wp-bar">
        <i class="a" style="width:${a}%"></i>
        ${draw ? `<i class="d" style="width:${draw}%"></i>` : ''}
        <i class="b" style="width:${b}%"></i>
      </div>
      <div class="wp-labels">
        <span><b>${pct(a)}</b> ${esc(m.team1_short || initials(m.team1))}</span>
        <span>${esc(label)}${draw ? ` · draw ${pct(draw)}` : ''}</span>
        <span>${esc(m.team2_short || initials(m.team2))} <b>${pct(b)}</b></span>
      </div>
    </div>`;
}

function matchHTML(m) {
  const pill = isLive(m) ? '<span class="pill live">Live</span>'
    : m.status === 'upcoming' ? '<span class="pill upcoming">Upcoming</span>'
    : m.status === 'abandoned' ? '<span class="pill done">Abandoned</span>'
    : '<span class="pill done">Result</span>';

  const tags = [];
  if (m.toss) tags.push(`<span class="tag">🪙 ${esc(m.toss.winner)} chose ${esc(m.toss.decision)}</span>`);
  else if (m.predicted_decision) tags.push(`<span class="tag pred">🎯 likely ${esc(m.predicted_decision)} first</span>`);
  if (m.weather_brief && m.weather_brief.condition) {
    const rain = m.weather_brief.rain_pct;
    const wet = rain != null && rain >= 50;
    tags.push(`<span class="tag ${wet ? 'warn' : ''}">${wet ? '🌧' : '🌤'} ${esc(m.weather_brief.condition)}${
      m.weather_brief.temp_c != null ? ` ${Math.round(m.weather_brief.temp_c)}°` : ''}</span>`);
  }
  if (m.source_count > 1 && !m.sources_agree) {
    tags.push(`<span class="tag warn" title="${esc(m.disagreement_note || '')}">⚠ feeds disagree</span>`);
  }

  const dots = (m.recent_balls || []).slice(0, 6).reverse().map((b) => {
    const k = b === 'W' ? 'wkt' : b === '4' ? 'four' : b === '6' ? 'six' : '';
    return `<span class="bl ${k}">${esc(b)}</span>`;
  }).join('');

  return `<article class="match" data-id="${esc(m.id)}" tabindex="0">
      <div class="match-top">
        ${pill}
        <span class="pill fmt">${esc(m.format || '')}</span>
        <span class="match-meta">${esc(m.venue || '')}</span>
        <span>${esc(startLabel(m))}</span>
      </div>
      ${sideRow(m, m.team1, m.team1_short)}
      ${sideRow(m, m.team2, m.team2_short)}
      <p class="match-status ${isDone(m) ? 'result' : ''}">${esc(m.status_text || '')}</p>
      ${wpStrip(m)}
      ${(tags.length || dots) ? `<div class="match-foot">${tags.join('')}${dots ? `<span class="balls">${dots}</span>` : ''}</div>` : ''}
    </article>`;
}

/* ─────────────────────────────── rendering ───────────────────────────── */
function render() {
  const items = visible();
  $('#section-title').textContent = {
    all: 'Live & Upcoming Matches', live: 'Live Matches',
    upcoming: 'Upcoming Matches', completed: 'Recent Results',
  }[state.filters.status] || 'Matches';
  $('#section-meta').textContent = items.length
    ? `${items.length} of ${state.matches.size}` : '';

  if (!items.length) {
    list.innerHTML = state.matches.size ? emptyFiltered() : emptyBoard();
    renderRail();
    return;
  }

  // Group by series. Live matches float to the top within their group, and
  // groups are ordered by whether anything in them is live.
  const groups = new Map();
  for (const m of items) {
    const key = m.competition || 'Other';
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(m);
  }
  const ordered = [...groups.entries()].sort((a, b) => {
    const liveA = a[1].some(isLive) ? 0 : 1;
    const liveB = b[1].some(isLive) ? 0 : 1;
    return liveA - liveB || a[0].localeCompare(b[0]);
  });

  list.innerHTML = ordered.map(([series, ms]) => `
    <section class="series-group">
      <div class="series-title">
        <span>${esc(series)}</span>
        <span class="badge-lvl">${esc(ms[0].level || '')}</span>
      </div>
      ${ms.map(matchHTML).join('')}
    </section>`).join('');
  renderRail();
}

function renderOne(m) {
  const el = list.querySelector(`[data-id="${CSS.escape(m.id)}"]`);
  if (!el) { render(); return; }
  const holder = document.createElement('div');
  holder.innerHTML = matchHTML(m);
  const fresh = holder.firstElementChild;
  el.replaceWith(fresh);
  fresh.classList.add('updated');
  setTimeout(() => fresh.classList.remove('updated'), 1000);
}

function emptyFiltered() {
  return `<div class="empty">${state.matches.size} matches tracked, but none match these filters.</div>`;
}

function emptyBoard() {
  const c = state.coverage || {};
  const fix = c.fix || c.optional_upgrade || {};
  return `<div class="empty setup">
      <h2>No cricket on right now</h2>
      <p>${esc(c.why_empty || 'No covered competition has a match in progress or scheduled soon.')}</p>
      <p class="ok">✓ The feed is connected — this is an empty schedule, not an error.</p>
      ${c.limitation ? `<p>${esc(c.limitation)}</p>
        <ul>${Object.values(fix).filter((v) => typeof v === 'string').map((v) => `<li>${esc(v)}</li>`).join('')}</ul>` : ''}
    </div>`;
}

/* series rail */
function renderRail() {
  const counts = new Map();
  for (const m of state.matches.values()) {
    if (state.filters.level !== 'all' && m.level !== state.filters.level) continue;
    const k = m.competition || 'Other';
    counts.set(k, (counts.get(k) || 0) + 1);
  }
  const rows = [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  $('#rail-list').innerHTML = rows.map(([name, n]) => `
    <button class="rail-item ${state.filters.series === name ? 'active' : ''}" data-series="${esc(name)}">
      <span>${esc(name)}</span><b>${n}</b>
    </button>`).join('') || '<div style="padding:11px;color:var(--text-faint);font-size:12px">No series yet</div>';
  $('#rail-clear').hidden = !state.filters.series;

  const live = [...state.matches.values()].filter(isLive).length;
  const badge = $('#live-count');
  badge.textContent = live;
  badge.classList.toggle('zero', live === 0);
}

function renderSideRails() {
  const h = state.health;
  const store = (h && h.store) || {};
  const budgets = (h && h.provider_budgets) || [];
  $('#feed-status').innerHTML = `
    <div class="stat-row"><span>Matches</span><b>${store.tracked_matches ?? '—'}</b></div>
    <div class="stat-row"><span>Last update</span><b>${ago(store.age_of_freshest_update_ms)}</b></div>
    <div class="stat-row"><span>Deduped</span><b>${store.updates_skipped_identical ?? 0}</b></div>
    ${budgets.map((b) => `<div class="stat-row">
        <span>${esc(b.provider)}</span>
        <b class="${b.throttled ? 'bad' : 'ok'}">${b.throttled ? 'throttled' : (b.metered ? `${b.used_month}/${b.per_month}` : 'unmetered')}</b>
      </div>`).join('')}`;

  const today = new Date().toDateString();
  const todays = [...state.matches.values()]
    .filter((m) => m.start_time && new Date(m.start_time).toDateString() === today)
    .sort((a, b) => String(a.start_time).localeCompare(String(b.start_time)))
    .slice(0, 8);
  $('#today-list').innerHTML = todays.length ? todays.map((m) => `
      <div class="mini-match">
        <div class="t">${esc(m.team1_short || initials(m.team1))} v ${esc(m.team2_short || initials(m.team2))}</div>
        <div class="s">${isLive(m) ? '● Live' : esc(startLabel(m))} · ${esc((m.competition || '').slice(0, 26))}</div>
      </div>`).join('')
    : '<div style="color:var(--text-faint);font-size:12px">Nothing scheduled today</div>';
}

setInterval(renderSideRails, 5000);

/* ────────────────────────────────── SSE ──────────────────────────────── */
function setConn(status, text) {
  $('#conn-dot').className = `dot ${status}`;
  $('#conn-label').textContent = text;
}

function connect() {
  if (state.source) state.source.close();
  setConn('connecting', 'connecting');
  const es = new EventSource(`/api/stream${state.version ? `?since=${state.version}` : ''}`);
  state.source = es;

  es.addEventListener('snapshot', (ev) => {
    const d = JSON.parse(ev.data);
    state.version = d.version;
    state.matches.clear();
    d.matches.forEach((m) => state.matches.set(m.id, m));
    state.lastEventAt = Date.now();
    state.retry = 0;
    setConn('live', 'live');
    render(); renderSideRails();
  });

  es.addEventListener('update', (ev) => {
    const d = JSON.parse(ev.data);
    const m = d.match;
    const wasShown = state.matches.has(m.id) && visible().some((x) => x.id === m.id);
    state.matches.set(m.id, m);
    state.version = d.version;
    state.lastEventAt = Date.now();
    const nowShown = visible().some((x) => x.id === m.id);
    if (wasShown && nowShown) renderOne(m); else render();
    if (state.openId === m.id && state.detail) {
      Object.assign(state.detail, m);
      renderDrawerHead(); renderDrawerBody();
    }
  });

  es.addEventListener('detail', (ev) => {
    const d = JSON.parse(ev.data);
    state.version = d.version;
    state.lastEventAt = Date.now();
    if (state.detail && state.openId === d.match_id) {
      state.detail.detail = d.detail;
      if (d.detail && d.detail.toss && !state.detail.toss) state.detail.toss = d.detail.toss;
      renderDrawerBody();
    }
  });

  es.addEventListener('removed', (ev) => {
    const { match_id } = JSON.parse(ev.data);
    state.matches.delete(match_id);
    if (state.openId === match_id) closeDrawer();
    render();
  });

  es.onerror = () => {
    setConn('down', 'reconnecting');
    es.close();
    state.retry = Math.min(state.retry + 1, 6);
    setTimeout(connect, Math.min(500 * 2 ** state.retry, 15000));
  };
}

/* ───────────────────────────────── drawer ────────────────────────────── */
const backdrop = $('#drawer-backdrop');
let focusTimer = null;

async function openDrawer(id) {
  state.openId = id;
  state.openTab = 'overview';
  backdrop.classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  document.querySelectorAll('.dtab').forEach((t) => t.classList.toggle('active', t.dataset.tab === 'overview'));
  $('#drawer-body').innerHTML = '<div class="empty">Loading…</div>';
  const cached = state.matches.get(id);
  if (cached) { state.detail = { ...cached }; renderDrawerHead(); }
  await loadDetail(id);
}

function closeDrawer() {
  clearInterval(focusTimer);
  state.openId = null; state.detail = null;
  backdrop.classList.add('hidden');
  document.body.style.overflow = '';
}

// The server treats a detail request as "someone is watching", which is what
// makes the engine deep-poll this match. Re-ping so a long look keeps it fresh.
function keepFocus(id) {
  clearInterval(focusTimer);
  focusTimer = setInterval(() => {
    if (state.openId !== id) { clearInterval(focusTimer); return; }
    fetch(`/api/match/${encodeURIComponent(id)}/predictions`).catch(() => {});
  }, 30000);
}

async function loadDetail(id) {
  try {
    const r = await fetch(`/api/match/${encodeURIComponent(id)}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    state.detail = await r.json();
  } catch (e) { state.detail = { error: String(e) }; }
  renderDrawerHead(); renderDrawerBody(); keepFocus(id);
}

function renderDrawerHead() {
  const d = state.detail || {};
  $('#drawer-head').innerHTML = `
    <h2>${esc(d.team1 || '')} vs ${esc(d.team2 || '')}</h2>
    <p class="sub">${esc(d.competition || '')} · ${esc(d.format || '')} · ${esc(d.venue || '')}</p>
    <p class="st">${esc(d.status_text || '')}</p>`;
}

function renderDrawerBody() {
  const d = state.detail;
  const body = $('#drawer-body');
  if (!d) return;
  if (d.error) { body.innerHTML = `<div class="empty">Could not load: ${esc(d.error)}</div>`; return; }
  const tabs = {
    overview: tabOverview, commentary: tabCommentary, scorecard: tabScorecard,
    squads: tabSquads, toss: tabToss, conditions: tabConditions,
    winner: tabWinner, info: tabInfo,
  };
  body.innerHTML = (tabs[state.openTab] || tabOverview)(d);
}

function kv(label, value, mono) {
  if (value == null || value === '') return '';
  return `<div class="kv"><span>${esc(label)}</span><b class="${mono ? 'mono' : ''}">${value}</b></div>`;
}

function lagBadge(sec) {
  if (sec == null) return '';
  const c = sec <= 15 ? 'high' : sec <= 45 ? 'medium' : 'low';
  return `<span class="conf ${c}" title="How stale the newest delivery was when the feed published it. This app adds ~6ms.">feed lag ${sec < 90 ? Math.round(sec) + 's' : Math.round(sec / 60) + 'm'}</span>`;
}

/* ─── tabs ─── */
function tabOverview(d) {
  const w = d.win_prediction || {}, p = w.probability || {};
  const h = (d.history || {}), h2h = h.head_to_head || {}, vp = h.venue_profile || {};
  const a = Number(p[d.team1] ?? 0), b = Number(p[d.team2] ?? 0);
  const sc = (d.scorecard || []).map((i) =>
    `<div class="kv"><span>${esc(i.team)} (inns ${i.innings})</span><b class="mono">${i.runs}/${i.wickets} (${i.overs} ov)</b></div>`
  ).join('') || '<div class="note">No innings played yet.</div>';

  return `
    ${(a || b) ? `<div class="split">
      <div><div class="pct ${a >= b ? 'lead' : ''}">${pct(a)}</div><div class="who">${esc(d.team1)}</div></div>
      ${w.draw_probability ? `<div><div class="pct">${pct(w.draw_probability)}</div><div class="who">Draw</div></div>` : ''}
      <div><div class="pct ${b > a ? 'lead' : ''}">${pct(b)}</div><div class="who">${esc(d.team2)}</div></div>
    </div>` : ''}
    ${(d.detail && d.detail.source_lag_s != null)
      ? `<div class="card"><h3>Feed freshness ${lagBadge(d.detail.source_lag_s)}</h3>
          <div class="note">Newest delivery was ${Math.round(d.detail.source_lag_s)}s old when published. Everything after — fetch, models, push — costs single-digit milliseconds.</div></div>` : ''}
    <div class="card"><h3>Score</h3>${sc}</div>
    <div class="card"><h3>Head to head</h3>
      ${h2h.played ? `${kv('Played', h2h.played, true)}
        ${kv(`${d.team1} wins`, `${h2h.wins[d.team1]} (${pct(h2h.win_pct[d.team1])})`, true)}
        ${kv(`${d.team2} wins`, `${h2h.wins[d.team2]} (${pct(h2h.win_pct[d.team2])})`, true)}`
        : `<div class="note">${esc(h2h.note || 'No head-to-head data.')}</div>`}
    </div>
    <div class="card"><h3>Ground</h3>
      ${kv('Venue', esc(vp.venue || d.venue))}
      ${kv('Pitch', esc(vp.pitch || '—'))}
      ${kv('Par score', vp.par_score, true)}
      ${kv('Bat-first win rate', pct(vp.bat_first_win_pct), true)}
      <div class="note">${esc(vp.source || '')}</div>
    </div>`;
}

function awaiting(what) {
  return `<div class="card"><h3>${esc(what)}</h3>
    <div class="note">Loading… deep detail is only fetched for matches you have open,
    so it arrives a moment after you click rather than being pulled for all 250+ matches.</div></div>`;
}

function tabCommentary(d) {
  const c = (d.detail || {}).commentary;
  if (!c || !(c.balls || []).length) return awaiting('Commentary');
  const rows = c.balls.map((b) => {
    const k = b.wicket ? 'wkt' : b.outcome === '4' ? 'four' : b.outcome === '6' ? 'six' : '';
    const agoS = b.recorded_at ? `${Math.max(0, Math.round(Date.now() / 1000 - b.recorded_at))}s ago` : '';
    return `<div class="ballrow">
        <span class="bl ${k}">${esc(b.outcome)}</span>
        <div class="ballmain"><b>${esc(String(b.over ?? ''))}</b>${esc(b.text || '')}
          <div class="ballmeta">${esc(b.innings_text || '')}${agoS ? ` · ${agoS}` : ''}</div></div>
      </div>`;
  }).join('');
  return `<div class="card"><h3>Ball by ball ${lagBadge(c.source_lag_s)}</h3>${rows}
    <div class="note">${c.total_balls_recorded} deliveries recorded. Newest first.</div></div>`;
}

function tabScorecard(d) {
  const det = d.detail;
  if (!det || !(det.scorecard || []).length) return awaiting('Scorecard');
  return det.scorecard.map((c) => `
    <div class="card">
      <div class="innings-head">
        <h3>Innings ${c.innings} · ${esc(c.batting_team || '')}</h3>
        <span class="innings-total">${esc(c.runs ?? '')} <em>${esc(c.total ?? '')}</em></span>
      </div>
      <table class="tbl">
        <tr><th>Batter</th><th class="num">R</th><th class="num">B</th><th class="num">4s</th><th class="num">6s</th><th class="num">SR</th></tr>
        ${c.batters.map((b) => `<tr>
            <td><b>${esc(b.short_name || b.name)}</b>${b.captain ? ' <span class="cap">(c)</span>' : ''}
              <div class="dismissal">${esc(b.dismissal || '')}</div></td>
            <td class="num mono"><b>${b.runs}</b></td><td class="num mono">${b.balls}</td>
            <td class="num mono">${b.fours}</td><td class="num mono">${b.sixes}</td>
            <td class="num mono">${esc(b.strike_rate ?? '—')}</td>
          </tr>`).join('') || '<tr><td colspan="6">Yet to bat.</td></tr>'}
      </table>
      ${c.extras ? `<div class="extras">Extras ${esc(c.extras)}</div>` : ''}
      <h3 style="margin:15px 0 8px">Bowling · ${esc(c.bowling_team || '')}</h3>
      <table class="tbl">
        <tr><th>Bowler</th><th class="num">O</th><th class="num">M</th><th class="num">R</th><th class="num">W</th><th class="num">Econ</th></tr>
        ${c.bowlers.map((b) => `<tr>
            <td><b>${esc(b.short_name || b.name)}</b></td>
            <td class="num mono">${esc(b.overs)}</td><td class="num mono">${b.maidens}</td>
            <td class="num mono">${b.runs}</td><td class="num mono"><b>${b.wickets}</b></td>
            <td class="num mono">${esc(b.economy ?? '—')}</td>
          </tr>`).join('') || '<tr><td colspan="6">No bowling recorded.</td></tr>'}
      </table>
      ${(c.partnerships || []).length ? `<details class="more"><summary>Partnerships (${c.partnerships.length})</summary>
        <table class="tbl"><tr><th>Wkt</th><th class="num">Runs</th><th class="num">Ov</th><th>Batters</th></tr>
        ${c.partnerships.map((p) => `<tr><td class="mono">${esc(p.wicket ?? '')}</td>
          <td class="num mono">${esc(p.runs ?? '')}</td><td class="num mono">${esc(p.overs ?? '')}</td>
          <td>${esc([p.player1, p.player2].filter(Boolean).join(' & '))}</td></tr>`).join('')}
        </table></details>` : ''}
    </div>`).join('');
}

function tabSquads(d) {
  const det = d.detail;
  if (!det || !(det.squads || []).length) return awaiting('Squads');
  const row = (p) => `<div class="player"><div>
      <b>${esc(p.name)}</b>${p.captain ? ' <span class="cap">(c)</span>' : ''}
      <div class="player-meta">${esc([p.role, p.batting_style, p.bowling_style].filter(Boolean).join(' · '))}</div>
    </div></div>`;
  return det.squads.map((s) => {
    const xi = s.players.filter((p) => p.playing), bench = s.players.filter((p) => !p.playing);
    return `<div class="card"><h3>${esc(s.team)}${s.home_away ? ` · ${esc(s.home_away)}` : ''}</h3>
      ${xi.map(row).join('') || '<div class="note">XI not announced.</div>'}
      ${bench.length ? `<details class="more"><summary>Bench (${bench.length})</summary>${bench.map(row).join('')}</details>` : ''}
    </div>`;
  }).join('');
}

function tabToss(d) {
  const t = d.toss_prediction;
  if (!t) return '<div class="empty">No toss model output.</div>';
  const p = t.protocol || {}, bf = t.batting_first, dec = d.decision_prediction || {};
  const ctx = t.trend_context || {};
  const teamCard = (team) => {
    const c = ctx[team]; if (!c) return '';
    return `<div class="card"><h3>${esc(team)} — toss record</h3>
      ${kv('Toss win rate', pct(c.toss_win_pct_all_time), true)}
      ${kv('In dataset', c.tosses_in_dataset, true)}
      ${kv('Last 10', `<span class="mono">${esc(c.recent_10 || '—')}</span>`)}
      ${kv('Usually chooses', esc(c.usually_chooses || '—'))}</div>`;
  };

  return `
    ${t.resolved && t.actual
      ? `<div class="card"><h3>Toss result</h3>${kv('Won by', esc(t.actual.winner))}${kv('Chose to', esc(t.actual.decision))}</div>`
      : `<div class="split">
          <div><div class="pct">50.0%</div><div class="who">${esc(d.team1)}</div></div>
          <div><div class="pct">50.0%</div><div class="who">${esc(d.team2)}</div></div>
        </div>
        ${t.predicted_winner ? `<div class="card"><h3>Our pick</h3>
          ${kv('Toss winner', `<b style="color:var(--warn)">${esc(t.predicted_winner)}</b>`)}
          <div class="note warn">${esc(t.prediction_kind || '')}. ${esc(t.why_5050 || '')}</div></div>` : ''}`}

    <div class="card"><h3>Who tosses, who calls</h3>
      ${kv('Tosses the coin', esc(p.tosses_the_coin))}
      ${kv('Calls the coin', esc(p.calls_the_coin))}
      ${kv('Neutral venue', p.neutral_venue ? 'Yes' : 'No')}
      <div class="note">${esc(p.note || '')}<br><br>How we decided: ${esc(p.how_we_decided || '')}</div>
    </div>

    ${bf ? `<div class="card"><h3>Who bats first ${confBadge(bf.confidence)}</h3>
      <div class="split">
        <div><div class="pct ${(bf.probability_bats_first[d.team1] || 0) >= 50 ? 'lead' : ''}">${pct(bf.probability_bats_first[d.team1])}</div><div class="who">${esc(d.team1)}</div></div>
        <div><div class="pct ${(bf.probability_bats_first[d.team2] || 0) > 50 ? 'lead' : ''}">${pct(bf.probability_bats_first[d.team2])}</div><div class="who">${esc(d.team2)}</div></div>
      </div>
      ${kv('Toss winner will choose', `<b style="color:var(--purple)">${esc((bf.toss_winner_will_choose || '').toUpperCase())}</b> (${pct(bf.toss_winner_choice_probability)})`)}
      ${kv('Captains agree', pct(bf.captains_agree), true)}
      <div class="note">${esc(bf.why_this_is_predictable_when_the_toss_is_not || '')}</div>
    </div>` : ''}

    ${dec.factors ? factorCard(dec) : ''}
    ${teamCard(d.team1)}${teamCard(d.team2)}`;
}

function factorCard(dec) {
  const max = Math.max(0.1, ...dec.factors.map((f) => Math.abs(f.weight || 0)));
  return `<div class="card"><h3>Why ${esc(dec.predicted_choice || '')} first ${confBadge(dec.confidence)}</h3>
    ${dec.factors.map((f) => {
      const w = Number(f.weight || 0);
      return `<div class="factor">
        <div class="factor-head"><b>${esc(f.factor)}</b><em>${w >= 0 ? '+' : ''}${w.toFixed(3)} → ${esc(f.pushes || '')}</em></div>
        <div class="factor-detail">${esc(f.detail || '')}</div>
        ${f.explanation ? `<div class="factor-explain">${esc(f.explanation)}</div>` : ''}
        <div class="factor-bar"><i class="${w >= 0 ? 'pos' : 'neg'}" style="width:${(Math.abs(w) / max) * 50}%"></i></div>
      </div>`;
    }).join('')}
    <div class="note">Positive pushes toward bowling first, negative toward batting.<br><br>${esc(dec.basis || '')}</div>
  </div>`;
}

function tabConditions(d) {
  const wx = d.weather || {}, dec = d.decision_prediction || {};
  if (!wx.available) {
    return `<div class="card"><h3>Weather</h3><div class="note warn">${esc(wx.reason || 'Unavailable.')}</div></div>
      ${dec.factors ? factorCard(dec) : ''}`;
  }
  const s = wx.signals || {};
  const sig = (n, v, col) => `<div class="sig-row"><span class="name">${esc(n)}</span>
      <span class="track"><i style="width:${(v * 100).toFixed(0)}%;background:${col}"></i></span>
      <span class="val">${v.toFixed(2)}</span></div>`;
  return `
    <div class="card"><h3>Conditions at ${esc(wx.venue || d.venue)}</h3>
      <div class="wx-grid">
        <div class="wx-cell"><div class="v">${wx.temp_c ?? '—'}°</div><div class="l">Temp</div></div>
        <div class="wx-cell"><div class="v">${wx.humidity_pct ?? '—'}%</div><div class="l">Humidity</div></div>
        <div class="wx-cell"><div class="v">${wx.dew_point_c ?? '—'}°</div><div class="l">Dew pt</div></div>
        <div class="wx-cell"><div class="v">${wx.cloud_cover_pct ?? '—'}%</div><div class="l">Cloud</div></div>
        <div class="wx-cell"><div class="v">${wx.wind_kph ?? '—'}</div><div class="l">Wind kph</div></div>
        <div class="wx-cell"><div class="v">${wx.precip_probability_pct ?? '—'}%</div><div class="l">Rain</div></div>
      </div>
      <p class="sub" style="margin:11px 0 0;font-size:12px;color:var(--text-dim)">${esc(wx.condition || '')}</p>
      <div style="margin-top:9px">
        ${sig('Swing', s.swing_index ?? 0, 'var(--accent)')}
        ${sig('Dew', s.dew_index ?? 0, 'var(--live)')}
        ${sig('Rain risk', s.rain_risk ?? 0, 'var(--danger)')}
        ${sig('Spin assist', s.spin_assist ?? 0, 'var(--purple)')}
      </div>
      <div class="note">These four indices are what the bat/bowl model reads. Source: ${esc(wx.source || '')}</div>
    </div>
    ${dec.factors ? factorCard(dec) : ''}`;
}

function tabWinner(d) {
  const w = d.win_prediction;
  if (!w) return '<div class="empty">No win model output.</div>';
  const p = w.probability || {}, st = w.state || {};
  const a = Number(p[d.team1] ?? 0), b = Number(p[d.team2] ?? 0);
  return `
    <div class="split">
      <div><div class="pct ${a >= b ? 'lead' : ''}">${pct(a)}</div><div class="who">${esc(d.team1)}</div></div>
      ${w.draw_probability ? `<div><div class="pct">${pct(w.draw_probability)}</div><div class="who">Draw</div></div>` : ''}
      <div><div class="pct ${b > a ? 'lead' : ''}">${pct(b)}</div><div class="who">${esc(d.team2)}</div></div>
    </div>
    <div class="card"><h3>Model ${confBadge(w.confidence)}</h3>
      ${kv('Phase', esc(w.phase))}${kv('Favourite', esc(w.favourite))}
      ${w.summary ? `<div class="note">${esc(w.summary)}</div>` : ''}
    </div>
    ${Object.keys(st).length ? `<div class="card"><h3>Match state used</h3>
      ${kv('Day', st.day, true)}${kv('Innings', st.innings, true)}
      ${kv('Batting', esc(st.batting_team))}${kv('Lead', st.lead, true)}
      ${kv('Score', esc(st.score), true)}${kv('Overs', st.overs, true)}
      ${kv('Target', st.target, true)}${kv('Runs needed', st.runs_needed, true)}
      ${kv('Balls remaining', st.balls_remaining, true)}
      ${kv('Required RR', st.required_run_rate, true)}${kv('Current RR', st.current_run_rate, true)}
      ${kv('DLS resources left', st.resources_remaining_pct != null ? `${st.resources_remaining_pct}%` : null, true)}
      ${kv('Projected score', st.projected_score, true)}${kv('Venue par', st.venue_par, true)}
    </div>` : ''}
    ${(w.factors || []).length ? `<div class="card"><h3>Contributing factors</h3>
      ${w.factors.map((f) => `<div class="factor">
        <div class="factor-head"><b>${esc(f.factor)}</b><em>${(f.weight >= 0 ? '+' : '') + Number(f.weight).toFixed(3)} → ${esc(f.favours || '')}</em></div>
        <div class="factor-detail">${esc(f.detail || '')}${f.sample ? ` · ${esc(f.sample)}` : ''}</div>
      </div>`).join('')}</div>` : ''}
    <div class="note">${esc(w.basis || '')}</div>`;
}

function tabInfo(d) {
  const det = d.detail || {}, venue = det.venue || {}, sources = d.sources || {};
  return `
    <div class="card"><h3>Match</h3>
      ${kv('Competition', esc(d.competition))}${kv('Format', esc(d.format))}
      ${kv('Level', esc(d.level))}${kv('Start', esc(d.start_time))}
      ${d.toss ? kv('Toss', `${esc(d.toss.winner)} chose to ${esc(d.toss.decision)}`) : ''}
    </div>
    <div class="card"><h3>Venue</h3>
      ${kv('Ground', esc(venue.name || d.venue))}${kv('City', esc(venue.city))}
      ${kv('Country', esc(venue.country))}
      ${kv('Capacity', venue.capacity ? Number(venue.capacity).toLocaleString() : null, true)}
    </div>
    ${(det.officials || []).length ? `<div class="card"><h3>Officials</h3>
      ${det.officials.map((o) => `<div class="kv"><span>${esc(o.role || 'official')}</span><b>${esc(o.name)}</b></div>`).join('')}</div>` : ''}
    <div class="card"><h3>Feeds reporting this match</h3>
      <table class="tbl"><tr><th>Feed</th><th>Score</th><th>Freshness</th></tr>
      ${Object.entries(sources).map(([n, s]) => `<tr>
          <td>${esc(n)}${n === d.primary_source ? ' <span class="conf high">primary</span>' : ''}</td>
          <td class="mono">${esc(s.score || '')}</td>
          <td class="mono ${s.behind_by_balls > 0 ? 'bad' : 'ok'}">${s.behind_by_balls > 0 ? `${s.behind_by_balls} balls behind` : 'level'}</td>
        </tr>`).join('') || '<tr><td colspan="3">No source detail.</td></tr>'}
      </table>
      <div class="note">Freshness is measured in balls bowled, not clock time — feeds disagree
        about the clock, but more balls means genuinely more of the match seen.</div>
    </div>`;
}

/* ─────────────────────────────── events ──────────────────────────────── */
list.addEventListener('click', (e) => {
  const el = e.target.closest('.match');
  if (el) openDrawer(el.dataset.id);
});
list.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ' ') {
    const el = e.target.closest('.match');
    if (el) { e.preventDefault(); openDrawer(el.dataset.id); }
  }
});

$('#drawer-close').addEventListener('click', closeDrawer);
backdrop.addEventListener('click', (e) => { if (e.target === backdrop) closeDrawer(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDrawer(); });

$('#drawer-tabs').addEventListener('click', (e) => {
  const t = e.target.closest('.dtab'); if (!t) return;
  state.openTab = t.dataset.tab;
  document.querySelectorAll('.dtab').forEach((x) => x.classList.toggle('active', x === t));
  renderDrawerBody();
});

$('#status-filters').addEventListener('click', (e) => {
  const b = e.target.closest('.topnav-item'); if (!b) return;
  state.filters.status = b.dataset.status;
  document.querySelectorAll('.topnav-item').forEach((x) => x.classList.toggle('active', x === b));
  render();
});

$('#level-filters').addEventListener('click', (e) => {
  const b = e.target.closest('.chip'); if (!b) return;
  state.filters.level = b.dataset.level;
  state.filters.series = null;
  document.querySelectorAll('#level-filters .chip').forEach((x) => x.classList.toggle('active', x === b));
  render();
});

$('#rail-list').addEventListener('click', (e) => {
  const b = e.target.closest('.rail-item'); if (!b) return;
  state.filters.series = state.filters.series === b.dataset.series ? null : b.dataset.series;
  render();
});
$('#rail-clear').addEventListener('click', () => { state.filters.series = null; render(); });

let searchTimer;
$('#search').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { state.filters.q = e.target.value; render(); }, 140);
});

/* ─────────────────────────────── boot ────────────────────────────────── */
fetch('/api/matches').then((r) => r.json()).then((d) => {
  state.coverage = d.coverage || null;
  if (!state.matches.size) render();
}).catch(() => {});

function pollHealth() {
  fetch('/api/health').then((r) => r.json()).then((h) => {
    state.health = h; renderSideRails();
  }).catch(() => {});
}
pollHealth();
setInterval(pollHealth, 15000);

connect();
