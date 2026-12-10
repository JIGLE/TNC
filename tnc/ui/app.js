(() => {
'use strict';
const root = document.getElementById('app');
let schema = null, config = null, status = null;
let route = (location.hash.replace('#/', '') || 'watches');
let wDraft = null, cDraft = null, iDraft = null;   // the open editor, or null
let icons = null, iLoading = false;               // /api/icons, loaded when the Icons page opens
let note = {};                      // short messages: {watch, channel, settings, activity}
let timer = null;

// ---------------------------------------------------------------- helpers
const PROPS = ['value', 'checked', 'disabled', 'selected'];
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  const late = [];
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false && !PROPS.includes(k)) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') el.style.cssText = v;   // CSSOM, not a style attribute: allowed by our strict CSP
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (PROPS.includes(k)) late.push([k, v]);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  for (const [k, v] of late) el[k] = v;   // after children, so <select> can find its option
  return el;
}

async function api(method, path, body) {
  const res = await fetch(path, {
    method, credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', 'X-TNC': '1'},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== '/api/login') { showLogin(); throw new Error('login required'); }
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

const COLORS = ['#b4532a', '#2f7d6d', '#5a4bc4', '#7a5f14', '#1f77a8', '#7a3b6e'];
function color(name) { let n = 0; for (const c of name) n = (n * 31 + c.charCodeAt(0)) >>> 0; return COLORS[n % COLORS.length]; }
function tile(name) { return h('span', {class: 'tile', style: 'background:' + color(name), 'aria-hidden': 'true'}, name.charAt(0).toUpperCase()); }

function ago(ts) {
  if (!ts) return 'never';
  const s = Math.max(0, (status ? status.now : Date.now() / 1000) - ts);
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s / 60) + ' min ago';
  if (s < 86400) return Math.floor(s / 3600) + ' h ago';
  return Math.floor(s / 86400) + ' d ago';
}

function typeLabel(t) { return schema.channels[t] ? schema.channels[t].label : t; }

function sourceText(w) {
  const src = schema.sources[w.source];
  return src ? src.label + ' · ' + (w[src.field.key] ?? '?') : w.source;
}

function chipFor(w) {
  if (!w.enabled) return ['Paused', ''];
  const live = status.watches.find(s => s.name === w.name) || {};
  if (live.failures > 0) return ['Check failing', 'bad'];
  if (!live.value) return ['Waiting for first check', ''];
  return ['Watching', 'ok'];
}

// ------------------------------------------------------------------ login
function showLogin(error) {
  clearInterval(timer);
  const input = h('input', {id: 'pw', type: 'password', autocomplete: 'current-password', required: true});
  const err = h('p', {class: 'err', role: 'alert'}, error || '');
  const form = h('form', {class: 'card', onsubmit: async (e) => {
    e.preventDefault();
    try { await api('POST', '/api/login', {password: input.value}); await start(); }
    catch (ex) { err.textContent = ex.message === 'wrong password' ? 'Wrong password.' : ex.message; input.select(); }
  }},
    h('h1', {}, 'TNC Companion'),
    h('p', {class: 'muted'}, 'Enter the password. On first start it is printed in the app’s log.'),
    h('label', {class: 'f', for: 'pw'}, 'Password', input), err,
    h('button', {class: 'btn primary', type: 'submit'}, 'Log in'));
  root.replaceChildren(h('div', {class: 'login'}, form));
  input.focus();
}

// ----------------------------------------------------------------- layout
function shell(content) {
  const paused = status.problems.length > 0;
  const link = (id, text) => h('a', {href: '#/' + id, 'aria-current': route === id ? 'page' : null}, text);
  return h('div', {class: 'shell'},
    h('nav', {class: 'side', 'aria-label': 'Companion'},
      h('div', {class: 'brand'}, h('span', {class: 'logo', 'aria-hidden': 'true'}, 'C'),
        h('div', {}, h('strong', {}, 'Companion'), h('div', {class: 'muted'}, 'for TrueNAS SCALE'))),
      h('div', {class: 'nav'}, link('watches', 'Watches'), link('channels', 'Channels'), link('icons', 'Icons'), link('settings', 'Settings')),
      h('div', {class: 'foot'},
        h('div', {}, h('span', {class: 'dot' + (paused ? ' warn' : '')}), paused ? 'Watcher paused' : 'Watcher running'),
        h('button', {class: 'btn', onclick: async () => { await api('POST', '/api/logout', {}); showLogin(); }}, 'Log out'))),
    h('main', {class: 'main'},
      paused && h('div', {class: 'banner', role: 'alert'},
        h('strong', {}, 'The watcher is paused until this is fixed:'),
        h('ul', {}, status.problems.map(p => h('li', {}, p))),
        h('p', {class: 'muted'}, 'Open ', h('a', {href: '#/channels'}, 'Channels'), ' to fix a webhook or other channel setting.')),
      content));
}

// ---------------------------------------------------------------- watches
function newWatch() {
  const only = Object.keys(config.channels);
  return {orig: null, name: '', enabled: true, source: 'steam', value: '', channels: only.length === 1 ? only : [], message: '', manifest: '', news: '', restartApp: '', restartDelay: '15', error: ''};
}
function editWatch(w) {
  const f = schema.sources[w.source].field.key;
  return {orig: w.name, name: w.name, enabled: w.enabled !== false, source: w.source, value: String(w[f] ?? ''),
          channels: [...(w.channels || [])], message: w.message || '', manifest: w.manifest_path || '', news: w.news_app_id || '', restartApp: w.restart_app || '', restartDelay: String(w.restart_delay_minutes ?? 15), error: ''};
}
function watchFromDraft(d) {
  const w = {name: d.name.trim(), source: d.source, enabled: d.enabled, channels: d.channels};
  w[schema.sources[d.source].field.key] = d.value.trim();
  if (d.message.trim()) w.message = d.message;
  if (d.source === 'steam' && d.manifest.trim()) w.manifest_path = d.manifest.trim();
  if (d.source === 'steam' && d.news) w.news_app_id = d.news;
  if (d.source === 'steam' && d.restartApp.trim()) { w.restart_app = d.restartApp.trim(); w.restart_delay_minutes = Number(d.restartDelay); }
  return w;
}
async function pushConfig(next) { await api('PUT', '/api/config', next); await refresh(); }

async function saveWatch() {
  const d = wDraft, w = watchFromDraft(d);
  const next = structuredClone(config);
  const i = next.watches.findIndex(x => x.name === d.orig);
  if (i >= 0) next.watches[i] = w; else next.watches.push(w);
  try { await pushConfig(next); wDraft = null; note.watch = 'Saved. Checking now…'; }
  catch (e) { d.error = e.message; }
  render();
}
async function deleteWatch() {
  if (!confirm('Delete the watch "' + wDraft.orig + '"?')) return;
  const next = structuredClone(config);
  next.watches = next.watches.filter(x => x.name !== wDraft.orig);
  try { await pushConfig(next); wDraft = null; note.watch = 'Deleted.'; }
  catch (e) { wDraft.error = e.message; }
  render();
}

function watchEditor() {
  const d = wDraft;
  const src = schema.sources[d.source];
  const names = Object.keys(config.channels);
  const toggle = (n) => { d.channels = d.channels.includes(n) ? d.channels.filter(x => x !== n) : [...d.channels, n]; render(); };
  return h('form', {class: 'card editor', onsubmit: (e) => { e.preventDefault(); saveWatch(); }},
    h('h2', {}, d.orig ? 'Edit ' + d.orig : 'New watch'),
    h('label', {class: 'f'}, 'Name' + (d.orig ? '' : ' (letters, digits, - and _)'),
      h('input', {type: 'text', value: d.name, disabled: !!d.orig, required: true, maxlength: 40, placeholder: 'dragonwilds-server',
        oninput: (e) => { d.name = e.target.value; }})),
    h('div', {role: 'group', 'aria-label': 'What to watch', class: 'seg'},
      Object.entries(schema.sources).map(([id, s]) =>
        h('button', {type: 'button', class: 'pill', 'aria-pressed': String(id === d.source), onclick: () => { d.source = id; d.value = ''; render(); }}, s.label))),
    h('p', {class: 'muted'}, src.hint),
    h('label', {class: 'f'}, src.field.label,
      h('input', {type: 'text', value: d.value, required: true, placeholder: src.field.placeholder, oninput: (e) => { d.value = e.target.value; }})),
    d.source === 'steam' && h('label', {class: 'f'}, 'Running-build file (optional)',
      h('input', {type: 'text', value: d.manifest, placeholder: '/server/steamapps/appmanifest_4019830.acf', autocomplete: 'off',
        oninput: (e) => { d.manifest = e.target.value; }}),
      h('span', {class: 'muted'}, 'Mount the game server\u2019s folder read-only into this app, then point here. Updates then say which build is actually running.')),
    d.source === 'steam' && h('div', {class: 'f'},
      h('label', {class: 'f'}, 'Restart this TrueNAS app after an update (optional)',
        h('input', {type: 'text', value: d.restartApp, placeholder: 'dragonwilds  (the app\u2019s name in TrueNAS)', autocomplete: 'off',
          oninput: (e) => { d.restartApp = e.target.value; }}),
        h('span', {class: 'muted'}, 'Needs the TrueNAS address and API key under Settings. Restarts once per build.')),
      d.restartApp.trim() && h('label', {class: 'f'}, 'Wait this many minutes after the update first',
        h('input', {type: 'number', min: 0, max: 1440, value: d.restartDelay, oninput: (e) => { d.restartDelay = e.target.value; }}))),
    h('div', {}, h('div', {class: 'f muted', style: 'font-weight:600;margin-bottom:6px'}, 'Notify through'),
      names.length
        ? h('div', {role: 'group', 'aria-label': 'Channels', class: 'seg'},
            names.map(n => h('button', {type: 'button', class: 'pill', 'aria-pressed': String(d.channels.includes(n)), onclick: () => toggle(n)},
              n + ' (' + typeLabel(config.channels[n].type) + ')')))
        : h('p', {class: 'muted'}, 'No channels yet. ', h('a', {href: '#/channels'}, 'Add one first.'))),
    h('label', {class: 'f'}, 'Message (optional; variables {app} {old} {new} {notes} {running})',
      h('textarea', {rows: 3, value: d.message, placeholder: config.message || 'Default: "{app} has updated" plus a short summary of the latest patch notes.',
        oninput: (e) => { d.message = e.target.value; }})),
    h('label', {class: 'check'}, h('input', {type: 'checkbox', checked: d.enabled, onchange: (e) => { d.enabled = e.target.checked; }}), 'Active'),
    h('p', {class: 'err', role: 'alert'}, d.error),
    h('div', {class: 'btns'},
      h('button', {class: 'btn primary', type: 'submit'}, 'Save'),
      h('button', {class: 'btn', type: 'button', onclick: () => { wDraft = null; render(); }}, 'Cancel'),
      d.orig && h('button', {class: 'btn danger', type: 'button', onclick: deleteWatch}, 'Delete')));
}

function eventsCard() {
  const rows = status.events.slice(0, 15);
  return h('section', {class: 'card', 'aria-labelledby': 'h-act'},
    h('div', {class: 'head'}, h('h2', {id: 'h-act'}, 'Recent activity'),
      h('span', {}, h('span', {class: 'good', 'aria-live': 'polite'}, note.activity || ''), ' ',
        h('button', {class: 'btn', onclick: async () => {
          await api('POST', '/api/check-now', {}); note.activity = 'Checking…'; render();
          setTimeout(async () => { await refresh(); note.activity = ''; render(); }, 2500);
        }}, 'Check now'))),
    rows.length ? h('div', {class: 'scroll'}, h('table', {},
      h('thead', {}, h('tr', {}, ['When', 'Watch', 'What', 'Sent to'].map(t => h('th', {scope: 'col'}, t)))),
      h('tbody', {}, rows.map(e => h('tr', {}, h('td', {}, ago(e.ts)), h('td', {}, e.watch),
        h('td', {}, e.kind === 'update' ? 'Updated: ' + e.text : e.kind === 'alert' ? 'Check failing: ' + e.text : e.text),
        h('td', {}, e.kind === 'baseline' ? '' : e.delivered + ' channel(s)'))))))
      : h('p', {class: 'muted'}, 'Nothing yet. Activity shows up after the first check.'));
}

function watchesView() {
  const list = config.watches.map(w => {
    const [text, cls] = chipFor(w);
    const live = status.watches.find(s => s.name === w.name) || {};
    return h('button', {class: 'row', 'aria-pressed': String(!!wDraft && wDraft.orig === w.name), onclick: () => { wDraft = editWatch(w); note.watch = ''; render(); }},
      tile(w.name),
      h('span', {class: 'grow'}, h('strong', {}, w.name), h('span', {class: 'muted'}, sourceText(w)),
        h('span', {class: 'muted'}, '→ ' + ((w.channels || []).join(', ') || 'no channel') + ' · checked ' + ago(live.last_check)),
        live.last_error && h('span', {class: 'err'}, live.last_error)),
      h('span', {class: 'chip ' + cls}, text));
  });
  return [
    h('header', {class: 'head'}, h('div', {}, h('h1', {}, 'Watches'), h('p', {class: 'muted'}, 'Each watch tracks one app and tells your channels when it changes.')),
      h('button', {class: 'btn primary', onclick: () => { wDraft = newWatch(); note.watch = ''; render(); }}, 'New watch')),
    h('div', {class: 'cols'},
      h('section', {class: 'list', 'aria-label': 'Your watches'},
        h('p', {class: 'good', 'aria-live': 'polite'}, note.watch || ''),
        list.length ? list : h('p', {class: 'muted'}, 'No watches yet. Add one to start.')),
      wDraft && watchEditor()),
    eventsCard(),
  ];
}

// --------------------------------------------------------------- channels
function newChannel() { return {orig: null, name: '', type: 'discord', values: defaults('discord'), error: '', result: ''}; }
function defaults(type) { const v = {}; for (const f of schema.channels[type].fields) if (f.default != null) v[f.key] = f.default; return v; }
function editChannel(name) { return {orig: name, name, type: config.channels[name].type, values: {...config.channels[name]}, error: '', result: ''}; }

async function saveChannel(thenTest) {
  const d = cDraft;
  const next = structuredClone(config);
  next.channels[d.name.trim()] = {...d.values, type: d.type};
  try {
    await pushConfig(next);
    d.orig = d.name.trim(); d.values = {...config.channels[d.orig]}; d.error = '';
    d.result = 'Saved.';
    if (thenTest) {
      const r = await api('POST', '/api/test-channel', {name: d.orig});
      d.result = r.ok ? 'Saved. Test message sent. Check the channel.' : '';
      d.error = r.ok ? '' : 'Saved, but the test failed: ' + r.error;
    }
  } catch (e) { d.error = e.message; d.result = ''; }
  render();
}
async function deleteChannel() {
  const used = config.watches.filter(w => (w.channels || []).includes(cDraft.orig)).map(w => w.name);
  if (used.length && !confirm('"' + cDraft.orig + '" is used by ' + used.join(', ') + '. Remove it from those watches too?')) return;
  if (!used.length && !confirm('Delete the channel "' + cDraft.orig + '"?')) return;
  const next = structuredClone(config);
  delete next.channels[cDraft.orig];
  for (const w of next.watches) w.channels = (w.channels || []).filter(c => c !== cDraft.orig);
  try { await pushConfig(next); cDraft = null; } catch (e) { cDraft.error = e.message; }
  render();
}

function fieldInput(d, f) {
  const v = d.values[f.key] ?? '';
  const common = {value: String(v), placeholder: f.placeholder || ''};
  if (f.options) return h('select', {value: String(v), onchange: (e) => { d.values[f.key] = e.target.value; }}, f.options.map(o => h('option', {value: o}, o)));
  if (f.kind === 'int') return h('input', {...common, type: 'number', min: 1, max: 65535, oninput: (e) => { d.values[f.key] = e.target.value; }});
  return h('input', {...common, type: f.secret ? 'password' : 'text', autocomplete: 'off', required: f.required, oninput: (e) => { d.values[f.key] = e.target.value; }});
}

function channelEditor() {
  const d = cDraft, type = schema.channels[d.type];
  return h('form', {class: 'card editor', onsubmit: (e) => { e.preventDefault(); saveChannel(false); }},
    h('h2', {}, d.orig ? 'Edit ' + d.orig : 'New channel'),
    !d.orig && h('label', {class: 'f'}, 'Type', h('select', {value: d.type, onchange: (e) => { d.type = e.target.value; d.values = defaults(d.type); render(); }},
      Object.entries(schema.channels).map(([id, c]) => h('option', {value: id}, c.label)))),
    h('label', {class: 'f'}, 'Name' + (d.orig ? '' : ' (letters, digits, - and _)'),
      h('input', {type: 'text', value: d.name, disabled: !!d.orig, required: true, maxlength: 40, placeholder: d.type, oninput: (e) => { d.name = e.target.value; }})),
    type.fields.map(f => h('label', {class: 'f'}, f.label + (f.required ? ' (required)' : ''), fieldInput(d, f),
      f.secret && d.values[f.key] === schema.mask && h('span', {class: 'muted', style: 'font-weight:400'}, 'Saved. Leave as is to keep it, or type a new value.'))),
    d.type === 'discord' && status.env_override && h('p', {class: 'banner'}, 'DISCORD_WEBHOOK_URL is set in the app settings, so it overrides the webhook above. Remove it there to use this one.'),
    h('p', {class: 'good', 'aria-live': 'polite'}, d.result),
    h('p', {class: 'err', role: 'alert'}, d.error),
    h('div', {class: 'btns'},
      h('button', {class: 'btn primary', type: 'submit'}, 'Save'),
      h('button', {class: 'btn', type: 'button', onclick: () => saveChannel(true)}, 'Save and send test'),
      h('button', {class: 'btn', type: 'button', onclick: () => { cDraft = null; render(); }}, 'Cancel'),
      d.orig && h('button', {class: 'btn danger', type: 'button', onclick: deleteChannel}, 'Delete')));
}

function channelsView() {
  const rows = Object.entries(config.channels).map(([name, ch]) => {
    const missing = (schema.channels[ch.type] ? schema.channels[ch.type].fields : []).filter(f => f.required && (!ch[f.key] || ch[f.key] === 'PASTE_YOUR_WEBHOOK_URL_HERE'));
    const used = config.watches.filter(w => (w.channels || []).includes(name)).length;
    return h('button', {class: 'row', 'aria-pressed': String(!!cDraft && cDraft.orig === name), onclick: () => { cDraft = editChannel(name); render(); }},
      tile(name),
      h('span', {class: 'grow'}, h('strong', {}, name), h('span', {class: 'muted'}, typeLabel(ch.type) + ' · used by ' + used + ' watch' + (used === 1 ? '' : 'es'))),
      h('span', {class: 'chip ' + (missing.length ? 'warn' : 'ok')}, missing.length ? 'Needs setup' : 'Ready'));
  });
  return [
    h('header', {class: 'head'}, h('div', {}, h('h1', {}, 'Channels'), h('p', {class: 'muted'}, 'Set a channel up once, then pick it in any watch.')),
      h('button', {class: 'btn primary', onclick: () => { cDraft = newChannel(); render(); }}, 'New channel')),
    h('div', {class: 'cols'},
      h('section', {class: 'list', 'aria-label': 'Your channels'}, rows.length ? rows : h('p', {class: 'muted'}, 'No channels yet.')),
      cDraft && channelEditor()),
  ];
}

// ------------------------------------------------------------------ icons
async function loadIcons() {
  iLoading = true;
  try { icons = await api('GET', '/api/icons'); } catch (e) { icons = {available: false, path: '', apps: [], error: e.message}; }
  iLoading = false;
  if (route === 'icons' && !iDraft) render();
}
function iconTile(a) {
  if (!a.icon) return tile(a.name);
  const img = h('img', {class: 'ico', src: a.icon, alt: '', referrerpolicy: 'no-referrer', loading: 'lazy'});
  img.addEventListener('error', () => img.replaceWith(tile(a.name)));
  return img;
}
function iconChip(a) {
  if (a.wanted) return a.applied ? ['Kept in place', 'ok'] : ['Restoring…', 'warn'];
  return a.icon ? ['Has an icon', ''] : ['Default icon', ''];
}
async function saveIcon(clear) {
  const d = iDraft;
  try {
    await api('PUT', '/api/icons', {name: d.name, icon: clear ? '' : d.url.trim()});
    d.error = ''; d.result = clear ? 'Removed.' : 'Saved. Reload the TrueNAS Apps page to see it.';
    if (clear) d.url = '';
    await loadIcons();
  } catch (e) { d.error = e.message; d.result = ''; }
  render();
}
async function findIcons() {
  const d = iDraft;
  d.finding = true; d.error = ''; d.found = null; render();
  try { d.found = await api('POST', '/api/icons/find', {url: d.page.trim()}); }
  catch (e) { d.error = e.message; }
  d.finding = false;
  render();
}
function pick(c) {
  const d = iDraft;
  d.url = d.embed && c.data ? c.data : c.url;
  d.result = d.embed && !c.data ? 'That image is too big to embed, so the link is used instead.' : '';
  render();
}
const isData = (v) => v.startsWith('data:');
function finder() {
  const d = iDraft;
  return h('div', {class: 'finder'},
    h('label', {class: 'f'}, 'Find it on the app’s web page',
      h('input', {type: 'text', value: d.page, placeholder: 'http://192.168.1.10:8096  (the address you open the app at)', autocomplete: 'off',
        oninput: (e) => { d.page = e.target.value; }, onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); findIcons(); } }})),
    h('div', {class: 'btns'},
      h('button', {class: 'btn', type: 'button', disabled: d.finding, onclick: findIcons}, d.finding ? 'Looking…' : 'Find icon'),
      h('label', {class: 'check'}, h('input', {type: 'checkbox', checked: d.embed, onchange: (e) => { d.embed = e.target.checked; }}),
        'Embed the image in TrueNAS (still works when the app is stopped)')),
    d.found && (d.found.candidates.length
      ? h('div', {class: 'seg', role: 'group', 'aria-label': 'Icons found'}, d.found.candidates.map(c =>
          h('button', {type: 'button', class: 'pill cand', 'aria-pressed': String(d.url === c.data || d.url === c.url), onclick: () => pick(c),
              title: c.url},
            h('img', {class: 'ico', src: c.data || c.url, alt: '', referrerpolicy: 'no-referrer'}),
            h('span', {}, c.mime.replace('image/', '') + ' · ' + Math.max(1, Math.round(c.bytes / 1024)) + ' KB'))))
      : h('p', {class: 'muted'}, d.found.error || 'No icon found on that page. Check the address, or paste an image link below.')));
}
function iconEditor() {
  const d = iDraft, a = icons.apps.find(x => x.name === d.name) || {};
  const img = h('img', {class: 'ico big', alt: 'Preview', referrerpolicy: 'no-referrer'});
  const prev = h('div', {class: 'preview'}, img, h('span', {class: 'muted'}, 'Preview. If it stays empty, the link is not an image.'));
  const showPreview = () => {   // updated in place, so typing is never interrupted by a redraw
    const ok = isData(d.url) || /^https?:\/\/\S+$/.test(d.url.trim());
    prev.style.cssText = ok ? '' : 'display:none';
    if (ok) img.src = d.url.trim();
  };
  showPreview();
  return h('form', {class: 'card editor', onsubmit: (e) => { e.preventDefault(); saveIcon(false); }},
    h('h2', {}, 'Icon for ' + (a.title || d.name)),
    finder(),
    h('label', {class: 'f'}, 'Or an image link (PNG, SVG, WebP)',
      isData(d.url)
        ? h('input', {type: 'text', value: 'Embedded image, ' + Math.max(1, Math.round(d.url.length * 3 / 4 / 1024)) + ' KB', disabled: true})
        : h('input', {type: 'text', value: d.url, required: true, placeholder: 'https://…/icon.png', autocomplete: 'off',
            oninput: (e) => { d.url = e.target.value; showPreview(); }})),
    isData(d.url) && h('div', {class: 'btns'}, h('button', {class: 'btn', type: 'button', onclick: () => { d.url = ''; render(); }}, 'Use a link instead')),
    prev,
    a.wanted && h('p', {class: 'muted'}, 'If TrueNAS resets this icon (for example when the app is updated or reinstalled), Companion puts it back within a minute.'),
    h('p', {class: 'good', 'aria-live': 'polite'}, d.result),
    h('p', {class: 'err', role: 'alert'}, d.error),
    h('div', {class: 'btns'},
      h('button', {class: 'btn primary', type: 'submit'}, 'Save'),
      h('button', {class: 'btn', type: 'button', onclick: () => { iDraft = null; render(); }}, 'Close'),
      a.wanted && h('button', {class: 'btn danger', type: 'button', onclick: () => saveIcon(true)}, 'Go back to the original icon')));
}
function iconsView() {
  const head = h('header', {class: 'head'}, h('div', {}, h('h1', {}, 'Icons'),
    h('p', {class: 'muted'}, 'Give any app an icon in the TrueNAS Apps list. Companion puts it back if TrueNAS removes it.')));
  if (!icons) { if (!iLoading) loadIcons(); return [head, h('p', {class: 'muted'}, 'Loading…')]; }
  if (!icons.available) return [head, h('section', {class: 'card', style: 'max-width:640px'},
    h('h2', {}, 'One more step to turn this on'),
    h('p', {}, 'Icons live in TrueNAS’s own app storage, so Companion needs to see it. In TrueNAS, open this app, choose Edit, and add this line under volumes:'),
    h('pre', {class: 'code'}, '- /mnt/.ix-apps:/ixapps'),
    h('p', {class: 'muted'}, 'Save, and the app restarts. This lets Companion edit TrueNAS’s app files, so only do it if you want this feature. Before every change it keeps a copy of the file in its data folder.'),
    icons.error && h('p', {class: 'err'}, icons.error))];
  const rows = icons.apps.map(a => {
    const [text, cls] = iconChip(a);
    return h('button', {class: 'row', 'aria-pressed': String(!!iDraft && iDraft.name === a.name),
      onclick: () => { iDraft = {name: a.name, url: a.wanted || a.icon || '', error: '', result: '', page: '', embed: true, found: null, finding: false}; render(); }},
      iconTile(a),
      h('span', {class: 'grow'}, h('strong', {}, a.title), h('span', {class: 'muted'}, a.name)),
      h('span', {class: 'chip ' + cls}, text));
  });
  return [head, h('div', {class: 'cols'},
    h('section', {class: 'list', 'aria-label': 'Your apps'}, rows.length ? rows : h('p', {class: 'muted'}, 'No apps found.')),
    iDraft && iconEditor())];
}

