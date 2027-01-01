const $ = id => document.getElementById(id);
const el = (tag, text = '', cls = '') => Object.assign(document.createElement(tag), {textContent: text, className: cls});

let fields, keys, data = {}, rev = 0, errors = {}, photos = [], ai = {settings: {}, config: {}};
let current = null, page = 1, zoom = 100, photoZoom = 100, mode = 'Form', filter = 'All';
let timer, busy, dirty = false, failed = false, currentPhoto = null;
let photoRun = false, toastTimer, ssn = '', redactMode = false, redactionDrag = null;

const SSN_KEY = 'Social Security number';
const row = k => data[k] || {};
const show = (k, v) => fields[k].options[v] || v || '—';
const pageOf = k => fields[k].boxes[0].page;
const photoMeta = id => photos.find(p => p.id === id);
const photoLabel = (p, i) => `Photo ${i + 1} · page ${p.page}`;

function toast(message) {
  const node = $('toast');
  node.textContent = message;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 4200);
}

function buttons(id, labels, on, fn) {
  $(id).replaceChildren(...labels.map(name => {
    const b = el('button', name, name === on ? 'on' : '');
    b.type = 'button';
    b.onclick = () => fn(name);
    return b;
  }));
}

function options(node, items, val) {
  node.replaceChildren(...items.map(([v, l]) => new Option(l, v)));
  node.value = val || '';
}

function applyState(payload) {
  if (typeof payload.rev === 'number') rev = payload.rev;
  if (payload.data) data = payload.data;
  if (payload.errors) errors = payload.errors;
  if (typeof payload.ssn === 'string') ssn = payload.ssn;
  if (Array.isArray(payload.photos)) photos = payload.photos;
  if (payload.ai) ai = payload.ai;
  refreshAIDot();
  syncSsnUI();
}

function syncSsnUI() {
  const input = $('ssn');
  if (!input) return;
  if (document.activeElement !== input && input.value !== ssn) input.value = ssn;
  const err = $('ssnError');
  if (!err) return;
  if (/^\d{9}$/.test(ssn)) {
    err.hidden = true;
    err.textContent = '';
  } else if (ssn) {
    err.hidden = false;
    err.textContent = 'Enter all 9 digits.';
  } else {
    err.hidden = false;
    err.textContent = 'Required before AI transcription or export.';
  }
}

function refreshAIDot() {
  const s = ai.settings || {};
  const ok = !!(s.saved && s.model && s.endpoint);
  $('aiDot').classList.toggle('on', ok);
  $('aiBtn').title = ok ? `Local AI: ${s.model} at ${s.endpoint}` : 'Configure local AI';
}

async function errorFromResponse(res) {
  let message = `Request failed (${res.status})`;
  try {
    const body = await res.json();
    if (body && body.error) message = body.error;
  } catch (_) {
    try {
      const text = await res.text();
      if (text) message = text.slice(0, 240);
    } catch (_) {}
  }
  return new Error(message);
}

async function post(path, payload) {
  const res = await fetch('/' + path, {
    method: 'POST',
    headers: {'X-Review': '1', 'Content-Type': 'application/json'},
    body: JSON.stringify(payload || {})
  });
  if (!res.ok) throw await errorFromResponse(res);
  return res.json();
}

async function postBlob(path, payload) {
  const res = await fetch('/' + path, {
    method: 'POST',
    headers: {'X-Review': '1', 'Content-Type': 'application/json'},
    body: JSON.stringify(payload || {})
  });
  if (!res.ok) throw await errorFromResponse(res);
  return res.blob();
}

async function postRaw(path, blob) {
  const res = await fetch(path, {
    method: 'POST',
    headers: {'X-Review': '1', 'Content-Type': 'image/jpeg'},
    body: blob
  });
  if (!res.ok) throw await errorFromResponse(res);
  return res.json();
}

async function getJSON(path) {
  const res = await fetch(path);
  if (!res.ok) throw await errorFromResponse(res);
  return res.json();
}

function status(k) {
  const {old, now} = row(k);
  return errors[k] ? 'Fix' : old ? (now ? (old === now ? 'Same' : 'Changed') : 'Pending') : (now ? 'New' : 'Blank');
}

function needs(k) {
  const r = row(k);
  return !!(errors[k] || ((r.old || r.now || r.note) && !r.verified));
}

function stats() {
  $('count').textContent = keys.filter(k => row(k).now).length + ' of ' + keys.length + ' filled';
  const n = Object.keys(errors).length;
  $('warning').hidden = !n && !failed;
  $('warning').textContent = failed
    ? 'Save failed. Keep this tab open and check the local service or another open draft.'
    : n + ' flagged. Check the Review tab before export.';
}

function badge(k, node) {
  const s = status(k);
  node.textContent = errors[k] || s;
  node.className = errors[k] ? 'bad' : s.toLowerCase();
  if (needs(k) && !errors[k]) node.textContent += ' · Check';
  else if (row(k).verified && !errors[k]) node.textContent += ' · Reviewed';
}

function list() {
  stats();
  buttons('tabs', ['All', 'Same', 'Changed', 'New', 'Review'], filter, v => { filter = v; list(); });
  const q = $('search').value.toLowerCase().trim();
  const scope = +$('scope').value;
  const L = $('list');
  L.replaceChildren();
  for (const k of keys) {
    const f = fields[k], r = row(k), s = status(k);
    if (scope && !f.boxes.some(b => b.page === scope)) continue;
    if (filter === 'Review' ? (!errors[k] && !needs(k)) : filter !== 'All' && s !== filter) continue;
    if (q && ![k, f.label, r.old, r.now, r.note, ...Object.values(f.options)].join(' ').toLowerCase().includes(q)) continue;
    const box = el('div', '', 'entry' + (current === k ? ' chosen' : ''));
    const b = el('button', '', 'item');
    b.type = 'button';
    const meta = el('small', k === 'Social Security number' ? 'All pages' : 'Page ' + pageOf(k));
    const tag = el('span');
    badge(k, tag);
    meta.append(tag);
    b.append(meta, document.createTextNode(f.label));
    if (current !== k && (r.old || r.now)) b.append(el('span', show(k, r.old) + '  →  ' + show(k, r.now), 'value'));
    b.onclick = () => select(k, scope || pageOf(k));
    box.append(b);
    if (k === current) box.append(editor(k, tag));
    L.append(box);
  }
  if (!L.children.length) L.append(el('p', 'No matching answers. Try All or clear the search.', 'empty'));
}

