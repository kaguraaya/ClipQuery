/* X 监控 · management UI (vanilla JS, no dependencies). All untrusted text
   is escaped through esc() before it reaches innerHTML. */
(() => {
'use strict';

// ---------- helpers ----------
const CSRF = document.querySelector('meta[name="csrf"]').content;
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const safeUrl = (u) => /^https:\/\//i.test(u || '') ? esc(u) : '#';
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const store = { get(k, d) { try { const v = localStorage.getItem('xm.' + k); return v == null ? d : JSON.parse(v); } catch { return d; } }, set(k, v) { try { localStorage.setItem('xm.' + k, JSON.stringify(v)); } catch {} } };

const I = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  play: '<path d="M7 4v16l13-8z"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  more: '<circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/>',
  edit: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
  trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v7h-7"/>',
  deep: '<path d="M12 3v14M6 11l6 6 6-6M5 21h14"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  bell: '<path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.9 1.9 0 0 0 3.4 0"/>',
  belloff: '<path d="M8.7 3A6 6 0 0 1 18 8c0 3 .7 5 1.5 6.5M17 17H3s3-2 3-9c0-.8.1-1.6.4-2.3M3 3l18 18"/><path d="M10.3 21a1.9 1.9 0 0 0 3.4 0"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
  hash: '<path d="M5 9h14M5 15h14M10 3 8 21M16 3l-2 18"/>',
  code: '<path d="m8 8-4 4 4 4M16 8l4 4-4 4"/>',
  combo: '<circle cx="9" cy="9" r="5"/><circle cx="15" cy="15" r="5"/>',
  check: '<path d="m5 12 5 5L20 7"/>',
  alert: '<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 2 18a2 2 0 0 0 1.7 3h16.6a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
  link: '<path d="M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1"/><path d="M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1-1"/>',
  send: '<path d="M22 2 11 13M22 2l-7 20-4-9-9-4z"/>',
  radar: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><path d="M12 12 18 6"/>',
  download: '<path d="M12 4v12M6 10l6 6 6-6M4 20h16"/>',
  db: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
  power: '<path d="M12 2v10M18.4 6.6a9 9 0 1 1-12.8 0"/>',
  filter: '<path d="M3 5h18l-7 9v6l-4-2v-4z"/>',
  image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="2"/><path d="m21 16-5-5L5 20"/>',
  key: '<circle cx="8" cy="15" r="4"/><path d="m10.8 12.2 9.2-9.2M17 6l3 3M15 8l2 2"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5z"/><path d="m3 13 9 5 9-5"/>',
};
const icon = (n, cls = '') => `<svg viewBox="0 0 24 24" class="${cls}">${I[n] || ''}</svg>`;

async function api(method, path, body) {
  const opt = { method, headers: { 'X-CSRF-Token': CSRF } };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  let res;
  try { res = await fetch(path, opt); } catch (e) { const err = new Error('无法连接到后台服务，请确认程序仍在运行'); err.network = true; throw err; }
  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('json') ? await res.json() : { error: await res.text() };
  if (!res.ok) { const err = new Error(data.error || ('HTTP ' + res.status)); err.status = res.status; err.data = data; throw err; }
  return data;
}

function toast(msg, kind = 'ok', ms = 3200) {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.innerHTML = (kind === 'bad' ? icon('alert') : icon('check')) + '<span>' + esc(msg) + '</span>';
  $('#toasts').appendChild(el);
  setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 220); }, ms);
}

const pad = (n) => String(n).padStart(2, '0');
const toDate = (t) => (t ? new Date(t) : null);
function fmtTime(t, withSec) {
  const d = toDate(t); if (!d || isNaN(d)) return '—';
  const now = new Date();
  const same = d.toDateString() === now.toDateString();
  const hm = pad(d.getHours()) + ':' + pad(d.getMinutes()) + (withSec ? ':' + pad(d.getSeconds()) : '');
  if (same) return hm;
  return (d.getFullYear() !== now.getFullYear() ? d.getFullYear() + '-' : '') + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + hm;
}
function fmtJST(t) { const d = toDate(t); if (!d) return ''; const j = new Date(d.getTime() + 9 * 3600e3); return pad(j.getUTCMonth() + 1) + '-' + pad(j.getUTCDate()) + ' ' + pad(j.getUTCHours()) + ':' + pad(j.getUTCMinutes()) + ' JST'; }
function rel(t) {
  const d = toDate(t); if (!d) return '—';
  const s = Math.round((Date.now() - d.getTime()) / 1000);
  if (s < -5) return until(t);
  if (s < 10) return '刚刚';
  if (s < 60) return s + ' 秒前';
  if (s < 3600) return Math.floor(s / 60) + ' 分钟前';
  if (s < 86400) return Math.floor(s / 3600) + ' 小时前';
  if (s < 86400 * 30) return Math.floor(s / 86400) + ' 天前';
  return fmtTime(t);
}
function until(t) {
  const s = Math.round((new Date(t).getTime() - Date.now()) / 1000);
  if (s <= 0) return '即将执行';
  if (s < 60) return s + ' 秒后';
  if (s < 3600) return Math.floor(s / 60) + ' 分 ' + pad(s % 60) + ' 秒后';
  return Math.floor(s / 3600) + ' 小时 ' + Math.floor((s % 3600) / 60) + ' 分后';
}
function fmtInterval(sec) {
  if (sec % 3600 === 0) return '每 ' + sec / 3600 + ' 小时';
  if (sec % 60 === 0) return '每 ' + sec / 60 + ' 分钟';
  return '每 ' + sec + ' 秒';
}
function fmtRange(t) {
  if (t.range_kind === 'all') return '不限发布时间';
  if (t.range_kind === 'relative') return '最近 ' + t.range_value + ({ m: ' 分钟', h: ' 小时', d: ' 天' }[t.range_unit] || '');
  const a = t.range_start ? fmtTime(t.range_start) : '…', b = t.range_end ? fmtTime(t.range_end) : '…';
  return a + ' ~ ' + b;
}
const HEALTH = { ok: '正常', degraded: '降级', failed: '失败', paused: '已暂停', pending: '等待首次执行', ended: '已结束', idle: '非生效时段', running: '检索中' };
const statusPill = (h) => `<span class="status ${esc(h)}">${esc(HEALTH[h] || h)}</span>`;

// ---------- global state ----------
const S = { boot: null, tasks: [], paused: false, health: null, route: 'tasks', filterTask: '', selected: new Set(), taskQuery: '' };

// ---------- modal / drawer / menu ----------
function openModal(html, cls = '') {
  const wrap = $('#modal'), box = $('.modal', wrap);
  box.className = 'modal ' + cls;
  box.innerHTML = html;
  wrap.hidden = false;
  document.body.style.overflow = 'hidden';
  setTimeout(() => { const f = $('[autofocus]', box) || $('input,select,textarea,button', box); f && f.focus(); }, 30);
  return box;
}
function closeModal() { $('#modal').hidden = true; $('.modal', $('#modal')).innerHTML = ''; if ($('#drawer').hidden) document.body.style.overflow = ''; S.wizard = null; }
function confirmDialog({ title, body, ok = '确定', danger = false }) {
  return new Promise((resolve) => {
    const box = openModal(`<div class="confirm-body"><div class="ci ${danger ? 'bad' : ''}">${icon(danger ? 'trash' : 'alert')}</div><div><h3>${esc(title)}</h3><p>${esc(body || '')}</p></div></div>
      <div class="m-foot"><button class="btn" data-a="no">取消</button><button class="btn ${danger ? 'danger' : 'primary'}" data-a="yes" autofocus>${esc(ok)}</button></div>`);
    box.addEventListener('click', (e) => { const a = e.target.closest('[data-a]'); if (!a) return; closeModal(); resolve(a.dataset.a === 'yes'); });
    S.confirmResolve = () => resolve(false);
  });
}
function openDrawer(html) {
  const w = $('#drawer'); $('.drawer', w).innerHTML = html; w.hidden = false; document.body.style.overflow = 'hidden';
  return $('.drawer', w);
}
function closeDrawer() {
  $('#drawer').hidden = true; S.drawerTask = null; if ($('#modal').hidden) document.body.style.overflow = '';
  if (location.hash.startsWith('#/tasks/')) history.replaceState(null, '', '#/tasks');
}
document.addEventListener('click', (e) => {
  if (e.target.closest('#modal [data-close]') || e.target.matches('#modal .modal-mask')) { if (S.confirmResolve) { S.confirmResolve(); S.confirmResolve = null; } closeModal(); }
  if (e.target.closest('#drawer [data-close]') || e.target.matches('#drawer .drawer-mask')) closeDrawer();
  if (!e.target.closest('.menu') && !e.target.closest('[data-menu]')) closeMenu();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if ($('.menu')) return closeMenu();
    if (!$('#modal').hidden) { if (S.wizard && S.wizard.dirty) { wizardClose(); return; } if (S.confirmResolve) { S.confirmResolve(); S.confirmResolve = null; } return closeModal(); }
    if (!$('#drawer').hidden) return closeDrawer();
  }
  if (e.key === 'n' && !e.ctrlKey && !e.metaKey && !e.altKey && !/input|textarea|select/i.test(document.activeElement.tagName) && $('#modal').hidden) { e.preventDefault(); openWizard(); }
});
function closeMenu() { $$('.menu').forEach((m) => m.remove()); }
function showMenu(anchor, items) {
  closeMenu();
  const m = document.createElement('div');
  m.className = 'menu';
  m.innerHTML = items.map((it) => it === '-' ? '<hr>' : `<button class="${it.danger ? 'danger' : ''}" data-i="${items.indexOf(it)}">${icon(it.icon)}<span>${esc(it.label)}</span></button>`).join('');
  document.body.appendChild(m);
  const r = anchor.getBoundingClientRect();
  const w = m.offsetWidth, h = m.offsetHeight;
  m.style.left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8)) + 'px';
  m.style.top = (r.bottom + h + 8 > innerHeight ? r.top - h - 6 : r.bottom + 6) + 'px';
  m.addEventListener('click', (e) => { const b = e.target.closest('[data-i]'); if (!b) return; closeMenu(); items[+b.dataset.i].run(); });
}