// --------------------------------------------------------------- settings
function settingsView() {
  const d = {interval: config.interval_minutes, fails: config.alert_after_failures, first: !!config.notify_on_first_run, message: config.message || '',
    tnUrl: (config.truenas || {}).url || '', tnKey: (config.truenas || {}).api_key || '', tnTls: !!(config.truenas || {}).verify_tls};
  const tnResult = h('p', {class: 'muted', 'aria-live': 'polite'});
  const result = h('p', {class: 'good', 'aria-live': 'polite'}, note.settings || '');
  const err = h('p', {class: 'err', role: 'alert'});
  return [
    h('header', {class: 'head'}, h('div', {}, h('h1', {}, 'Settings'))),
    h('form', {class: 'card', style: 'max-width:560px', onsubmit: async (e) => {
      e.preventDefault();
      const next = structuredClone(config);
      Object.assign(next, {interval_minutes: Number(d.interval), alert_after_failures: Number(d.fails), notify_on_first_run: d.first, message: d.message});
      if (d.tnUrl.trim() || d.tnKey) next.truenas = {url: d.tnUrl.trim(), api_key: d.tnKey, verify_tls: d.tnTls}; else delete next.truenas;
      try { await pushConfig(next); note.settings = 'Saved.'; err.textContent = ''; } catch (ex) { note.settings = ''; err.textContent = ex.message; }
      render();
    }},
      h('label', {class: 'f'}, 'Check every (minutes)', h('input', {type: 'number', min: 1, max: 1440, value: String(d.interval), oninput: (e) => { d.interval = e.target.value; }})),
      h('label', {class: 'f'}, 'Warn me after this many failed checks in a row', h('input', {type: 'number', min: 1, max: 100, value: String(d.fails), oninput: (e) => { d.fails = e.target.value; }})),
      h('label', {class: 'f'}, 'Default message (variables {app} {old} {new} {notes})', h('textarea', {rows: 3, value: d.message, placeholder: 'Leave empty for the default: "{app} has updated" plus patch-note summary', oninput: (e) => { d.message = e.target.value; }})),
      h('label', {class: 'check'}, h('input', {type: 'checkbox', checked: d.first, onchange: (e) => { d.first = e.target.checked; }}), 'Send a message when a new watch starts'),
      h('h2', {}, 'TrueNAS (for automatic restarts)'),
      h('p', {class: 'muted'}, 'Create a TrueNAS user that can only manage apps, then an API key for it. Save, then test.'),
      h('label', {class: 'f'}, 'TrueNAS address', h('input', {type: 'text', value: d.tnUrl, placeholder: 'https://192.168.1.10', autocomplete: 'off', oninput: (e) => { d.tnUrl = e.target.value; }})),
      h('label', {class: 'f'}, 'API key', h('input', {type: 'password', value: d.tnKey, autocomplete: 'new-password', oninput: (e) => { d.tnKey = e.target.value; }})),
      h('label', {class: 'check'}, h('input', {type: 'checkbox', checked: d.tnTls, onchange: (e) => { d.tnTls = e.target.checked; }}), 'Check the TLS certificate (leave off for TrueNAS\u2019s self-signed one)'),
      h('div', {class: 'btns'}, h('button', {class: 'btn', type: 'button', onclick: async () => {
        tnResult.textContent = 'Testing\u2026';
        try { const r = await api('POST', '/api/test-truenas', {}); tnResult.className = r.ok ? 'good' : 'err'; tnResult.textContent = r.ok ? r.message : r.error; }
        catch (ex) { tnResult.className = 'err'; tnResult.textContent = ex.message; }
      }}, 'Test saved connection')), tnResult,
      result, err,
      h('div', {class: 'btns'}, h('button', {class: 'btn primary', type: 'submit'}, 'Save'))),
  ];
}

// ------------------------------------------------------------------- core
function render() {
  const views = {watches: watchesView, channels: channelsView, icons: iconsView, settings: settingsView};
  root.replaceChildren(shell(h('div', {style: 'display:contents'}, (views[route] || watchesView)())));
}
async function refresh() {
  [config, status] = await Promise.all([api('GET', '/api/config'), api('GET', '/api/status')]);
}
async function start() {
  schema = await api('GET', '/api/schema');
  await refresh();
  render();
  clearInterval(timer);
  timer = setInterval(async () => {   // keep status fresh, but never redraw while you are typing
    try {
      await refresh();
      if (route === 'icons' && !iDraft) await loadIcons();
      else if (!wDraft && !cDraft && !iDraft && route !== 'settings' && route !== 'icons') render();
    } catch (e) { /* login screen handles 401 */ }
  }, 10000);
}
window.addEventListener('hashchange', () => { route = location.hash.replace('#/', '') || 'watches'; wDraft = cDraft = iDraft = null; icons = null; if (config) render(); });
start().catch(() => showLogin());
})();