function editor(k, tag) {
  const f = fields[k], r = row(k);
  const div = el('div', '', 'edit'), pair = el('div', '', 'pair');

  function change(key, value, keepVerified = false) {
    const next = {...row(k), [key]: value};
    if (!keepVerified) delete next.verified;
    data[k] = next;
    delete errors[k];
    badge(k, tag);
    stats();
    schedule();
    overlay();
  }

  for (const key of ['old', 'now']) {
    const label = el('label', key === 'old' ? 'Last year' : 'This year');
    const opts = Object.entries(f.options);
    const input = el(opts.length ? 'select' : 'input');
    input.id = key;
    if (opts.length) options(input, [['', 'Select…'], ...opts], r[key]);
    else {
      input.value = r[key] || '';
      input.autocomplete = 'off';
      input.placeholder = f.label.toLowerCase().includes('two digit month') ? 'MM/DD/YYYY' : 'Enter answer';
    }
    input.oninput = () => { change(key, input.value); if (key === 'old') copy.disabled = !input.value; };
    input.onchange = () => { if (key === 'now') jump(false); };
    label.append(input);
    pair.append(label);
  }

  const actions = el('div', '', 'actions');
  const copy = el('button', 'Use last year →');
  copy.type = 'button';
  copy.disabled = !r.old;
  copy.onclick = () => {
    if ($('now').value && $('now').value !== $('old').value && !confirm('Replace this year’s answer?')) return;
    $('now').value = $('old').value;
    $('now').oninput();
    jump(false);
  };
  const link = el('select');
  link.setAttribute('aria-label', 'Linked reference photo');
  options(link, [['', 'Link photo…'], ...photos.map((p, i) => [p.id, photoLabel(p, i)])], r.photo || '');
  link.onchange = () => {
    change('photo', link.value);
    if (link.value) { showPhoto(link.value); view('Compare'); }
  };
  const review = el('button', r.verified ? 'Reviewed ✓' : 'Mark reviewed');
  review.type = 'button';
  review.disabled = !(r.old || r.now || r.note);
  review.onclick = () => {
    data[k] = {...row(k), verified: !r.verified};
    delete errors[k];
    list();
    schedule();
  };
  actions.append(copy, link, review);

  const note = el('input');
  note.id = 'note';
  note.placeholder = 'Source or review note';
  note.setAttribute('aria-label', note.placeholder);
  note.value = r.note || '';
  note.oninput = () => change('note', note.value);
  div.append(pair, actions);
  if (r.note) div.append(el('p', r.note));
  div.append(note);
  return div;
}

function select(k, p, from = false) {
  current = k;
  if (from) {
    $('scope').value = '';
    filter = 'All';
    $('search').value = '';
  }
  const targetPage = p || pageOf(k);
  if (row(k).photo && photoMeta(row(k).photo)) {
    showPhoto(row(k).photo);
    view('Compare', false);
  } else {
    const match = photos.find(ph => ph.page === targetPage);
    if (match && mode !== 'Photos' && mode !== 'Form') showPhoto(match.id);
  }
  list();
  const chosen = document.querySelector('.chosen');
  if (chosen && $('list').firstChild) $('list').scrollTop = Math.max(0, chosen.offsetTop - $('list').firstChild.offsetTop);
  go(targetPage, true);
}

function overlay() {
  $('overlay').replaceChildren();
  for (const k of keys) for (const b of fields[k].boxes) {
    if (b.page !== page) continue;
    const v = row(k).now, hit = !b.opt || v === b.opt;
    const box = el('button', '', 'box ' + (current === k && (hit || !v) ? 'active' : hit && v ? (status(k) === 'Changed' ? 'diff' : 'filled') : ''));
    box.type = 'button';
    box.style.cssText = 'left:' + b.x / 6.12 + '%;top:' + b.y / 7.92 + '%;width:' + b.w / 6.12 + '%;height:' + b.h / 7.92 + '%';
    box.title = fields[k].label + (b.opt ? ' · ' + show(k, b.opt) : '');
    box.setAttribute('aria-label', box.title);
    box.onclick = () => select(k, page, true);
    $('overlay').append(box);
  }
}

function jump(smooth) {
  requestAnimationFrame(() => {
    const a = document.querySelector('.box.active'), p = $('paper');
    if (!a) return;
    p.scrollTo({top: a.offsetTop - p.clientHeight * 0.4, left: a.offsetLeft - p.clientWidth * 0.33, behavior: smooth ? 'smooth' : 'instant'});
  });
}

function go(p, focus = false) {
  page = p;
  $('page').value = p;
  $('prev').disabled = p === 1;
  $('next').disabled = p === 12;
  const path = '/page/' + page + '?rev=' + rev;
  if ($('pdf').getAttribute('src') !== path) {
    $('pdf').style.visibility = 'hidden';
    $('pdf').src = path;
  }
  overlay();
  if (focus) jump(true);
}

function navigate(p) {
  const match = photos.find(ph => ph.page === p);
  if (match) showPhoto(match.id);
  else if (p === 12 && mode !== 'Photos') view('Form');
  current = null;
  filter = 'All';
  $('search').value = '';
  $('scope').value = p;
  list();
  $('list').scrollTop = 0;
  $('paper').scrollTo(0, 0);
  go(p);
}

function resize(n) {
  zoom = Math.max(70, Math.min(300, n));
  $('sheet').style.width = zoom + '%';
  $('zoom').textContent = zoom + '%';
  jump(false);
}

function view(v, doJump = true) {
  mode = v;
  buttons('modes', ['Form', 'Compare', 'Photos'], v, view);
  $('source').hidden = v === 'Form';
  $('dest').hidden = v === 'Photos';
  $('stage').classList.toggle('stage-photos', v === 'Photos');
  if (v === 'Photos' && photos.length && (!currentPhoto || !photoMeta(currentPhoto))) currentPhoto = photos[0].id;
  if (v === 'Compare' && !currentPhoto && photos.length) currentPhoto = photos[0].id;
  updatePhotoPanels();
  if (v !== 'Photos' && doJump) jump(false);
  if (v !== 'Form') requestAnimationFrame(applyPhotoTransform);
}

