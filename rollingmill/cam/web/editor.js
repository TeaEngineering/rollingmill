// Project editor: every value shown in the UI can be edited, and the whole project (SVG, stock, tools,
// operations) can be built from scratch with New project. Edits go to the server (PUT /api/config), which
// validates and writes the project JSON; the page then reloads the plan, as it does for edits made in an editor.
'use strict';
const E = { schema: null, cfg: null, files: null, open: false, view: { kind: 'project' }, timer: null, inflight: false, toastT: null, state: 'saved', msg: '' };

// ---------- plumbing
async function send(method, url, body, raw) {
  const r = await fetch(url, { method, headers: { 'X-Rollingmill': '1' }, body: raw ? body : (body === undefined ? undefined : JSON.stringify(body)) });
  const j = await r.json().catch(() => ({ error: 'bad response' }));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
function toast(msg, bad) {
  let t = $('#toast'); if (!t) { t = document.createElement('div'); t.id = 'toast'; document.body.appendChild(t); }
  t.textContent = msg; t.className = bad ? 'bad' : ''; t.style.display = 'block';
  clearTimeout(E.toastT); E.toastT = setTimeout(() => t.style.display = 'none', bad ? 9000 : 3500);
}
const clone = o => JSON.parse(JSON.stringify(o));
const keyParts = k => k.split('.').map(p => /^\d+$/.test(p) ? +p : p);
function getp(o, k) { for (const p of keyParts(k)) { if (o == null) return undefined; o = o[p]; } return o; }
function setp(o, k, v) { const ps = keyParts(k); for (let i = 0; i < ps.length - 1; i++) { if (o[ps[i]] == null || typeof o[ps[i]] !== 'object') o[ps[i]] = typeof ps[i + 1] === 'number' ? [] : {}; o = o[ps[i]]; } o[ps[ps.length - 1]] = v; }
function delp(o, k) {  // delete and prune now-empty parents (so a cleared tabs.* group disappears)
  const ps = keyParts(k), chain = [o];
  for (let i = 0; i < ps.length - 1; i++) { o = o?.[ps[i]]; if (o == null) return; chain.push(o); }
  if (Array.isArray(o)) { o[ps[ps.length - 1]] = null; } else delete o[ps[ps.length - 1]];
  for (let i = ps.length - 2; i >= 0 && !Array.isArray(chain[i + 1]) && !Object.keys(chain[i + 1]).length; i--) delete chain[i][ps[i]];
}

async function syncCfg() {
  if (E.timer || E.inflight) return;  // never clobber an edit that is still on its way to the server
  try { const c = await jget('/api/config'); E.cfg = c.config ? clone(c.config) : null; } catch (e) { /* keep what we have */ }
  if (E.open) drawEditor();
}
function setState(st, msg = '') {
  E.state = st; E.msg = msg;
  const s = $('#savestate'); if (!s) return;
  s.className = 'ss ' + st; s.textContent = { saved: 'Saved', pending: 'Unsaved changes…', saving: 'Saving…', failed: 'Not saved' }[st];
  s.title = msg; const b = $('#savebtn'); if (b) b.style.display = st === 'failed' || st === 'pending' ? '' : 'none';
}
function save(now) {  // edits apply to the page at once and are written ~0.35 s later; "Save now" forces it / retries after an error
  clearTimeout(E.timer); setState('pending');
  E.timer = setTimeout(flush, now ? 0 : 350);
}
async function flush() {
  clearTimeout(E.timer); E.timer = null; E.inflight = true; setState('saving');
  try { await send('PUT', '/api/config', E.cfg); setState('saved'); await load(true); }
  catch (e) { setState('failed', e.message); toast('Not saved: ' + e.message, true); }
  finally { E.inflight = false; }
}

// ---------- hooking into the viewer
const _load = load, _drawSide = drawSide, _drawDetail = drawDetail;
// one reload at a time: a save's reload and the change-poller's reload used to overlap and corrupt each other's caches
let _loading = null, _again = null;
load = function (...a) {
  if (_loading) { _again = a; return _loading; }  // run once more afterwards, with the latest request
  _loading = (async () => {
    try { await _load(...a); await syncCfg(); }
    finally { _loading = null; }
    if (_again) { const b = _again; _again = null; return load(...b); }
  })();
  return _loading;
};
drawSide = function () { _drawSide(); decorateSide(); };
let _lastSel = null;
drawDetail = function () { _drawDetail(); if (S.sel !== _lastSel) { _lastSel = S.sel; if (E.open && E.view.kind === 'op' && S.sel) { E.view = { kind: 'op', id: S.sel }; drawEditor(); } } };

function decorateSide() {
  const side = $('#side'), bar = document.createElement('div');
  bar.className = 'sec'; bar.id = 'projbar';
  bar.innerHTML = `<div class="row" style="cursor:default;gap:6px;flex-wrap:wrap">
    <button class="eb" data-a="new">New project…</button><button class="eb" data-a="open">Open…</button>
    <button class="eb pri" data-a="edit">${E.open ? 'Close editor' : 'Edit'}</button><button class="eb" data-a="build" title="write the .nc files">Write NC</button></div>`;
  side.prepend(bar);
  bar.onclick = e => { const a = e.target.dataset?.a; if (a) ({ new: newDialog, open: openDialog, edit: toggleEditor, build: buildNC })[a](); };
  if (!S.proj?.operations) return;
  const ops = side.querySelectorAll('[data-op]');
  ops.forEach(r => { const b = document.createElement('span'); b.className = 'badge'; b.textContent = '✎'; b.title = 'edit'; b.style.cursor = 'pointer';
    b.onclick = ev => { ev.stopPropagation(); S.sel = r.dataset.op; E.open = true; E.view = { kind: 'op', id: S.sel }; drawSide(); render(); drawDetail(); drawEditor(); }; r.appendChild(b); });
  const add = document.createElement('div');
  add.className = 'row'; add.style.cursor = 'default';
  add.innerHTML = `<select id="addtype" class="ei">${(E.schema?.op_types || []).map(t => `<option value="${t}">${esc(E.schema.ops[t].label)}</option>`).join('')}</select><button class="eb" id="addop">＋ Add</button>`;
  const secs = side.querySelectorAll('.sec'); // the Operations section is the third (after project bar, project, setup)
  const opsSec = [...secs].find(s => s.querySelector('[data-op]')) || secs[secs.length - 1];
  if (!opsSec) return;
  opsSec.querySelectorAll('.row.err').forEach(r => r.remove());  // the old non-clickable error lines
  const planned = new Set((S.proj.operations || []).map(o => o.id)), cfgOps = E.cfg?.operations || [];
  cfgOps.forEach((o, i) => {
    if (planned.has(o.id)) return;
    const why = o.enabled === false ? 'disabled' : S.proj.errors?.[o.id] || 'not planned';
    const row = document.createElement('div');
    row.className = 'row ' + (o.enabled === false ? 'dim' : 'err'); row.dataset.un = o.id; row.title = why;
    row.innerHTML = `<div class="grow"><div class="ell">${o.enabled === false ? '○' : '✖'} ${esc(o.id)} <span class="dim">${esc(o.type)}</span></div><div class="ell ${o.enabled === false ? '' : 'err'}" style="font-size:11px">${esc(why.replace(/^\w*Error: /, '').slice(0, 110))}</div></div><span class="badge" style="cursor:pointer">✎</span>`;
    row.onclick = () => { E.open = true; E.view = { kind: 'op', id: o.id }; drawEditor(); };
    let prev = null; for (let j = i - 1; j >= 0 && !prev; j--) prev = opsSec.querySelector(`[data-op="${cfgOps[j].id}"],[data-un="${cfgOps[j].id}"]`);
    if (prev) prev.after(row); else opsSec.prepend(row);
  });
  opsSec.appendChild(add);
  $('#addop').onclick = () => addOp($('#addtype').value);
}

function toggleEditor() { E.open = !E.open; if (E.open && !E.view) E.view = { kind: 'project' }; drawSide(); drawEditor(); }

// ---------- the editor panel
function panel() {
  let p = $('#editor'); if (p) return p;
  p = document.createElement('div'); p.id = 'editor'; $('#main').appendChild(p);
  p.addEventListener('change', onChange);
  p.addEventListener('click', onClick);
  return p;
}
const LAYER_OPTS = () => (S.proj?.layers || []).map(l => ({ v: l.id, t: l.id + (l.label && l.label !== l.id ? ' — ' + l.label : '') }));
const TOOL_OPTS = () => (S.proj?.tools || []).map(t => ({ v: t.id, t: `${t.id} (${t.type.replace('_', ' ')} Ø${t.diameter_mm})` }));

function fieldHtml(f, obj, scope) {
  const cur = getp(obj, f.key), ph = f.default !== undefined ? String(f.default) : '';
  const a = `data-k="${f.key}" data-s="${scope}" class="ei ${f.required && (cur === undefined || cur === '') ? 'need' : ''}"`;
  let inp;
  if (f.type === 'bool') inp = `<input type="checkbox" ${a} ${(cur ?? f.default) ? 'checked' : ''}>`;
  else if (f.type === 'select' || f.type === 'layer' || f.type === 'tool') {
    const opts = f.type === 'select' ? f.options.map(o => ({ v: o, t: o })) : f.type === 'layer' ? LAYER_OPTS() : TOOL_OPTS();
    const v = cur ?? (f.type === 'select' ? f.default : '');
    const known = opts.some(o => o.v === v);
    inp = `<select ${a}>${f.type === 'select' && f.required ? '' : `<option value="">${f.type === 'select' ? '(default)' : '(none)'}</option>`}${known || v === '' || v == null ? '' : `<option value="${esc(v)}" selected>${esc(v)} (not found)</option>`}${opts.map(o => `<option value="${esc(o.v)}" ${o.v === v ? 'selected' : ''}>${esc(o.t)}</option>`).join('')}</select>`;
  } else {
    const shown = cur === undefined || cur === null ? '' : Array.isArray(cur) ? cur.join(', ') : cur;
    inp = `<input type="text" inputmode="${f.type === 'number' || f.type === 'int' ? 'decimal' : 'text'}" ${a} value="${esc(shown)}" placeholder="${esc(ph)}">`;
  }
  return `<label class="fl"><span class="fn" title="${esc(f.help || '')}">${esc(f.label)}${f.required ? ' *' : ''}</span>${inp}${f.help ? `<span class="fh">${esc(f.help)}</span>` : ''}</label>`;
}
function fieldsHtml(fields, obj, scope) {
  let h = '', grp = null;
  for (const f of fields) { if ((f.group || null) !== grp) { grp = f.group || null; if (grp) h += `<div class="fg">${esc(grp)}</div>`; } h += fieldHtml(f, obj, scope); }
  return h;
}
const toolUsers = id => (E.cfg?.operations || []).filter(o => o.tool === id).map(o => o.id);
const findOp = id => E.cfg?.operations?.find(o => o.id === id);
const scopeObj = s => s === 'project' ? E.cfg : s === 'op' ? findOp(E.view.id) : s.startsWith('tool:') ? E.cfg.tools[+s.slice(5)] : null;

function drawEditor() {
  const p = panel();
  p.style.display = E.open ? 'block' : 'none';
  if (!E.open) return;
  if (!E.cfg || !E.schema) { p.innerHTML = '<div class="dim" style="padding:12px">No project loaded. Use New project… or Open….</div>'; return; }
  const tabs = `<div class="etabs"><button data-a="v-project" class="${E.view.kind === 'project' ? 'on' : ''}">Project &amp; tools</button><button data-a="v-op" class="${E.view.kind === 'op' ? 'on' : ''}">Operation</button><span id="savestate" class="ss ${E.state}" title="${esc(E.msg)}">${{ saved: 'Saved', pending: 'Unsaved changes…', saving: 'Saving…', failed: 'Not saved' }[E.state]}</span><button class="eb pri" id="savebtn" data-a="savenow" style="${E.state === 'failed' || E.state === 'pending' ? '' : 'display:none'}">Save now</button><button data-a="close" title="close">✕</button></div>`;
  p.innerHTML = tabs + (E.view.kind === 'op' ? opView() : projectView());
}

function projectView() {
  const c = E.cfg, files = E.files?.svgs || [];
  const svgSel = `<label class="fl"><span class="fn">SVG file</span><select class="ei" data-k="svg" data-s="project">${files.includes(c.svg) ? '' : `<option selected>${esc(c.svg)}</option>`}${files.map(f => `<option ${f === c.svg ? 'selected' : ''}>${esc(f)}</option>`).join('')}</select>
    <span class="fh">relative to the project file · <a href="#" data-a="upload">upload another…</a> <input type="file" id="upl" accept=".svg,image/svg+xml" hidden></span></label>`;
  let h = `<div class="eh">Project ${esc(S.proj?.file || '')}</div>` + svgSel + fieldsHtml(E.schema.project_fields, c, 'project');
  h += `<div class="eh">Tools in this project</div><div class="fh" style="padding:0 12px 6px">Library tools (from ~/.rollingmill/tools.json) can be used by any operation; add one here to define or override it for this project.</div>`;
  (c.tools || []).forEach((t, i) => { h += `<details class="td" ${E.openTool === i ? 'open' : ''}><summary><b>${esc(t.id || '(new)')}</b> <span class="dim">${esc(t.type || '')} Ø${esc(t.diameter_mm ?? '')}</span> ${toolUsers(t.id).length ? `<span class="badge" title="used by ${esc(toolUsers(t.id).join(', '))}">used by ${toolUsers(t.id).length}</span>` : '<span class="badge">unused</span>'} <a href="#" data-a="deltool:${i}" class="err" title="remove from project">remove</a></summary>${fieldsHtml(E.schema.tool_fields, t, 'tool:' + i)}</details>`; });
  const lib = (S.proj?.tools || []).filter(t => !(c.tools || []).some(x => x.id === t.id));
  h += `<div class="row" style="cursor:default;gap:6px"><button class="eb" data-a="addtool">＋ New tool</button><select id="libtool" class="ei"><option value="">copy from library…</option>${lib.map(t => `<option value="${esc(t.id)}">${esc(t.id)}</option>`).join('')}</select></div>`;
  return h + '<div style="height:40px"></div>';
}

function opView() {
  const o = findOp(E.view.id);
  if (!o) return '<div class="dim" style="padding:12px">Select an operation in the list (✎), or add one.</div>';
  const sch = E.schema.ops[o.type], i = E.cfg.operations.indexOf(o), err = S.proj?.errors?.[o.id];
  const plan = S.proj?.operations?.find(x => x.id === o.id);
  let h = `<div class="eh">${esc(sch.label)}</div>${sch.help ? `<div class="fh" style="padding:0 12px 6px">${esc(sch.help)}</div>` : ''}`;
  if (err) h += `<div class="err" style="padding:2px 12px 6px">✖ ${esc(err)}</div>`;
  if (o.tool && !(S.proj?.tools || []).some(t => t.id === o.tool)) h += `<div class="err" style="padding:2px 12px 6px">✖ Tool “${esc(o.tool)}” is not defined: choose another tool below, or add it again under Project &amp; tools.</div>`;
  (plan?.warnings || []).forEach(w => h += `<div class="warn" style="padding:0 12px 4px">⚠ ${esc(w)}</div>`);
  h += `<div class="row" style="cursor:default;gap:6px"><button class="eb" data-a="up" ${i === 0 ? 'disabled' : ''}>↑</button><button class="eb" data-a="down" ${i === E.cfg.operations.length - 1 ? 'disabled' : ''}>↓</button><button class="eb" data-a="dup">Duplicate</button><button class="eb err" data-a="del">Delete</button></div>`;
  h += fieldHtml({ key: 'id', label: 'Id', type: 'text', required: true, help: 'names the .nc file; other ops refer to it' }, o, 'op');
  h += fieldHtml({ key: 'label', label: 'Label', type: 'text' }, o, 'op');
  h += fieldHtml({ key: 'enabled', label: 'Enabled', type: 'bool', default: true }, o, 'op');
  h += fieldHtml({ key: 'tool', label: 'Tool', type: 'tool', required: true }, o, 'op');
  return h + fieldsHtml(sch.fields, o, 'op') + '<div style="height:40px"></div>';
}

// ---------- editing
function coerce(f, raw, el) {
  raw = raw.trim();
  if (raw === '') return undefined;
  if (f.type === 'number' || f.type === 'int') {
    const n = Number(raw); if (!Number.isFinite(n)) throw new Error(`${f.label}: "${raw}" is not a number`);
    if (f.min !== undefined && n < f.min) throw new Error(`${f.label} must be at least ${f.min}`);
    return f.type === 'int' ? Math.round(n) : n;
  }
  if (f.type === 'numtext') return /^-?\d+(\.\d+)?$/.test(raw) ? Number(raw) : raw;
  if (f.type === 'rect') { const v = raw.split(/[\s,]+/).map(Number); if (v.length !== 4 || v.some(x => !Number.isFinite(x))) throw new Error('rectangle needs four numbers: x0, y0, x1, y1'); return v; }
  if (f.type === 'ids') { const v = raw.split(/[\s,]+/).filter(Boolean); return (v.length === 1 && !['elements', 'exclude'].includes(f.key)) ? v[0] : v; }
  return raw;
}
function fieldDef(scope, key) {
  if (scope === 'project') return E.schema.project_fields.find(f => f.key === key) || { key, label: key, type: 'text' };
  if (scope.startsWith('tool:')) return E.schema.tool_fields.find(f => f.key === key);
  const o = findOp(E.view.id), extra = { id: { type: 'text', label: 'Id' }, label: { type: 'text', label: 'Label' }, enabled: { type: 'bool', label: 'Enabled' }, tool: { type: 'tool', label: 'Tool' }, svg: { type: 'text', label: 'SVG' } };
  return E.schema.ops[o.type].fields.find(f => f.key === key) || { key, ...extra[key] };
}
function onChange(e) {
  const el = e.target, k = el.dataset.k, s = el.dataset.s;
  if (el.id === 'libtool') return addLibTool(el.value);
  if (el.id === 'upl') return upload(el.files[0]);
  if (!k) return;
  const obj = scopeObj(s), f = fieldDef(s, k);
  let v;
  try {
    v = f.type === 'bool' ? el.checked : coerce(f, el.value, el);
    if (k === 'id') { if (v === undefined) throw new Error('Id cannot be blank'); if (E.cfg.operations.some(x => x !== obj && x.id === v)) throw new Error(`there is already an operation "${v}"`); renameOp(obj, v); return; }
    if (k === 'tool' && v === undefined) throw new Error('an operation needs a tool');
  } catch (err) { toast(err.message, true); el.classList.add('need'); return; }
  el.classList.remove('need');
  if (v === undefined) delp(obj, k); else setp(obj, k, v);
  if (k.startsWith('stock.svg_origin')) { const a = getp(obj, 'stock.svg_origin') || []; (obj.stock ||= {}).svg_origin = [a[0] ?? 0, a[1] ?? 0]; }
  if (k.startsWith('tabs.')) fixTabs(obj, k, v === undefined);
  if (s === 'project' && k === 'svg') { E.structural = true; }
  if (s.startsWith('tool:') && (k === 'id' || k === 'type' || k === 'diameter_mm')) E.structural = true;
  save();
  if (E.structural) { E.structural = false; setTimeout(() => { fetchFiles().then(drawEditor); }, 500); }
}
function fixTabs(o, k, cleared) {
  if (cleared && k === 'tabs.count') { delete o.tabs; drawEditor(); return; }
  if (!o.tabs) return;
  const d = { count: 4, width: 6, height: 2 };
  for (const x in d) if (o.tabs[x] === undefined) o.tabs[x] = d[x];
  if (k !== 'tabs.count') return;
  drawEditor();
}
function renameOp(o, nid) {
  const old = o.id; o.id = nid;
  for (const x of E.cfg.operations) { const r = x.region; if (!r) continue;
    if (Array.isArray(r.from_vcarve)) r.from_vcarve = r.from_vcarve.map(i => i === old ? nid : i); else if (r.from_vcarve === old) r.from_vcarve = nid;
    if (r.uncleared_by === old) r.uncleared_by = nid; }
  if (S.opVis[old] !== undefined) { S.opVis[nid] = S.opVis[old]; delete S.opVis[old]; }
  if (S.sel === old) S.sel = nid; E.view.id = nid;
  save(); drawEditor();
}
function onClick(e) {
  const a = e.target.dataset?.a; if (!a) return;
  if (e.target.tagName === 'A') e.preventDefault();
  const ops = E.cfg?.operations || [], o = E.view.kind === 'op' ? findOp(E.view.id) : null, i = ops.indexOf(o);
  if (a === 'savenow') flush();
  else if (a === 'close') { E.open = false; drawSide(); drawEditor(); }
  else if (a === 'v-project') { E.view = { kind: 'project' }; drawEditor(); }
  else if (a === 'v-op') { E.view = { kind: 'op', id: S.sel }; drawEditor(); }
  else if (a === 'upload') $('#upl').click();
  else if (a === 'addtool') { (E.cfg.tools ||= []).push({ id: uniq('tool', E.cfg.tools.map(t => t.id)), name: 'New tool', type: 'end_mill', diameter_mm: 3, length_mm: 38, flute_length_mm: 12, shank_diameter_mm: 3.175, flutes: 2, feed_mm_min: 400, plunge_feed_mm_min: 100, spindle_rpm: 12000 }); E.openTool = E.cfg.tools.length - 1; save(); drawEditor(); }
  else if (a.startsWith('deltool:')) { const t = E.cfg.tools[+a.slice(8)]; const fallback = (S.proj?.tools || []).some(x => x.id === t.id && x.in_library), users = fallback ? [] : toolUsers(t.id);
    if (confirm(users.length ? `Tool ${t.id} is used by: ${users.join(', ')}.\n\nThose operations will fail until you give them another tool. Remove it anyway?` : `Remove tool ${t.id} from this project?`)) { E.cfg.tools.splice(+a.slice(8), 1); save(); drawEditor(); } }
  else if (o && a === 'up' && i > 0) { ops.splice(i, 1); ops.splice(i - 1, 0, o); save(); drawEditor(); }
  else if (o && a === 'down' && i < ops.length - 1) { ops.splice(i, 1); ops.splice(i + 1, 0, o); save(); drawEditor(); }
  else if (o && a === 'dup') { const c = clone(o); c.id = uniq(o.id, ops.map(x => x.id)); ops.splice(i + 1, 0, c); S.sel = c.id; E.view.id = c.id; save(); drawEditor(); }
  else if (o && a === 'del') { if (confirm(`Delete operation ${o.id}?`)) { ops.splice(i, 1); S.sel = ops[Math.min(i, ops.length - 1)]?.id || null; E.view = S.sel ? { kind: 'op', id: S.sel } : { kind: 'project' }; save(); drawEditor(); } }
}
function uniq(base, taken) { let n = 1, id = base.replace(/-\d+$/, ''); while (taken.includes(`${id}-${n}`)) n++; return taken.includes(base) ? `${id}-${n}` : base; }

function addOp(type) {
  if (!E.cfg) return;
  const sch = E.schema.ops[type], ops = E.cfg.operations ||= [];
  const want = E.schema.op_tool_types[type] || [];
  const inUse = ops.map(x => x.tool), tools = S.proj.tools;
  const tool = tools.find(t => want.includes(t.type) && inUse.includes(t.id)) || tools.find(t => want.includes(t.type)) || tools[0];
  const o = { id: uniq(type, ops.map(x => x.id)), type, tool: tool?.id || '' };
  for (const f of sch.fields) if (f.required && f.default !== undefined) setp(o, f.key, f.default);
  if (sch.fields.some(f => f.key === 'layer') && type !== 'facing') { const l = S.proj.layers.find(x => !x.hidden) || S.proj.layers[0]; if (l) o.layer = l.id; }
  const at = Math.max(ops.findIndex(x => x.id === S.sel) + 1, 0) || ops.length;
  ops.splice(at, 0, o); S.sel = o.id; E.open = true; E.view = { kind: 'op', id: o.id };
  if (!tool) toast('No tools are defined: add one under Project & tools', true);
  save(); drawEditor();
}
function addLibTool(id) {
  const t = S.proj.tools.find(x => x.id === id); if (!t) return;
  const keys = E.schema.tool_fields.map(f => f.key), c = {};
  for (const k of keys) if (t[k] !== undefined && t[k] !== null) c[k] = t[k];
  (E.cfg.tools ||= []).push(c); E.openTool = E.cfg.tools.length - 1; save(); drawEditor();
}

// ---------- files, new/open, build
async function fetchFiles() { try { E.files = await jget('/api/files'); } catch (e) { /* ignore */ } }
async function upload(file) {
  if (!file) return;
  try { const r = await send('POST', '/api/upload?name=' + encodeURIComponent(file.name), file, true); await fetchFiles(); setp(E.cfg, 'svg', r.path); save(); drawEditor(); toast('Uploaded ' + r.path); }
  catch (e) { toast('Upload failed: ' + e.message, true); }
}
function modal(html) {
  let m = $('#modal'); if (m) m.remove();
  m = document.createElement('div'); m.id = 'modal'; m.innerHTML = `<div class="mbox">${html}</div>`; document.body.appendChild(m);
  m.addEventListener('click', e => { if (e.target === m) m.remove(); });
  return m;
}
async function newDialog() {
  await fetchFiles();
  const svgs = E.files?.svgs || [];
  const m = modal(`<h3>New project</h3>
    <label class="fl"><span class="fn">Name</span><input id="nn" class="ei" value="My project"></label>
    <label class="fl"><span class="fn">SVG file</span><select id="ns" class="ei">${svgs.map(s => `<option>${esc(s)}</option>`).join('')}</select>
      <span class="fh">${svgs.length ? '' : 'No SVG files under ' + esc(E.files?.root || '') + '. '}or <a href="#" id="nup">upload an SVG…</a><input type="file" id="nuf" accept=".svg,image/svg+xml" hidden></span></label>
    <label class="fl"><span class="fn">Project file</span><input id="nf" class="ei" placeholder="from the name"><span class="fh">saved in ${esc(E.files?.root || '')}</span></label>
    <div class="row" style="cursor:default;justify-content:flex-end;gap:8px"><button class="eb" id="nc">Cancel</button><button class="eb pri" id="ncreate">Create</button></div>`);
  $('#nup', m).onclick = e => { e.preventDefault(); $('#nuf', m).click(); };
  $('#nuf', m).onchange = async e => { const f = e.target.files[0]; if (!f) return; try { const r = await send('POST', '/api/upload?name=' + encodeURIComponent(f.name), f, true); await fetchFiles(); $('#ns', m).innerHTML = E.files.svgs.map(s => `<option ${s === r.path ? 'selected' : ''}>${esc(s)}</option>`).join(''); toast('Uploaded ' + r.path); } catch (er) { toast('Upload failed: ' + er.message, true); } };
  $('#nc', m).onclick = () => m.remove();
  $('#ncreate', m).onclick = async () => {
    try { await send('POST', '/api/new', { name: $('#nn', m).value, svg: $('#ns', m).value, file: $('#nf', m).value || undefined }); m.remove(); S.sel = null; E.open = true; E.view = { kind: 'project' }; E.cfg = null; await load(); toast('Project created: add tools and operations'); }
    catch (er) { toast(er.message, true); }
  };
}
async function openDialog() {
  await fetchFiles();
  const ps = E.files?.projects || [];
  const m = modal(`<h3>Open project</h3><div class="plist">${ps.map(p => `<div class="row" data-p="${esc(p)}">${esc(p)}${p === E.files.current ? ' <span class="badge">open</span>' : ''}</div>`).join('') || '<div class="dim">No project files found under ' + esc(E.files?.root || '') + '</div>'}</div>
    <div class="row" style="cursor:default;justify-content:flex-end"><button class="eb" id="oc">Cancel</button></div>`);
  $('#oc', m).onclick = () => m.remove();
  m.querySelectorAll('[data-p]').forEach(r => r.onclick = async () => { try { await send('POST', '/api/open', { path: r.dataset.p }); m.remove(); S.sel = null; E.cfg = null; await load(); } catch (er) { toast(er.message, true); } });
}
async function buildNC() {
  try {
    if (E.timer || E.state === 'failed') await flush();
    if (E.state === 'failed') return;
    const r = await send('POST', '/api/build');
    const bad = Object.keys(r.errors || {});
    toast(`Wrote ${r.files.length} file(s) to ${r.dir}` + (bad.length ? `. Skipped (errors): ${bad.join(', ')}` : ''), bad.length > 0);
  } catch (e) { toast('Build failed: ' + e.message, true); }
}

// ---------- styles + start
document.head.insertAdjacentHTML('beforeend', `<style>
  #editor { position:absolute; top:44px; right:8px; bottom:8px; width:380px; z-index:8; background:var(--panel); border:1px solid var(--line); border-radius:8px; overflow:auto; box-shadow:0 6px 24px #0008; display:none; }
  .etabs { position:sticky; top:0; background:var(--panel); display:flex; gap:4px; padding:6px; border-bottom:1px solid var(--line); z-index:2; }
  .etabs button, .eb { background:#2e353d; color:var(--text); border:1px solid var(--line); border-radius:5px; padding:3px 9px; cursor:pointer; font:inherit; }
  .ss { margin-left:auto; align-self:center; font-size:11px; color:var(--dim); } .ss.pending,.ss.saving { color:var(--warn); } .ss.failed { color:var(--err); font-weight:600; }
  .etabs button:last-child { margin-left:6px !important; }
  .etabs button.on, .eb.pri { background:#263c58; border-color:var(--acc); } .eb:disabled { opacity:.35; cursor:default; }
  .eh { font-size:11px; letter-spacing:.08em; text-transform:uppercase; color:var(--dim); padding:10px 12px 4px; }
  .fl { display:grid; grid-template-columns:150px 1fr; gap:2px 8px; padding:3px 12px; align-items:center; }
  .fl .fh { grid-column:2; color:var(--dim); font-size:11px; } .fn { color:#cfd6df; } .fg { padding:8px 12px 0; color:var(--acc); font-size:11px; text-transform:uppercase; letter-spacing:.06em; }
  .ei { background:#1b1f24; color:var(--text); border:1px solid var(--line); border-radius:4px; padding:3px 6px; font:inherit; min-width:0; width:100%; }
  input[type=checkbox].ei { width:auto; justify-self:start; } .ei.need { border-color:var(--warn); } .ei:focus { outline:1px solid var(--acc); }
  details.td { margin:4px 8px; border:1px solid var(--line); border-radius:6px; } details.td summary { padding:5px 8px; cursor:pointer; } details.td summary a { float:right; font-size:11px; }
  #toast { position:fixed; bottom:14px; left:50%; transform:translateX(-50%); background:#263c58; border:1px solid var(--acc); padding:8px 14px; border-radius:6px; z-index:50; max-width:70%; display:none; }
  #toast.bad { background:#4a2326; border-color:var(--err); }
  #modal { position:fixed; inset:0; background:#000a; z-index:40; display:flex; align-items:center; justify-content:center; }
  .mbox { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:14px 6px; width:480px; max-height:80vh; overflow:auto; } .mbox h3 { margin:0 12px 8px; }
  .plist { max-height:300px; overflow:auto; margin-bottom:8px; }
</style>`);
(async () => {
  try { E.schema = await jget('/api/schema'); await fetchFiles(); await syncCfg(); } catch (e) { console.error(e); }
  drawSide(); drawEditor();
})();