// ---------- router ----------
const routes = { tasks: renderTasks, posts: renderPosts, outbox: renderOutbox, health: renderHealth, settings: renderSettings };
function parseHash() {
  const h = location.hash.replace(/^#\/?/, '') || 'tasks';
  const [path, qs] = h.split('?');
  const parts = path.split('/');
  return { name: parts[0], id: parts[1], params: new URLSearchParams(qs || '') };
}
async function route() {
  const r = parseHash();
  const name = routes[r.name] ? r.name : 'tasks';
  $$('#nav a').forEach((a) => a.classList.toggle('active', a.dataset.route === name));
  if (S.route !== name || !$('#main').dataset.page) {
    S.route = name;
    $('#main').dataset.page = name;
    $('#main').innerHTML = '<div class="skeleton"></div>';
    try { await routes[name](r); } catch (e) { $('#main').innerHTML = `<div class="callout bad">${icon('alert')}<span>${esc(e.message)}</span></div>`; }
  } else if (name === 'posts') {
    renderPosts(r);
  }
  if (name === 'tasks' && r.id) openTaskDrawer(+r.id);
}
window.addEventListener('hashchange', route);

// ---------- polling ----------
let pollTimer = null;
async function poll() {
  if (document.hidden) return;
  try {
    const h = await api('GET', '/api/health');
    S.health = h;
    updateChrome();
    if (S.route === 'tasks') await refreshTasks();
    if (S.route === 'health') paintHealth();
    if (S.drawerTask && !$('#drawer').hidden) refreshDrawer();
  } catch (e) { if (e.network) toast(e.message, 'bad', 2500); }
}
function startPolling() { clearInterval(pollTimer); pollTimer = setInterval(poll, 5000); }
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
setInterval(() => { if (document.hidden) return; $$('[data-until]').forEach((el) => { el.textContent = until(el.dataset.until); }); $$('[data-rel]').forEach((el) => { el.textContent = rel(el.dataset.rel); }); }, 1000);

function updateChrome() {
  const h = S.health; if (!h) return;
  $('#side-mem').textContent = '内存 ' + h.mem_sys_mb.toFixed(1) + ' MB';
  const ob = h.outbox || {};
  $('#nav-outbox').textContent = ob.failed ? ob.failed : (ob.pending || '');
  $('#nav-outbox').classList.toggle('warn', !!ob.failed);
  $('#nav-tasks').textContent = h.enabled || '';
  const srcBad = (h.sources || []).some((s) => s.state === 'failing' || s.state === 'backoff');
  const srcWarn = (h.sources || []).some((s) => s.state === 'degraded');
  const d = $('#nav-health'); d.className = 'dot on ' + (srcBad ? 'bad' : srcWarn ? 'warn' : '');
  S.paused = h.paused;
  const g = h.governor || {};
  const pa = $('#pause-all'); pa.classList.toggle('paused', h.paused || g.busy);
  $('.pa-text', pa).textContent = h.paused ? '已暂停全部 · 点击恢复' : g.busy ? '系统繁忙 · 已自动暂停' : '运行中 · 点击暂停全部';
  pa.title = g.busy ? '原因：' + g.reason + '。系统空闲后会自动继续；点击可手动暂停全部。' : '';
  const gs = $('#gov-status'); if (gs) gs.innerHTML = governorLine(g);
}
$('#pause-all').addEventListener('click', async () => {
  const to = !S.paused;
  if (to && !(await confirmDialog({ title: '暂停全部任务？', body: '暂停后不会检索也不会产生新推送；已排队的推送仍会发送。可随时恢复。', ok: '暂停' }))) return;
  await api('POST', '/api/pause', { paused: to });
  toast(to ? '已暂停全部任务' : '已恢复运行');
  poll();
});

// theme
function applyTheme(t) { if (t) document.documentElement.dataset.theme = t; else delete document.documentElement.dataset.theme; }
applyTheme(store.get('theme', ''));
$('#theme-btn').addEventListener('click', () => {
  const cur = document.documentElement.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  const next = cur === 'dark' ? 'light' : 'dark'; store.set('theme', next); applyTheme(next);
});

// ---------- tasks page ----------
async function renderTasks() {
  $('#main').innerHTML = `
    <div class="page-head"><div><h1>监控任务</h1><p>按设定周期检索 X 公开动态，命中后保存并推送</p></div>
      <div class="head-actions"><button class="btn primary" id="new-task">${icon('plus')}新建任务 <kbd style="background:transparent;color:inherit;border-color:rgba(255,255,255,.5)">N</kbd></button></div></div>
    <div class="stats" id="stats"></div>
    <div id="task-zone"></div>`;
  $('#new-task').addEventListener('click', () => openWizard());
  await refreshTasks(true);
}
async function refreshTasks(force) {
  const data = await api('GET', '/api/tasks');
  S.tasks = data.tasks; S.paused = data.paused;
  if (S.route !== 'tasks') return;
  paintStats();
  // Avoid repainting while the user interacts with a menu or selection checkbox.
  if (!force && $('.menu')) return;
  paintTaskList();
}
function paintStats() {
  const el = $('#stats'); if (!el) return;
  const h = S.health || {};
  const enabled = S.tasks.filter((t) => t.enabled).length;
  const m24 = S.tasks.reduce((a, t) => a + t.matches_24h, 0);
  const bad = S.tasks.filter((t) => t.enabled && (t.health === 'failed' || t.health === 'degraded')).length;
  const ob = h.outbox || {};
  const y = (h.sources || []).find((s) => s.name === 'yahoo') || {};
  const load = h.load_yahoo_per_min || 0, budget = (h.budget || {}).yahoo || 60;
  el.innerHTML = `
    <div class="stat hl"><span class="k">${icon('radar')}运行中任务</span><span class="v">${enabled}<small style="font-size:14px;opacity:.8"> / ${S.tasks.length}</small></span><span class="s">${S.paused ? '全部已暂停' : (bad ? bad + ' 个需要关注' : '全部正常')}</span></div>
    <div class="stat"><span class="k">${icon('bell')}24 小时命中</span><span class="v">${m24}</span><span class="s">累计 ${(h.counts || {}).matches ?? '—'} 条</span></div>
    <div class="stat"><span class="k">${icon('send')}推送队列</span><span class="v">${ob.pending ?? 0}<small style="font-size:14px;color:var(--muted)"> 待发</small></span><span class="s">${ob.failed ? '<span style="color:var(--bad)">' + ob.failed + ' 条失败</span>' : '24h 已送达 ' + (ob.sent_24h ?? 0)}</span></div>
    <div class="stat"><span class="k">${icon('layers')}Yahoo 负载</span><span class="v">${load.toFixed(1)}<small style="font-size:14px;color:var(--muted)"> 次/分</small></span><span class="s">预算 ${budget} · ${esc(srcLabel(y.state))}${y.p50_ms ? ' · ' + y.p50_ms + 'ms' : ''}</span></div>
    <div class="stat"><span class="k">${icon('db')}资源占用</span><span class="v">${h.mem_sys_mb ? h.mem_sys_mb.toFixed(1) : '—'}<small style="font-size:14px;color:var(--muted)"> MB</small></span><span class="s">数据库 ${h.db_size_mb ? h.db_size_mb.toFixed(1) : '—'} MB · ${esc(h.uptime || '')}</span></div>`;
}
const srcLabel = (s) => ({ ok: '正常', degraded: '偶有失败', failing: '连续失败', backoff: '退避中', idle: '尚未请求' }[s] || '—');

function ruleTags(t, max = 6) {
  const tags = [];
  (t.accounts || []).forEach((a) => tags.push(`<span class="tag acc">@${esc(a)}</span>`));
  if (t.raw_query) tags.push(`<span class="tag kw">${icon('code')}${esc(t.raw_query)}</span>`);
  (t.all_words || []).forEach((w) => tags.push(`<span class="tag kw">${esc(w)}</span>`));
  if ((t.any_words || []).length) tags.push(`<span class="tag kw">${esc(t.any_words.join(' | '))}</span>`);
  (t.none_words || []).forEach((w) => tags.push(`<span class="tag neg">−${esc(w)}</span>`));
  const extra = tags.length - max;
  return tags.slice(0, max).join('') + (extra > 0 ? `<span class="tag">+${extra}</span>` : '');
}

function paintTaskList() {
  const zone = $('#task-zone'); if (!zone) return;
  if (!S.tasks.length) {
    zone.innerHTML = `<div class="empty"><div class="ill">${icon('radar')}</div><h3>还没有监控任务</h3><p>创建第一个任务，例如监控画师账号的色纸、BOOTH 通贩、抽选公告。</p>
      <div class="steps-intro"><div><b><em>1</em>选择监控对象</b>填写账号、关键词，或两者组合</div><div><b><em>2</em>设定频率与范围</b>间隔可精确到秒，按发布时间过滤</div><div><b><em>3</em>开启推送</b>通过 Server酱³ 推送到手机</div></div>
      <button class="btn primary" id="empty-new">${icon('plus')}新建任务</button></div>`;
    $('#empty-new').onclick = () => openWizard();
    return;
  }
  const q = S.taskQuery.trim().toLowerCase();
  const list = S.tasks.filter((t) => !q || (t.name + ' ' + t.describe).toLowerCase().includes(q));
  const sel = S.selected;
  [...sel].forEach((id) => { if (!S.tasks.some((t) => t.id === id)) sel.delete(id); });
  const focusSearch = document.activeElement && document.activeElement.id === 'task-search';
  const caret = focusSearch ? document.activeElement.selectionStart : 0;
  zone.innerHTML = `
    <div class="toolbar"><div class="search">${icon('search')}<input class="input" id="task-search" placeholder="搜索任务名称、账号或关键词" value="${esc(S.taskQuery)}"></div>
      <span class="muted small task-count">${list.length} 个任务</span></div>
    ${sel.size ? `<div class="batchbar">已选择 ${sel.size} 个任务<span style="flex:1"></span>
      <button class="btn sm" data-batch="run">${icon('refresh')}立即检索</button><button class="btn sm" data-batch="resume">${icon('play')}启用</button>
      <button class="btn sm" data-batch="pause">${icon('pause')}暂停</button><button class="btn sm danger" data-batch="delete">${icon('trash')}删除</button>
      <button class="btn sm ghost" data-batch="clear">取消选择</button></div>` : ''}
    <div class="tasks">${list.map(taskCard).join('') || '<div class="empty"><p>没有匹配的任务</p></div>'}</div>`;
  const si = $('#task-search');
  si.addEventListener('input', debounce(() => { S.taskQuery = si.value; paintTaskList(); }, 150));
  if (focusSearch) { si.focus(); si.setSelectionRange(caret, caret); }
  zone.onclick = onTaskZoneClick;
  zone.onchange = (e) => {
    if (e.target.matches('.sel')) { const id = +e.target.dataset.id; e.target.checked ? sel.add(id) : sel.delete(id); paintTaskList(); }
    if (e.target.matches('[data-toggle]')) toggleTask(+e.target.dataset.toggle, e.target.checked);
  };
}
function taskCard(t) {
  const h = t.running ? 'running' : t.health;
  const notes = [];
  if (t.last_error) notes.push(`<span class="${t.health === 'failed' ? 'err-text' : 'warn-text'}">${icon('alert')}${esc(t.last_error.slice(0, 140))}</span>`);
  if (t.missing_count) notes.push(`<span class="warn-text">${icon('info')}疑似漏帖 ${t.missing_count}</span>`);
  return `<article class="task ${t.enabled ? '' : 'disabled'}" data-id="${t.id}">
    <input type="checkbox" class="sel" data-id="${t.id}" ${S.selected.has(t.id) ? 'checked' : ''} aria-label="选择">
    <div class="t-main">
      <div class="t-title"><span class="t-name">${esc(t.name)}</span>${statusPill(h)}${t.notify_enabled ? '' : `<span class="tag" title="推送已关闭">${icon('belloff')}静默</span>`}</div>
      <div class="t-rule">${ruleTags(t)}</div>
      <div class="t-meta">
        <span>${icon('clock')}${esc(fmtInterval(t.interval_sec))}</span>
        <span>${icon('filter')}${esc(fmtRange(t))}</span>
        ${t.last_run_at ? `<span title="${esc(fmtTime(t.last_run_at, true))}">上次 <b data-rel="${esc(t.last_run_at)}">${esc(rel(t.last_run_at))}</b></span>` : ''}
        ${t.enabled && t.next_at && !t.running ? `<span>下次 <b data-until="${esc(t.next_at)}">${esc(until(t.next_at))}</b></span>` : ''}
        ${t.source_mode !== 'yahoo' ? `<span>${icon('layers')}${t.source_mode === 'rsshub' ? 'RSSHub' : 'Yahoo + RSSHub'}</span>` : ''}
        ${notes.join('')}
      </div>
    </div>
    <div class="t-side">
      <div class="t-count"><b>${t.matches_24h}</b><small>24h 命中 · 共 ${t.match_count}</small></div>
      <div class="t-actions">
        <button class="icon-btn" title="立即检索" data-act="run" data-id="${t.id}">${icon('refresh')}</button>
        <label class="switch" title="${t.enabled ? '暂停' : '启用'}"><input type="checkbox" data-toggle="${t.id}" ${t.enabled ? 'checked' : ''}><span class="track"></span></label>
        <button class="icon-btn" title="更多" data-menu data-act="menu" data-id="${t.id}">${icon('more')}</button>
      </div>
    </div></article>`;
}
async function onTaskZoneClick(e) {
  const b = e.target.closest('[data-batch]');
  if (b) return batch(b.dataset.batch);
  if (e.target.closest('.sel, .switch')) return;
  const act = e.target.closest('[data-act]');
  if (act) {
    e.stopPropagation();
    const id = +act.dataset.id, t = S.tasks.find((x) => x.id === id);
    if (act.dataset.act === 'run') return runTask(id, false, act);
    if (act.dataset.act === 'menu') return showMenu(act, taskMenu(t));
  }
  const card = e.target.closest('.task');
  if (card) location.hash = '#/tasks/' + card.dataset.id;
}
function taskMenu(t) {
  return [
    { icon: 'edit', label: '编辑任务', run: () => editTask(t.id) },
    { icon: 'deep', label: '深度补查（最近 24h）', run: () => runTask(t.id, true) },
    { icon: 'bell', label: '查看命中消息', run: () => { location.hash = '#/posts?task=' + t.id; } },
    { icon: 'copy', label: '复制为新任务', run: () => duplicateTask(t.id) },
    '-',
    { icon: 'trash', label: '删除任务', danger: true, run: () => deleteTask(t) },
  ];
}
async function runTask(id, deep, btn) {
  try {
    btn && btn.classList.add('loading');
    await api('POST', `/api/tasks/${id}/run`, { deep });
    toast(deep ? '已安排深度补查' : '已开始检索');
    setTimeout(poll, 1500); setTimeout(poll, 4000);
  } catch (e) { toast(e.message, 'bad'); } finally { btn && setTimeout(() => btn.classList.remove('loading'), 800); }
}
async function toggleTask(id, enabled) {
  try { await api('POST', `/api/tasks/${id}/toggle`, { enabled }); toast(enabled ? '任务已启用，将立即检索一次' : '任务已暂停'); await refreshTasks(true); if (S.drawerTask === id) refreshDrawer(); }
  catch (e) { toast(e.message, 'bad'); refreshTasks(true); }
}
async function duplicateTask(id) {
  try { const t = await api('POST', `/api/tasks/${id}/duplicate`); toast('已复制（默认暂停），可编辑后启用'); await refreshTasks(true); editTask(t.id); }
  catch (e) { toast(e.message, 'bad'); }
}
async function deleteTask(t) {
  if (!(await confirmDialog({ title: `删除任务“${t.name}”？`, body: '任务配置、匹配记录和运行记录会被删除；已保存的帖子仍保留在本地历史中。此操作无法撤销。', ok: '删除', danger: true }))) return;
  try { await api('DELETE', '/api/tasks/' + t.id); toast('任务已删除'); if (S.drawerTask === t.id) closeDrawer(); refreshTasks(true); }
  catch (e) { toast(e.message, 'bad'); }
}
async function batch(action) {
  const ids = [...S.selected];
  if (action === 'clear') { S.selected.clear(); return paintTaskList(); }
  if (action === 'delete' && !(await confirmDialog({ title: `删除选中的 ${ids.length} 个任务？`, body: '此操作无法撤销，帖子历史会保留。', ok: '删除', danger: true }))) return;
  try { await api('POST', '/api/tasks/batch', { ids, action }); toast('操作已完成'); if (action === 'delete') S.selected.clear(); refreshTasks(true); }
  catch (e) { toast(e.message, 'bad'); }
}

// ---------- task drawer ----------
async function openTaskDrawer(id, tab) {
  S.drawerTask = id; S.drawerTab = tab || S.drawerTab || 'overview';
  const box = openDrawer('<div class="d-body"><div class="skeleton"></div></div>');
  box.onclick = onDrawerClick;
  await refreshDrawer(true);
}
async function refreshDrawer(full) {
  const id = S.drawerTask; if (!id) return;
  let data;
  try { data = await api('GET', '/api/tasks/' + id); } catch (e) { closeDrawer(); toast('任务不存在或已删除', 'bad'); return; }
  const t = data.task, box = $('#drawer .drawer');
  S.drawerData = data;
  const h = t.running ? 'running' : t.health;
  const head = `<div class="d-head">
      <div class="d-title"><h2>${esc(t.name)}</h2><button class="icon-btn" data-d="rename" title="重命名任务">${icon('edit')}</button>${statusPill(h)}<button class="icon-btn" data-close title="关闭">${icon('x')}</button></div>
      <div class="d-sub"><span>${esc(fmtInterval(t.interval_sec))}</span>·<span>${esc(fmtRange(t))}</span>·<span>${t.notify_enabled ? '推送：' + (t.push_mode === 'digest' ? '合并摘要' : '即时') : '推送已关闭'}</span>
        ${t.enabled && t.next_at && !t.running ? `·<span>下次 <b data-until="${esc(t.next_at)}">${esc(until(t.next_at))}</b></span>` : ''}</div>
      <div class="tabs">${[['overview', '概览'], ['matches', '命中消息', t.match_count], ['runs', '运行记录']].map(([k, l, n]) => `<button data-tab="${k}" class="${S.drawerTab === k ? 'on' : ''}">${l}${n != null ? `<em>${n}</em>` : ''}</button>`).join('')}</div></div>`;
  if (full || !$('.d-head', box)) {
    box.innerHTML = head + '<div class="d-body" id="d-body"></div>';
  } else {
    const old = $('.d-head', box); const tmp = document.createElement('div'); tmp.innerHTML = head; old.replaceWith(tmp.firstChild);
    if (S.drawerTab !== 'overview') return; // keep scroll position in lists
  }
  paintDrawerBody(full);
}
async function paintDrawerBody() {
  const body = $('#d-body'); if (!body) return;
  const { task: t, gaps } = S.drawerData;
  if (S.drawerTab === 'overview') {
    const callouts = [];
    if (t.last_error) callouts.push(`<div class="callout ${t.health === 'failed' ? 'bad' : 'warn'}">${icon('alert')}<span>${esc(t.last_error)}</span></div>`);
    if (gaps && gaps.length) callouts.push(`<div class="callout warn">${icon('info')}<span>存在 ${gaps.length} 个未覆盖区间（分页预算不足或翻页失败），程序会有界补查：${gaps.map((g) => esc(fmtTime(g.from) + ' ~ ' + fmtTime(g.until))).join('；')}</span></div>`);
    if (t.missing_count) callouts.push(`<div class="callout warn">${icon('info')}<span>RSSHub 发现 ${t.missing_count} 条 Yahoo 未收录的帖子（已正常入库/推送）。<a href="#/posts?task=${t.id}&missing=1">查看</a></span></div>`);
    if (!t.enabled) callouts.push(`<div class="callout info">${icon('pause')}<span>任务已暂停，不会检索。</span></div>`);
    body.innerHTML = `
      <div class="d-actions">
        <button class="btn primary sm" data-d="run">${icon('refresh')}立即检索</button>
        <button class="btn sm" data-d="toggle">${t.enabled ? icon('pause') + '暂停' : icon('play') + '启用'}</button>
        <button class="btn sm" data-d="edit">${icon('edit')}编辑</button>
        <button class="btn sm" data-d="deep">${icon('deep')}深度补查</button>
        <button class="btn sm" data-d="copy">${icon('copy')}复制</button>
        <span style="flex:1"></span><button class="btn sm danger" data-d="delete">${icon('trash')}删除</button></div>
      ${callouts.join('')}
      <div class="stats" style="grid-template-columns:repeat(4,minmax(0,1fr))">
        <div class="stat"><span class="k">24h 命中</span><span class="v">${t.matches_24h}</span><span class="s">累计 ${t.match_count}</span></div>
        <div class="stat"><span class="k">上次执行</span><span class="v" style="font-size:16px">${t.last_run_at ? esc(rel(t.last_run_at)) : '—'}</span><span class="s">${t.last_run_at ? esc(fmtTime(t.last_run_at, true)) : '尚未执行'}</span></div>
        <div class="stat"><span class="k">最近成功</span><span class="v" style="font-size:16px">${t.last_ok_at ? esc(rel(t.last_ok_at)) : '—'}</span><span class="s">连续失败 ${t.consecutive_fail} 次</span></div>
        <div class="stat"><span class="k">最新发现</span><span class="v" style="font-size:16px">${t.last_new_at ? esc(rel(t.last_new_at)) : '—'}</span><span class="s">疑似漏帖 ${t.missing_count}</span></div>
      </div>
      <div class="card card-pad" style="margin-bottom:14px"><h3>${icon('filter')}检索规则</h3>
        <div class="t-rule" style="margin-bottom:12px">${ruleTags(t, 40)}</div>
        <div class="field-label" style="margin-bottom:6px">实际上游查询 <span class="opt">${t.source_mode === 'rsshub' ? '' : 'Yahoo 实时搜索 · 多账号自动拆分并与其他任务共享结果'}</span></div>
        <div class="qlist">${t.source_mode === 'rsshub' ? t.accounts.map((a) => `<code>RSSHub /twitter/user/${esc(a)}</code>`).join('') : t.queries.map((q) => `<code>${esc(q)}</code>`).join('')}</div>
      </div>
      <div class="card card-pad"><h3>${icon('info')}配置</h3><dl class="kv">
        <dt>来源</dt><dd>${esc({ yahoo: 'Yahoo 实时搜索', 'yahoo+rsshub': 'Yahoo + RSSHub 交叉校验', rsshub: '仅 RSSHub' }[t.source_mode])}</dd>
        <dt>帖子类型</dt><dd>${(t.kinds && t.kinds.length) ? esc(t.kinds.map((k) => ({ original: '原帖', reply: '回复', quote: '引用' }[k])).join('、')) : '全部'}${t.media_only ? ' · 仅含媒体' : ''}</dd>
        <dt>每日生效时段</dt><dd>${t.active_from ? esc(t.active_from + ' – ' + t.active_to) : '全天'}</dd>
        <dt>结束日期</dt><dd>${t.end_at ? esc(fmtTime(t.end_at)) : '不结束'}</dd>
        <dt>分页预算</dt><dd>常规 ${t.max_pages} 页 · 补查 ${t.backfill_pages} 页</dd>
        <dt>推送目标</dt><dd>${esc(targetNames(t.targets)) || '—'}</dd>
        <dt>推送标签</dt><dd>${esc(t.tags || t.name)}</dd>
        <dt>每轮即时上限</dt><dd>${t.max_per_round} 条（超出合并为摘要）</dd>
        <dt>推送历史帖</dt><dd>${t.push_history ? '是' : '否（仅推送任务创建/规则修改后发布的帖子）'}</dd>
        <dt>创建时间</dt><dd>${esc(fmtTime(t.created_at))}</dd>
      </dl></div>`;
  } else if (S.drawerTab === 'matches') {
    body.innerHTML = '<div class="skeleton"></div>';
    const data = await api('GET', `/api/posts?task=${t.id}&limit=30`);
    body.innerHTML = data.posts.length ? `<div class="posts">${data.posts.map((p) => postCard(p)).join('')}</div>
      ${data.total > 30 ? `<div class="load-more"><a class="btn" href="#/posts?task=${t.id}">查看全部 ${data.total > 10000 ? '10000+' : data.total} 条</a></div>` : ''}` :
      `<div class="empty"><div class="ill">${icon('bell')}</div><h3>暂无命中</h3><p>任务运行后，符合条件的帖子会出现在这里。</p></div>`;
  } else {
    body.innerHTML = '<div class="skeleton"></div>';
    const { runs } = await api('GET', `/api/tasks/${t.id}/runs`);
    body.innerHTML = runs.length ? `<div class="card table-wrap"><table class="tbl"><thead><tr><th>时间</th><th>结果</th><th class="num">请求</th><th class="num">获取</th><th class="num">新帖</th><th class="num">命中</th><th class="num">耗时</th><th>说明</th></tr></thead><tbody>
      ${runs.map((r) => `<tr><td class="mono">${esc(fmtTime(r.started_at, true))}${r.repeats > 1 ? `<div class="muted small">~${esc(fmtTime(r.finished_at, true))} · 合并 ${r.repeats} 次</div>` : ''}</td><td>${statusPill({ ok: 'ok', degraded: 'degraded', error: 'failed', ended: 'ended' }[r.status] || r.status)}</td>
        <td class="num">${r.requests}</td><td class="num">${r.fetched}</td><td class="num">${r.new_posts}</td><td class="num">${r.matches}${r.queued ? ` <span class="muted small">(推 ${r.queued})</span>` : ''}</td>
        <td class="num">${((new Date(r.finished_at) - new Date(r.started_at)) / 1000).toFixed(1)}s</td>
        <td class="wrap small">${r.deep ? '<span class="tag">深度</span> ' : ''}${r.gap ? '<span class="tag warn">缺口</span> ' : ''}${r.lag_ms > 2000 ? `<span class="tag warn">滞后 ${(r.lag_ms / 1000).toFixed(0)}s</span> ` : ''}${esc([r.note, r.error].filter(Boolean).join('；'))}</td></tr>`).join('')}
      </tbody></table></div>` : `<div class="empty"><p>暂无运行记录</p></div>`;
  }
}
function onDrawerClick(e) {
  const tab = e.target.closest('[data-tab]');
  if (tab) { S.drawerTab = tab.dataset.tab; $$('.tabs button').forEach((b) => b.classList.toggle('on', b === tab)); paintDrawerBody(); return; }
  const d = e.target.closest('[data-d]'); if (!d) return;
  const t = S.drawerData.task;
  ({ run: () => runTask(t.id, false, d), deep: () => runTask(t.id, true, d), edit: () => editTask(t.id), rename: () => renameTaskDialog(t), copy: () => duplicateTask(t.id), delete: () => deleteTask(t), toggle: () => toggleTask(t.id, !t.enabled) })[d.dataset.d]();
}
function renameTaskDialog(t) {
  const box = openModal(`<div class="m-head"><h2>重命名任务</h2><button class="icon-btn" data-close>${icon('x')}</button></div>
    <div class="m-body"><div class="field" data-f="name"><label>任务名称</label><input class="input" name="name" value="${esc(t.name)}" maxlength="60" autofocus><span class="hint">只修改显示名称和推送中的任务名，不影响检索规则和已保存的消息。</span><span class="err"></span></div></div>
    <div class="m-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="rn-save">保存</button></div>`, 'mid');
  const inp = $('[name="name"]', box);
  inp.select();
  const save = async () => {
    const name = inp.value.trim(); const fld = $('[data-f="name"]', box);
    if (!name) { fld.classList.add('invalid'); $('.err', fld).textContent = '请输入任务名称'; return; }
    try {
      await api('POST', '/api/tasks/' + t.id + '/rename', { name });
      closeModal(); toast('已重命名');
      refreshTasks(true); refreshDrawer(false);
    } catch (err) { fld.classList.add('invalid'); $('.err', fld).textContent = err.message; }
  };
  $('#rn-save', box).onclick = save;
  inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') save(); });
}
function targetNames(ids) { const ts = (S.boot && S.boot.targets) || []; return (ids || []).map((id) => (ts.find((t) => t.id === id) || {}).name).filter(Boolean).join('、'); }

// ---------- post card ----------
function highlight(text, terms) {
  let html = esc(text);
  (terms || []).filter((t) => t && t.length > 0).forEach((t) => {
    const e = esc(t).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    try { html = html.replace(new RegExp(e, 'gi'), (m) => '<mark>' + m + '</mark>'); } catch {}
  });
  return html;
}
function postCard(p, opts = {}) {
  const showImg = store.get('showImages', true);
  const media = (p.media || []);
  const kind = { original: '原帖', reply: '回复', quote: '引用', repost: '转发', unknown: '类型未知' }[p.kind] || p.kind;
  const srcs = (p.sources || '').split(',').filter(Boolean);
  const avatar = p.avatar && showImg ? `<img src="${safeUrl(p.avatar)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : esc((p.name || p.screen_raw || '?').trim().slice(0, 1).toUpperCase());
  return `<article class="post ${opts.unmatched ? 'unmatched' : ''}">
    <div class="avatar">${avatar}</div>
    <div style="min-width:0">
      <div class="p-head"><b>${esc(p.name || p.screen_raw)}</b><a class="handle" href="https://x.com/${encodeURIComponent(p.screen_raw)}" target="_blank" rel="noopener noreferrer">@${esc(p.screen_raw)}</a>
        <span class="time" title="${esc(fmtTime(p.created_at, true))} · ${esc(fmtJST(p.created_at))}">${esc(rel(p.created_at))} · ${esc(fmtJST(p.created_at))}</span></div>
      <div class="p-text">${highlight(p.text, opts.terms)}</div>
      ${p.quote_text ? `<div class="p-quote">${esc(p.quote_text)}</div>` : ''}
      ${media.length ? (showImg ? `<div class="p-media">${media.slice(0, 4).map((m) => `<a href="${safeUrl(m.url || m.thumb)}" target="_blank" rel="noopener noreferrer"><img src="${safeUrl(m.thumb || m.url)}" alt="" loading="lazy" referrerpolicy="no-referrer"></a>`).join('')}</div>` : `<div class="p-foot" style="margin-bottom:8px"><span class="tag">${icon('image')}${media.length} 个媒体</span></div>`) : ''}
      <div class="p-foot">
        <span class="tag">${esc(kind)}</span>
        ${srcs.map((s) => `<span class="tag ${s === 'rsshub' && !srcs.includes('yahoo') ? 'warn' : ''}">${s === 'yahoo' ? 'Yahoo' : 'RSSHub'}${s === 'rsshub' && !srcs.includes('yahoo') ? ' 独有' : ''}</span>`).join('')}
        ${(p.match_tasks || '').split('、').filter(Boolean).map((n) => `<span class="tag acc">${esc(n)}</span>`).join('')}
        ${opts.query ? `<span class="tag mono">${esc(opts.query)}</span>` : ''}
        <span class="grow"></span>
        ${p.first_seen && !opts.preview ? `<span class="muted small" title="首次发现时间">发现 ${esc(fmtTime(p.first_seen, true))}</span>` : ''}
        <a class="btn sm ghost" href="${safeUrl(p.url)}" target="_blank" rel="noopener noreferrer">${icon('link')}原帖</a>
      </div>
    </div></article>`;
}

// ---------- posts page ----------
const PF = { task: '', source: '', q: '', account: '', range: '7d', missing: false, offset: 0 };
async function renderPosts(r) {
  if (r && r.params) {
    if (r.params.has('task')) PF.task = r.params.get('task');
    PF.missing = r.params.get('missing') === '1';
    PF.offset = 0;
  }
  const opts = S.tasks.length ? S.tasks : (await api('GET', '/api/tasks')).tasks;
  S.tasks = opts;
  $('#main').innerHTML = `
    <div class="page-head"><div><h1>消息历史</h1><p>所有命中的帖子都保存在本地数据库，可筛选与导出</p></div>
      <div class="head-actions"><button class="btn" id="toggle-img">${icon('image')}<span>${store.get('showImages', true) ? '隐藏图片' : '显示图片'}</span></button>
      <button class="btn" data-export="csv">${icon('download')}导出 CSV</button><button class="btn" data-export="json">${icon('download')}JSON</button>
      <button class="btn danger ghost" id="pf-delete" title="删除当前筛选条件下的消息">${icon('trash')}删除筛选结果</button></div></div>
    <div class="filters">
      <select class="select sm" id="pf-task"><option value="">全部任务</option>${opts.map((t) => `<option value="${t.id}" ${String(t.id) === String(PF.task) ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}</select>
      <div class="seg" id="pf-range">${[['24h', '24 小时'], ['7d', '7 天'], ['30d', '30 天'], ['all', '全部']].map(([k, l]) => `<button data-r="${k}" class="${PF.range === k ? 'on' : ''}">${l}</button>`).join('')}</div>
      <select class="select sm" id="pf-source"><option value="">全部来源</option><option value="yahoo" ${PF.source === 'yahoo' ? 'selected' : ''}>Yahoo</option><option value="rsshub" ${PF.source === 'rsshub' ? 'selected' : ''}>RSSHub</option></select>
      <input class="input sm" id="pf-account" placeholder="@账号" value="${esc(PF.account)}" style="max-width:140px">
      <input class="input sm q" id="pf-q" placeholder="搜索正文关键词…" value="${esc(PF.q)}">
      <label class="check" style="padding:4px 10px"><input type="checkbox" id="pf-missing" ${PF.missing ? 'checked' : ''}>仅疑似漏帖</label>
    </div>
    <div class="muted small" id="pf-count" style="margin:-4px 2px 10px"></div>
    <div class="posts" id="post-list"><div class="skeleton"></div></div>
    <div class="load-more" id="post-more"></div>`;
  const reload = () => { PF.offset = 0; loadPosts(false); };
  $('#pf-task').onchange = (e) => { PF.task = e.target.value; reload(); };
  $('#pf-source').onchange = (e) => { PF.source = e.target.value; reload(); };
  $('#pf-missing').onchange = (e) => { PF.missing = e.target.checked; reload(); };
  $('#pf-q').oninput = debounce((e) => { PF.q = e.target.value; reload(); }, 300);
  $('#pf-account').oninput = debounce((e) => { PF.account = e.target.value; reload(); }, 300);
  $('#pf-range').onclick = (e) => { const b = e.target.closest('[data-r]'); if (!b) return; PF.range = b.dataset.r; $$('#pf-range button').forEach((x) => x.classList.toggle('on', x === b)); reload(); };
  $('#toggle-img').onclick = () => { store.set('showImages', !store.get('showImages', true)); renderPosts(); };
  $$('[data-export]').forEach((b) => { b.onclick = () => { location.href = '/api/export?format=' + b.dataset.export + '&' + postQuery(true); }; });
  $('#pf-delete').onclick = async () => {
    const span = { '24h': 864e5, '7d': 7 * 864e5, '30d': 30 * 864e5 }[PF.range];
    const scope = { task_ids: PF.task ? [Number(PF.task)] : [], accounts: PF.account ? [PF.account] : [], q: PF.q.trim(),
      from: span ? Math.floor((Date.now() - span) / 1000) : 0, source: PF.missing ? 'rsshub_only' : '' };
    if (PF.source) { toast('“来源”筛选不支持批量删除，请改用其他条件', 'warn'); return; }
    if (!scope.task_ids.length && !scope.accounts.length && !scope.q && !scope.from && !scope.source) { toast('请先设置筛选条件（不能一次删除全部消息）', 'warn'); return; }
    if (await deleteFlow(scope, '删除筛选结果')) reload();
  };
  loadPosts(false);
}
function postQuery(noPage) {
  const p = new URLSearchParams();
  if (PF.task) p.set('task', PF.task);
  if (PF.source) p.set('source', PF.source);
  if (PF.q) p.set('q', PF.q);
  if (PF.account) p.set('account', PF.account);
  if (PF.missing) p.set('missing', '1');
  const span = { '24h': 864e5, '7d': 7 * 864e5, '30d': 30 * 864e5 }[PF.range];
  if (span) p.set('from', new Date(Date.now() - span).toISOString().replace(/\.\d+Z$/, 'Z'));
  if (!noPage) { p.set('limit', '40'); p.set('offset', PF.offset); }
  return p.toString();
}
async function loadPosts(append) {
  const list = $('#post-list'); if (!list) return;
  const data = await api('GET', '/api/posts?' + postQuery());
  const terms = PF.q ? [PF.q] : [];
  const html = data.posts.map((p) => postCard(p, { terms })).join('');
  if (append) list.insertAdjacentHTML('beforeend', html); else list.innerHTML = html || `<div class="empty"><div class="ill">${icon('search')}</div><h3>没有找到消息</h3><p>调整筛选条件，或等待任务运行后再来看看。</p></div>`;
  const capped = data.total > 10000;
  $('#pf-count').textContent = capped ? '超过 10000 条（可缩小筛选范围）' : `共 ${data.total} 条`;
  const shown = PF.offset + data.posts.length;
  $('#post-more').innerHTML = data.posts.length === 40 && (capped || shown < data.total) ? `<button class="btn" id="more-btn">加载更多${capped ? '' : `（剩余 ${data.total - shown}）`}</button>` : '';
  const mb = $('#more-btn'); if (mb) mb.onclick = () => { PF.offset = shown; loadPosts(true); };
}

// ---------- outbox page ----------
let OB_STATUS = '';
async function renderOutbox() {
  $('#main').innerHTML = `<div class="page-head"><div><h1>推送记录</h1><p>本地 Outbox 保证“已记录即已排队”；成功表示 Server酱³ 已接收，不代表手机一定已展示</p></div>
    <div class="head-actions"><a class="btn" href="#/settings?s=targets">${icon('key')}管理推送目标</a></div></div>
    <div class="stats" id="ob-stats" style="grid-template-columns:repeat(4,minmax(0,1fr))"></div>
    <div class="toolbar"><div class="seg" id="ob-seg">${[['', '全部'], ['pending', '待发送'], ['retry', '重试中'], ['failed', '失败'], ['sent', '已发送']].map(([k, l]) => `<button data-s="${k}" class="${OB_STATUS === k ? 'on' : ''}">${l}</button>`).join('')}</div></div>
    <div class="card table-wrap" id="ob-list"><div class="skeleton"></div></div>`;
  $('#ob-seg').onclick = (e) => { const b = e.target.closest('[data-s]'); if (!b) return; OB_STATUS = b.dataset.s; $$('#ob-seg button').forEach((x) => x.classList.toggle('on', x === b)); loadOutbox(); };
  $('#ob-list').onclick = async (e) => {
    const b = e.target.closest('[data-ob]'); if (!b) return;
    try { await api('POST', `/api/outbox/${b.dataset.id}/${b.dataset.ob}`); toast(b.dataset.ob === 'resend' ? '已重新加入发送队列' : '已丢弃'); setTimeout(loadOutbox, 600); } catch (err) { toast(err.message, 'bad'); }
  };
  loadOutbox();
}
async function loadOutbox() {
  const data = await api('GET', '/api/outbox' + (OB_STATUS ? '?status=' + OB_STATUS : ''));
  const st = data.stats;
  $('#ob-stats').innerHTML = `
    <div class="stat"><span class="k">待发送</span><span class="v">${st.pending}</span><span class="s">${st.oldest_pending ? '最早 ' + esc(rel(st.oldest_pending)) : '队列为空'}</span></div>
    <div class="stat"><span class="k">24h 已送达</span><span class="v">${st.sent_24h}</span><span class="s">${st.last_sent ? '最近 ' + esc(rel(st.last_sent)) : '—'}</span></div>
    <div class="stat"><span class="k">失败</span><span class="v" style="${st.failed ? 'color:var(--bad)' : ''}">${st.failed}</span><span class="s">可手动重发</span></div>
    <div class="stat"><span class="k">推送目标</span><span class="v">${((S.boot && S.boot.targets) || []).length}</span><span class="s">${esc(targetNames(((S.boot && S.boot.targets) || []).map((t) => t.id)) || '未配置')}</span></div>`;
  const ST = { pending: ['pending', '待发送'], retry: ['degraded', '重试中'], sent: ['ok', '已发送'], failed: ['failed', '失败'], dropped: ['paused', '已丢弃'], sending: ['running', '发送中'] };
  $('#ob-list').innerHTML = data.items.length ? `<table class="tbl"><thead><tr><th>创建</th><th>内容</th><th>目标</th><th>状态</th><th class="num">尝试</th><th>说明</th><th></th></tr></thead><tbody>
    ${data.items.map((o) => { const [cls, lbl] = ST[o.status] || ['pending', o.status];
      const title = o.post ? `@${o.post.screen_raw}：${o.post.text.slice(0, 60)}` : o.title;
      return `<tr><td class="mono small">${esc(fmtTime(o.created_at, true))}</td>
        <td class="wrap">${o.post ? `<a href="${safeUrl(o.post.url)}" target="_blank" rel="noopener noreferrer">${esc(title)}</a>` : esc(title)}<div class="muted small">${esc(o.task_names || o.tags)}${o.mode === 'digest' ? ' · 摘要' : ''}</div></td>
        <td>${esc(o.target)}</td><td><span class="status ${cls}">${esc(lbl)}</span>${o.sent_at ? `<div class="muted small">${esc(fmtTime(o.sent_at, true))}</div>` : ''}</td>
        <td class="num">${o.attempts}</td><td class="wrap small ${o.status === 'failed' ? '' : 'muted'}" style="${o.status === 'failed' ? 'color:var(--bad)' : ''}">${esc(o.last_error || (o.status === 'retry' ? '下次 ' + fmtTime(o.next_at, true) : ''))}</td>
        <td style="white-space:nowrap">${o.status === 'failed' || o.status === 'dropped' || o.status === 'sent' ? `<button class="btn sm" data-ob="resend" data-id="${o.id}">${icon('refresh')}${o.status === 'sent' ? '再发' : '重发'}</button>` : ''}
          ${o.status === 'pending' || o.status === 'retry' || o.status === 'failed' ? `<button class="btn sm ghost" data-ob="drop" data-id="${o.id}">丢弃</button>` : ''}</td></tr>`; }).join('')}
    </tbody></table>` : `<div class="empty"><div class="ill">${icon('send')}</div><h3>暂无推送记录</h3><p>任务命中并开启推送后，消息会出现在这里。</p></div>`;
}

// ---------- health page ----------
async function renderHealth() {
  $('#main').innerHTML = `<div class="page-head"><div><h1>健康与日志</h1><p>可检测、可恢复、可解释 —— 区分“没有新帖”与“检索失败”</p></div>
    <div class="head-actions"><button class="btn" id="h-refresh">${icon('refresh')}刷新</button></div></div>
    <div class="hgrid" id="h-grid"><div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div></div>
    <div class="card card-pad"><div class="row" style="justify-content:space-between;margin-bottom:8px"><h3 style="margin:0">${icon('info')}事件日志</h3>
      <div class="seg" id="ev-seg"><button data-l="" class="on">全部</button><button data-l="warn">警告</button><button data-l="error">错误</button></div></div>
      <div class="events" id="ev-list"></div></div>`;
  $('#h-refresh').onclick = () => { poll(); loadEvents(); };
  $('#ev-seg').onclick = (e) => { const b = e.target.closest('[data-l]'); if (!b) return; $$('#ev-seg button').forEach((x) => x.classList.toggle('on', x === b)); loadEvents(b.dataset.l); };
  if (!S.health) S.health = await api('GET', '/api/health');
  paintHealth(); loadEvents();
}
function paintHealth() {
  const g = $('#h-grid'); const h = S.health; if (!g || !h) return;
  const SRC = { yahoo: 'Yahoo 实时搜索（主源）', rsshub: 'RSSHub（辅助源）' };
  const stTag = (s) => `<span class="status ${{ ok: 'ok', degraded: 'degraded', failing: 'failed', backoff: 'degraded', idle: 'idle' }[s] || 'idle'}">${esc(srcLabel(s))}</span>`;
  const load = h.load_yahoo_per_min, budget = h.budget.yahoo, pct = Math.min(100, (load / budget) * 100);
  const ob = h.outbox;
  g.innerHTML = h.sources.map((s) => `<div class="card card-pad"><h3>${icon('radar')}${esc(SRC[s.name] || s.name)}<span style="flex:1"></span>${stTag(s.state)}</h3><dl class="kv">
      <dt>最近成功</dt><dd>${s.last_ok ? esc(rel(s.last_ok)) : '—'}</dd>
      <dt>请求 / 错误</dt><dd>${s.requests} / ${s.errors}</dd>
      <dt>连续失败</dt><dd>${s.consecutive_fail}</dd>
      <dt>延迟 P50 / P95</dt><dd>${s.p50_ms || '—'} / ${s.p95_ms || '—'} ms</dd>
      ${s.via ? `<dt>解析方式</dt><dd>${esc(s.via === 'json' ? 'JSON 接口' : s.via === 'html' ? 'HTML 备用解析' : s.via.toUpperCase())}</dd>` : ''}
      ${s.backoff_until ? `<dt>退避至</dt><dd>${esc(fmtTime(s.backoff_until, true))}</dd>` : ''}
      ${s.last_err_msg ? `<dt>最近错误</dt><dd style="color:var(--bad)">${esc(s.last_err_msg)}</dd>` : ''}
    </dl></div>`).join('') + `
    <div class="card card-pad"><h3>${icon('layers')}请求负载</h3>
      <div class="row" style="justify-content:space-between"><span>Yahoo 预计 <b>${load.toFixed(1)}</b> 次/分</span><span class="muted">预算 ${budget}</span></div>
      <div class="meter ${pct > 100 ? 'bad' : pct > 80 ? 'warn' : ''}"><i style="width:${pct}%"></i></div>
      <div class="muted small">按 Σ(60/间隔 × 查询数) + 深度复查摊销估算；超出预算时请求排队，不会擅自修改你的设定。</div>
      ${h.capacity_per_min && load > h.capacity_per_min * 0.9 ? `<div class="callout warn" style="margin:10px 0 0">${icon('alert')}<span>按当前并发（${S.boot ? S.boot.settings.concurrency : ''}）和上游延迟，每分钟大约只能完成 ${Math.round(h.capacity_per_min)} 次请求，低于预计负载。任务会排队、实际间隔变长。可在“设置 → 采集与频率”调高并发，或放宽部分任务的间隔。</span></div>` : ''}
      <dl class="kv" style="margin-top:12px"><dt>RSSHub 预计</dt><dd>${h.load_rss_per_min.toFixed(1)} 次/分（预算 ${h.budget.rsshub}）</dd><dt>最近 1 小时请求</dt><dd>${h.requests_1h}</dd></dl></div>
    <div class="card card-pad"><h3>${icon('send')}推送健康</h3><dl class="kv">
      <dt>待发送</dt><dd>${ob.pending}</dd><dt>失败</dt><dd style="${ob.failed ? 'color:var(--bad)' : ''}">${ob.failed}</dd>
      <dt>24h 已送达</dt><dd>${ob.sent_24h}</dd><dt>最近成功</dt><dd>${ob.last_sent ? esc(rel(ob.last_sent)) : '—'}</dd>
      <dt>本次运行 成功/失败</dt><dd>${h.push_ok} / ${h.push_err}</dd></dl></div>
    <div class="card card-pad"><h3>${icon('pause')}繁忙自动暂停<span style="flex:1"></span>${h.governor && h.governor.busy ? '<span class="status degraded">已暂停</span>' : h.governor && h.governor.enabled ? '<span class="status ok">监测中</span>' : '<span class="status idle">已关闭</span>'}</h3>
      ${governorLine(h.governor)}<dl class="kv" style="margin-top:8px"><dt>本次运行自动暂停</dt><dd>${h.governor ? h.governor.pauses : 0} 次</dd></dl>
      <div class="muted small" style="margin-top:6px"><a href="#/settings?s=busy">调整阈值</a></div></div>
    <div class="card card-pad"><h3>${icon('db')}服务进程</h3><dl class="kv">
      <dt>运行时长</dt><dd>${esc(h.uptime)}</dd><dt>内存（Go 运行时）</dt><dd>${h.mem_sys_mb.toFixed(1)} MB（堆 ${h.mem_heap_mb.toFixed(1)}）</dd>
      <dt>协程</dt><dd>${h.goroutines}</dd><dt>数据库</dt><dd>${h.db_size_mb.toFixed(2)} MB · ${h.counts.posts} 帖</dd>
      <dt>任务</dt><dd>${h.enabled} 启用 / ${h.tasks}，执行中 ${h.running}</dd><dt>密钥保护</dt><dd>${esc(h.secret_kind)}</dd></dl></div>`;
}
async function loadEvents(level = '') {
  const el = $('#ev-list'); if (!el) return;
  const { events } = await api('GET', '/api/events' + (level ? '?level=' + level : ''));
  el.innerHTML = events.length ? events.map((e) => `<div class="ev"><time>${esc(fmtTime(e.at, true))}</time><span class="lvl ${esc(e.level)}">${esc(e.level)}</span><span>${esc(e.message)}</span></div>`).join('') : '<div class="empty"><p>暂无事件</p></div>';
}

// ---------- settings page ----------
async function renderSettings(r) {
  S.boot = await api('GET', '/api/bootstrap');
  const s = S.boot.settings;
  const sec = (id, title, desc, body) => `<section class="sec card" id="sec-${id}"><div class="card-pad"><h3>${title}</h3>${desc ? `<p class="desc">${desc}</p>` : ''}${body}</div></section>`;
  const num = (k, label, hint, min, max, unit) => `<div class="field"><label>${label}</label><div class="row"><input class="input" type="number" data-k="${k}" value="${esc(s[k])}" min="${min}" max="${max}" style="max-width:140px"><span class="muted">${unit || ''}</span></div>${hint ? `<span class="hint">${hint}</span>` : ''}</div>`;
  const sw = (k, label, hint) => `<div class="field"><label class="switch"><input type="checkbox" data-k="${k}" ${s[k] ? 'checked' : ''}><span class="track"></span><span>${label}</span></label>${hint ? `<span class="hint" style="padding-left:48px">${hint}</span>` : ''}</div>`;
  $('#main').innerHTML = `<div class="page-head"><div><h1>设置</h1><p>全局参数均为设计建议值，可按实际网络与需求调整</p></div></div>
    <div class="settings"><nav class="subnav" id="subnav">
      <a href="#sec-targets" class="on">推送目标</a><a href="#sec-fetch">采集与频率</a><a href="#sec-backfill">补查策略</a><a href="#sec-rsshub">RSSHub</a><a href="#sec-alert">告警</a><a href="#sec-busy">繁忙暂停</a><a href="#sec-data">数据管理</a><a href="#sec-system">系统</a></nav>
    <div id="set-form">
      ${sec('targets', icon('key') + 'Server酱³ 推送目标', 'SendKey 在本机加密保存（' + esc(S.boot.platform.startsWith('windows') ? 'Windows DPAPI，仅当前用户可解密' : 'AES-GCM 本地密钥') + '），界面与日志中始终遮蔽。可添加多个目标，任务中按需选择。', `<div id="targets"></div><button class="btn" id="add-target">${icon('plus')}添加推送目标</button>
        <div class="muted small" style="margin-top:10px">获取 SendKey：<a href="https://sc3.ft07.com/" target="_blank" rel="noopener noreferrer">sc3.ft07.com</a> · Server酱³ 与 Turbo 版的 Key 不通用。</div>`)}
      ${sec('fetch', icon('radar') + '采集与频率', '每个任务的检索间隔在任务中单独设置；这里控制全局请求预算与并发。', `<div class="grid2">
        ${num('yahoo_per_min', 'Yahoo 请求预算', '超过预算的请求会排队等待，不会静默改变任务设定', 1, 600, '次 / 分钟')}
        ${num('concurrency', '全局并发', '同时进行的检索数。检索主要是等待网络，CPU 占用很低；任务多时可适当调高', 1, 16, '个')}
        ${num('http_timeout_sec', 'HTTP 超时', '', 3, 60, '秒')}
        ${num('rsshub_per_min', 'RSSHub 请求预算', '', 1, 600, '次 / 分钟')}</div>
        ${sw('html_fallback', 'JSON 接口异常时使用 HTML 页面备用解析', '仅解析页面内嵌数据，不执行任何网页脚本')}
        <div class="grid2">
          <div class="field"><label>网络代理</label><select class="select" data-k="proxy_mode" id="proxy-mode">
            ${[['system', '跟随系统代理（推荐）'], ['none', '不使用代理（直连）'], ['manual', '手动填写']].map(([v, l]) => `<option value="${v}" ${s.proxy_mode === v ? 'selected' : ''}>${l}</option>`).join('')}</select>
            <span class="hint">“跟随系统代理”会使用 Clash、v2rayN 等工具开启的 Windows 系统代理；未开启时自动直连。本机和局域网地址（如自建 RSSHub）始终直连。当前访问 Yahoo：<b>${esc(S.boot.proxyEffective || '直连')}</b></span></div>
          <div class="field" id="proxy-url-f" ${s.proxy_mode === 'manual' ? '' : 'hidden'}><label>代理地址</label><input class="input mono" data-k="proxy_url" value="${esc(s.proxy_url || '')}" placeholder="http://127.0.0.1:7890">
            <span class="hint">支持 http:// 和 socks5://，例如 Clash 默认 http://127.0.0.1:7890</span></div>
        </div>
        <div class="callout info">${icon('info')}<span>直连时如果系统 DNS 给出的地址连不上（DNS 劫持/污染），程序会自动改用此前验证过的地址或加密 DNS 查询到的地址，并在事件日志里提示；所有连接都校验 HTTPS 证书。</span></div>`)}
      ${sec('backfill', icon('deep') + '补查策略', '索引可能延迟或乱序，程序会在边界附近保留重叠窗口，并定期复查近期结果；分页均有预算上限，不会无限翻页。', `<div class="grid2">
        ${num('overlap_min', '重叠窗口', '每轮回看上次边界之前的时长', 1, 120, '分钟')}
        ${num('initial_backfill_hours', '新任务初次回填', '首次运行回看的时长（默认不推送历史）', 0, 720, '小时')}
        ${num('deep_every_min', '深度复查间隔', '0 表示关闭；复查使用任务的补查页数预算', 0, 1440, '分钟')}
        ${num('deep_hours', '深度复查范围', '', 1, 168, '小时')}</div>`)}
      ${sec('rsshub', icon('layers') + 'RSSHub（可选）', 'RSSHub 仅用于指定账号的交叉校验与故障补充；建议自建实例并固定版本。公共实例只适合测试。不配置时 Yahoo 独立工作。', `
        <div class="field"><label>实例地址 <span class="opt">管理员配置，仅接受 http(s) 地址</span></label><input class="input" data-k="rsshub_url" value="${esc(s.rsshub_url)}" placeholder="http://127.0.0.1:1200"></div>
        ${num('rsshub_interval_sec', '账号时间线刷新周期', '与实例缓存（默认 300 秒 CACHE_EXPIRE）匹配，过高频率只会拿到缓存', 30, 86400, '秒')}
        ${num('missing_grace_min', '漏帖判定宽限期', 'RSSHub 发现但 Yahoo 未收录超过该时长才计为疑似漏帖', 1, 1440, '分钟')}`)}
      ${sec('alert', icon('alert') + '告警', '告警会发送到勾选了“接收告警”的推送目标。默认连续 3 次失败或超过 max(3×周期, 120 秒) 无成功时触发，恢复时通知一次。', `<div class="grid2">
        ${num('alert_failures', '连续失败阈值', '', 1, 50, '次')}
        ${num('alert_cooldown_min', '同类告警冷却', '', 1, 1440, '分钟')}</div>
        ${sw('daily_report', '发送每日运行报告', '')}
        <div class="field"><label>报告时间</label><input class="input" type="time" data-k="daily_report_at" value="${esc(s.daily_report_at)}" style="max-width:140px"></div>
        <div class="callout info">${icon('info')}<span>程序完全停止或电脑离线时无法自行告警；如需离线告警，可配合外部心跳监控访问 <code class="mono">/healthz</code>。</span></div>`)}
      ${sec('busy', icon('pause') + '系统繁忙时自动暂停', '玩游戏、全屏或电脑负载很高时，暂停定时检索，把资源完全让给前台；系统恢复空闲并稳定一段时间后自动继续，并补查暂停期间的内容。已排队的推送照常发送，“立即运行”不受影响。', `
        <div id="gov-status">${governorLine(S.health && S.health.governor)}</div>
        ${sw('auto_pause', '启用自动暂停', '')}
        ${sw('busy_fullscreen', '全屏游戏 / 全屏应用 / 演示模式时暂停', 'Windows 通知状态接口检测；全屏视频也会触发')}
        <div class="grid2">
          ${num('busy_cpu', '整机 CPU 占用高于', '0 表示不按 CPU 判断', 0, 100, '%')}
          ${num('busy_mem_pct', '可用内存低于', '0 表示不按内存判断', 0, 50, '%')}
          ${num('busy_hold_sec', '持续多久才暂停', '短暂峰值不会触发；全屏/指定程序最多 10 秒即暂停', 5, 600, '秒')}
          ${num('calm_sec', '恢复空闲多久后继续', '避免在暂停与运行之间来回切换', 10, 1800, '秒')}</div>
        <div class="field"><label>运行这些程序时暂停 <span class="opt">进程名，逗号或换行分隔，如 eldenring.exe</span></label>
          <textarea class="input" rows="2" data-k="busy_apps" data-list="1" placeholder="eldenring.exe, obs64.exe">${esc((s.busy_apps || []).join(', '))}</textarea></div>`)}
      ${sec('data', icon('db') + '数据管理', '查看占用、按任务/账号/时间等条件批量删除，或按建议清理。所有删除都需要你确认，只影响本程序自己的数据。', `
        <div class="auth-box">
          ${sw('auto_clean', '授权自动清理旧数据', '开启后，每 6 小时按下面的规则删除过旧的帖子命中记录（最近 7 天的数据永远不会被自动删除）。默认关闭。')}
          <div class="grid2">${num('post_retention_days', '保留最近', '发布时间早于此的帖子会被清理', 7, 36500, '天')}${num('auto_clean_max_mb', '数据库大小上限', '0 = 不限；超出时从最旧的数据开始清理', 0, 1000000, 'MB')}</div>
        </div>
        <h4 class="sub-h">${icon('clock')}清理策略组</h4>
        <p class="desc">为指定任务单独设置自动清理规则，并给每个策略起一个好记的名字。例如“画师A 只留 3 天”：选中任务 A，发布超过 3 天的命中记录每小时自动清理一次（电脑繁忙时顺延）。只删除本程序数据库里的记录，不会碰任何文件。</p>
        <div id="policies"><div class="skeleton"></div></div>
        <button class="btn" id="add-policy" type="button" style="margin-bottom:18px">${icon('plus')}新建清理策略</button>
        <div id="data-panel"></div>`)}
      ${sec('system', icon('power') + '系统', '', `
        ${S.boot.autostartSupported ? `<div class="field"><label class="switch"><input type="checkbox" id="autostart" ${S.boot.autostart ? 'checked' : ''}><span class="track"></span><span>登录 Windows 时自动在后台启动</span></label><span class="hint" style="padding-left:48px">写入当前用户启动项，无需管理员权限；启动后仅驻留托盘，不打开浏览器。</span></div>` : `<div class="callout info">${icon('info')}<span>Linux 请使用 systemd 服务实现开机启动（见 README）。</span></div>`}
        ${sw('eco_mode', '效率模式（Windows 11 EcoQoS + 低于正常优先级）', '让系统优先调度前台应用，本程序只在空闲时间片运行；重启程序后生效')}
        ${sw('auto_open_browser', '手动启动时自动打开管理界面', '')}
        <div class="grid2">${num('retention_days', '运行记录 / 日志保留', '运行记录、事件和已结束的推送记录', 1, 3650, '天')}</div>
        <div class="row" style="margin-top:4px"><button class="btn" id="backup-btn">${icon('db')}立即备份数据库</button><button class="btn danger" id="quit-btn">${icon('power')}退出后台服务</button></div>
        <div class="muted small" style="margin-top:10px">数据目录：<span class="mono">${esc(S.boot.dataDir)}</span> · 版本 ${esc(S.boot.version)} · ${esc(S.boot.platform)}</div>`)}
    </div></div>`;
  paintTargets();
  loadDataPanel();
  loadPolicies();
  $('#add-policy').onclick = () => policyDialog();
  $('#proxy-mode').addEventListener('change', (e) => { $('#proxy-url-f').hidden = e.target.value !== 'manual'; });
  const form = $('#set-form');
  const dirty = () => {
    if ($('#save-bar')) return;
    form.insertAdjacentHTML('beforeend', `<div class="save-bar" id="save-bar"><span>${icon('info')} 设置已修改，尚未保存</span><span class="row"><button class="btn" id="set-reset">撤销</button><button class="btn primary" id="set-save">保存设置</button></span></div>`);
    $('#set-reset').onclick = () => renderSettings();
    $('#set-save').onclick = saveSettings;
  };
  form.addEventListener('input', (e) => { if (e.target.dataset.k) dirty(); });
  form.addEventListener('change', (e) => { if (e.target.dataset.k) dirty(); });
  $('#add-target').onclick = () => targetDialog();
  $('#backup-btn').onclick = async (e) => { e.target.classList.add('loading'); try { const r = await api('POST', '/api/backup'); toast('备份完成：' + r.path, 'ok', 6000); } catch (err) { toast(err.message, 'bad'); } e.target.classList.remove('loading'); };
  $('#quit-btn').onclick = async () => { if (!(await confirmDialog({ title: '退出后台服务？', body: '退出后所有监控和推送都会停止，直到你再次启动程序。', ok: '退出', danger: true }))) return; await api('POST', '/api/quit'); document.body.innerHTML = '<div class="empty" style="padding-top:20vh"><div class="ill">' + icon('power') + '</div><h3>服务已退出</h3><p>可以关闭此页面。重新运行程序即可恢复监控。</p></div>'; };
  const as = $('#autostart');
  if (as) as.onchange = async () => { try { await api('POST', '/api/autostart', { enabled: as.checked }); toast(as.checked ? '已开启开机启动' : '已关闭开机启动'); } catch (err) { as.checked = !as.checked; toast(err.message, 'bad'); } };
  $('#subnav').onclick = (e) => { const a = e.target.closest('a'); if (!a) return; e.preventDefault(); $$('#subnav a').forEach((x) => x.classList.toggle('on', x === a)); $(a.getAttribute('href')).scrollIntoView({ behavior: 'smooth', block: 'start' }); };
  if (r && r.params && r.params.get('s')) setTimeout(() => { const el = $('#sec-' + r.params.get('s')); el && el.scrollIntoView(); }, 50);
}
async function saveSettings() {
  const s = { ...S.boot.settings };
  $$('#set-form [data-k]').forEach((el) => { const k = el.dataset.k; s[k] = el.dataset.list ? el.value.split(/[,，;\n]+/).map((x) => x.trim()).filter(Boolean) : el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value.trim(); });
  try { S.boot.settings = await api('PUT', '/api/settings', s); toast('设置已保存'); $('#save-bar') && $('#save-bar').remove(); }
  catch (e) { toast(e.message, 'bad', 5000); }
}
function paintTargets() {
  const el = $('#targets'); if (!el) return;
  const ts = S.boot.targets || [];
  el.innerHTML = ts.length ? ts.map((t) => `<div class="target"><div class="ti">${icon('send')}</div><div class="tm"><b>${esc(t.name)} ${t.enabled ? '' : '<span class="tag">已停用</span>'} ${t.is_alert ? '<span class="tag warn">接收告警</span>' : ''}</b>
      <small class="mono">${esc(t.key_hint || '—')}</small> <small>${t.last_ok ? ' · 最近成功 ' + esc(rel(t.last_ok)) : ''}${t.last_err ? ' · <span style="color:var(--bad)">' + esc(t.last_err) + '</span>' : ''}</small></div>
      <button class="btn sm" data-tg="test" data-id="${t.id}">${icon('send')}测试推送</button><button class="icon-btn" data-tg="edit" data-id="${t.id}" title="编辑">${icon('edit')}</button><button class="icon-btn" data-tg="del" data-id="${t.id}" title="删除">${icon('trash')}</button></div>`).join('')
    : `<div class="callout warn">${icon('alert')}<span>尚未配置推送目标。任务仍会监控并保存消息，但无法推送到手机。</span></div>`;
  el.onclick = async (e) => {
    const b = e.target.closest('[data-tg]'); if (!b) return;
    const t = ts.find((x) => x.id === +b.dataset.id);
    if (b.dataset.tg === 'edit') return targetDialog(t);
    if (b.dataset.tg === 'del') {
      if (!(await confirmDialog({ title: `删除推送目标“${t.name}”？`, body: '使用它的任务将不再向它推送，待发送的消息会被丢弃。', ok: '删除', danger: true }))) return;
      await api('DELETE', '/api/targets/' + t.id); S.boot = await api('GET', '/api/bootstrap'); paintTargets(); toast('已删除'); return;
    }
    b.classList.add('loading');
    try { await api('POST', `/api/targets/${t.id}/test`); toast('测试推送已被 Server酱³ 接收，请查看手机', 'ok', 5000); }
    catch (err) { toast('测试失败：' + err.message, 'bad', 7000); }
    b.classList.remove('loading'); S.boot = await api('GET', '/api/bootstrap'); paintTargets();
  };
}
function targetDialog(t) {
  const editing = !!t;
  const box = openModal(`<div class="m-head"><h2>${editing ? '编辑推送目标' : '添加 Server酱³ 推送目标'}</h2><button class="icon-btn" data-close>${icon('x')}</button></div>
    <div class="m-body">
      <div class="field" data-f="name"><label>名称</label><input class="input" name="name" value="${esc(t ? t.name : '我的手机')}" autofocus><span class="err"></span></div>
      <div class="field" data-f="sendkey"><label>SendKey ${editing ? '<span class="opt">留空则保持不变（当前 ' + esc(t.key_hint) + '）</span>' : ''}</label><input class="input mono" name="sendkey" placeholder="sctp12345t…" autocomplete="off" spellcheck="false"><span class="hint">格式为 sctp&lt;数字&gt;t…，程序会从中提取 UID 并调用官方接口 https://&lt;uid&gt;.push.ft07.com/send/&lt;key&gt;.send</span><span class="err"></span></div>
      <details class="adv"><summary>高级：自定义 API 基础地址</summary><div class="adv-body"><div class="field" data-f="api_url"><input class="input mono" name="api_url" value="${esc(t ? t.api_url : '')}" placeholder="https://12345.push.ft07.com"><span class="hint">一般无需填写。只接受官方域名 *.ft07.com，且不要包含 Key。</span><span class="err"></span></div></div></details>
      <div class="field"><label class="switch"><input type="checkbox" name="enabled" ${!t || t.enabled ? 'checked' : ''}><span class="track"></span><span>启用</span></label></div>
      <div class="field"><label class="switch"><input type="checkbox" name="is_alert" ${t && t.is_alert ? 'checked' : (!t && !(S.boot.targets || []).length ? 'checked' : '')}><span class="track"></span><span>接收服务告警（任务连续失败、推送积压等）</span></label></div>
    </div>
    <div class="m-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="tg-save">${editing ? '保存' : '添加'}</button></div>`, 'mid');
  $('#tg-save', box).onclick = async (e) => {
    const f = (n) => $(`[name="${n}"]`, box);
    $$('.field', box).forEach((x) => { x.classList.remove('invalid'); const er = $('.err', x); if (er) er.textContent = ''; });
    const body = { name: f('name').value, sendkey: f('sendkey').value, api_url: f('api_url').value, enabled: f('enabled').checked, is_alert: f('is_alert').checked };
    e.target.classList.add('loading');
    try {
      const saved = await api(editing ? 'PUT' : 'POST', editing ? '/api/targets/' + t.id : '/api/targets', body);
      closeModal(); S.boot = await api('GET', '/api/bootstrap'); paintTargets();
      toast(editing ? '已保存' : '已添加，建议点击“测试推送”验证');
      return saved;
    } catch (err) {
      const fld = err.data && err.data.field && $(`[data-f="${err.data.field}"]`, box);
      if (fld) { fld.classList.add('invalid'); $('.err', fld).textContent = err.message; if (err.data.field === 'api_url') $('details', box).open = true; } else toast(err.message, 'bad');
    } finally { e.target.classList.remove('loading'); }
  };
}

// ---------- cleanup policies ----------
async function loadPolicies() {
  const el = $('#policies'); if (!el) return;
  try {
    if (!S.tasks.length) S.tasks = (await api('GET', '/api/tasks')).tasks;
    S.policies = (await api('GET', '/api/data/policies')).policies;
  } catch (e) { el.innerHTML = `<div class="callout bad">${icon('alert')}<span>${esc(e.message)}</span></div>`; return; }
  const ps = S.policies;
  el.innerHTML = ps.length ? ps.map((p) => `<div class="target"><div class="ti">${icon('clock')}</div><div class="tm"><b>${esc(p.name)} ${p.enabled ? '<span class="tag ok">自动执行中</span>' : '<span class="tag">已停用</span>'}</b>
      <small>${esc(policyTargetText(p))} · 发布超过 ${p.days} 天的内容</small>
      <small>${p.last_run ? '上次执行 ' + esc(rel(new Date(p.last_run * 1000).toISOString())) + `，清理 ${p.last_deleted} 条` : '尚未执行'}${p.total_deleted ? ` · 累计 ${p.total_deleted.toLocaleString()} 条` : ''}</small></div>
      <button class="btn sm" data-pl="run" data-id="${p.id}">${icon('play')}立即执行</button><button class="icon-btn" data-pl="edit" data-id="${p.id}" title="编辑">${icon('edit')}</button><button class="icon-btn" data-pl="del" data-id="${p.id}" title="移除策略">${icon('trash')}</button></div>`).join('')
    : `<div class="callout info">${icon('info')}<span>还没有清理策略。新建一个策略，为某个任务设置“超过 N 天自动清理”。</span></div>`;
  el.onclick = async (e) => {
    const b = e.target.closest('[data-pl]'); if (!b) return;
    const p = ps.find((x) => x.id === +b.dataset.id); if (!p) return;
    if (b.dataset.pl === 'edit') return policyDialog(p);
    if (b.dataset.pl === 'del') {
      if (!(await confirmDialog({ title: `移除策略“${p.name}”？`, body: '只移除这条规则本身，不会删除任何帖子；之后将不再自动清理。', ok: '移除策略', danger: true }))) return;
      try { await api('DELETE', '/api/data/policies/' + p.id); toast('已移除策略'); } catch (err) { toast(err.message, 'bad'); }
      return loadPolicies();
    }
    let pv;
    try { pv = await api('POST', '/api/data/policies/preview', p); } catch (err) { toast(err.message, 'bad'); return; }
    if (!pv.matches) { toast('当前没有符合条件的内容需要清理'); return; }
    if (!(await confirmDialog({ title: `立即执行“${p.name}”？`, body: `将清理 ${pv.matches.toLocaleString()} 条命中记录${pv.posts ? `（其中 ${pv.posts.toLocaleString()} 条帖子不再被任何任务引用，会一并清理）` : ''}${pv.pending ? `，并取消 ${pv.pending} 条尚未发送的推送` : ''}。此操作无法撤销。`, ok: '立即清理', danger: true }))) return;
    b.classList.add('loading');
    try { const r = await api('POST', '/api/data/policies/' + p.id + '/run'); toast(`已清理 ${r.deleted} 条`, 'ok'); } catch (err) { toast(err.message, 'bad'); }
    loadPolicies(); loadDataPanel();
  };
}
function policyTargetText(p) {
  if (p.all_tasks) return '全部任务';
  const names = p.task_ids.map((id) => (S.tasks.find((t) => t.id === id) || {}).name).filter(Boolean);
  if (!names.length) return '任务已删除';
  return names.length > 3 ? names.slice(0, 3).join('、') + ` 等 ${names.length} 个任务` : names.join('、');
}
function policyDialog(p) {
  const editing = !!p;
  p = p || { name: '', enabled: true, all_tasks: false, task_ids: [], days: 3 };
  const box = openModal(`<div class="m-head"><h2>${editing ? '编辑清理策略' : '新建清理策略'}</h2><button class="icon-btn" data-close>${icon('x')}</button></div>
    <div class="m-body">
      <div class="field" data-f="name"><label>策略名称</label><input class="input" name="name" value="${esc(p.name)}" maxlength="40" placeholder="例如：画师A 只留 3 天" autofocus><span class="err"></span></div>
      <div class="field" data-f="tasks"><label>应用到哪些任务</label>
        <label class="check sm" style="margin-bottom:6px"><input type="checkbox" name="all_tasks" ${p.all_tasks ? 'checked' : ''}>全部任务（包括以后新建的任务）</label>
        <div class="chk-list" id="pl-tasks">${S.tasks.map((t) => `<label class="check sm"><input type="checkbox" value="${t.id}" ${p.task_ids.includes(t.id) ? 'checked' : ''}>${esc(t.name)} <span class="muted small">${t.match_count}</span></label>`).join('') || '<span class="muted small">暂无任务</span>'}</div><span class="err"></span></div>
      <div class="field" data-f="days"><label>清理发布超过多少天的内容</label><div class="row"><input class="input" type="number" name="days" min="1" max="3650" value="${p.days}" style="max-width:120px"><span class="muted">天</span>
        <span class="seg" id="pl-quick">${[1, 3, 7, 30, 90].map((n) => `<button type="button" data-d="${n}">${n} 天</button>`).join('')}</span></div>
        <span class="hint">按帖子的发布时间计算。同一帖子若还被其他任务命中，只清理本任务的记录，帖子会保留给其他任务。</span><span class="err"></span></div>
      <div class="field"><label class="switch"><input type="checkbox" name="enabled" ${p.enabled ? 'checked' : ''}><span class="track"></span><span>自动执行（每小时一次）</span></label></div>
      <div id="pl-preview" class="muted small"></div>
    </div>
    <div class="m-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="pl-save">${editing ? '保存' : '创建策略'}</button></div>`, 'mid');
  const f = (n) => $(`[name="${n}"]`, box);
  const read = () => ({ name: f('name').value, enabled: f('enabled').checked, all_tasks: f('all_tasks').checked, task_ids: $$('#pl-tasks input:checked', box).map((c) => Number(c.value)), days: Number(f('days').value) });
  const syncAll = () => { $('#pl-tasks', box).style.opacity = f('all_tasks').checked ? '.45' : ''; $$('#pl-tasks input', box).forEach((c) => { c.disabled = f('all_tasks').checked; }); };
  let timer;
  const preview = () => { clearTimeout(timer); timer = setTimeout(async () => {
    const body = read(); const el = $('#pl-preview', box); if (!el) return;
    if (!body.all_tasks && !body.task_ids.length) { el.textContent = ''; return; }
    try { const pv = await api('POST', '/api/data/policies/preview', { ...body, name: body.name || '预览' }); el.innerHTML = pv.matches ? `${icon('info')} 按当前数据，首次执行会清理 <b>${pv.matches.toLocaleString()}</b> 条命中记录。` : `${icon('check')} 按当前数据，暂时没有需要清理的内容。`; }
    catch { el.textContent = ''; }
  }, 250); };
  syncAll(); preview();
  box.addEventListener('change', () => { syncAll(); preview(); });
  f('days').addEventListener('input', preview);
  $('#pl-quick', box).onclick = (e) => { const b = e.target.closest('[data-d]'); if (!b) return; f('days').value = b.dataset.d; preview(); };
  $('#pl-save', box).onclick = async (e) => {
    const body = read();
    $$('.field', box).forEach((x) => { x.classList.remove('invalid'); const er = $('.err', x); if (er) er.textContent = ''; });
    const fail = (fld, msg) => { const x = $(`[data-f="${fld}"]`, box); x.classList.add('invalid'); $('.err', x).textContent = msg; };
    if (!body.name.trim()) return fail('name', '请给策略取一个名字');
    if (!body.all_tasks && !body.task_ids.length) return fail('tasks', '请至少选择一个任务，或勾选“全部任务”');
    if (!(body.days >= 1 && body.days <= 3650)) return fail('days', '请输入 1–3650 之间的天数');
    e.target.classList.add('loading');
    try {
      await api(editing ? 'PUT' : 'POST', editing ? '/api/data/policies/' + p.id : '/api/data/policies', body);
      closeModal(); toast(editing ? '策略已保存' : '策略已创建' + (body.enabled ? '，将在一小时内首次执行' : ''), 'ok'); loadPolicies();
    } catch (err) {
      const m = err.message || '';
      if (m.includes('名')) fail('name', m); else if (m.includes('任务')) fail('tasks', m); else if (m.includes('天')) fail('days', m); else toast(m, 'bad');
    } finally { e.target.classList.remove('loading'); }
  };
}

// ---------- data management ----------
const KIND_LABEL = { original: '原创', reply: '回复', quote: '引用', repost: '转发', unknown: '未知类型' };
function fmtBytes(b) { if (!b) return '0 B'; const u = ['B', 'KB', 'MB', 'GB']; let i = 0; while (b >= 1024 && i < 3) { b /= 1024; i++; } return b.toFixed(i ? 1 : 0) + ' ' + u[i]; }
function fmtDay(unix) { if (!unix) return '—'; const d = new Date(unix * 1000); return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }
function scopeText(sc) {
  const parts = [];
  if (sc.task_ids && sc.task_ids.length) parts.push('任务：' + sc.task_ids.map((id) => (S.tasks.find((t) => t.id === id) || { name: '#' + id }).name).join('、'));
  if (sc.accounts && sc.accounts.length) parts.push('账号：' + sc.accounts.map((a) => '@' + a.replace(/^@/, '')).join('、'));
  if (sc.kinds && sc.kinds.length) parts.push('类型：' + sc.kinds.map((k) => KIND_LABEL[k] || k).join('、'));
  if (sc.source === 'rsshub_only') parts.push('仅 RSSHub 发现（疑似漏帖）');
  if (sc.q) parts.push('正文包含“' + sc.q + '”');
  if (sc.from) parts.push('发布于 ' + fmtDay(sc.from) + ' 之后');
  if (sc.to) parts.push('发布于 ' + fmtDay(sc.to) + ' 之前');
  return parts.join('；');
}
// deleteFlow previews a scope, explains exactly what goes, and deletes only
// after an explicit confirmation. Resolves to the delete result or null.
async function deleteFlow(scope, title = '删除消息记录') {
  let pv;
  try { pv = await api('POST', '/api/data/preview', scope); } catch (e) { toast(e.message, 'bad'); return null; }
  if (!pv.matches) { toast('没有符合条件的记录', 'warn'); return null; }
  return new Promise((resolve) => {
    const big = pv.matches >= 1000;
    const box = openModal(`<div class="m-head"><h2>${icon('trash')}${esc(title)}</h2><button class="icon-btn" data-a="no" aria-label="关闭">${icon('x')}</button></div>
      <div class="m-body">
        <div class="callout warn">${icon('alert')}<span>删除只影响本程序数据库里的记录，不会删除电脑上的其他任何文件。删除后，近期帖子即使被再次检索到也不会重新出现或重复推送。</span></div>
        <dl class="kv" style="margin-bottom:12px">
          <dt>条件</dt><dd style="text-align:left">${esc(scopeText(scope))}</dd>
          <dt>命中记录</dt><dd><b>${pv.matches.toLocaleString()}</b> 条${pv.truncated ? '以上' : ''}</dd>
          <dt>随之删除的帖子</dt><dd>${pv.posts.toLocaleString()} 条 <span class="muted small">（其他任务仍命中的帖子会保留）</span></dd>
          <dt>发布时间范围</dt><dd>${fmtDay(pv.oldest_at)} ~ ${fmtDay(pv.newest_at)}</dd>
          <dt>约释放</dt><dd>${fmtBytes(pv.bytes)}</dd>
          ${pv.pending ? `<dt>待发送推送</dt><dd style="color:var(--warn)">${pv.pending} 条将取消发送</dd>` : ''}
        </dl>
        <label class="check"><input type="checkbox" id="del-backup" ${big ? 'checked' : ''}>删除前先备份数据库（data\\backups）</label>
      </div>
      <div class="m-foot"><button class="btn" data-a="no">取消</button><button class="btn danger" data-a="yes">${icon('trash')}确认删除 ${pv.matches.toLocaleString()} 条</button></div>`);
    S.confirmResolve = () => resolve(null);
    box.addEventListener('click', async (e) => {
      const a = e.target.closest('[data-a]'); if (!a) return;
      if (a.dataset.a === 'no') { closeModal(); resolve(null); return; }
      a.classList.add('loading'); a.disabled = true;
      try {
        const r = await api('POST', '/api/data/delete', { scope, backup: $('#del-backup').checked });
        closeModal(); toast(`已删除 ${r.deleted.toLocaleString()} 条记录` + (r.backup ? `（已备份为 ${r.backup}）` : ''), 'ok', 5000); resolve(r);
      } catch (err) { a.classList.remove('loading'); a.disabled = false; toast(err.message, 'bad', 6000); }
    });
  });
}

async function loadDataPanel() {
  const el = $('#data-panel'); if (!el) return;
  el.innerHTML = '<div class="skeleton"></div>';
  if (!S.tasks.length) S.tasks = (await api('GET', '/api/tasks')).tasks;
  let d;
  try { d = await api('GET', '/api/data'); } catch (e) { el.innerHTML = `<div class="callout bad">${icon('alert')}<span>${esc(e.message)}</span></div>`; return; }
  const st = d.storage;
  const TL = { posts: '帖子正文', task_matches: '任务命中', observations: '检索观测（增量边界）', outbox: '推送记录', runs: '运行记录', events: '事件日志', tombstones: '删除标记', checkpoints: '检索进度' };
  const total = st.tables.reduce((a, t) => a + t.bytes, 0) || 1;
  const sized = st.tables.some((t) => t.bytes > 0);
  el.innerHTML = `
    <div class="data-sum">
      <div><span class="k">数据库文件</span><b>${fmtBytes(st.file_bytes)}</b></div>
      <div><span class="k">可回收空间</span><b>${fmtBytes(st.free_bytes)}</b></div>
      <div><span class="k">WAL 日志</span><b>${fmtBytes(st.wal_bytes)}</b></div>
      <div><span class="k">备份</span><b>${d.backups.length} 份 · ${fmtBytes(d.backups.reduce((a, b) => a + b.size, 0))}</b></div>
    </div>
    <table class="tbl compact"><thead><tr><th>类别</th><th class="num">条数</th>${sized ? '<th class="num">占用</th><th style="width:30%"></th>' : ''}</tr></thead><tbody>
      ${st.tables.map((t) => `<tr><td>${esc(TL[t.name] || t.name)}</td><td class="num">${t.rows.toLocaleString()}</td>${sized ? `<td class="num">${fmtBytes(t.bytes)}</td><td><div class="meter" style="margin:4px 0"><i style="width:${(100 * t.bytes / total).toFixed(1)}%"></i></div></td>` : ''}</tr>`).join('')}
    </tbody></table>

    <h4 class="sub-h">${icon('check')}智能清理建议</h4>
    <p class="desc">根据当前数据给出的建议。<b>不会自动执行</b>：勾选你同意的项目，确认后才会清理；每一项都只删除本程序数据库中的对应记录（备份文件仅限 data\\backups 中本程序创建的 xmonitor-*.db）。</p>
    ${d.suggestions.length ? `<div class="sugg" id="sugg">${d.suggestions.map((s, i) => `<label class="sugg-item"><input type="checkbox" data-i="${i}" ${s.default ? 'checked' : ''}>
        <div><b>${esc(s.title)}</b>${s.count ? ` <span class="tag">${s.count.toLocaleString()} 条</span>` : ''}${s.bytes ? ` <span class="tag">约 ${fmtBytes(s.bytes)}</span>` : ''}<div class="muted small">${esc(s.detail)}</div></div></label>`).join('')}</div>
      <div class="row" style="margin-top:10px"><button class="btn primary" id="sugg-run">${icon('check')}清理所选项目</button></div>` : `<div class="callout info">${icon('info')}<span>暂时没有需要清理的内容，数据库状态良好。</span></div>`}

    <h4 class="sub-h">${icon('filter')}按条件批量删除</h4>
    <p class="desc">选择要删除的范围（条件之间为“且”），先预览影响范围再确认。也可以在“消息”页筛选后直接“删除筛选结果”。</p>
    <div class="grid2">
      <div class="field"><label>任务 <span class="opt">可多选，留空表示所有任务</span></label>
        <div class="chk-list" id="dm-tasks">${S.tasks.map((t) => `<label class="check sm"><input type="checkbox" value="${t.id}">${esc(t.name)} <span class="muted small">${t.match_count}</span></label>`).join('') || '<span class="muted small">暂无任务</span>'}</div></div>
      <div class="field"><label>帖子类型 <span class="opt">留空表示全部</span></label>
        <div class="chk-list" id="dm-kinds">${Object.entries(KIND_LABEL).map(([k, l]) => `<label class="check sm"><input type="checkbox" value="${k}">${l}</label>`).join('')}</div></div>
      <div class="field"><label>账号 <span class="opt">逗号分隔</span></label><input class="input" id="dm-accounts" placeholder="@foo, @bar"></div>
      <div class="field"><label>正文包含</label><input class="input" id="dm-q" placeholder="关键词"></div>
      <div class="field"><label>发布时间早于</label><div class="row"><input class="input" type="date" id="dm-to" style="max-width:180px">
        <span class="seg" id="dm-quick">${[[30, '30 天前'], [90, '90 天前'], [180, '半年前'], [365, '一年前']].map(([n, l]) => `<button type="button" data-d="${n}">${l}</button>`).join('')}</span></div></div>
      <div class="field"><label>发布时间晚于 <span class="opt">可选</span></label><input class="input" type="date" id="dm-from" style="max-width:180px"></div>
    </div>
    <label class="check sm" style="margin-bottom:10px"><input type="checkbox" id="dm-rssonly">仅 RSSHub 发现、Yahoo 未收录的帖子</label>
    <div class="row"><button class="btn danger" id="dm-run">${icon('trash')}预览并删除…</button></div>

    <h4 class="sub-h">${icon('clock')}记录类数据</h4>
    <p class="desc">运行记录、事件日志和已结束的推送记录不影响帖子本身。</p>
    <div class="row wrap">${[['runs', '运行记录'], ['events', '事件日志'], ['outbox', '已结束推送']].map(([k, l]) => `<span class="purge"><span>${l}</span><select class="select sm" data-pk="${k}"><option value="7">7 天前</option><option value="30" selected>30 天前</option><option value="0">全部</option></select><button class="btn sm" data-purge="${k}">清理</button></span>`).join('')}</div>

    <h4 class="sub-h">${icon('db')}备份文件</h4>
    ${d.backups.length ? `<table class="tbl compact"><thead><tr><th style="width:28px"><input type="checkbox" id="bk-all"></th><th>文件</th><th class="num">大小</th><th>时间</th></tr></thead><tbody>
      ${d.backups.map((b) => `<tr><td><input type="checkbox" data-bk="${esc(b.name)}"></td><td class="mono small">${esc(b.name)}</td><td class="num">${fmtBytes(b.size)}</td><td class="small">${esc(fmtTime(b.mod_time))}</td></tr>`).join('')}</tbody></table>
      <div class="row" style="margin-top:8px"><button class="btn sm danger" id="bk-del">${icon('trash')}删除所选备份</button><span class="muted small">只会删除列表中的文件</span></div>` : '<p class="muted small">还没有备份。</p>'}
    <div class="row" style="margin-top:14px"><button class="btn" id="dm-backup">${icon('db')}立即备份</button>
      <button class="btn" id="dm-compact" ${st.free_bytes < 1 << 20 ? 'disabled' : ''}>${icon('layers')}压缩数据库（回收 ${fmtBytes(st.free_bytes)}）</button></div>`;

  const sugg = d.suggestions;
  const runSel = $('#sugg-run');
  if (runSel) runSel.onclick = async () => {
    const chosen = $$('#sugg input:checked').map((c) => sugg[Number(c.dataset.i)]);
    if (!chosen.length) { toast('请先勾选要清理的项目', 'warn'); return; }
    const hasRows = chosen.some((s) => s.kind === 'delete');
    if (!(await confirmDialog({ title: `清理 ${chosen.length} 个项目？`, body: chosen.map((s) => '· ' + s.title).join('\n') + (hasRows ? '\n\n包含帖子删除，执行前会自动备份数据库。' : ''), ok: '开始清理', danger: true }))) return;
    runSel.classList.add('loading'); runSel.disabled = true;
    let backedUp = false;
    try {
      for (const s of chosen) {
        if (s.kind === 'sweep') await api('POST', '/api/data/sweep');
        else if (s.kind === 'purge') await api('POST', '/api/data/purge', { kind: s.purge, days: s.days });
        else if (s.kind === 'backups') await api('POST', '/api/data/backups/delete', { names: s.backups });
        else if (s.kind === 'delete') { await api('POST', '/api/data/delete', { scope: s.scope, backup: !backedUp }); backedUp = true; }
      }
      if (chosen.some((s) => s.kind === 'compact')) await api('POST', '/api/data/compact');
      toast('清理完成', 'ok');
    } catch (e) { toast(e.message, 'bad', 6000); }
    loadDataPanel();
  };
  $('#dm-quick').onclick = (e) => { const b = e.target.closest('[data-d]'); if (!b) return; const d0 = new Date(Date.now() - Number(b.dataset.d) * 864e5); $('#dm-to').value = d0.getFullYear() + '-' + pad(d0.getMonth() + 1) + '-' + pad(d0.getDate()); };
  $('#dm-run').onclick = async () => {
    const day = (v) => (v ? Math.floor(new Date(v + 'T00:00:00').getTime() / 1000) : 0);
    const scope = {
      task_ids: $$('#dm-tasks input:checked').map((c) => Number(c.value)),
      kinds: $$('#dm-kinds input:checked').map((c) => c.value),
      accounts: $('#dm-accounts').value.split(/[,，\s]+/).map((s) => s.trim().replace(/^@/, '')).filter(Boolean),
      q: $('#dm-q').value.trim(), from: day($('#dm-from').value), to: day($('#dm-to').value),
      source: $('#dm-rssonly').checked ? 'rsshub_only' : '',
    };
    if (!scope.task_ids.length && !scope.kinds.length && !scope.accounts.length && !scope.q && !scope.from && !scope.to && !scope.source) { toast('请至少选择一个条件（不能一次删除全部数据）', 'warn'); return; }
    if (await deleteFlow(scope)) loadDataPanel();
  };
  $$('[data-purge]').forEach((b) => { b.onclick = async () => {
    const k = b.dataset.purge, days = Number($(`[data-pk="${k}"]`).value);
    const label = { runs: '运行记录', events: '事件日志', outbox: '已结束的推送记录' }[k];
    if (!(await confirmDialog({ title: `清理${label}？`, body: days ? `删除 ${days} 天前的${label}。` : `删除全部${label}。`, ok: '清理', danger: true }))) return;
    try { const r = await api('POST', '/api/data/purge', { kind: k, days }); toast(`已清理 ${r.deleted} 条`); loadDataPanel(); } catch (e) { toast(e.message, 'bad'); }
  }; });
  const all = $('#bk-all'); if (all) all.onchange = () => $$('[data-bk]').forEach((c) => { c.checked = all.checked; });
  const bd = $('#bk-del');
  if (bd) bd.onclick = async () => {
    const names = $$('[data-bk]:checked').map((c) => c.dataset.bk);
    if (!names.length) { toast('请先勾选备份', 'warn'); return; }
    if (!(await confirmDialog({ title: `删除 ${names.length} 份备份？`, body: names.join('\n'), ok: '删除', danger: true }))) return;
    const r = await api('POST', '/api/data/backups/delete', { names });
    if (r.error) toast(r.error, 'bad', 6000); else toast(`已删除 ${r.deleted.length} 份备份`);
    loadDataPanel();
  };
  $('#dm-backup').onclick = async (e) => { e.target.classList.add('loading'); try { const r = await api('POST', '/api/backup'); toast('备份完成：' + r.path, 'ok', 6000); } catch (err) { toast(err.message, 'bad'); } loadDataPanel(); };
  $('#dm-compact').onclick = async (e) => {
    if (!(await confirmDialog({ title: '压缩数据库？', body: '会重写数据库文件以回收空间，期间检索会短暂等待。需要与数据库大小相当的空闲磁盘空间。', ok: '压缩' }))) return;
    e.target.classList.add('loading');
    try { const r = await api('POST', '/api/data/compact'); toast(`已压缩：${fmtBytes(r.before)} → ${fmtBytes(r.after)}`); } catch (err) { toast(err.message, 'bad'); }
    loadDataPanel();
  };
}

function governorLine(g) {
  if (!g) return '';
  const sm = g.sample;
  const now = sm ? `当前 CPU ${sm.cpu_pct.toFixed(0)}% · 可用内存 ${sm.mem_avail_pct.toFixed(0)}%（${sm.mem_avail_mb} MB）${sm.fullscreen_supported ? (sm.fullscreen ? ' · 检测到全屏' : ' · 无全屏应用') : ''}${sm.app ? ' · 运行中：' + sm.app : ''}` : '正在采样…';
  const st = !g.enabled ? '已关闭' : g.busy ? `<b style="color:var(--warn)">已自动暂停</b>：${esc(g.reason)}（${esc(rel(g.since))}起）` : g.pending ? esc(g.pending) : '正常运行';
  return `<div class="gov-line">${icon('radar')}<span>状态：${st}<br><span class="muted small">${esc(now)}</span></span></div>`;
}

// ---------- task wizard ----------
const STEPS = ['监控对象', '筛选条件', '执行频率', '推送通知'];
const FIELD_STEP = { name: 0, accounts: 0, keywords: 0, raw_query: 0, range: 1, kinds: 1, source_mode: 1, interval: 2, active: 2, pages: 2, push_mode: 3, targets: 3, max_per_round: 3 };
const PRESET_WORDS = ['色紙', '直筆', '抽選', '通販', 'BOOTH', 'Skeb', '募集', '受注', '再販', '予約'];
const INTERVAL_PRESETS = [[15, '15 秒'], [30, '30 秒'], [60, '1 分钟'], [300, '5 分钟'], [900, '15 分钟'], [3600, '1 小时']];

function blankTask() {
  return { name: '', enabled: true, accounts: [], all_words: [], any_words: [], none_words: [], raw_query: '', kinds: [], media_only: false, source_mode: 'yahoo',
    range_kind: 'relative', range_value: 24, range_unit: 'h', range_start: null, range_end: null, interval_sec: 30, active_from: '', active_to: '', end_at: null,
    max_pages: 3, backfill_pages: 10, notify_enabled: true, push_mode: 'instant', targets: [], tags: '', push_history: false, max_per_round: 5 };
}
async function editTask(id) {
  try { const { task } = await api('GET', '/api/tasks/' + id); openWizard(task); } catch (e) { toast(e.message, 'bad'); }
}
async function openWizard(task) {
  if (!S.boot) S.boot = await api('GET', '/api/bootstrap');
  const t = task ? JSON.parse(JSON.stringify(task)) : blankTask();
  if (!task) { const ts = S.boot.targets.filter((x) => x.enabled); t.targets = ts.length ? [ts[0].id] : []; t.notify_enabled = ts.length > 0; }
  let mode = t.raw_query ? 'raw' : (t.accounts.length && (t.all_words.length || t.any_words.length)) ? 'both' : (t.accounts.length || !task) ? 'account' : 'keyword';
  if (!task) mode = 'account';
  let unit = t.interval_sec % 3600 === 0 && t.interval_sec >= 3600 ? 3600 : t.interval_sec % 60 === 0 && t.interval_sec >= 60 ? 60 : 1;
  S.wizard = { t, mode, step: 0, editing: !!task, dirty: false, unit, errors: {}, nameTouched: !!task, visited: new Set([0]) };
  openModal(`<div class="m-head"><h2>${task ? '编辑任务' : '新建监控任务'}</h2><span class="muted small">${task ? '修改检索规则后不会重推历史消息' : '按步骤填写，右侧实时预览'}</span><button class="icon-btn" id="wz-x">${icon('x')}</button></div>
    <div class="wizard"><div class="wz-main"><div class="wz-steps" id="wz-steps"></div><div class="wz-body" id="wz-body"></div>
      <div class="m-foot"><div class="left" id="wz-left"></div><button class="btn" id="wz-prev">上一步</button><button class="btn primary" id="wz-next">下一步</button></div></div>
    <aside class="wz-side"><div class="wz-side-head"><h4>${icon('search')}查询预览</h4><span class="muted small">规则摘要、负载估算与试检索</span></div><div class="wz-side-body" id="wz-side"></div></aside></div>`, 'wide');
  $('#wz-x').onclick = wizardClose;
  $('#wz-prev').onclick = () => wizardGo(S.wizard.step - 1);
  $('#wz-next').onclick = () => (S.wizard.step === STEPS.length - 1 ? wizardSave() : wizardGo(S.wizard.step + 1));
  $('#wz-steps').onclick = (e) => { const b = e.target.closest('[data-step]'); if (b) wizardGo(+b.dataset.step); };
  paintWizard();
}
async function wizardClose() {
  if (S.wizard && S.wizard.dirty && !(await confirmDialogKeep('放弃未保存的修改？', '关闭后本次填写的内容将丢失。'))) return;
  closeModal();
}
// A confirm that preserves the wizard underneath (stacked).
function confirmDialogKeep(title, body) {
  return new Promise((resolve) => {
    const wrap = document.createElement('div');
    wrap.className = 'modal-wrap';
    wrap.style.zIndex = 70;
    wrap.innerHTML = `<div class="modal-mask"></div><section class="modal"><div class="confirm-body"><div class="ci">${icon('alert')}</div><div><h3>${esc(title)}</h3><p>${esc(body)}</p></div></div>
      <div class="m-foot"><button class="btn" data-a="no">继续编辑</button><button class="btn danger" data-a="yes">放弃</button></div></section>`;
    document.body.appendChild(wrap);
    $('[data-a="no"]', wrap).focus();
    wrap.addEventListener('click', (e) => { const a = e.target.closest('[data-a]'); if (!a && !e.target.matches('.modal-mask')) return; wrap.remove(); resolve(!!a && a.dataset.a === 'yes'); });
  });
}
function wizardGo(step) {
  const W = S.wizard;
  if (step < 0 || step >= STEPS.length) return;
  if (step > W.step) { const errs = validateStep(W.step); if (Object.keys(errs).length) { W.errors = errs; paintWizard(); return; } }
  W.errors = {}; W.step = step; W.visited.add(step); paintWizard(); $('#wz-body').scrollTop = 0;
}
function suggestName(W) {
  const t = W.t;
  const acc = t.accounts.slice(0, 2).map((a) => '@' + a).join(' ');
  const kw = (W.mode === 'raw' ? [t.raw_query] : [...t.all_words, ...t.any_words]).slice(0, 2).join(' ');
  return [acc, kw].filter(Boolean).join(' · ').slice(0, 40);
}
function validateStep(step) {
  const W = S.wizard, t = W.t, e = {};
  if (step === 0) {
    if (W.mode === 'raw') { if (!t.raw_query.trim()) e.raw_query = '请输入高级查询表达式'; else if (!/[^\s()]/.test(t.raw_query.replace(/\bOR\b|\bAND\b|-\S+/g, ''))) e.raw_query = '至少需要一个正向条件，不能只有排除或运算符'; }
    else {
      if ((W.mode === 'account' || W.mode === 'both') && !t.accounts.length) e.accounts = '请至少添加一个账号';
      if ((W.mode === 'keyword' || W.mode === 'both') && !t.all_words.length && !t.any_words.length) e.keywords = t.none_words.length ? '只有排除词无法检索，请添加包含关键词' : '请至少添加一个包含关键词';
      const bad = t.accounts.find((a) => !/^[A-Za-z0-9_]{1,15}$/.test(a)); if (bad) e.accounts = `“${bad}” 不是有效的用户名（1–15 位字母、数字、下划线）`;
    }
    if (!t.name.trim()) e.name = '请填写任务名称';
  }
  if (step === 1) {
    if (t.range_kind === 'relative' && !(t.range_value > 0)) e.range = '请填写正数';
    if (t.range_kind === 'fixed' && !t.range_start && !t.range_end) e.range = '请至少设置开始或结束时间';
    if (t.range_kind === 'fixed' && t.range_start && t.range_end && new Date(t.range_end) <= new Date(t.range_start)) e.range = '结束时间必须晚于开始时间';
    if (t.source_mode !== 'yahoo' && !t.accounts.length) e.source_mode = 'RSSHub 需要指定账号';
  }
  if (step === 2) {
    if (!(t.interval_sec >= 5)) e.interval = '检索间隔至少 5 秒';
    if ((t.active_from && !t.active_to) || (!t.active_from && t.active_to)) e.active = '请同时填写开始和结束';
  }
  if (step === 3) { if (t.notify_enabled && !t.targets.length) e.targets = '请选择至少一个推送目标，或关闭推送'; }
  return e;
}
function applyMode(W) {
  const t = W.t;
  if (W.mode === 'account') { t.all_words = []; t.any_words = []; t.raw_query = ''; }
  if (W.mode === 'keyword') { t.accounts = []; t.raw_query = ''; if (t.source_mode !== 'yahoo') t.source_mode = 'yahoo'; }
  if (W.mode === 'both') t.raw_query = '';
  if (W.mode === 'raw') { t.accounts = []; t.all_words = []; t.any_words = []; }
}
function errHTML(k) { const m = S.wizard.errors[k]; return m ? `<span class="err">${esc(m)}</span>` : ''; }
function inv(k) { return S.wizard.errors[k] ? 'invalid' : ''; }
function chipsHTML(key, items, cls, ph) {
  return `<div class="chips" data-chips="${key}">${items.map((v, i) => `<span class="chip ${cls}">${esc(key === 'accounts' ? '@' + v : v)}<button type="button" data-rm="${key}:${i}" aria-label="移除">${icon('x')}</button></span>`).join('')}<input data-chip-input="${key}" placeholder="${esc(items.length ? '' : ph)}" autocomplete="off"></div>`;
}
function paintWizard() {
  const W = S.wizard; if (!W) return;
  const t = W.t;
  const doneStep = (i) => W.visited.has(i) && i !== W.step && !Object.keys(validateStepSilent(i)).length;
  $('#wz-steps').innerHTML = STEPS.map((s, i) => `${i ? '<span class="wz-sep"></span>' : ''}<button class="wz-step ${i === W.step ? 'on' : ''} ${doneStep(i) ? 'done' : ''} ${Object.keys(W.errors).some((k) => FIELD_STEP[k] === i) ? 'bad' : ''}" data-step="${i}"><em>${doneStep(i) ? '✓' : i + 1}</em>${s}</button>`).join('');
  $('#wz-prev').style.visibility = W.step ? 'visible' : 'hidden';
  $('#wz-next').innerHTML = W.step === STEPS.length - 1 ? (W.editing ? icon('check') + '保存修改' : icon('play') + '保存并启动') : '下一步';
  $('#wz-left').innerHTML = W.step < STEPS.length - 1 ? `<button class="btn ghost sm" id="wz-quick">${W.editing ? '直接保存' : '使用默认设置，直接创建'}</button>` : '';
  const q = $('#wz-quick'); if (q) q.onclick = wizardSave;
  const body = $('#wz-body');
  if (W.step === 0) body.innerHTML = step0(W);
  if (W.step === 1) body.innerHTML = step1(W);
  if (W.step === 2) body.innerHTML = step2(W);
  if (W.step === 3) body.innerHTML = step3(W);
  bindWizard();
  updatePreview();
}
function validateStepSilent(i) { return validateStep(i); }

function step0(W) {
  const t = W.t;
  const modes = [['account', 'user', '指定账号', '监控一个或多个账号的全部公开动态'], ['keyword', 'hash', '关键词', '全站搜索包含关键词的帖子'], ['both', 'combo', '账号 + 关键词', '只关注某些账号里提到关键词的帖子'], ['raw', 'code', '高级查询', '直接输入 Yahoo 搜索表达式']];
  return `<h4>你想监控什么？</h4><p class="lead">至少需要一个账号或一个包含关键词；不允许无条件检索。</p>
    <div class="modes">${modes.map(([k, ic, l, d]) => `<button type="button" class="mode ${W.mode === k ? 'on' : ''}" data-mode="${k}"><span class="mi">${icon(ic)}</span><b>${l}</b><small>${d}</small></button>`).join('')}</div>
    ${W.mode === 'account' || W.mode === 'both' ? `<div class="field ${inv('accounts')}"><label>${icon('user')}账号 <span class="opt">多个账号为“或”关系；支持粘贴 @用户名 或主页链接</span></label>
      ${chipsHTML('accounts', t.accounts, '', '输入用户名后按回车，例如 konpe0217')}${errHTML('accounts')}</div>` : ''}
    ${W.mode === 'keyword' || W.mode === 'both' ? `
      <div class="field ${inv('keywords')}"><label>包含任一关键词 <span class="opt">命中其中任何一个即可（OR）</span></label>${chipsHTML('any_words', t.any_words, 'any', '例如 色紙、通販、BOOTH，回车添加')}
        <div class="preset-row"><span class="muted small">日本通贩常用：</span>${PRESET_WORDS.map((w) => `<button type="button" class="preset" data-preset="${esc(w)}">+ ${esc(w)}</button>`).join('')}</div>${errHTML('keywords')}</div>
      <div class="field"><label>必须同时包含 <span class="opt">可选，全部出现才算命中（AND）</span></label>${chipsHTML('all_words', t.all_words, '', '例如 直筆')}</div>` : ''}
    ${W.mode === 'raw' ? `<div class="field ${inv('raw_query')}"><label>${icon('code')}Yahoo 查询表达式</label><input class="input mono" data-bind="raw_query" value="${esc(t.raw_query)}" placeholder='例如 id:konpe0217 (色紙 OR 通販) -RT'>
      <span class="hint">空格 = 并且；OR = 或者；id:用户名 = 指定账号。复杂语法请先用右侧“试检索”验证；排除词也可在下方单独填写，由本地再次过滤。</span>${errHTML('raw_query')}</div>` : ''}
    <div class="field"><label>排除词 <span class="opt">可选，出现任意一个就忽略（本地过滤）</span></label>${chipsHTML('none_words', t.none_words, 'neg', '例如 交換、譲渡')}</div>
    <div class="field ${inv('name')}"><label>任务名称</label><input class="input" data-bind="name" value="${esc(t.name)}" placeholder="自动根据账号/关键词生成，可修改" maxlength="60">${errHTML('name')}</div>`;
}
function step1(W) {
  const t = W.t;
  const dt = (v) => (v ? new Date(new Date(v).getTime() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16) : '');
  return `<h4>筛选条件</h4><p class="lead">按帖子的发布时间（created_at）过滤，与检索频率相互独立。上游 Yahoo 约覆盖最近一个月。</p>
    <div class="field ${inv('range')}"><label>${icon('filter')}发布时间范围</label>
      <div class="seg" data-seg="range_kind">${[['relative', '最近一段时间'], ['fixed', '固定区间'], ['all', '不限']].map(([k, l]) => `<button type="button" data-v="${k}" class="${t.range_kind === k ? 'on' : ''}">${l}</button>`).join('')}</div>
      ${t.range_kind === 'relative' ? `<div class="row" style="margin-top:8px"><span>最近</span><input class="input" type="number" min="1" data-bind="range_value" data-num value="${esc(t.range_value)}" style="width:110px"><select class="select" data-bind="range_unit" style="width:110px">${[['m', '分钟'], ['h', '小时'], ['d', '天']].map(([k, l]) => `<option value="${k}" ${t.range_unit === k ? 'selected' : ''}>${l}</option>`).join('')}</select>
        <span class="preset-row">${[[30, 'm', '30 分钟'], [6, 'h', '6 小时'], [24, 'h', '24 小时'], [3, 'd', '3 天'], [7, 'd', '7 天']].map(([v, u, l]) => `<button type="button" class="preset" data-range="${v}${u}">${l}</button>`).join('')}</span></div>
        <span class="hint">相对时间每轮重新计算；超出窗口的旧帖不会被视为命中。</span>` : ''}
      ${t.range_kind === 'fixed' ? `<div class="grid2" style="margin-top:8px"><div><span class="hint">开始</span><input class="input" type="datetime-local" data-dt="range_start" value="${dt(t.range_start)}"></div><div><span class="hint">结束（可空）</span><input class="input" type="datetime-local" data-dt="range_end" value="${dt(t.range_end)}"></div></div><span class="hint">固定区间结束后不会自动扩大；时间段搜索不保证能找回上游未收录的内容。</span>` : ''}
      ${t.range_kind === 'all' ? `<span class="hint">不限发布时间（实际受上游约一个月的覆盖限制）。</span>` : ''}
      ${errHTML('range')}</div>
    <div class="field ${inv('kinds')}"><label>帖子类型 <span class="opt">不选 = 全部；来源无法判定的类型标为未知并保留</span></label>
      <div class="row">${[['original', '原帖'], ['reply', '回复'], ['quote', '引用']].map(([k, l]) => `<label class="check"><input type="checkbox" data-kind="${k}" ${t.kinds.includes(k) ? 'checked' : ''}>${l}</label>`).join('')}
      <label class="check"><input type="checkbox" data-bind="media_only" ${t.media_only ? 'checked' : ''}>${icon('image')}仅含图片/视频</label></div>
      <span class="hint">Yahoo 实时搜索不收录纯转发（RT）。“仅含图片”可能漏掉纯文字公告，默认不建议开启。</span></div>
    <div class="field ${inv('source_mode')}"><label>${icon('layers')}数据来源</label>
      <div class="seg" data-seg="source_mode">${[['yahoo', 'Yahoo（推荐）'], ['yahoo+rsshub', 'Yahoo + RSSHub 校验'], ['rsshub', '仅 RSSHub']].map(([k, l]) => `<button type="button" data-v="${k}" class="${t.source_mode === k ? 'on' : ''}" ${k !== 'yahoo' && !t.accounts.length ? 'disabled title="需要指定账号"' : ''}>${l}</button>`).join('')}</div>
      <span class="hint">${t.source_mode === 'yahoo' ? '主数据源，无需额外部署。' : S.boot.settings.rsshub_url ? 'RSSHub 用于账号时间线交叉校验，发现 Yahoo 漏收的帖子会正常入库并推送。' : '<span style="color:#b45309">尚未在设置中配置 RSSHub 地址，RSSHub 部分将不会运行。</span>'}</span>${errHTML('source_mode')}</div>`;
}
function step2(W) {
  const t = W.t;
  const val = t.interval_sec / W.unit;
  const dt = (v) => (v ? new Date(new Date(v).getTime() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16) : '');
  return `<h4>执行频率</h4><p class="lead">固定周期检索；间隔可手动填写任意正数（最少 5 秒）。同一查询在多个任务间自动合并请求。</p>
    <div class="field ${inv('interval')}"><label>${icon('clock')}检索间隔</label>
      <div class="row"><span>每</span><input class="input" type="number" min="1" step="1" id="iv-val" value="${esc(Number.isInteger(val) ? val : t.interval_sec)}" style="width:120px">
        <select class="select" id="iv-unit" style="width:100px">${[[1, '秒'], [60, '分钟'], [3600, '小时']].map(([k, l]) => `<option value="${k}" ${W.unit === k ? 'selected' : ''}>${l}</option>`).join('')}</select><span>检索一次</span></div>
      <div class="preset-row">${INTERVAL_PRESETS.map(([s, l]) => `<button type="button" class="preset" data-iv="${s}" style="${t.interval_sec === s ? 'border-color:var(--accent);color:var(--accent-text);border-style:solid' : ''}">${l}</button>`).join('')}</div>
      <span class="hint" id="iv-hint"></span>${errHTML('interval')}</div>
    <div class="field ${inv('active')}"><label class="switch"><input type="checkbox" id="act-on" ${t.active_from ? 'checked' : ''}><span class="track"></span><span>仅在每日指定时段内运行</span></label>
      ${t.active_from ? `<div class="row" style="margin-top:6px"><input class="input" type="time" data-bind="active_from" value="${esc(t.active_from)}" style="width:130px"><span>至</span><input class="input" type="time" data-bind="active_to" value="${esc(t.active_to)}" style="width:130px"><span class="hint">本地时间，支持跨午夜（如 22:00 至 06:00）</span></div>` : ''}${errHTML('active')}</div>
    <div class="field"><label class="switch"><input type="checkbox" id="end-on" ${t.end_at ? 'checked' : ''}><span class="track"></span><span>到期后自动停用任务</span></label>
      ${t.end_at ? `<input class="input" type="datetime-local" data-dt="end_at" value="${dt(t.end_at)}" style="max-width:260px;margin-top:6px"><span class="hint">适合抽选、限时通贩等有截止时间的活动。</span>` : ''}</div>
    <details class="adv" ${W.errors.pages ? 'open' : ''}><summary>高级：分页预算</summary><div class="adv-body"><div class="grid2">
      <div class="field"><label>常规每轮最多翻页</label><input class="input" type="number" min="1" max="10" data-bind="max_pages" data-num value="${esc(t.max_pages)}"><span class="hint">每页最多 40 条；遇到已知边界会提前停止</span></div>
      <div class="field"><label>补查最多翻页</label><input class="input" type="number" min="1" max="30" data-bind="backfill_pages" data-num value="${esc(t.backfill_pages)}"><span class="hint">用于初次回填、深度复查和缺口补查</span></div></div>${errHTML('pages')}</div></details>`;
}
function step3(W) {
  const t = W.t;
  const ts = S.boot.targets || [];
  return `<h4>推送通知</h4><p class="lead">命中后通过 Server酱³ 推送到手机。同一帖子被多个任务命中时，同一目标只推送一次并合并标签。</p>
    <div class="field"><label class="switch"><input type="checkbox" data-bind="notify_enabled" ${t.notify_enabled ? 'checked' : ''}><span class="track"></span><span><b>开启推送</b></span></label>
      <span class="hint" style="padding-left:48px">关闭后仍会监控并保存命中的消息，可在“消息”页查看。</span></div>
    ${!t.notify_enabled && !ts.length ? `<div class="callout info">${icon('info')}<span>想在手机上收到通知？<a href="#" id="wz-add-target">添加 Server酱³ SendKey</a> 后开启推送（只需一次）。</span></div>` : ''}
    ${t.notify_enabled ? `
      <div class="field ${inv('targets')}"><label>${icon('send')}推送目标</label>
        ${ts.length ? `<div class="row">${ts.map((x) => `<label class="check"><input type="checkbox" data-target="${x.id}" ${t.targets.includes(x.id) ? 'checked' : ''}>${esc(x.name)} <span class="muted small mono">${esc(x.key_hint)}</span></label>`).join('')}</div>`
          : `<div class="callout warn">${icon('alert')}<span>还没有推送目标。<a href="#" id="wz-add-target">现在添加 Server酱³ SendKey</a>，或先关闭推送。</span></div>`}${errHTML('targets')}</div>
      <div class="field"><label>推送方式</label><div class="seg" data-seg="push_mode"><button type="button" data-v="instant" class="${t.push_mode === 'instant' ? 'on' : ''}">每条即时推送</button><button type="button" data-v="digest" class="${t.push_mode === 'digest' ? 'on' : ''}">合并为摘要</button></div>
        <span class="hint">${t.push_mode === 'instant' ? '每条命中单独推送；单轮超过上限的部分自动合并为一条摘要，避免刷屏。' : '同一轮命中的多条消息合并为一条推送（每条摘要最多 10 条）。适合热门关键词。'}</span></div>
      <div class="grid2">
        <div class="field"><label>推送标签 <span class="opt">可选，显示在通知标题中</span></label><input class="input" data-bind="tags" value="${esc(t.tags)}" placeholder="${esc(t.name || '例如 色纸')}"><span class="hint">多个标签用竖线 | 分隔</span></div>
        ${t.push_mode === 'instant' ? `<div class="field ${inv('max_per_round')}"><label>每轮即时推送上限</label><div class="row"><input class="input" type="number" min="1" max="50" data-bind="max_per_round" data-num value="${esc(t.max_per_round)}" style="width:110px"><span class="muted">条</span></div>${errHTML('max_per_round')}</div>` : '<div></div>'}
      </div>
      <div class="field"><label class="switch"><input type="checkbox" data-bind="push_history" ${t.push_history ? 'checked' : ''}><span class="track"></span><span>首次运行时也推送已有的历史帖子</span></label>
        <span class="hint" style="padding-left:48px">默认关闭：只推送任务${W.editing ? '规则修改' : '创建'}之后发布的帖子，历史帖子仅入库。离线期间发布的帖子在恢复后会补推。</span></div>` : ''}
    <div class="summary-line" style="margin-top:6px"><span class="lbl">通知预览</span><b>[${esc((t.tags || t.name || '标签').split('|')[0])}] @${esc(t.accounts[0] || 'username')} 发布新动态</b><div class="muted small">正文摘要 · 发布时间（本地 / JST）· 原帖链接 · 任务名称</div></div>`;
}
function bindWizard() {
  const W = S.wizard, t = W.t, body = $('#wz-body');
  const mark = () => { W.dirty = true; };
  body.onclick = (e) => {
    const m = e.target.closest('[data-mode]');
    if (m) { W.mode = m.dataset.mode; applyMode(W); mark(); W.errors = {}; autoName(); return paintWizard(); }
    const rm = e.target.closest('[data-rm]');
    if (rm) { const [k, i] = rm.dataset.rm.split(':'); t[k].splice(+i, 1); mark(); autoName(); return paintWizard(); }
    const pr = e.target.closest('[data-preset]');
    if (pr) { const w = pr.dataset.preset; if (!t.any_words.includes(w) && !t.all_words.includes(w)) t.any_words.push(w); mark(); autoName(); return paintWizard(); }
    const seg = e.target.closest('[data-seg] button');
    if (seg && !seg.disabled) { t[seg.parentElement.dataset.seg] = seg.dataset.v; mark(); if (seg.parentElement.dataset.seg === 'range_kind' && t.range_kind === 'relative' && !(t.range_value > 0)) { t.range_value = 24; t.range_unit = 'h'; } return paintWizard(); }
    const rg = e.target.closest('[data-range]');
    if (rg) { const m2 = rg.dataset.range.match(/(\d+)(\w)/); t.range_value = +m2[1]; t.range_unit = m2[2]; mark(); return paintWizard(); }
    const iv = e.target.closest('[data-iv]');
    if (iv) { t.interval_sec = +iv.dataset.iv; W.unit = t.interval_sec % 3600 === 0 ? 3600 : t.interval_sec % 60 === 0 ? 60 : 1; mark(); return paintWizard(); }
    if (e.target.id === 'wz-add-target') { e.preventDefault(); inlineTargetAdd(); return; }
    const chips = e.target.closest('[data-chips]');
    if (chips) $('input', chips).focus();
  };
  $$('[data-chip-input]', body).forEach((inp) => {
    const key = inp.dataset.chipInput;
    const commit = () => {
      const raw = inp.value; if (!raw.trim()) return false;
      const parts = raw.split(key === 'accounts' ? /[\s,，、;；\n]+/ : /[,，、;；\n]+/).map((s) => s.trim()).filter(Boolean);
      parts.forEach((p) => {
        let v = p;
        if (key === 'accounts') { v = v.replace(/^https?:\/\/(www\.|mobile\.)?(x|twitter)\.com\//i, '').replace(/[/?#].*$/, '').replace(/^@/, '').replace(/^id:/i, '').toLowerCase(); }
        if (v && !t[key].some((x) => x.toLowerCase() === v.toLowerCase())) t[key].push(v);
      });
      inp.value = ''; mark(); autoName(); return true;
    };
    inp.addEventListener('keydown', (e) => {
      if ((e.key === 'Enter' || e.key === ',' || e.key === '，' || (key === 'accounts' && e.key === ' ')) && !e.isComposing) { e.preventDefault(); if (commit()) { paintWizard(); $(`[data-chip-input="${key}"]`).focus(); } }
      if (e.key === 'Backspace' && !inp.value && t[key].length) { t[key].pop(); mark(); paintWizard(); $(`[data-chip-input="${key}"]`).focus(); }
    });
    inp.addEventListener('paste', () => setTimeout(() => { if (/[\s,，、\n]/.test(inp.value)) { commit(); paintWizard(); $(`[data-chip-input="${key}"]`).focus(); } }, 0));
    inp.addEventListener('blur', () => { setTimeout(() => { if (S.wizard && commit()) paintWizard(); }, 120); });
  });
  $$('[data-bind]', body).forEach((el) => {
    const k = el.dataset.bind;
    const ev = el.type === 'checkbox' || el.tagName === 'SELECT' ? 'change' : 'input';
    el.addEventListener(ev, () => {
      t[k] = el.type === 'checkbox' ? el.checked : el.dataset.num !== undefined ? Number(el.value) : el.value;
      if (k === 'name') W.nameTouched = !!el.value.trim();
      mark();
      if (el.type === 'checkbox' || el.tagName === 'SELECT') paintWizard(); else updatePreview();
    });
  });
  $$('[data-dt]', body).forEach((el) => el.addEventListener('change', () => { t[el.dataset.dt] = el.value ? new Date(el.value).toISOString() : null; mark(); updatePreview(); }));
  $$('[data-kind]', body).forEach((el) => el.addEventListener('change', () => { const k = el.dataset.kind; t.kinds = el.checked ? [...new Set([...t.kinds, k])] : t.kinds.filter((x) => x !== k); mark(); updatePreview(); }));
  $$('[data-target]', body).forEach((el) => el.addEventListener('change', () => { const id = +el.dataset.target; t.targets = el.checked ? [...new Set([...t.targets, id])] : t.targets.filter((x) => x !== id); mark(); }));
  const ivv = $('#iv-val'), ivu = $('#iv-unit');
  if (ivv) {
    const upd = () => { const v = Number(ivv.value); W.unit = Number(ivu.value); t.interval_sec = Math.round(v * W.unit); mark(); ivHint(); updatePreview(); };
    ivv.addEventListener('input', upd); ivu.addEventListener('change', () => { upd(); paintWizard(); });
    ivHint();
  }
  const ao = $('#act-on'); if (ao) ao.onchange = () => { if (ao.checked) { t.active_from = '09:00'; t.active_to = '23:00'; } else { t.active_from = ''; t.active_to = ''; } mark(); paintWizard(); };
  const eo = $('#end-on'); if (eo) eo.onchange = () => { t.end_at = eo.checked ? new Date(Date.now() + 7 * 864e5).toISOString() : null; mark(); paintWizard(); };
}
function ivHint() {
  const h = $('#iv-hint'); if (!h) return; const t = S.wizard.t;
  const s = t.interval_sec;
  if (!(s >= 5)) { h.innerHTML = '<span style="color:var(--bad)">间隔至少 5 秒</span>'; return; }
  const perDay = Math.round(86400 / s);
  h.textContent = `约每天 ${perDay.toLocaleString()} 轮` + (s < 15 ? '。间隔很短，请留意请求预算与上游限流（遇到 429 会自动退避）。' : s >= 3600 ? '。间隔较长，可能错过限时公告的第一时间。' : '。');
}
function autoName() {
  const W = S.wizard; if (W.nameTouched) return;
  W.t.name = suggestName(W);
  const el = $('[data-bind="name"]'); if (el) el.value = W.t.name;
}
function inlineTargetAdd() {
  // Stacked dialog on top of the wizard so the draft is kept.
  const wrap = document.createElement('div');
  wrap.className = 'modal-wrap'; wrap.style.zIndex = 70;
  wrap.innerHTML = `<div class="modal-mask"></div><section class="modal mid"><div class="m-head"><h2>添加 Server酱³ 推送目标</h2></div><div class="m-body">
    <div class="field"><label>名称</label><input class="input" name="name" value="我的手机"></div>
    <div class="field" data-f="sendkey"><label>SendKey</label><input class="input mono" name="sendkey" placeholder="sctp12345t…" autocomplete="off" spellcheck="false"><span class="hint">在 sc3.ft07.com 获取；本机加密保存。</span><span class="err"></span></div></div>
    <div class="m-foot"><button class="btn" data-a="no">取消</button><button class="btn primary" data-a="yes">添加</button></div></section>`;
  document.body.appendChild(wrap);
  $('[name="sendkey"]', wrap).focus();
  wrap.addEventListener('click', async (e) => {
    const a = e.target.closest('[data-a]');
    if (!a && !e.target.matches('.modal-mask')) return;
    if (!a || a.dataset.a === 'no') { wrap.remove(); return; }
    a.classList.add('loading');
    try {
      const t = await api('POST', '/api/targets', { name: $('[name="name"]', wrap).value, sendkey: $('[name="sendkey"]', wrap).value, enabled: true, is_alert: !(S.boot.targets || []).length });
      S.boot = await api('GET', '/api/bootstrap'); S.wizard.t.targets.push(t.id); S.wizard.t.notify_enabled = true; wrap.remove(); toast('已添加推送目标'); paintWizard();
    } catch (err) { a.classList.remove('loading'); const f = $('[data-f="sendkey"]', wrap); f.classList.add('invalid'); $('.err', f).textContent = err.message; }
  });
}
const updatePreview = debounce(async () => {
  const W = S.wizard; if (!W) return;
  const side = $('#wz-side'); if (!side) return;
  const t = W.t;
  let res = null, err = null;
  const ok0 = !Object.keys(validateStep(0)).filter((k) => k !== 'name').length;
  if (ok0) { try { res = await api('POST', '/api/preview', { task: { ...t, name: t.name || 'preview' }, fetch: false }); } catch (e) { err = e.message; } }
  if (!S.wizard || !$('#wz-side')) return;
  const load = res ? res.load_yahoo_per_min : 0, budget = res ? res.budget_yahoo : 60, pct = Math.min(100, (load / budget) * 100);
  side.innerHTML = `
    <div class="summary-line"><span class="lbl">规则摘要</span>${ok0 ? `<div class="t-rule">${ruleTags(t, 30)}</div>` : '<span class="muted">请先填写账号或关键词</span>'}</div>
    ${res ? `<div class="summary-line"><span class="lbl">实际上游查询（${res.queries.length} 个）</span><div class="qlist">${res.queries.map((q) => `<code>${esc(q)}</code>`).join('')}</div></div>` : ''}
    ${err ? `<div class="callout bad">${icon('alert')}<span>${esc(err)}</span></div>` : ''}
    <div class="summary-line"><span class="lbl">执行</span>${esc(fmtInterval(t.interval_sec || 0))} · ${esc(fmtRange(t))}${t.active_from ? ' · ' + esc(t.active_from + '–' + t.active_to) : ''}<br>${t.notify_enabled ? '推送：' + (t.push_mode === 'digest' ? '合并摘要' : '即时') + (t.targets.length ? ' → ' + esc(targetNames(t.targets)) : '') : '推送已关闭'}</div>
    ${res ? `<div class="load-box"><div class="row"><span>全部任务预计 Yahoo 请求</span><b>${load.toFixed(1)} / ${budget} 次/分</b></div><div class="meter ${pct >= 100 ? 'bad' : pct > 80 ? 'warn' : ''}"><i style="width:${pct}%"></i></div>
      <span class="muted small">${pct >= 100 ? '超出全局预算：请求会排队，实际间隔会变长。可加大间隔或在设置中调整预算。' : '包含其他已启用任务；相同查询只计算一次。'}</span></div>` : ''}
    <button class="btn" id="pv-run" style="width:100%" ${ok0 ? '' : 'disabled'}>${icon('search')}试检索（不保存、不推送）</button>
    <div id="pv-res" style="margin-top:12px"></div>`;
  const b = $('#pv-run');
  if (b) b.onclick = async () => {
    b.classList.add('loading');
    try {
      const r = await api('POST', '/api/preview', { task: { ...t, name: t.name || 'preview' }, fetch: true });
      const box = $('#pv-res'); if (!box) return;
      box.innerHTML = `<div class="row" style="justify-content:space-between;margin-bottom:8px"><b>${r.matched} 条命中</b><span class="muted small">共获取 ${r.posts.length} 条 · 灰色为本地规则未命中</span></div>
        ${(r.errors || []).map((e) => `<div class="callout warn">${icon('alert')}<span>${esc(e)}</span></div>`).join('')}
        ${r.posts.map((p) => `<div class="pv-post ${p.matched ? '' : 'no'}"><div class="ph"><b>${esc(p.name || p.screen_raw)}</b><span class="muted">@${esc(p.screen_raw)} · ${esc(rel(p.created_at))}</span><span class="tag ${p.matched ? 'ok' : ''}">${p.matched ? '命中' : '未命中'}</span></div><p>${highlight(p.text, [...t.all_words, ...t.any_words])}</p></div>`).join('') || '<div class="muted small">上游没有返回结果。可能是该账号近期没有被 Yahoo 收录的帖子，或关键词过窄。</div>'}`;
    } catch (e) { toast(e.message, 'bad'); }
    b.classList.remove('loading');
  };
}, 250);
async function wizardSave(force) {
  const W = S.wizard; if (!W) return;
  for (let i = 0; i < STEPS.length; i++) {
    const e = validateStep(i);
    if (Object.keys(e).length) { W.errors = e; W.step = i; paintWizard(); toast('请先完善“' + STEPS[i] + '”', 'bad'); return; }
  }
  const btn = $('#wz-next'); btn.classList.add('loading');
  const t = { ...W.t };
  if (!t.notify_enabled) t.targets = t.targets || [];
  try {
    if (W.editing) {
      const r = await api('PUT', '/api/tasks/' + t.id, t);
      toast(r.rule_changed ? '已保存，检索规则已更新（不会重推历史消息）' : '已保存');
    } else {
      await api('POST', '/api/tasks' + (force === true ? '?force=1' : ''), t);
      toast('任务已创建，正在执行首次检索…');
    }
    W.dirty = false; closeModal();
    if (S.route !== 'tasks') location.hash = '#/tasks'; else refreshTasks(true);
    setTimeout(poll, 2500);
    if (S.drawerTask) refreshDrawer(true);
  } catch (e) {
    btn.classList.remove('loading');
    if (e.status === 409 && e.data && e.data.duplicate) {
      if (await confirmDialogKeep('已有相同检索条件的任务', `任务“${e.data.duplicate}”已经在检索相同的内容（请求会自动共享，不会增加负载）。仍要创建吗？`)) return wizardSave(true);
      return;
    }
    const f = e.data && e.data.field;
    if (f && FIELD_STEP[f] != null) { W.errors = { [f]: e.message }; W.step = FIELD_STEP[f]; paintWizard(); }
    toast(e.message, 'bad', 5000);
  }
}

// ---------- boot ----------
(async function boot() {
  try {
    S.boot = await api('GET', '/api/bootstrap');
    S.health = await api('GET', '/api/health');
    updateChrome();
  } catch (e) { toast(e.message, 'bad', 8000); }
  await route();
  startPolling();
})();
})();