function showPhoto(id) {
  if (!photoMeta(id)) return;
  currentPhoto = id;
  updatePhotoPanels();
}

function forwardPoint(p, q, rot) {
  if (rot === 90) return [1 - q, p];
  if (rot === 180) return [1 - p, 1 - q];
  if (rot === 270) return [q, 1 - p];
  return [p, q];
}

function inversePoint(u, v, rot) {
  if (rot === 90) return [v, 1 - u];
  if (rot === 180) return [1 - u, 1 - v];
  if (rot === 270) return [1 - v, u];
  return [u, v];
}

function rectFromPoints(points) {
  const xs = points.map(p => p[0]), ys = points.map(p => p[1]);
  const x0 = Math.max(0, Math.min(...xs)), y0 = Math.max(0, Math.min(...ys));
  const x1 = Math.min(1, Math.max(...xs)), y1 = Math.min(1, Math.max(...ys));
  return {x: x0, y: y0, w: Math.max(0, x1 - x0), h: Math.max(0, y1 - y0)};
}

function originalRectToDisplay(rect, rot) {
  const pts = [
    forwardPoint(rect.x, rect.y, rot),
    forwardPoint(rect.x + rect.w, rect.y, rot),
    forwardPoint(rect.x + rect.w, rect.y + rect.h, rot),
    forwardPoint(rect.x, rect.y + rect.h, rot)
  ];
  return rectFromPoints(pts);
}

function displayRectToOriginal(u0, v0, u1, v1, rot) {
  const pts = [
    inversePoint(u0, v0, rot), inversePoint(u1, v0, rot),
    inversePoint(u1, v1, rot), inversePoint(u0, v1, rot)
  ];
  const rect = rectFromPoints(pts);
  return {x: +rect.x.toFixed(5), y: +rect.y.toFixed(5), w: +rect.w.toFixed(5), h: +rect.h.toFixed(5)};
}

function renderRedactions() {
  const overlay = $('redactions');
  if (!overlay) return;
  overlay.replaceChildren();
  const meta = photoMeta(currentPhoto);
  const has = !!meta;
  $('redact').classList.toggle('on', redactMode && has);
  $('redact').disabled = !has || photoRun;
  $('clearRedact').disabled = !has || !(meta.redactions || []).length || photoRun;
  $('redactHint').hidden = !(redactMode && has);
  $('frame').classList.toggle('redacting', !!(redactMode && has && !photoRun));
  if (!has) return;
  const rot = ((meta.rotate || 0) % 360 + 360) % 360;
  for (const rect of meta.redactions || []) {
    const d = originalRectToDisplay(rect, rot);
    const node = el('div', '', 'redaction');
    node.style.cssText = `left:${d.x * 100}%;top:${d.y * 100}%;width:${d.w * 100}%;height:${d.h * 100}%`;
    overlay.append(node);
  }
}

function updatePhotoPanels() {
  if (currentPhoto && !photoMeta(currentPhoto)) currentPhoto = null;
  const has = !!currentPhoto;
  $('blank').hidden = has;
  $('tools').hidden = !has;
  $('photobox').hidden = !has;
  if (!has) {
    renderRedactions();
    return;
  }
  options($('pick'), photos.map((p, i) => [p.id, photoLabel(p, i)]), currentPhoto);
  const src = '/photos/' + currentPhoto + '.jpg';
  if ($('photo').getAttribute('src') !== src) {
    $('photo').style.width = '';
    $('photo').style.height = '';
    $('frame').style.width = '';
    $('frame').style.height = '';
    $('photo').src = src;
  }
  renderRedactions();
  requestAnimationFrame(applyPhotoTransform);
}

function applyPhotoTransform() {
  const meta = photoMeta(currentPhoto);
  if (!meta) return;
  const img = $('photo'), frame = $('frame'), box = $('photobox');
  const natW = img.naturalWidth, natH = img.naturalHeight;
  if (!natW || !natH || !box.clientWidth) return;
  const rot = ((meta.rotate || 0) % 360 + 360) % 360;
  const rotated = rot % 180 !== 0;
  const availW = Math.max(120, box.clientWidth - 40);
  const availH = Math.max(120, box.clientHeight - 40);
  const fit = rotated ? Math.min(availW / natH, availH / natW) : Math.min(availW / natW, availH / natH);
  const scale = Math.max(0.03, fit * (photoZoom / 100));
  const rawW = natW * scale, rawH = natH * scale;
  frame.style.width = (rotated ? rawH : rawW) + 'px';
  frame.style.height = (rotated ? rawW : rawH) + 'px';
  img.style.width = rawW + 'px';
  img.style.height = rawH + 'px';
  img.style.transform = `translate(-50%,-50%) rotate(${rot}deg)`;
  if (!redactionDrag) renderRedactions();
}

async function rotateCurrent(delta) {
  const meta = photoMeta(currentPhoto);
  if (!meta || photoRun) return;
  const rotate = ((meta.rotate || 0) + delta + 360) % 360;
  try {
    const res = await post('photos/update', {id: meta.id, rotate});
    photos = res.photos;
    applyPhotoTransform();
    if (!$('trDialog').open) updatePhotoPanels();
  } catch (e) {
    toast(e.message);
  }
}

async function deleteCurrentPhoto() {
  const meta = photoMeta(currentPhoto);
  if (!meta || photoRun) return;
  if (!confirm('Remove this photo from the workspace?')) return;
  try {
    const res = await post('photos/delete', {id: meta.id});
    applyState(res);
    currentPhoto = photos.length ? photos[0].id : null;
    updatePhotoPanels();
    list();
    if (mode !== 'Form') requestAnimationFrame(applyPhotoTransform);
    toast('Photo removed.');
  } catch (e) {
    toast(e.message);
  }
}

