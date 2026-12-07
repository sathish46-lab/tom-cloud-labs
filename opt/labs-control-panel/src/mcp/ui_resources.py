"""
MCP App (UI) resources — served as ui:// URLs with MIME type
text/html;profile=mcp-app so the MCP Inspector surfaces them in its
"Apps" tab.

Each HTML page is a self-contained single-file app that:
  * Listens for window.postMessage messages from the MCP Inspector.
  * Sends tools/call requests to window.parent to invoke MCP tools.
  * Renders results as structured tables/cards instead of raw JSON text.
"""

import logging
from html import escape

from mcp.server.fastmcp import FastMCP
from src.mcp.settings import MCP_PUBLIC_URL

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HTML UI templates
# ---------------------------------------------------------------------------

_DATABASES_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Database List — Tom Labs MCP</title>
<style>
  :root {
    --bg: #0f0f0f;
    --panel: #1a1a1a;
    --text: #e0e0e0;
    --muted: #888888;
    --accent: #4a9eff;
    --success: #4caf50;
    --border: #333333;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    padding: 24px;
  }
  h1 { font-size: 1.5rem; margin-bottom: 16px; color: var(--text); }
  .toolbar {
    display: flex;
    gap: 8px;
    margin-bottom: 16px;
    align-items: center;
  }
  .btn {
    background: #2a2a2a;
    border: 1px solid var(--border);
    color: var(--text);
    padding: 8px 16px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 0.9rem;
  }
  .btn:hover { background: #3a3a3a; }
  .btn.primary { background: var(--accent); color: #fff; border: none; }
  .btn.primary:hover { background: #3a8ae0; }
  table {
    width: 100%;
    border-collapse: collapse;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
  }
  th, td {
    padding: 12px;
    text-align: left;
    border-bottom: 1px solid var(--border);
  }
  th { background: #252525; font-weight: 600; color: var(--text); font-size: 0.85rem; text-transform: uppercase; }
  tr:hover { background: #2a2a2a; }
  .empty { text-align: center; color: var(--muted); padding: 40px; }
  .badge {
    display: inline-block;
    padding: 4px 8px;
    border-radius: 4px;
    font-size: 0.75rem;
    background: #2a2a2a;
    color: var(--accent);
    border: 1px solid rgba(74, 158, 255, 0.3);
  }
  .status {
    font-family: monospace;
    font-size: 0.85rem;
  }
  .status.ok { color: var(--success); }
  .status.err { color: var(--danger); }
  .status.pending { color: var(--muted); }
  .log {
    margin-top: 16px;
    background: #0d0d0d;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px;
    font-family: 'SF Mono', 'Monaco', monospace;
    font-size: 0.8rem;
    color: #00ff41;
    max-height: 200px;
    overflow-y: auto;
  }
  .log .line { margin: 4px 0; white-space: pre-wrap; }
</style>
</head>
<body>
<h1>🗄️ Database List</h1>

<div class="toolbar">
  <button class="btn primary" id="refreshBtn">🔄 Refresh</button>
  <button class="btn" id="listServicesBtn">🔧 Services</button>
  <span id="statusBadge" class="badge">● Connected</span>
</div>

<table id="dbTable">
  <thead>
    <tr>
      <th>Database Name</th>
      <th>Collation</th>
      <th>Created At</th>
    </tr>
  </thead>
  <tbody id="dbBody">
    <tr><td colspan="3" class="empty">Loading databases...</td></tr>
  </tbody>
</table>

<div class="log" id="log"></div>

<script>
(function() {
  const tableBody = document.getElementById('dbBody');
  const logEl = document.getElementById('log');
  const statusBadge = document.getElementById('statusBadge');
  const refreshBtn = document.getElementById('refreshBtn');
  const listServicesBtn = document.getElementById('listServicesBtn');

  let nextId = 1;

  function log(msg) {
    const line = document.createElement('div');
    line.className = 'line';
    line.textContent = new Date().toLocaleTimeString() + ' ' + msg;
    logEl.appendChild(line);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function setStatus(msg, cls) {
    statusBadge.textContent = msg;
    statusBadge.className = 'badge ' + cls;
  }

  function callTool(name, args) {
    const id = nextId++;
    log('→ ' + name + ' ' + JSON.stringify(args || {}));
    window.parent.postMessage({
      jsonrpc: '2.0',
      id: id,
      method: 'tools/call',
      params: { name: name, arguments: args || {} }
    }, '*');
    return id;
  }

  function handleResult(msg) {
    const { id, result, error } = msg;
    log('← ' + id + ' → ' + (error ? JSON.stringify(error) : JSON.stringify(result)));
    renderData(result || error);
  }

  function renderData(result) {
    const tbody = document.getElementById('dbBody');
    tbody.innerHTML = '';

    if (!result || !result.data) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty">No data or error: ' + (result && result.error ? result.error : 'unknown') + '</td></tr>';
      return;
    }

    const dbs = result.databases;
    if (!dbs || dbs.length === 0) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty">No databases found.</td></tr>';
      return;
    }

    dbs.forEach(function(db) {
      const tr = document.createElement('tr');
      tr.innerHTML =
        '<td>' + escapeHtml(db.db_name || db.name || '—') + '</td>' +
        '<td>' + escapeHtml(db.collation || '—') + '</td>' +
        '<td><span class="status ' + (db.created_at ? 'ok' : 'err') + '">' + (db.created_at || '—') + '</span></td>';
      tbody.appendChild(tr);
    });
  }

  function escapeHtml(str) {
    if (str == null) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function loadDatabases() {
    setStatus('Loading…', 'pending');
    callTool('list_databases', { service: 'mysql', username: 'mysql' });
  }

  window.addEventListener('message', function(ev) {
    const msg = ev.data;
    if (!msg || msg.jsonrpc !== '2.0') return;
    if (msg.method === 'ui/notifications/tool-result') {
      handleResult(msg.params || msg);
    }
  });

  refreshBtn.addEventListener('click', loadDatabases);
  listServicesBtn.addEventListener('click', function() {
    window.parent.postMessage({
      jsonrpc: '2.0',
      id: nextId++,
      method: 'tools/call',
      params: { name: 'list_services', arguments: {} }
    }, '*');
  });

  // Initial load
  loadDatabases();
})();
</script>
</body>
</html>"""

_WHOAMI_UI = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Who am I — Tom Labs MCP</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0a0c13;
    --card: #05060a;
    --bar: rgba(255, 255, 255, 0.04);
    --text: #f3f4f6;
    --text-soft: #d1d5db;
    --muted: #9ca3af;
    --border: rgba(255, 255, 255, 0.14);
    --border-soft: rgba(255, 255, 255, 0.08);
    --indigo: #4f46e5;
    --green-strong: #15803d;
    --font: var(--font-sans, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif);
    --mono: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  [hidden] { display: none !important; }
  html { -webkit-text-size-adjust: 100%; }
  body {
    font-family: var(--font);
    font-size: 13px;
    color: var(--text);
    padding: 12px;
    background:
      radial-gradient(120% 90% at 0% 0%, rgba(79, 70, 229, 0.30) 0%, rgba(79, 70, 229, 0) 55%),
      radial-gradient(100% 80% at 100% 100%, rgba(37, 99, 235, 0.24) 0%, rgba(37, 99, 235, 0) 55%),
      var(--bg);
    background-attachment: fixed;
  }
  :focus-visible { outline: 2px solid #818cf8; outline-offset: 2px; }

  /* Card */
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 20px;
    overflow: hidden;
    box-shadow: 0 8px 30px rgba(0, 0, 0, 0.45);
  }
  .card-body { padding: 14px 14px 14px; }

  /* Header */
  .head { display: flex; align-items: center; gap: 10px; }
  .avatar {
    width: 56px;
    height: 56px;
    flex: none;
    border-radius: 50%;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 24px;
    font-weight: 700;
    color: #fff;
    background: linear-gradient(135deg, #6d5ff0, #4f46e5);
    box-shadow: 0 0 0 2px rgba(129, 140, 248, 0.45), 0 4px 14px rgba(79, 70, 229, 0.45);
  }
  .who { min-width: 0; }
  .name { font-size: 17px; font-weight: 700; line-height: 1.2; }
  .email { font-size: 13px; color: var(--text-soft); line-height: 1.3; margin-top: 1px; overflow-wrap: anywhere; }
  .badges { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 5px; }

  /* Pills */
  .pill {
    display: inline-flex;
    align-items: center;
    height: 16px;
    padding: 0 9px;
    border-radius: 999px;
    font-size: 10.5px;
    line-height: 1;
    white-space: nowrap;
  }
  .pill.plan { background: var(--indigo); color: #fff; font-weight: 700; }
  .pill.tier, .pill.role { border: 1px solid rgba(255, 255, 255, 0.2); color: var(--muted); }
  .pill.ok {
    border: 1px solid rgba(34, 197, 94, 0.7);
    background: rgba(34, 197, 94, 0.14);
    color: #4ade80;
    font-weight: 700;
  }

  /* Meta rows */
  .meta {
    margin-top: 12px;
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr);
    column-gap: 12px;
    row-gap: 4px;
    align-items: center;
    font-size: 12px;
  }
  .meta dt { color: var(--muted); }
  .meta dd { color: var(--text); min-width: 0; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .mono { font-family: var(--mono); font-weight: 700; font-size: 12px; letter-spacing: 0.02em; }
  #issuer { overflow-wrap: anywhere; }
  .icon-btn {
    display: inline-flex;
    padding: 2px;
    border: 0;
    border-radius: 4px;
    background: none;
    color: #e5e7eb;
    cursor: pointer;
  }
  .icon-btn:hover { background: rgba(255, 255, 255, 0.1); }
  .icon-btn svg { width: 14px; height: 14px; display: block; }

  /* Capabilities */
  .section-title {
    margin-top: 16px;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--text-soft);
  }
  .caps {
    list-style: none;
    margin-top: 7px;
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    grid-template-rows: repeat(var(--rows3, 2), auto);
    grid-auto-flow: column;
    gap: 5px 12px;
  }
  .cap { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text); min-width: 0; }
  .cap svg { width: 13px; height: 13px; flex: none; }
  @media (max-width: 460px) {
    .caps {
      grid-template-columns: repeat(2, minmax(0, 1fr));
      grid-template-rows: repeat(var(--rows2, 3), auto);
    }
  }

  .version { margin-top: 16px; font-size: 11px; color: var(--muted); }

  /* Action bar */
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    padding: 7px 12px;
    background: var(--bar);
    border-top: 1px solid var(--border-soft);
  }
  .btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 22px;
    padding: 0 12px 0 9px;
    border-radius: 999px;
    font: inherit;
    font-size: 12.5px;
    font-weight: 600;
    color: var(--text-soft);
    text-decoration: none;
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.18);
    cursor: pointer;
  }
  .btn svg { width: 13px; height: 13px; flex: none; }
  .btn:hover { background: rgba(255, 255, 255, 0.1); color: #fff; }
  .btn.primary { background: var(--green-strong); border-color: rgba(74, 222, 128, 0.55); color: #fff; font-weight: 700; }
  .btn.primary:hover { background: #16a34a; }
</style>
</head>
<body>
<main class="card" aria-label="Account">
  <div class="card-body">
    <header class="head">
      <div class="avatar" id="avatar" aria-hidden="true">S</div>
      <div class="who">
        <div class="name" id="name"></div>
        <div class="email" id="email"></div>
        <div class="badges">
          <span class="pill plan" id="plan"></span>
          <span class="pill tier" id="tier"></span>
        </div>
      </div>
    </header>

    <dl class="meta">
      <dt data-row="userId">User id</dt>
      <dd data-row="userId">
        <span class="mono" id="userId"></span>
        <button type="button" class="icon-btn" id="copyBtn" title="Copy user id" aria-label="Copy user id"></button>
      </dd>
      <dt data-row="issuer">Signs in with</dt>
      <dd data-row="issuer"><span id="issuer"></span></dd>
      <dt data-row="session">Session</dt>
      <dd data-row="session"><span class="pill ok" id="session"></span></dd>
      <dt data-row="roles">Roles</dt>
      <dd data-row="roles" id="roles"></dd>
    </dl>

    <h2 class="section-title" id="capsTitle">What you can do</h2>
    <ul class="caps" id="caps"></ul>

    <p class="version" id="version"></p>
  </div>

  <nav class="actions" aria-label="Quick actions">
    <a class="btn primary" id="btnAccount" href="__ACCOUNT_PROFILE_URL__" target="_blank" rel="noopener noreferrer">
      <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><circle cx="8" cy="5" r="3"/><path d="M2.5 14c0-3 2.5-5 5.5-5s5.5 2 5.5 5z"/></svg>
      My account
    </a>
    <button type="button" class="btn" id="btnLabs">
      <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1" opacity="0.55"/><rect x="2" y="9" width="5" height="5" rx="1" opacity="0.55"/><rect x="9" y="9" width="5" height="5" rx="1"/></svg>
      My labs
    </button>
    <button type="button" class="btn" id="btnAgents">
      <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="10" height="7" rx="1"/><path d="M1.5 12.5h13"/></svg>
      Connected agents
    </button>
  </nav>
</main>

<script>
(function () {
  'use strict';

  var ICON_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="rgba(34,197,94,0.18)" stroke="#22c55e" stroke-width="1.4"/><path d="M4.8 8.3l2.2 2.2 4.2-4.6" fill="none" stroke="#4ade80" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  var ICON_COPY = '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M5.5 1.5h5l3 3V12a1.5 1.5 0 0 1-1.5 1.5H5.5A1.5 1.5 0 0 1 4 12V3a1.5 1.5 0 0 1 1.5-1.5z"/><path d="M2.5 4.5V13A1.5 1.5 0 0 0 4 14.5h7" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/></svg>';
  var ICON_DONE = '<svg viewBox="0 0 16 16" fill="none" stroke="#4ade80" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7"/></svg>';
  // Shown until a live tool result arrives from the host.
  var DEFAULTS = {
    username: 'Account',
    email: '',
    plan: '',
    tier: '',
    userId: '',
    issuer: 'https://accounts.google.com',
    session: '',
    roles: [],
    capabilities: [],
    version: 'Labs MCP 3.0.0'
  };

  function byId(id) { return document.getElementById(id); }
  var el = {
    avatar: byId('avatar'), name: byId('name'), email: byId('email'),
    plan: byId('plan'), tier: byId('tier'), userId: byId('userId'),
    copy: byId('copyBtn'), issuer: byId('issuer'), session: byId('session'),
    roles: byId('roles'), capsTitle: byId('capsTitle'), caps: byId('caps'),
    version: byId('version')
  };

  /* ---------- helpers ---------- */

  function first(obj, keys) {
    for (var i = 0; i < keys.length; i++) {
      var v = obj[keys[i]];
      if (v !== undefined && v !== null && v !== '') return v;
    }
    return undefined;
  }

  function titleCase(s) {
    s = String(s).replace(/[_-]+/g, ' ').trim();
    return s.charAt(0).toUpperCase() + s.slice(1);
  }

  function labelOf(s) {
    s = String(s);
    return /[_-]/.test(s) ? titleCase(s) : s;
  }

  function listOf(v) {
    if (Array.isArray(v)) {
      return v.map(function (x) {
        return typeof x === 'string' ? x : ((x && (x.name || x.label)) || '');
      }).filter(Boolean);
    }
    if (v && typeof v === 'object') {
      return Object.keys(v).filter(function (k) { return v[k]; });
    }
    return (typeof v === 'string' && v) ? [v] : [];
  }

  function fmtPlan(v) {
    var s = titleCase(v);
    return /plan/i.test(s) ? s : s + ' Plan';
  }

  function fmtTier(v) {
    var s = String(v);
    return /tier/i.test(s) ? s : s + ' tier';
  }

  function sessionText(v) {
    if (typeof v === 'boolean') return v ? 'active' : 'inactive';
    return typeof v === 'string' ? v : '';
  }

  /* ---------- live data -> view model ---------- */

  function payloadOf(params) {
    if (!params || typeof params !== 'object') return null;
    if (params.structuredContent && typeof params.structuredContent === 'object') {
      return params.structuredContent;
    }
    var c = params.content;
    if (Array.isArray(c)) {
      for (var i = 0; i < c.length; i++) {
        if (c[i] && c[i].type === 'text' && typeof c[i].text === 'string') {
          try {
            var o = JSON.parse(c[i].text);
            if (o && typeof o === 'object') return o;
          } catch (e) { /* not JSON, keep looking */ }
        }
      }
    }
    return params;
  }

  // Adjust the key names below to match what your whoami tool returns.
  function normalize(payload) {
    if (!payload || typeof payload !== 'object') return null;
    var u = (payload.user && typeof payload.user === 'object') ? payload.user : payload;
    function get(keys) {
      var v = first(u, keys);
      return v !== undefined ? v : first(payload, keys);
    }

    var username = get(['username', 'login', 'preferred_username', 'user_name', 'name']);
    var email = get(['email']);
    if (!username && !email) return null;

    var plan = get(['plan', 'plan_name']);
    var tier = get(['tier', 'user_tier']);
    var ver = get(['version', 'server_version']);

    return {
      username: String(username || String(email).split('@')[0]),
      email: email ? String(email) : '',
      plan: plan ? fmtPlan(plan) : '',
      tier: tier ? fmtTier(tier) : '',
      userId: String(get(['user_id', 'id', 'uid']) || ''),
      issuer: String(get(['issuer', 'oidc_issuer', 'signs_in_with', 'provider']) || DEFAULTS.issuer),
      session: sessionText(get(['session', 'session_status'])),
      roles: listOf(get(['roles', 'role'])),
      capabilities: listOf(get(['capabilities', 'can_do', 'permissions'])).map(labelOf),
      version: ver ? (/^[0-9]/.test(String(ver)) ? 'Labs MCP ' + ver : String(ver)) : DEFAULTS.version
    };
  }

  /* ---------- rendering ---------- */

  function setRow(key, show) {
    var nodes = document.querySelectorAll('[data-row="' + key + '"]');
    for (var i = 0; i < nodes.length; i++) nodes[i].hidden = !show;
  }

  function fillRoles(list) {
    el.roles.innerHTML = '';
    (list || []).forEach(function (r) {
      var s = document.createElement('span');
      s.className = 'pill role';
      s.textContent = r;
      el.roles.appendChild(s);
    });
  }

  function fillCaps(list) {
    list = list || [];
    el.caps.innerHTML = '';
    el.caps.style.setProperty('--rows3', Math.max(1, Math.ceil(list.length / 3)));
    el.caps.style.setProperty('--rows2', Math.max(1, Math.ceil(list.length / 2)));
    list.forEach(function (label) {
      var li = document.createElement('li');
      li.className = 'cap';
      li.innerHTML = ICON_CHECK + '<span></span>';
      li.lastChild.textContent = label;
      el.caps.appendChild(li);
    });
    el.capsTitle.hidden = !list.length;
    el.caps.hidden = !list.length;
  }

  function render(p) {
    el.avatar.textContent = (p.username.charAt(0) || '?').toUpperCase();
    el.name.textContent = p.username;
    el.email.textContent = p.email ? 'Signed in as ' + p.email : '';
    el.email.hidden = !p.email;

    el.plan.textContent = p.plan;
    el.plan.hidden = !p.plan;
    el.tier.textContent = p.tier;
    el.tier.hidden = !p.tier;

    el.userId.textContent = p.userId;
    setRow('userId', !!p.userId);
    el.issuer.textContent = p.issuer;
    setRow('issuer', !!p.issuer);
    el.session.textContent = p.session;
    el.session.className = 'pill ' + (/^(active|ok|valid)$/i.test(p.session) ? 'ok' : 'role');
    setRow('session', !!p.session);
    fillRoles(p.roles);
    setRow('roles', !!(p.roles && p.roles.length));

    fillCaps(p.capabilities);
    el.version.textContent = p.version;
    el.version.hidden = !p.version;

    reportSize();
  }

  /* ---------- host messaging (MCP Apps / postMessage JSON-RPC) ---------- */

  var nextId = 1;
  var initId = 0;
  var lastHeight = 0;

  function post(msg) {
    try { window.parent.postMessage(msg, '*'); } catch (e) { /* ignore */ }
  }
  function notify(method, params) {
    post({ jsonrpc: '2.0', method: method, params: params || {} });
  }
  function request(method, params) {
    var id = nextId++;
    post({ jsonrpc: '2.0', id: id, method: method, params: params || {} });
    return id;
  }

  function reportSize() {
    var h = Math.ceil(document.body.getBoundingClientRect().height);
    if (!h || h === lastHeight) return;
    lastHeight = h;
    notify('ui/notifications/size-changed', { width: Math.ceil(document.body.getBoundingClientRect().width), height: h });
  }

  // Quick-action buttons send a follow-up prompt to the host.
  // Swap request('ui/message', ...) for callTool-style requests if you have dedicated tools.
  function ask(text) {
    request('ui/message', { role: 'user', content: { type: 'text', text: text } });
  }

  window.addEventListener('message', function (ev) {
    if (ev.source !== window.parent) return;
    var msg = ev.data;
    if (!msg || msg.jsonrpc !== '2.0') return;

    if (msg.method === undefined) {               // a response to one of our requests
      if (msg.id === initId && !msg.error) notify('ui/notifications/initialized');
      return;
    }
    if (msg.method === 'ui/notifications/tool-result') {
      var live = normalize(payloadOf(msg.params));
      if (live) render(live);
    }
  });

  /* ---------- copy user id ---------- */

  function legacyCopy(text) {
    return new Promise(function (resolve, reject) {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      ok ? resolve() : reject(new Error('copy failed'));
    });
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () { return legacyCopy(text); });
    }
    return legacyCopy(text);
  }

  el.copy.innerHTML = ICON_COPY;
  el.copy.addEventListener('click', function () {
    copyText(el.userId.textContent).then(function () {
      el.copy.innerHTML = ICON_DONE;
      el.copy.title = 'Copied';
      setTimeout(function () {
        el.copy.innerHTML = ICON_COPY;
        el.copy.title = 'Copy user id';
      }, 1200);
    }, function () { /* clipboard blocked by the host; nothing to do */ });
  });

  byId('btnLabs').addEventListener('click', function () { ask('List my labs.'); });
  byId('btnAgents').addEventListener('click', function () { ask('Show my connected agents.'); });

  /* ---------- start ---------- */

  render(DEFAULTS);
  if (window.ResizeObserver) new ResizeObserver(reportSize).observe(document.body);
  window.addEventListener('load', reportSize);

  // Best-effort MCP Apps handshake; harmless if the host ignores it.
  initId = request('ui/initialize', {
    protocolVersion: '2026-01-26',
    appInfo: { name: 'tom-labs-whoami', version: '3.0.0' },
    appCapabilities: {}
  });
})();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Resource registration
# ---------------------------------------------------------------------------

_UI_RESOURCES = [
    {
        "uri": "ui://tom-labs/databases",
        "name": "Database List",
        "description": "List databases for a service user",
        "mime_type": "text/html;profile=mcp-app",
        "html": _DATABASES_UI,
    },
    {
        "uri": "ui://tom-labs/services",
        "name": "Who am I",
        "description": "Your account profile and capabilities",
        "mime_type": "text/html;profile=mcp-app",
        "html": _WHOAMI_UI,
    },
]


def _make_html_handler(html_content):
    """Create a handler function that returns the HTML content."""
    profile_url = escape(f"{MCP_PUBLIC_URL.rstrip('/')}/profile", quote=True)
    html_content = html_content.replace("__ACCOUNT_PROFILE_URL__", profile_url)

    def handler():
        return html_content
    return handler


def setup_ui_resources(mcp: FastMCP) -> None:
    """Register ui:// resources with the MCP server."""

    for res in _UI_RESOURCES:
        mcp.resource(
            res["uri"],
            name=res["name"],
            description=res["description"],
            mime_type=res["mime_type"],
        )(_make_html_handler(res["html"]))
        logger.info("MCP UI resource registered: %s (%s)", res["uri"], res["mime_type"])

    logger.info("MCP UI resources registered: %d", len(_UI_RESOURCES))