async function send(path, body) {
  const res = await fetch('/' + path, {
    method: 'POST',
    headers: {'X-Review': '1', 'Content-Type': 'application/json'},
    body
  });
  if (!res.ok) throw await errorFromResponse(res);
  return (path === 'export' || path === 'fax') ? res.blob() : res.json();
}

function schedule() {
  dirty = true;
  $('save').textContent = 'Saving…';
  clearTimeout(timer);
  timer = setTimeout(() => flush().catch(() => {}), 450);
}

async function flush() {
  clearTimeout(timer);
  if (busy) await busy;
  if (!dirty) return;
  dirty = false;
  busy = send('save', JSON.stringify({data, rev, ssn})).then(s => {
    rev = s.rev;
    errors = s.errors;
    if (typeof s.ssn === 'string') ssn = s.ssn;
    failed = false;
    syncSsnUI();
    if (!dirty) {
      $('save').textContent = 'Saved locally';
      stats();
      go(page);
      const tag = document.querySelector('.chosen small span');
      if (tag && current) badge(current, tag);
    }
  }).catch(e => {
    dirty = failed = true;
    $('save').textContent = 'Unsaved';
    stats();
    throw e;
  }).finally(() => { busy = null; });
  await busy;
  if (dirty) await flush();
}

/* ---------- AI settings ---------- */

let aiAckOrigin = '';

function isLocalEndpointValue(raw) {
  let url;
  try { url = new URL(raw); } catch (_) { return true; }
  if (!['http:', 'https:'].includes(url.protocol)) return true;
  const host = url.hostname.toLowerCase().replace(/^\[|\]$/g, '');
  if (['localhost', 'host.docker.internal', 'host-gateway', '::1'].includes(host) || host.endsWith('.localhost') || host.endsWith('.local')) return true;
  if (/^127\./.test(host) || /^10\./.test(host) || /^192\.168\./.test(host) || /^172\.(1[6-9]|2\d|3[01])\./.test(host)) return true;
  if (/^(fc|fd|fe80:)/.test(host)) return true;
  return false;
}

function isOpenRouterValue(raw) {
  try {
    const host = new URL(raw).hostname.toLowerCase();
    return host === 'openrouter.ai' || host.endsWith('.openrouter.ai');
  } catch (_) {
    return false;
  }
}

function endpointIsRemoteForUI(raw) {
  const value = (raw || '').trim().replace(/\/+$/, '');
  const saved = ((ai.settings || {}).endpoint || '').trim().replace(/\/+$/, '');
  if (value && value === saved && ai.settings && ai.settings.saved) return !!ai.settings.remote;
  return !!value && !isLocalEndpointValue(value);
}

function updateKeyHint() {
  const s = ai.settings || {};
  const remote = endpointIsRemoteForUI($('aiEndpoint').value.trim());
  $('aiKey').placeholder = s.has_api_key ? 'Stored — type to replace' : (remote ? 'Required for remote APIs' : 'Optional');
  $('aiKeyHint').textContent = s.has_api_key
    ? 'A key is stored on this server. Leave blank to keep it.'
    : (remote ? 'Required for remote APIs such as OpenRouter; stored only on this server' : 'Optional for local servers; stored only on this server');
}

function syncRemoteUI() {
  const raw = $('aiEndpoint').value.trim();
  const remote = endpointIsRemoteForUI(raw);
  const c = ai.config || {};
  $('aiRemoteBox').hidden = !remote;
  updateKeyHint();
  if (!remote) return;
  const openrouter = isOpenRouterValue(raw);
  $('aiRemoteTitle').textContent = openrouter ? 'OpenRouter — remote API (not recommended)' : 'Remote API (not recommended)';
  $('aiRemoteDetail').textContent = openrouter
    ? 'OpenRouter requests from this app always include provider.zdr=true and data_collection="deny". For the strictest guarantee, set ZDR only in OpenRouter Settings → Privacy or a guardrail; Safety Retention endpoints may otherwise be eligible.'
    : 'This app cannot enforce or verify Zero Data Retention on a generic remote endpoint. Continue only if your provider guarantees ZDR.';
  $('aiRemoteDisabled').hidden = !!c.allow_remote;
  $('aiZdrAckWrap').hidden = !c.allow_remote;
  $('aiZdrAck').disabled = !c.allow_remote;
  if (!c.allow_remote) $('aiZdrAck').checked = false;
}

function updatePresetSelection() {
  const value = $('aiEndpoint').value.trim().replace(/\/+$/, '');
  [...$('aiPresets').children].forEach(b => {
    const endpoint = (b.dataset.endpoint || '').replace(/\/+$/, '');
    b.classList.toggle('on', endpoint === value);
  });
}

function onAiEndpointChanged() {
  const value = $('aiEndpoint').value.trim().replace(/\/+$/, '');
  if (value !== aiAckOrigin) $('aiZdrAck').checked = false;
  updatePresetSelection();
  syncRemoteUI();
  $('aiZdrStatus').textContent = '';
  $('aiZdrStatus').className = 'hint';
}

function fillAIDialog(message = '') {
  const s = ai.settings || {}, c = ai.config || {};
  $('aiGuard').textContent = c.allow_remote
    ? 'Local AI is recommended. Remote APIs are optional and require an explicit Zero Data Retention (ZDR) confirmation.'
    : 'Remote APIs are disabled by the server operator. Only local or private-network endpoints are allowed.';
  $('aiGuard').className = 'guard' + (c.allow_remote ? '' : ' remote');
  const endpoint = s.endpoint || c.default_endpoint || '';
  $('aiEndpoint').value = endpoint;
  aiAckOrigin = endpoint.trim().replace(/\/+$/, '');
  $('aiModel').value = s.model || '';
  $('aiKey').value = '';
  $('aiClearKeyWrap').hidden = !s.has_api_key;
  $('aiClearKey').checked = false;
  $('aiZdrAck').checked = !!(s.remote && s.zdr_ack);
  const presets = $('aiPresets');
  presets.replaceChildren();
  for (const p of c.presets || []) {
    if (p.kind === 'remote' && !c.allow_remote) continue;
    const b = el('button', p.name);
    b.type = 'button';
    b.dataset.endpoint = p.endpoint;
    b.dataset.kind = p.kind || 'local';
    b.onclick = () => {
      $('aiEndpoint').value = p.endpoint;
      onAiEndpointChanged();
      $('aiStatus').textContent = p.kind === 'remote'
        ? `${p.name} preset filled. Add an API key, tick the ZDR confirmation, then Save & detect models.`
        : 'Preset filled. Press “Save & detect models”.';
    };
    presets.append(b);
  }
  updatePresetSelection();
  syncRemoteUI();
  const select = $('aiModelSelect');
  select.replaceChildren(new Option('Detect models to choose…', ''));
  $('aiModels').replaceChildren();
  $('aiStatus').textContent = message;
  $('aiZdrStatus').textContent = '';
  $('aiZdrStatus').className = 'hint';
}

function openAIDialog(message = '') {
  fillAIDialog(message);
  $('aiDialog').showModal();
  $('aiEndpoint').focus();
}

async function saveAISettings(closeAfter = false) {
  const endpoint = $('aiEndpoint').value.trim();
  const remote = endpointIsRemoteForUI(endpoint);
  const config = ai.config || {};
  if (remote && !config.allow_remote) {
    throw new Error('Remote APIs are disabled by the server operator (ALLOW_REMOTE_AI=0).');
  }
  if (remote && !$('aiZdrAck').checked) {
    throw new Error('Confirm the remote-API and Zero Data Retention (ZDR) warning before saving a remote endpoint.');
  }
  const payload = {
    endpoint,
    model: $('aiModel').value.trim(),
    zdr_ack: remote ? true : false
  };
  if ($('aiKey').value.trim()) payload.api_key = $('aiKey').value.trim();
  if ($('aiClearKey').checked) payload.clear_api_key = true;
  const res = await post('api/ai/settings', payload);
  ai = res;
  refreshAIDot();
  const s = ai.settings;
  $('aiEndpoint').value = s.endpoint;
  aiAckOrigin = s.endpoint.trim().replace(/\/+$/, '');
  $('aiZdrAck').checked = !!(s.remote && s.zdr_ack);
  $('aiKey').value = '';
  $('aiClearKeyWrap').hidden = !s.has_api_key;
  $('aiClearKey').checked = false;
  updatePresetSelection();
  syncRemoteUI();
  if (closeAfter) {
    $('aiDialog').close();
    toast(s.model
      ? (s.remote
        ? (s.provider === 'openrouter' ? 'OpenRouter (ZDR) settings saved.' : 'Remote AI settings saved with ZDR confirmed.')
        : 'Local AI settings saved.')
      : 'Endpoint saved. Add a model when you are ready.');
  }
  return ai;
}

async function detectModels() {
  const data = await getJSON('api/ai/models');
  const models = data.models || [];
  const select = $('aiModelSelect');
  select.replaceChildren(new Option(models.length ? `${models.length} detected — choose one` : 'No models found', ''));
  for (const model of models) select.append(new Option(model, model));
  const list = $('aiModels');
  list.replaceChildren(...models.map(model => { const o = document.createElement('option'); o.value = model; return o; }));
  const currentModel = $('aiModel').value.trim();
  if (models.length) {
    if (!currentModel) $('aiModel').value = models[0];
    select.value = models.includes($('aiModel').value.trim()) ? $('aiModel').value.trim() : '';
  }
  return data;
}

function updateZdrStatus(info) {
  const node = $('aiZdrStatus');
  node.className = 'hint';
  node.textContent = '';
  if (info.zdr) {
    const z = info.zdr;
    if (z.verified && z.all_groups_required) {
      node.textContent = 'OpenRouter ZDR: requests send provider.zdr=true; this key policy requires ZDR for all model groups' + (z.training_disabled ? ' and training is disabled.' : '.');
      node.classList.add('zdr-ok');
    } else if (z.verified) {
      node.textContent = 'OpenRouter ZDR: requests send provider.zdr=true, but this key does not require ZDR for every model group. Set ZDR only in OpenRouter Privacy or a guardrail for the strictest rule.';
      node.classList.add('zdr-warn');
    } else {
      node.textContent = 'OpenRouter ZDR: requests send provider.zdr=true. Key policy check unavailable' + (z.error ? ` (${z.error})` : '') + '. Set ZDR only in OpenRouter Privacy or a guardrail for the strictest rule.';
      node.classList.add('zdr-warn');
    }
  } else if (info.provider === 'remote') {
    node.textContent = 'Generic remote endpoint: this app cannot verify Zero Data Retention. Confirm your provider guarantees ZDR.';
    node.classList.add('zdr-warn');
  }
}

/* ---------- AI transcription ---------- */

function setTranscribeRunning(run) {
  photoRun = run;
  $('trStart').disabled = run;
  $('trClose').disabled = run;
  $('trCancel').disabled = run;
  if (run) {
    $('trClose').title = 'Wait for transcription to finish';
    for (const node of $('trList').querySelectorAll('input,select,button')) node.disabled = true;
    $('trOverwrite').disabled = true;
  } else {
    $('trClose').title = '';
    for (const node of $('trList').querySelectorAll('input,select,button')) {
      node.disabled = node.classList.contains('tr-redact') && !photoMeta(node.dataset.photo || '');
    }
    $('trOverwrite').disabled = false;
    updateTranscribeReady();
  }
  $('trOverwriteWrap').style.opacity = run ? '.55' : '';
}

function transcribeItems() {
  return [...$('trList').children].map(itemEl => ({
    el: itemEl,
    id: itemEl.dataset.id,
    check: itemEl.querySelector('.tr-check'),
    page: +itemEl.querySelector('.tr-page').value,
    result: itemEl.querySelector('.photo-result')
  }));
}

function transcribeReadyForAI(id) {
  const meta = photoMeta(id);
  return !!(meta && ((meta.redactions || []).length || meta.no_ssn));
}

function updateTranscribeReady() {
  if (photoRun || !$('trList').isConnected) return;
  const items = transcribeItems();
  const selected = items.filter(item => item.check.checked);
  const blocked = selected.filter(item => !transcribeReadyForAI(item.id));
  $('trStart').disabled = !selected.length || blocked.length > 0;
  if (!selected.length) {
    $('trSummary').textContent = 'Select at least one photo.';
  } else if (blocked.length) {
    $('trSummary').textContent = 'Black out the SSN on each checked photo or mark “No SSN on photo” before transcribing.';
  } else if ($('trSummary').textContent.startsWith('Black out') || $('trSummary').textContent.startsWith('Select at least')) {
    $('trSummary').textContent = '';
  }
}

function openTranscribe() {
  const s = ai.settings || {};
  if (!/^\d{9}$/.test(ssn)) {
    syncSsnUI();
    $('ssn').focus();
    toast('Enter your 9-digit Social Security number first — it stays local and is never sent to AI.');
    return;
  }
  if (!s.model || !s.endpoint) {
    openAIDialog('Choose or detect a vision model before transcribing photos.');
    return;
  }
  fillTranscribe();
  $('trDialog').showModal();
}

function renderRowSsn(item, p) {
  const wrap = item.querySelector('.photo-ssn');
  if (!wrap) return;
  wrap.replaceChildren();
  wrap.className = 'photo-ssn';
  const count = (p.redactions || []).length;
  if (count) {
    wrap.classList.add('ok');
    wrap.textContent = `SSN blacked out (${count})`;
    return;
  }
  wrap.classList.add('warn');
  const label = el('label', '', 'check mini');
  const cb = el('input');
  cb.type = 'checkbox';
  cb.className = 'tr-no-ssn';
  cb.checked = !!p.no_ssn;
  cb.onchange = async () => {
    try {
      const res = await post('photos/update', {id: p.id, no_ssn: cb.checked});
      photos = res.photos;
      renderRowSsn(item, photoMeta(p.id));
      updateTranscribeReady();
    } catch (e) {
      toast(e.message);
      cb.checked = !cb.checked;
    }
  };
  label.append(cb, document.createTextNode('No SSN on photo'));
  const btn = el('button', 'Redact', 'tr-redact');
  btn.type = 'button';
  btn.dataset.photo = p.id;
  btn.onclick = () => {
    if (photoRun) return;
    $('trDialog').close();
    showPhoto(p.id);
    view('Compare');
    redactMode = true;
    renderRedactions();
    toast('Drag a box over the SSN on this photo, then reopen AI transcribe.');
  };
  wrap.append(label, btn);
}

function fillTranscribe() {
  const s = ai.settings;
  const remoteNote = s.remote
    ? (s.provider === 'openrouter' ? 'Remote API — OpenRouter request-level ZDR is enforced. ' : 'Remote API — confirm your provider guarantees ZDR. ')
    : '';
  $('trIntro').textContent = remoteNote + `Each checked photo is sent to ${s.model} at ${s.endpoint}. Filled answers are imported into “Last year” only; “This year” is never changed.`;
  const hasPhotos = photos.length > 0;
  $('trEmpty').hidden = hasPhotos;
  $('trList').hidden = !hasPhotos;
  $('trOverwriteWrap').hidden = !hasPhotos;
  $('trStart').hidden = !hasPhotos;
  $('trProgressWrap').hidden = true;
  $('trProgress').style.width = '0';
  $('trProgressText').textContent = '';
  $('trSummary').textContent = '';
  $('trList').replaceChildren();
  for (let i = 0; i < photos.length; i++) {
    const p = photos[i];
    const item = el('div', '', 'photo-item');
    item.dataset.id = p.id;
    const cb = el('input');
    cb.type = 'checkbox';
    cb.checked = true;
    cb.className = 'tr-check';
    cb.onchange = () => updateTranscribeReady();
    cb.setAttribute('aria-label', 'Transcribe ' + photoLabel(p, i));
    const name = el('span', photoLabel(p, i), 'photo-name');
    if (p.name) name.title = p.name;
    const sel = el('select');
    sel.className = 'tr-page';
    sel.setAttribute('aria-label', 'Form page for ' + photoLabel(p, i));
    for (let n = 1; n <= 11; n++) sel.append(new Option('Page ' + n, n));
    sel.value = String(p.page);
    sel.onchange = async () => {
      try {
        const res = await post('photos/update', {id: p.id, page: +sel.value});
        photos = res.photos;
        if (currentPhoto === p.id) updatePhotoPanels();
        list();
      } catch (e) {
        toast(e.message);
        sel.value = String(p.page);
      }
    };
    const ssnStatus = el('span', '', 'photo-ssn');
    const result = el('span', 'Ready', 'photo-result');
    item.append(cb, name, sel, ssnStatus, result);
    renderRowSsn(item, p);
    $('trList').append(item);
  }
  setTranscribeRunning(false);
}

async function startTranscription() {
  if (photoRun) return;
  const items = transcribeItems().filter(item => item.check.checked);
  if (!items.length) {
    $('trSummary').textContent = 'Select at least one photo.';
    updateTranscribeReady();
    return;
  }
  if (items.some(item => !transcribeReadyForAI(item.id))) {
    updateTranscribeReady();
    return;
  }
  try {
    await flush();
  } catch (e) {
    $('trSummary').textContent = 'Save failed: ' + e.message;
    return;
  }
  setTranscribeRunning(true);
  $('trProgressWrap').hidden = false;
  $('trSummary').textContent = '';
  let filled = 0, skipped = 0, done = 0, failure = null;
  for (let i = 0; i < items.length; i++) {
    const item = items[i];
    item.el.classList.remove('done', 'error');
    item.result.textContent = 'Reading…';
    $('trProgressText').textContent = `Transcribing ${i + 1} of ${items.length} — page ${item.page}…`;
    $('trProgress').style.width = (i / items.length * 100) + '%';
    try {
      const res = await post('api/ai/extract', {rev, photo: item.id, page: item.page, overwrite: $('trOverwrite').checked});
      applyState(res);
      done++;
      const values = (res.applied || []).filter(x => !x.note_only).length;
      const notes = (res.applied || []).filter(x => x.note_only).length;
      const skip = (res.skipped || []).length;
      filled += values;
      skipped += skip;
      item.result.textContent = values || notes
        ? `${values} filled${notes ? ' + ' + notes + ' note' + (notes === 1 ? '' : 's') : ''}${skip ? ' · ' + skip + ' skipped' : ''}`
        : (skip ? `${skip} skipped` : 'No answers found');
      item.el.classList.add('done');
    } catch (e) {
      item.el.classList.add('error');
      item.result.textContent = 'Failed';
      failure = e;
      break;
    }
  }
  setTranscribeRunning(false);
  if (failure) {
    $('trSummary').textContent = 'Stopped: ' + failure.message;
    if (done) { list(); go(page); }
    return;
  }
  $('trProgress').style.width = '100%';
  $('trProgressText').textContent = `Finished ${done} of ${items.length} photo${items.length === 1 ? '' : 's'}.`;
  $('trSummary').textContent = `Filled ${filled} last-year answer${filled === 1 ? '' : 's'}${skipped ? ` and skipped ${skipped}` : ''}. Review them before copying anything to this year.`;
  if (filled || done) {
    filter = 'Review';
    $('scope').value = '';
    $('search').value = '';
    current = null;
  }
  list();
  go(page);
  if (filled) toast(`AI filled ${filled} last-year answer${filled === 1 ? '' : 's'} — review them.`);
}

/* ---------- Photos & upload ---------- */

$('files').onchange = async e => {
  try {
    for (const file of e.target.files) {
      const img = await createImageBitmap(file);
      const canvas = el('canvas');
      const scale = Math.min(1, 3200 / Math.max(img.width, img.height));
      canvas.width = Math.max(1, Math.round(img.width * scale));
      canvas.height = Math.max(1, Math.round(img.height * scale));
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = 'white';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      img.close();
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.94));
      const res = await postRaw('upload?name=' + encodeURIComponent(file.name || 'photo.jpg'), blob);
      photos = res.photos;
      currentPhoto = res.photo.id;
      updatePhotoPanels();
      view('Compare');
      list();
      toast('Photo added.');
    }
  } catch (e) {
    toast(e.message);
  } finally {
    e.target.value = '';
  }
};

/* ---------- Event wiring ---------- */

$('add').onclick = $('up').onclick = () => $('files').click();
$('pick').onchange = e => { showPhoto(e.target.value); };
$('sm').onclick = () => { photoZoom = Math.max(50, Math.min(400, photoZoom - 25)); applyPhotoTransform(); };
$('lg').onclick = () => { photoZoom = Math.max(50, Math.min(400, photoZoom + 25)); applyPhotoTransform(); };
$('rotl').onclick = () => rotateCurrent(-90);
$('rotr').onclick = () => rotateCurrent(90);
$('delPhoto').onclick = deleteCurrentPhoto;
$('photo').onload = () => applyPhotoTransform();
$('photo').onerror = () => toast('That photo could not be loaded.');

$('ssn').oninput = () => {
  const raw = $('ssn').value;
  const digits = raw.replace(/\D/g, '').slice(0, 9);
  if (raw !== digits) $('ssn').value = digits;
  ssn = digits;
  syncSsnUI();
  schedule();
};
$('redact').onclick = () => {
  const meta = photoMeta(currentPhoto);
  if (!meta || photoRun) return;
  redactMode = !redactMode;
  renderRedactions();
  if (redactMode) toast('Drag a box over the SSN on the photo.');
};
$('clearRedact').onclick = async () => {
  const meta = photoMeta(currentPhoto);
  if (!meta || photoRun || !(meta.redactions || []).length) return;
  if (!confirm('Clear all blacked-out areas on this photo?')) return;
  try {
    const res = await post('photos/update', {id: meta.id, redactions: []});
    photos = res.photos;
    renderRedactions();
    toast('Blackout areas cleared.');
  } catch (e) {
    toast(e.message);
  }
};

const redactionOverlay = $('redactions');
function redactionPoint(e) {
  const box = $('frame').getBoundingClientRect();
  return {
    x: Math.max(0, Math.min(1, (e.clientX - box.left) / box.width)),
    y: Math.max(0, Math.min(1, (e.clientY - box.top) / box.height))
  };
}
redactionOverlay.addEventListener('pointerdown', e => {
  if (!redactMode || photoRun || !photoMeta(currentPhoto)) return;
  if (!e.isPrimary || (e.pointerType === 'mouse' && e.button !== 0)) return;
  e.preventDefault();
  const start = redactionPoint(e);
  const draft = el('div', '', 'redaction draft');
  draft.style.cssText = `left:${start.x * 100}%;top:${start.y * 100}%;width:0;height:0`;
  redactionOverlay.append(draft);
  redactionDrag = {start, draft, cur: null};
  try { redactionOverlay.setPointerCapture(e.pointerId); } catch (_) {}
});
redactionOverlay.addEventListener('pointermove', e => {
  if (!redactionDrag) return;
  const point = redactionPoint(e);
  const x0 = Math.min(redactionDrag.start.x, point.x), y0 = Math.min(redactionDrag.start.y, point.y);
  const x1 = Math.max(redactionDrag.start.x, point.x), y1 = Math.max(redactionDrag.start.y, point.y);
  redactionDrag.cur = {x: x0, y: y0, w: x1 - x0, h: y1 - y0};
  redactionDrag.draft.style.cssText = `left:${x0 * 100}%;top:${y0 * 100}%;width:${(x1 - x0) * 100}%;height:${(y1 - y0) * 100}%`;
});
redactionOverlay.addEventListener('pointercancel', () => {
  if (!redactionDrag) return;
  redactionDrag.draft.remove();
  redactionDrag = null;
});
redactionOverlay.addEventListener('pointerup', async e => {
  if (!redactionDrag) return;
  const drag = redactionDrag;
  redactionDrag = null;
  try { redactionOverlay.releasePointerCapture(e.pointerId); } catch (_) {}
  drag.draft.remove();
  if (!drag.cur || drag.cur.w < 0.015 || drag.cur.h < 0.015) return;
  const meta = photoMeta(currentPhoto);
  if (!meta) return;
  const rot = ((meta.rotate || 0) % 360 + 360) % 360;
  const rect = displayRectToOriginal(drag.cur.x, drag.cur.y, drag.cur.x + drag.cur.w, drag.cur.y + drag.cur.h, rot);
  if (rect.w < 0.005 || rect.h < 0.005) return;
  const redactions = [...(meta.redactions || []), rect].slice(0, 30);
  try {
    const res = await post('photos/update', {id: meta.id, redactions});
    photos = res.photos;
    renderRedactions();
    toast('Area blacked out — AI will not see it.');
  } catch (err) {
    toast(err.message);
  }
});

$('scope').onchange = e => { if (e.target.value) navigate(+e.target.value); else list(); };
$('search').oninput = list;
$('prev').onclick = () => navigate(page - 1);
$('next').onclick = () => navigate(page + 1);
$('page').onchange = e => navigate(+e.target.value);
$('minus').onclick = () => resize(zoom - 20);
$('plus').onclick = () => resize(zoom + 20);
$('zoom').onclick = () => resize(100);
$('pdf').onload = () => { $('pdf').style.visibility = 'visible'; };
$('pdf').onerror = () => toast('Page could not be rendered. Reload the site.');

$('aiBtn').onclick = () => openAIDialog();
$('aiClose').onclick = $('aiCancel').onclick = () => $('aiDialog').close();
$('aiEndpoint').oninput = () => { onAiEndpointChanged(); };
$('aiModelSelect').onchange = e => { if (e.target.value) $('aiModel').value = e.target.value; };
$('aiSave').onclick = async () => {
  try {
    $('aiStatus').textContent = 'Saving…';
    await saveAISettings(true);
  } catch (e) {
    $('aiStatus').textContent = e.message;
  }
};
$('aiDetect').onclick = async () => {
  try {
    $('aiStatus').textContent = 'Saving endpoint…';
    await saveAISettings(false);
    $('aiStatus').textContent = 'Checking for models…';
    $('aiZdrStatus').textContent = '';
    $('aiZdrStatus').className = 'hint';
    const data = await detectModels();
    const models = data.models || [];
    if (models.length) {
      if (!ai.settings.model && $('aiModel').value.trim()) {
        await saveAISettings(false);
      }
      const chosen = $('aiModel').value.trim();
      $('aiStatus').textContent = `Found ${models.length} model${models.length === 1 ? '' : 's'}.` + (chosen ? ` Using ${chosen}. Press Save if you change the model.` : '');
    } else {
      $('aiStatus').textContent = 'Connected, but the server listed no vision models. Load one, then detect again.';
    }
    updateZdrStatus(data);
  } catch (e) {
    $('aiStatus').textContent = e.message;
  }
};
$('resetWorkspace').onclick = async () => {
  if (!confirm('Clear this workspace? All draft answers, photos, and links will be deleted. AI settings are kept.')) return;
  try {
    const res = await post('api/reset', {confirm: 'clear'});
    applyState(res);
    current = null;
    currentPhoto = null;
    filter = 'All';
    $('search').value = '';
    $('scope').value = '';
    view('Form');
    list();
    go(1);
    $('aiDialog').close();
    toast('Workspace cleared.');
  } catch (e) {
    $('aiStatus').textContent = e.message;
  }
};

$('transcribe').onclick = openTranscribe;
$('trDialog').addEventListener('cancel', e => { if (photoRun) e.preventDefault(); });
$('trClose').onclick = $('trCancel').onclick = () => { if (!photoRun) $('trDialog').close(); };
$('trAddPhotos').onclick = () => { $('trDialog').close(); $('files').click(); };
$('trStart').onclick = startTranscription;

$('export').onclick = async () => {
  try {
    await flush();
    if (Object.keys(errors).length) {
      filter = 'Review';
      $('scope').value = $('search').value = '';
      current = Object.keys(errors)[0];
      list();
      go(pageOf(current), true);
      return;
    }
    if (!/^\d{9}$/.test(ssn)) {
      syncSsnUI();
      $('ssn').focus();
      toast('Enter your 9-digit Social Security number before exporting.');
      return;
    }
    const count = keys.filter(k => row(k).now).length;
    const unreviewed = keys.filter(k => row(k).now && !row(k).verified).length;
    $('summary').textContent = count + ' filled · ' + (keys.length - count) + ' blank · ' + unreviewed + ' filled answers awaiting review. SSN autofilled locally.';
    $('dialog').showModal();
  } catch (e) {
    toast(e.message);
  }
};
$('cancel').onclick = () => $('dialog').close();
for (const type of ['download', 'fax']) {
  $(type).onclick = async () => {
    try {
      const a = el('a');
      a.href = URL.createObjectURL(await postBlob(type === 'fax' ? 'fax' : 'export', {rev}));
      a.download = type === 'fax' ? 'DE1101ID-fax-draft.pdf' : 'DE1101ID-editable.pdf';
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 60000);
      $('dialog').close();
    } catch (e) {
      toast(e.message);
    }
  };
}

window.onbeforeunload = e => {
  if (dirty || busy) {
    e.preventDefault();
    e.returnValue = true;
  }
};

let resizeQueued = false;
window.addEventListener('resize', () => {
  if (resizeQueued) return;
  resizeQueued = true;
  requestAnimationFrame(() => {
    resizeQueued = false;
    if (mode !== 'Form') applyPhotoTransform();
  });
});

async function init() {
  fields = await getJSON('fields.json');
  keys = Object.keys(fields).filter(k => k !== SSN_KEY);
  const pages = Array.from({length: 12}, (_, i) => [i + 1, 'Page ' + (i + 1)]);
  options($('page'), pages, 1);
  options($('scope'), [['', 'All pages'], ...pages]);
  const s = await getJSON('state');
  applyState(s);
  syncSsnUI();
  currentPhoto = photos.length ? photos[0].id : null;
  updatePhotoPanels();
  view(photos.length ? 'Compare' : 'Form');
  if (location.hash === '#review') filter = 'Review';
  list();
  const first = (location.hash === '#review' ? Object.keys(errors)[0] : '') || (row('Text50').now ? 'Text50' : '') || keys.find(k => row(k).old || row(k).now) || keys[0];
  select(first, pageOf(first));
}

init().catch(e => {
  console.error(e);
  toast('Could not load the workspace: ' + e.message);
});
