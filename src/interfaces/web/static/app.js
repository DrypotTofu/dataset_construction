/* datacollection Web platform v0 skeleton — session browse + 3-view frames +
 * IN/OUT trim + status + save (T10 migration baseline). */
'use strict';

const LEGACY_CAMERAS = ['camera_arm_2', 'camera_arm_1', 'camera_arm_3'];
let CAMERAS = LEGACY_CAMERAS;
const CAMERA_SLOTS = {
  camera_arm_2: 2,
  camera_arm_1: 1,
  camera_arm_3: 3,
  'endoscope.left': 2,
  'endoscope.right': 4,
  'wrist.arm_1': 1,
  'wrist.arm_3': 3,
};
const CAMERA_LABELS = {
  camera_arm_2: '左目内窥镜',
  camera_arm_1: 'Arm1 腕部',
  camera_arm_3: 'Arm3 腕部',
  'endoscope.left': '左目内窥镜',
  'endoscope.right': '右目内窥镜',
  'wrist.arm_1': 'Arm1 腕部',
  'wrist.arm_3': 'Arm3 腕部',
};
const PREVIEW_WIDTH = 1280;
const PREVIEW_HEIGHT = 720;
const CAMERA_VISIBILITY_KEY = 'datacollection.hiddenCameras.v1';
const hiddenCameras = (() => {
  try {
    const saved = JSON.parse(window.localStorage.getItem(CAMERA_VISIBILITY_KEY) || '[]');
    return new Set(Array.isArray(saved) ? saved : []);
  } catch {
    return new Set();
  }
})();
const PRELOAD_NOTICE_MS = 4800;
const FRAME_CACHE_LIMIT = 192; // per camera
const PLAYBACK_BUFFER = 16; // decoded browser frames ahead during playback
const PLAYBACK_REFILL = 8;
const MOTION_POINTS = 2000; // motion-curve pixel budget (server downsample)
const JOINT_COLORS = [
  '#ffb43c',
  '#78dc78',
  '#78a6ff',
  '#ff7f50',
  '#c58cff',
  '#4dd0e1',
  '#f06292',
  '#aeea00',
  '#ffd54f',
  '#90a4ae',
  '#ba68c8',
  '#00bcd4',
];
let playbackFps = 30;

// Inline SVG icons for the transport buttons — no font-glyph dependency
// (text glyphs like ▶/⏸ can render as tofu/emoji on Chinese Windows and
// their width change between states shifts the button under the mouse,
// which swallows the click and makes pause unreliable).
const ICONS = {
  play:
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">' +
    '<path d="M5 3.4v9.2l7.4-4.6z" fill="currentColor"/></svg>',
  pause:
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">' +
    '<rect x="4" y="3.4" width="2.8" height="9.2" rx="1" fill="currentColor"/>' +
    '<rect x="9.2" y="3.4" width="2.8" height="9.2" rx="1" fill="currentColor"/></svg>',
  prev:
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">' +
    '<path d="M10.6 3.6 5.8 8l4.8 4.4" fill="none" stroke="currentColor" ' +
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  next:
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">' +
    '<path d="M5.4 3.6l4.8 4.4-4.8 4.4" fill="none" stroke="currentColor" ' +
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
};

const state = {
  session: null,
  nRows: 0,
  row: 0,
  playing: false,
  playTimer: null,
  playClock: 0, // last performance.now() while playing
  playAccum: 0, // fractional row accumulator (time-based advance)
  speed: 1, // 0.5 / 1 / 2 / 4
  trim: null, // {start_row, end_row}
  status: 'pending',
  annotations: null,
  alignmentRevision: 0, // active manual revision (0 = automatic baseline)
  annotationRevision: 0, // v2 annotation revision
  stale: null, // {artifacts:[...]} from the backend lineage
  qualityOk: true, // active alignment revision quality gate
  gridStepNs: null, // one output-grid step (integer ns, from v2 API)
  refreshing: false, // dedupe concurrent alignment.changed refreshes
  motionRows: [],
  motionJoints: {}, // arm -> joint -> degrees (downsampled)
  motionLayout: [], // canvas plot bounds for coordinate-accurate scrubbing
  motionHoverIndex: -1, // nearest downsampled point under the pointer
  motionHoverArm: null,
  motionScrubbing: false,
  motionDrawRaf: null,
  lastScrubRow: -1,
  curveArm: '1', // curve selection: 'all' | '1' | '2' | '3' | '4'
  arm: 1, // arm shown in the robot status panel
  rowStatus: null, // latest /api/row/{row} payload
  statusTimer: null, // debounce for row-status fetches
  frameCache: {}, // cam -> Map(row -> decoded Image) active-revision cache
  alignmentPreview: null, // temporary row -> sample mapping; never edits the active revision
  previewFrameCache: {}, // isolated decoded frames for the temporary alignment preview
  crit: {}, // cam -> {inFlight} one coalesced critical fetch per cam
  lastDraw: {}, // cam -> last row actually drawn (render-loop dedup)
  rafId: null, // requestAnimationFrame render-loop handle
  frameController: new AbortController(),
  legacyReviewLocked: false,
  sessionPreload: null,
  lastMotionRow: -1, // drawMotion throttle: last row the curve drew
  lastMotionAt: 0, // drawMotion throttle: last curve draw timestamp
  pipelineJob: null, // active pipeline job id (verify/build/video)
  pipelineTimer: null, // pipeline status poller
  settings: null, // /api/settings payload (active data root)
  browse: null, // last /api/fs/list payload (picker state)
  browseTarget: null, // directory the picker would switch to
  cache: null, // last /api/settings/cache scan (cache cleanup)
  acqConfigs: null, // /api/acquisition/configs payload
  acqHardware: [],
  acqDisk: null,
  acqNameCheck: null,
  acqTargetTimer: null,
  acqTargetRequest: 0,
  acqAction: false,
  acqLoading: false,
  acqStatus: null,
  acqStopPending: false,
  acqTimer: null, // acquisition status poller
  acqPollRequest: 0,
  acqLiveTimer: null, // recording-only JPEG sidecar poller
  acqLiveRequest: 0, // generation: invalidate late responses on stop/reopen
  acqLiveInFlight: false,
  acqLiveSignature: '',
  acqWasRecording: false, // true while a run is live (list refresh edge)
  acqSuggestedName: '', // last auto-generated session name (refresh rule)
  pipeOpen: false, // pipeline dialog visibility
  trash: null, // last /api/trash listing
  toastTimer: null, // toast auto-hide handle
};

const $ = (id) => document.getElementById(id);

// HTML-escape untrusted strings before interpolating into innerHTML
// (session names come from the filesystem; never trust them).
function esc(v) {
  return String(v).replace(
    /[&<>"']/g,
    (c) =>
      ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
      })[c],
  );
}

function fmt(v, digits = 2) {
  if (v === null || v === undefined) return '—';
  if (Array.isArray(v)) return v.map((x) => fmt(x, digits)).join(', ');
  return typeof v === 'number' ? v.toFixed(digits) : String(v);
}

function fmtVec(v, digits = 1) {
  return v && v.length ? fmt(v, digits) : '—';
}

// quaternion [w,x,y,z] -> intrinsic ZYX euler angles in degrees
function quatToEulerDeg(q) {
  if (!q || q.some((x) => x === null)) return null;
  const [w, x, y, z] = q;
  const roll = Math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y));
  const sinp = 2 * (w * y - z * x);
  const pitch = Math.abs(sinp) >= 1 ? (Math.sign(sinp) * Math.PI) / 2 : Math.asin(sinp);
  const yaw = Math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z));
  return [roll, pitch, yaw].map((v) => ((v * 180) / Math.PI).toFixed(1));
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  return r.json();
}

// ---------------------------------------------------- shared frontend core
// Loaded by index.html before app.js.  The helpers are looked up lazily so a
// stale cached HTML (old script order) degrades to the previous behaviour
// instead of breaking the page.
const datacollectionEvents = window.datacollection && window.datacollection.events;
const datacollectionRequests = window.datacollection && window.datacollection.requests;
const datacollectionStore = window.datacollection && window.datacollection.sessionStore;
const datacollectionJobs = window.datacollection && window.datacollection.jobs;

function emitEvent(type, detail) {
  if (datacollectionEvents) datacollectionEvents.emit(type, detail);
}

function storeSession(name, info) {
  if (!datacollectionStore) return;
  datacollectionStore.setSession(name, {
    nRows: info.n_rows || 0,
    row: 0,
    fps: info.fps || 30,
    gridStepNs: info.grid_step_ns || null,
    alignmentRevision: info.alignment_revision || 0,
    annotationRevision: info.annotation_revision || 0,
    annotations: info.annotations || null,
    trim: (info.annotations || {}).trim || null,
    qualityOk: info.alignment_quality_ok !== false,
    stale: info.stale || null,
  });
}

// A single health line for the active session: stale derived artifacts, a
// failed quality gate, or just the active alignment revision.  The same data
// comes from /api/sessions/{name} and is mirrored into the session store.
function renderSessionHealth(info) {
  const el = $('session-health');
  if (!el) return;
  const stale = info && info.stale;
  const artifacts = (stale && stale.artifacts) || [];
  if (artifacts.length) {
    el.hidden = false;
    el.className = 'session-health';
    el.textContent =
      '需重建：' +
      artifacts.slice(0, 2).join('、') +
      (artifacts.length > 2 ? ` 等 ${artifacts.length} 项` : '');
    el.title = '对齐已更新，以下派生产物已过期：' + artifacts.join('、');
    return;
  }
  const qualityOk = !info || info.alignment_quality_ok !== false;
  const revision = Number((info && info.alignment_revision) || 0);
  if (info && info.has_alignment === false) {
    el.hidden = false;
    el.className = 'session-health err';
    el.textContent = '未对齐';
    el.title = '该会话还没有可用的对齐网格';
    return;
  }
  if (!qualityOk) {
    el.hidden = false;
    el.className = 'session-health err';
    el.textContent = '对齐质量失败';
    el.title = '当前对齐版本未通过质量门禁，构建/导出前请检查';
    return;
  }
  el.hidden = false;
  el.className = 'session-health ok';
  el.textContent = revision ? `对齐 v${revision}` : '自动对齐';
  el.title = revision ? `当前生效的对齐版本 v${revision}` : '自动对齐（尚未应用人工偏移）';
}

async function loadSessions() {
  const token = datacollectionRequests ? datacollectionRequests.begin('sessions') : null;
  let sessions = [];
  let data = {};
  try {
    data = await api('/api/sessions');
    if (datacollectionRequests && token && !datacollectionRequests.isCurrent(token)) return;
    sessions = data.sessions || [];
  } catch (e) {
    if (datacollectionRequests && token && !datacollectionRequests.isCurrent(token)) return;
    $('session-list').innerHTML = '';
    const li = document.createElement('li');
    li.textContent = '读取会话失败: ' + e.message;
    $('session-list').appendChild(li);
    return;
  }
  const ul = $('session-list');
  ul.innerHTML = '';
  if (!sessions.length) {
    const li = document.createElement('li');
    li.className = 'empty';
    li.textContent = '该数据目录下没有已对齐的会话';
    ul.appendChild(li);
  }
  for (const s of sessions) {
    const li = document.createElement('li');
    li.dataset.session = s.name;
    li.classList.toggle('active', s.name === state.session);
    li.appendChild(document.createTextNode(s.name)); // no innerHTML
    if (!s.has_alignment) {
      const badge = document.createElement('span');
      badge.className = 'badge';
      badge.textContent = '未对齐';
      li.appendChild(badge);
    }
    if (s.stale && (s.stale.artifacts || []).length) {
      const badge = document.createElement('span');
      badge.className = 'badge warn';
      badge.textContent = '需重建';
      badge.title = '派生产物已过期：' + s.stale.artifacts.join('、');
      li.appendChild(badge);
    }
    if (s.alignment_quality_ok === false) {
      const badge = document.createElement('span');
      badge.className = 'badge err';
      badge.textContent = '质量失败';
      li.appendChild(badge);
    }
    const sub = document.createElement('span');
    sub.className = 'sub';
    sub.textContent = `${s.n_rows} 行`;
    li.appendChild(sub);
    // delete button: stops propagation so it does not also select the session
    const del = document.createElement('button');
    del.className = 'del';
    del.textContent = '×';
    del.title = '删除会话（默认移入回收站，可恢复）';
    del.onclick = (ev) => {
      ev.stopPropagation();
      deleteSessionFlow(s.name);
    };
    li.appendChild(del);
    li.onclick = () => selectSession(s.name);
    ul.appendChild(li);
  }
}

// ------------------------------------------------------------- toasts
function toast(text, kind) {
  const el = $('toast');
  el.textContent = text;
  el.className = kind || '';
  el.hidden = false;
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(
    () => {
      el.hidden = true;
    },
    kind === 'err' ? 12000 : 6000,
  );
}

// ------------------------------------------------------- session deletion
// Raw acquisition data cannot be re-created without the rig, so the default is
// a same-volume move into <data root>/_trash (instant even for 150 GB, and
// restorable); permanent deletion is a second, explicit choice.
async function deleteSessionFlow(name) {
  let info;
  try {
    info = await acqJson(`/api/sessions/${encodeURIComponent(name)}/delete-preview`);
  } catch (e) {
    toast('无法读取会话信息: ' + e.message, 'err');
    return;
  }
  const size = info.bytes >= 1073741824 ? `${info.gb} GB` : `${info.mb} MB`;
  const cams = Object.keys(info.cameras || {})
    .map((c) => c.replace('camera_arm_', 'arm'))
    .join(',');
  const msg =
    `删除会话 ${name}？\n\n` +
    `大小：${size}（${info.files} 个文件）\n` +
    `对齐表：${info.has_alignment ? '有' : '无'}　相机：${cams || '无'}\n` +
    `评审状态：${info.status}` +
    (info.trim ? `　IN/OUT：[${info.trim.start_row}, ${info.trim.end_row}]` : '') +
    `\n\n“确定”继续（下一步再选 回收站 / 永久删除），“取消”什么都不做。`;
  if (!window.confirm(msg)) return;
  const permanent = window.confirm(
    `要怎么删？\n\n` +
      `“确定” = 永久删除（不可恢复，立刻释放 ${size}）\n` +
      `“取消” = 移入回收站 _trash（可恢复，但空间要等清空回收站才释放）`,
  );
  try {
    const out = await acqJson(
      `/api/sessions/${encodeURIComponent(name)}/delete` +
        `?mode=${permanent ? 'permanent' : 'trash'}&confirm=1`,
      { method: 'POST' },
    );
    if (state.session === name) resetSessionView();
    await loadSessions();
    toast(
      permanent
        ? `已永久删除 ${name}（释放 ${size}）`
        : `已把 ${name} 移入回收站（${out.trash_entry}），可在「数据目录 → 回收站」恢复`,
    );
  } catch (e) {
    toast('删除失败: ' + e.message, 'err');
  }
}

// ------------------------------------------------------------ trash panel
async function loadTrash() {
  const ul = $('trash-list');
  ul.innerHTML = '';
  $('trash-stat').textContent = '读取中…';
  try {
    const data = await acqJson('/api/trash');
    state.trash = data;
    const n = data.count || 0;
    $('trash-stat').textContent = n
      ? `${n} 个已删除会话，共 ${data.total_gb} GB（清空后才真正释放）`
      : '回收站是空的';
    $('trash-empty').disabled = !n;
    if (!n) {
      const li = document.createElement('li');
      li.className = 'empty';
      li.textContent = `（${data.trash_dir} 为空）`;
      ul.appendChild(li);
      return;
    }
    for (const e of data.entries) {
      const li = document.createElement('li');
      const nm = document.createElement('span');
      nm.className = 'tname';
      nm.textContent = e.entry;
      nm.title = e.path;
      const sz = document.createElement('span');
      sz.className = 'tsize';
      sz.textContent = `${e.gb} GB`;
      const btn = document.createElement('button');
      btn.className = 'mini';
      btn.textContent = '恢复';
      btn.onclick = () => restoreTrash(e.entry);
      li.appendChild(nm);
      li.appendChild(sz);
      li.appendChild(btn);
      ul.appendChild(li);
    }
  } catch (e) {
    $('trash-stat').textContent = '读取失败: ' + e.message;
  }
}

async function restoreTrash(entry) {
  try {
    const out = await acqJson('/api/trash/restore', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ entry }),
    });
    toast(`已恢复为 ${out.name}`);
    await loadTrash();
    await loadSessions();
  } catch (e) {
    toast('恢复失败: ' + e.message, 'err');
  }
}

async function emptyTrash() {
  const t = state.trash;
  if (!t || !t.count) return;
  if (
    !window.confirm(
      `彻底删除回收站里的 ${t.count} 个会话（共 ${t.total_gb} GB）？\n\n` +
        `这会永久删除，无法恢复，之后才真正释放空间。`,
    )
  )
    return;
  $('trash-stat').textContent = '清空中…（大目录需要一会儿）';
  try {
    const out = await acqJson('/api/trash/empty', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    });
    const summary = `已删除 ${out.removed_count} 个会话，释放 ${out.freed_gb} GB`;
    if (out.failed_count) toast(`${summary}。${out.failed_count} 个会话删除失败`, 'err');
    else toast(summary);
    await loadTrash();
  } catch (e) {
    toast('清空失败: ' + e.message, 'err');
  }
}

// ------------------------------------------------------- data root picker
// The browser cannot open a folder dialog on the server, so the picker is
// built from /api/fs/* (drives + directory listing + capacity) and the active
// root is switched through PUT /api/settings/root (persisted server-side).
function fmtGb(v) {
  return v === null || v === undefined ? '?' : `${v} GB`;
}

function renderRootBar() {
  const s = state.settings;
  const cur = $('root-current');
  const disk = $('root-disk');
  if (!s) {
    cur.textContent = '未读取数据目录…';
    disk.textContent = '';
    return;
  }
  cur.textContent = s.root;
  cur.title = s.root;
  const d = s.disk;
  let t = `${s.n_sessions} 个会话`;
  if (d) t += ` · 剩余 ${fmtGb(d.free_gb)} / ${fmtGb(d.total_gb)} (${d.free_pct}%)`;
  if (!s.writable) t += ' · 只读';
  disk.textContent = t;
  disk.classList.toggle('warn', !!d && d.free_pct < 10);
}

async function loadSettings() {
  try {
    state.settings = await api('/api/settings');
  } catch {
    state.settings = null;
  }
  renderRootBar();
}

function setDialogMsg(text, kind) {
  const el = $('root-dialog-msg');
  el.textContent = text || '';
  el.className = 'dialog-msg' + (kind ? ' ' + kind : '');
}

function renderDrives(drives) {
  const box = $('root-drives');
  box.innerHTML = '';
  for (const d of drives) {
    const b = document.createElement('button');
    b.className = 'chip';
    const free = d.disk ? d.disk.free_gb : null;
    if (d.disk && d.disk.free_pct < 10) b.classList.add('low');
    b.innerHTML = `${esc(d.label)}<span class="free">${
      free === null ? '' : '剩余 ' + esc(String(free)) + ' GB'
    }</span>`;
    b.onclick = () => browseTo(d.path);
    box.appendChild(b);
  }
}

function renderRecent(roots) {
  const box = $('root-recent');
  box.innerHTML = '';
  if (!roots || !roots.length) {
    box.textContent = '（暂无）';
    return;
  }
  for (const r of roots) {
    const b = document.createElement('button');
    b.className = 'chip';
    b.textContent = r;
    b.title = r;
    b.onclick = () => browseTo(r);
    box.appendChild(b);
  }
}

function renderAcq(info) {
  if (!info) return;
  $('acq-dir-input').value = info.base_dir || '';
  const cfg = (info.configs || [])
    .map((c) => `${c.path}${c.base_dir ? ' = ' + c.base_dir : '（无 base_dir）'}`)
    .join('　|　');
  const warn = info.in_sync ? '' : '  ⚠ 两个采集配置的 base_dir 不一致';
  $('acq-hint').textContent = cfg + warn;
}

function renderEntries(data) {
  const ul = $('root-entries');
  ul.innerHTML = '';
  const entries = data.entries || [];
  if (!entries.length) {
    const li = document.createElement('li');
    li.className = 'empty';
    li.textContent = '（没有子文件夹）';
    ul.appendChild(li);
  }
  for (const e of entries) {
    const li = document.createElement('li');
    const name = document.createElement('span');
    name.className = 'ename';
    name.textContent = e.name;
    li.appendChild(name);
    const mark = document.createElement('span');
    mark.className = 'emark';
    if (e.is_session) mark.textContent = '会话';
    else if (e.n_sessions) mark.textContent = `${e.n_sessions} 个会话`;
    li.appendChild(mark);
    const pick = document.createElement('button');
    pick.className = 'pick';
    pick.textContent = '选择此项';
    pick.onclick = (ev) => {
      ev.stopPropagation();
      state.browseTarget = e.path;
      renderEntries(data);
      $('root-path-input').value = e.path;
    };
    li.appendChild(pick);
    li.onclick = () => browseTo(e.path);
    li.classList.toggle('sel', state.browseTarget === e.path);
    ul.appendChild(li);
  }
}

async function browseTo(path) {
  setDialogMsg('读取中…');
  try {
    const data = await api('/api/fs/list?path=' + encodeURIComponent(path));
    state.browse = data;
    state.browseTarget = data.path;
    $('root-path-input').value = data.path;
    $('root-up').disabled = !data.parent;
    const d = data.disk;
    let stat = `${data.path}　·　${
      data.n_sessions === null ? '会话数未统计（目录过大）' : data.n_sessions + ' 个会话'
    }`;
    if (d) stat += `　·　剩余 ${fmtGb(d.free_gb)} / ${fmtGb(d.total_gb)} (${d.free_pct}%)`;
    if (!data.writable) stat += '　·　只读（缓存与标注将回退到仓库 var/ 或无法保存）';
    $('root-browse-stat').textContent = stat;
    renderEntries(data);
    setDialogMsg('');
  } catch (e) {
    setDialogMsg('无法读取: ' + e.message, 'err');
  }
}

async function openRootPicker() {
  $('root-dialog').hidden = false;
  setDialogMsg('');
  if (!state.settings) await loadSettings();
  const s = state.settings;
  renderRecent(s ? s.recent_roots : []);
  renderAcq(s ? s.acquisition : null);
  state.cache = null;
  $('cache-stat').textContent = '尚未扫描';
  $('cache-hint').textContent = '';
  $('cache-clean').disabled = true;
  $('trash-list').innerHTML = '';
  $('trash-stat').textContent = '尚未扫描';
  $('trash-empty').disabled = true;
  state.trash = null;
  $('acq-save').disabled = false;
  try {
    const { drives } = await api('/api/fs/drives');
    renderDrives(drives);
  } catch {
    /* leave the drive chips empty */
  }
  await browseTo(s ? s.root : $('root-path-input').value);
}

function closeRootPicker() {
  $('root-dialog').hidden = true;
}

async function switchRoot(path) {
  if (window.datacollection?.workbench?.canLeave() === false) return;
  if (!path) return;
  setDialogMsg('切换中…');
  $('root-use').disabled = true;
  try {
    const r = await fetch('/api/settings/root', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        path,
        sync_acquisition: $('root-sync-acq').checked,
      }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const d = body.detail || body;
      setDialogMsg((d && (d.message || d.error)) || `切换失败 (${r.status})`, 'err');
      return;
    }
    state.settings = body;
    renderRootBar();
    renderRecent(body.recent_roots);
    renderAcq(body.acquisition);
    const acq = body.acquisition_applied;
    if (acq && acq.error) setDialogMsg('数据目录已切换，但采集目录未更新: ' + acq.error, 'err');
    closeRootPicker();
    resetSessionView(); // stale frames belong to the previous root
    await loadSessions();
  } catch (e) {
    setDialogMsg('切换失败: ' + e.message, 'err');
  } finally {
    $('root-use').disabled = false;
  }
}

async function saveAcqDir() {
  const base_dir = $('acq-dir-input').value.trim();
  if (!base_dir) {
    setDialogMsg('采集输出目录不能为空', 'err');
    return;
  }
  setDialogMsg('保存中…');
  try {
    const r = await fetch('/api/settings/acquisition', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_dir, sync_configs: true }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const d = body.detail || body;
      setDialogMsg((d && d.error) || `保存失败 (${r.status})`, 'err');
      return;
    }
    renderAcq(body.acquisition);
    setDialogMsg(`已写入 ${body.base_dir}${body.created ? '（目录已创建）' : ''}`, 'ok');
  } catch (e) {
    setDialogMsg('保存失败: ' + e.message, 'err');
  }
}

// =========================================================== acquisition UI
// Camera binding (grab a frame per index to identify the device) + recording
// control. The server refuses camera access while a recording runs, so the
// buttons follow the job state.

function setAcqMsg(text, kind) {
  const el = $('acq-msg');
  el.textContent = text || '';
  el.className = 'dialog-msg' + (kind ? ' ' + kind : '');
}

async function acqJson(path, opts) {
  const r = await fetch(path, opts);
  let body = {};
  try {
    body = await r.json();
  } catch {
    /* empty body */
  }
  if (!r.ok) {
    const d = body.detail || body;
    const msg =
      (d && (d.message || d.error)) ||
      (typeof d === 'string' ? d : '') ||
      `${r.status} ${r.statusText}`;
    const err = new Error(msg);
    err.status = r.status;
    err.body = d;
    throw err;
  }
  return body;
}

async function openAcqDialog() {
  $('acq-dialog').hidden = false;
  setAcqMsg('');
  $('acq-log').hidden = true;
  await loadAcqConfigs();
  await pollAcq();
  // Opening the panel performs the same full hardware/target preflight as the
  // recording gate. Never grab devices while an acquisition is active.
  if (!acqRunning()) await runPreflight();
}

function closeAcqDialog() {
  if (state.acqAction) return;
  $('acq-dialog').hidden = true;
  clearTimeout(state.acqTimer);
  state.acqPollRequest += 1;
  clearTimeout(state.acqTargetTimer);
  state.acqTargetRequest += 1;
  state.acqTimer = null;
  stopAcqLivePreview();
}

async function loadAcqConfigs() {
  state.acqLoading = true;
  updateAcqControls();
  try {
    const data = await acqJson('/api/acquisition/configs');
    if (!data.start_checks) throw new Error('采集服务仍在运行旧版本，请重启 Web 服务');
    const previousConfig = acqConfigKey();
    state.acqConfigs = data.configs || [];
    const sel = $('acq-config');
    const keep = sel.value;
    sel.innerHTML = '';
    for (const c of state.acqConfigs) {
      const o = document.createElement('option');
      o.value = c.path;
      o.textContent = `${c.name}${c.exists ? '' : '（缺失）'}`;
      sel.appendChild(o);
    }
    if (keep && state.acqConfigs.some((c) => c.path === keep)) sel.value = keep;
    // Keep the session name at "now" on every open, unless the operator typed
    // something of their own: the field used to be filled only when empty, so
    // after the first recording it kept proposing the already-used old name.
    const suggested = data.suggested_name || '';
    const field = $('acq-name');
    field.value = sessionNameFor(field.value, state.acqSuggestedName, suggested);
    state.acqSuggestedName = suggested;
    renderAcqCameras();
    if (previousConfig !== acqConfigKey()) resetAcqDevices();
    queueAcqTargetCheck();
    setAcqState(data.status);
    const config = currentAcqConfig();
    if (!config?.exists || config.errors?.length) {
      setAcqMsg(config?.errors?.join(' / ') || '采集配置文件不可用', 'err');
    }
  } catch (e) {
    state.acqConfigs = null;
    setAcqMsg('读取采集配置失败: ' + e.message, 'err');
  } finally {
    state.acqLoading = false;
    updateAcqControls();
  }
}

// Pure helper (unit-tested by tools/probes/check_ui_logic.mjs): pick the
// session name shown when the dialog opens.
function sessionNameFor(previousValue, lastSuggested, suggested) {
  const prev = (previousValue || '').trim();
  const untouched = prev === '' || prev === (lastSuggested || '');
  return untouched ? suggested : prev;
}

function currentAcqConfig() {
  const p = $('acq-config').value;
  return (state.acqConfigs || []).find((c) => c.path === p) || null;
}

function acqConfigKey() {
  const cfg = currentAcqConfig();
  return cfg ? JSON.stringify([cfg.path, cfg.mtime_ns, cfg.base_dir]) : '';
}

function acqTargetInputs() {
  return {
    config: currentAcqConfig()?.path,
    reserve_minutes: $('acq-reserve').valueAsNumber,
    session_name: $('acq-name').value.trim() || null,
  };
}

function resetAcqDevices() {
  state.acqHardware = [];
  $('acq-preview-grid').hidden = true;
  $('acq-preview-grid').replaceChildren();
  $('acq-scan-result').textContent = '';
  renderAcqChecks();
}

function renderAcqTarget() {
  const c = currentAcqConfig();
  $('acq-target').textContent = c?.base_dir ? `保存到 ${c.base_dir}` : '未设置采集目录';
  const disk = state.acqDisk;
  const valid = $('acq-reserve').validity.valid;
  $('acq-disk').textContent = !valid
    ? '请输入 1–240 分钟'
    : disk?.available_minutes != null
      ? `预计 ${disk.need_gb} GB · 剩余 ${disk.free_gb} GB · 可录约 ${disk.available_minutes} 分钟` +
        (disk.ok ? '' : ' · 空间不足')
      : disk?.detail || (c ? '正在估算磁盘占用…' : '');
  $('acq-disk').className = !valid || disk?.ok === false ? 'err' : 'sub';
  $('acq-disk-retry').hidden = disk?.ok !== false;
  const nameError = $('acq-name-error');
  nameError.hidden = state.acqNameCheck?.status !== 'fail';
  nameError.textContent = nameError.hidden ? '' : state.acqNameCheck.detail;
}

function applyAcqTargetReport(report, disk = true, name = true) {
  const config = report.checks.find((c) => c.id === 'config' && c.status === 'fail');
  if (disk) state.acqDisk = report.disk || (config && { ok: false, detail: config.detail });
  if (name) state.acqNameCheck = report.checks.find((c) => c.id === 'name');
  renderAcqTarget();
  updateAcqControls();
}

function queueAcqTargetCheck(part) {
  if (part !== 'name') state.acqDisk = null;
  if (part !== 'disk') state.acqNameCheck = null;
  const request = ++state.acqTargetRequest;
  clearTimeout(state.acqTargetTimer);
  renderAcqTarget();
  updateAcqControls();
  const inputs = acqTargetInputs();
  if (!inputs.config) return;
  const valid = $('acq-reserve').validity.valid;
  const disk = valid && !state.acqDisk;
  const name = !state.acqNameCheck;
  if (!disk && !name) return;
  state.acqTargetTimer = setTimeout(async () => {
    try {
      const report = await acqJson('/api/acquisition/preflight', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...inputs,
          reserve_minutes: valid ? inputs.reserve_minutes : 0,
          check_cameras: false,
          check_robot: false,
          target: disk && name ? null : disk ? 'disk' : 'name',
        }),
      });
      if (request === state.acqTargetRequest) applyAcqTargetReport(report, disk, name);
    } catch (e) {
      if (request === state.acqTargetRequest) setAcqMsg('无法检查保存条件：' + e.message, 'err');
    }
  }, 250);
}

function renderAcqCameras() {
  const c = currentAcqConfig();
  const t = $('acq-bind-table');
  t.innerHTML = '';
  if (!c) return;
  if (c.errors && c.errors.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 4;
    td.className = 'err';
    td.textContent = '配置校验失败: ' + c.errors.join(' / ');
    tr.appendChild(td);
    t.appendChild(tr);
    return;
  }
  const head = document.createElement('tr');
  for (const h of ['视频流', '机械臂', '设备', '分辨率/FPS']) {
    const th = document.createElement('th');
    th.textContent = h;
    head.appendChild(th);
  }
  t.appendChild(head);

  for (const cam of c.cameras || []) {
    const tr = document.createElement('tr');
    if (!cam.enabled) tr.className = 'off';

    const name = document.createElement('td');
    name.textContent = cam.name + (cam.enabled ? '' : '（已禁用）');
    tr.appendChild(name);

    const arm = document.createElement('td');
    arm.textContent = cam.arm_id === null || cam.arm_id === undefined ? '—' : `arm${cam.arm_id}`;
    tr.appendChild(arm);

    const device = document.createElement('td');
    device.textContent = cam.device_name || cam.ip_address || '—';
    tr.appendChild(device);

    const res = document.createElement('td');
    res.textContent =
      `${cam.width || '?'}x${cam.height || '?'}` +
      `${cam.target_fps ? ' @' + cam.target_fps : cam.fps ? ' @' + cam.fps : ''}`;
    tr.appendChild(res);

    t.appendChild(tr);
  }
  updateAcqControls();
}

function stopAcqLivePreview(clear = true) {
  clearTimeout(state.acqLiveTimer);
  state.acqLiveTimer = null;
  state.acqLiveRequest += 1;
  state.acqLiveInFlight = false;
  state.acqLiveSignature = '';
  if (clear) {
    const grid = $('acq-preview-grid');
    grid.replaceChildren();
    grid.hidden = true;
  }
}

function syncAcqLivePreview() {
  // Recording never renders or polls live frames. Keep the on-demand,
  // pre-recording SDK preview untouched while the acquisition is idle.
  if (acqRunning()) stopAcqLivePreview();
}

async function previewAllCameras() {
  const cfg = currentAcqConfig();
  if (!cfg) return;
  const grid = $('acq-preview-grid');
  grid.hidden = false;
  grid.replaceChildren();
  await withAcqAction(async () => {
    const previews = [];
    for (const cam of cfg.cameras.filter((c) => c.enabled)) {
      const figure = document.createElement('figure');
      const label = document.createElement('figcaption');
      label.textContent = cameraLabel(cam.stream_id || cam.name);
      const box = document.createElement('div');
      box.textContent = '等待取帧…';
      figure.append(label, box);
      grid.appendChild(figure);
      previews.push({ cam, box });
    }
    for (const { cam, box } of previews) await previewCamera(cfg.path, cam, box);
  });
}

async function previewCamera(config, camera, box) {
  box.className = 'sub';
  box.textContent = '抓帧中…';
  try {
    const query = new URLSearchParams({ config, stream: camera.stream_id || camera.name });
    const url = '/api/acquisition/cameras/preview?' + query;
    const device = camera.device_name || camera.ip_address || camera.name;
    const r = await fetch(url);
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      const d = body.detail || body;
      box.className = 'err';
      box.textContent = d.summary || d.message || '无法取帧';
      if (d.error) box.appendChild(acqTechnicalDetails(d.error));
      return;
    }
    const blob = await r.blob();
    const img = document.createElement('img');
    const objectUrl = URL.createObjectURL(blob);
    img.onload = img.onerror = () => URL.revokeObjectURL(objectUrl);
    img.src = objectUrl;
    img.alt = cameraLabel(camera.stream_id || camera.name);
    img.title = `${device} · ${r.headers.get('X-Camera-Size') || ''}`;
    const meta = document.createElement('div');
    meta.textContent = `${device} ${r.headers.get('X-Camera-Size') || ''}`;
    box.textContent = '';
    box.className = 'sub';
    box.appendChild(img);
    box.appendChild(meta);
  } catch (e) {
    box.className = 'err';
    box.textContent = '失败: ' + e.message;
  }
}

async function scanCameras() {
  const out = $('acq-scan-result');
  out.textContent = '正在枚举 HWS 和 MVS 设备…';
  try {
    const data = await acqJson('/api/acquisition/cameras/scan', {
      method: 'POST',
    });
    const parts = (data.entries || []).map((e) => [e.selector, e.model].filter(Boolean).join(' '));
    for (const [sdk, error] of Object.entries(data.errors || {})) parts.push(`${sdk} ${error}`);
    out.textContent = parts.length ? parts.join('　|　') : '未发现设备';
  } catch (e) {
    out.textContent = '扫描失败: ' + e.message;
  }
}

function acqTechnicalDetails(text) {
  const details = document.createElement('details');
  const label = document.createElement('summary');
  label.textContent = '技术详情';
  details.append(label, text);
  return details;
}

function renderAcqChecks() {
  const ul = $('acq-checks');
  ul.replaceChildren();
  const rows = state.acqHardware.flatMap((c) =>
    c.devices ? c.devices.map((d) => ({ ...d, label: cameraLabel(d.id) })) : [c],
  );
  for (const row of rows) {
    const li = document.createElement('li');
    const tag = document.createElement('span');
    tag.className = 'tag ' + row.status;
    tag.textContent = { ok: '通过', fail: '失败', warn: '提示' }[row.status];
    li.append(tag, `${row.label} · ${row.summary || row.detail}`);
    if (row.summary && row.detail) {
      li.appendChild(
        acqTechnicalDetails(row.selector ? `${row.selector} · ${row.detail}` : row.detail),
      );
    }
    ul.appendChild(li);
  }
}

function applyAcqPreflight(report) {
  clearTimeout(state.acqTargetTimer);
  state.acqTargetRequest += 1;
  state.acqHardware = report.checks.filter((c) => c.id === 'cameras' || c.id === 'robot');
  renderAcqChecks();
  applyAcqTargetReport(report);
}

async function withAcqAction(action) {
  if (state.acqAction || acqRunning()) return;
  state.acqAction = true;
  updateAcqControls();
  try {
    await action();
  } finally {
    state.acqAction = false;
    updateAcqControls();
  }
}

async function runPreflight() {
  const inputs = acqTargetInputs();
  if (!inputs.config) return;
  await withAcqAction(async () => {
    setAcqMsg('正在重新检查相机和 PLC…');
    try {
      const report = await acqJson('/api/acquisition/preflight', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...inputs,
          reserve_minutes: $('acq-reserve').validity.valid ? inputs.reserve_minutes : 0,
        }),
      });
      applyAcqPreflight(report);
      setAcqMsg(
        report.ok ? '检查通过，可以开始录制' : '请处理上方检查结果',
        report.ok ? 'ok' : 'err',
      );
    } catch (e) {
      setAcqMsg('设备检查失败：' + e.message, 'err');
    }
  });
}

async function startRecording() {
  if ($('acq-start').disabled) return;
  const { config, session_name: name, reserve_minutes } = acqTargetInputs();
  await withAcqAction(async () => {
    setAcqMsg('正在检查录制条件…');
    try {
      const out = await acqJson('/api/acquisition/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ config, name, reserve_minutes }),
      });
      if (out.busy) {
        setAcqMsg('已有录制在进行中', 'err');
        return;
      }
      applyAcqPreflight(out.preflight);
      state.acqWasRecording = true;
      setAcqState(out);
      setAcqMsg('已启动，等待录制开始…', 'ok');
      pollAcq();
    } catch (e) {
      if (e.body?.preflight) applyAcqPreflight(e.body.preflight);
      setAcqMsg('无法开始录制：' + e.message, 'err');
    }
  });
}

async function stopRecording() {
  if ($('acq-stop').disabled) return;
  state.acqStopPending = true;
  updateAcqControls();
  setAcqMsg('正在保存录制…');
  try {
    const out = await acqJson('/api/acquisition/stop', { method: 'POST' });
    if (out.error) {
      setAcqMsg('无法停止录制：' + out.error, 'err');
    } else if (out.still_running) {
      setAcqMsg(`仍在保存录制（已等待 ${out.waited_s} 秒）`);
    }
  } catch (e) {
    setAcqMsg('无法确认停止结果：' + e.message, 'err');
  } finally {
    await pollAcq();
    state.acqStopPending = false;
    updateAcqControls();
  }
}

async function killRecording() {
  if (
    !window.confirm(
      '强制结束采集进程？\n\nsession.json 可能缺失、CSV/图片流尾部可能' +
        '不完整。只有在“停止并保存”长时间无响应时才使用。',
    )
  )
    return;
  try {
    const out = await acqJson('/api/acquisition/kill', { method: 'POST' });
    setAcqMsg(`已强制结束（exit ${out.exit_code}）`, 'err');
    pollAcq();
  } catch (e) {
    setAcqMsg('强制结束失败: ' + e.message, 'err');
  }
}

function acqRunning() {
  const st = state.acqStatus;
  return !!(st && (st.recording || ['starting', 'recording', 'stopping'].includes(st.state)));
}

function updateAcqControls() {
  const cfg = currentAcqConfig();
  const st = state.acqStatus;
  const saving = state.acqStopPending || st?.state === 'stopping';
  const busy = state.acqAction || state.acqLoading || acqRunning() || saving;
  const cameraEnabled = cfg?.cameras.some((c) => c.enabled);
  const deviceFailed = state.acqHardware.some((c) => c.status === 'fail');
  const status = $('acq-state');
  status.textContent = saving
    ? '正在保存'
    : !st || st.state === 'idle'
      ? '空闲'
      : st.state === 'starting'
        ? '准备中'
        : st.state === 'recording'
          ? '● 录制中'
          : st.state === 'done'
            ? '已结束'
            : '出错';
  status.className =
    'acq-state' + (!saving && st?.recording ? ' rec' : st?.state === 'done' ? ' ok' : '');
  $('acq-start').disabled =
    busy ||
    !cfg?.exists ||
    cfg.errors?.length > 0 ||
    !$('acq-reserve').validity.valid ||
    deviceFailed ||
    state.acqDisk?.ok === false ||
    state.acqNameCheck?.status === 'fail';
  $('acq-stop').disabled = saving || !st?.recording;
  $('acq-stop').textContent = saving ? '正在保存…' : '停止并保存';
  $('acq-preflight').hidden = !deviceFailed;
  $('acq-preflight').disabled = busy;
  $('acq-preview-all').disabled = busy || !cameraEnabled;
  $('acq-scan').disabled = busy;
  $('acq-disk-retry').disabled = busy;
  for (const id of ['acq-name', 'acq-reserve', 'acq-config']) $(id).disabled = busy;
}

function setAcqState(st) {
  state.acqStatus = st;
  const recording = st && st.recording;
  updateAcqControls();
  $('acq-kill').disabled = !recording && !(st && st.state === 'stopping');
  // a fresh recording of its own: allow the next completion to refresh once
  if (recording) state.acqWasRecording = true;
  syncAcqLivePreview();
}

async function pollAcq() {
  clearTimeout(state.acqTimer);
  state.acqTimer = null;
  if ($('acq-dialog').hidden) return;
  const request = ++state.acqPollRequest;
  try {
    const st = await acqJson('/api/acquisition/status');
    if (request !== state.acqPollRequest) return;
    setAcqState(st);
    // Replace the transient start message as the recorder advances. Completion
    // and failure messages are still handled by the idle transition below. While
    // stopRecording() is awaiting its result, preserve its more specific error
    // or "still flushing" feedback instead of overwriting it with a live state.
    if (!state.acqStopPending) {
      if (st.error) {
        setAcqMsg('录制异常：' + st.error, 'err');
      } else if (st.state === 'starting') {
        setAcqMsg('设备正在启动，等待首帧…');
      } else if (st.state === 'recording') {
        setAcqMsg('正在录制，数据持续写入。', 'ok');
      } else if (st.state === 'stopping') {
        setAcqMsg('正在停止并保存录制…');
      }
    }
    const live = $('acq-live');
    const warn = $('acq-warn');
    if (st.state === 'idle') {
      // a finished run is NOT the current state: show it as "上次录制", so
      // reopening the panel before a new recording reads 空闲
      const last = st.last_run;
      live.textContent = last
        ? `未开始（上次：${last.session} · ${last.elapsed_s}s · ` +
          `${
            last.bytes_written >= 1073741824 ? last.gb_written + ' GB' : last.mb_written + ' MB'
          } · ` +
          `${last.exit_code === 0 ? '正常结束' : '退出码 ' + last.exit_code}）`
        : '未开始';
      if (last && (last.error || (last.warnings || []).length)) {
        warn.hidden = false;
        warn.textContent =
          '⚠ 上次录制: ' + [last.error, ...(last.warnings || [])].filter(Boolean).join('  |  ');
      } else {
        warn.hidden = true;
        warn.textContent = '';
      }
      // refresh the session list exactly once, when a run just finished
      if (state.acqWasRecording && last?.exit_code != null) {
        state.acqWasRecording = false;
        loadSessions();
        loadAcqConfigs();
        if (last.state === 'done' && last.exit_code === 0 && !last.error) {
          setAcqMsg(`已保存 ${last.session}。可从会话列表打开回看。`, 'ok');
        } else {
          setAcqMsg(`录制异常结束：${last.error || '退出码 ' + last.exit_code}`, 'err');
        }
      }
    } else {
      state.acqWasRecording = true;
      // small amounts in MB — "已写 0 GB" while 30 MB is on disk reads as broken
      const written =
        st.bytes_written >= 1073741824 ? `${st.gb_written} GB` : `${st.mb_written} MB`;
      const cams =
        st.camera_frames && Object.keys(st.camera_frames).length
          ? ' · 帧 ' +
            Object.entries(st.camera_frames)
              .map(([k, v]) => `${k.replace('camera_arm_', 'arm')}=${v}`)
              .join(' ')
          : '';
      live.textContent =
        `${st.state === 'stopping' ? '正在保存' : st.state} · ${st.elapsed_s}s · 已写 ${written}` +
        (st.mb_per_s !== null && st.mb_per_s !== undefined
          ? ` · ${st.mb_per_s} MB/s (${st.gb_per_min} GB/分钟)`
          : '') +
        (st.state === 'starting' ? ' · 正在打开相机…' : '') +
        cams +
        (st.stdin_failsafe ? '' : ' · [无 stdin 兜底]');
      if (st.warnings && st.warnings.length) {
        warn.hidden = false;
        warn.textContent = '⚠ ' + st.warnings.join('  |  ');
      } else {
        warn.hidden = true;
        warn.textContent = '';
      }
      if (st.error) {
        warn.hidden = false;
        warn.textContent = '⚠ ' + st.error;
      }
      if (!$('acq-log').hidden) {
        const r = await fetch('/api/acquisition/log');
        if (r.ok) {
          const log = await r.text();
          if (request === state.acqPollRequest) $('acq-log').textContent = log;
        }
      }
    }
    if (request === state.acqPollRequest) state.acqTimer = setTimeout(pollAcq, 1500);
  } catch {
    if (request === state.acqPollRequest) state.acqTimer = setTimeout(pollAcq, 3000);
  }
}

async function revealCurrentDir() {
  const p = (state.browse && state.browse.path) || $('root-path-input').value.trim();
  if (!p) return;
  try {
    const r = await fetch('/api/fs/reveal', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: p }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      const d = body.detail || body;
      setDialogMsg((d && d.error) || `打开失败 (${r.status})`, 'err');
    }
  } catch (e) {
    setDialogMsg('打开失败: ' + e.message, 'err');
  }
}

// Preview caches of deleted sessions are the main way the platform wastes
// disk (a full 10-min session preload leaves ~0.9 GB behind).
async function scanCache() {
  $('cache-stat').textContent = '扫描中…（缓存文件很多时需数秒）';
  $('cache-clean').disabled = true;
  try {
    const r = await fetch('/api/settings/cache');
    const body = await r.json();
    if (!r.ok) {
      $('cache-stat').textContent = '扫描失败';
      return;
    }
    state.cache = body;
    $('cache-stat').textContent =
      `共 ${body.total_mb} MB / ${(body.dirs || []).length} 个会话；` +
      `其中失效 ${body.stale_mb} MB (${body.stale_count} 个)`;
    $('cache-hint').textContent = (body.cache_roots || []).join('　|　');
    $('cache-clean').disabled = !body.stale_count;
  } catch (e) {
    $('cache-stat').textContent = '扫描失败: ' + e.message;
  }
}

async function cleanCache() {
  const c = state.cache;
  const names = ((c && c.dirs) || []).filter((d) => d.stale).map((d) => d.session);
  if (!names.length) return;
  const files = (c.dirs || []).filter((d) => d.stale).reduce((n, d) => n + (d.files || 0), 0);
  // deleting ~370k small JPEGs measured 286 s — say so before starting
  const msg =
    `将删除 ${names.length} 个已不存在会话的预览缓存` +
    `（约 ${c.stale_mb} MB / ${files} 个文件）：\n` +
    names.join(', ') +
    `\n\n缓存可以重新生成（重新打开会话时自动重建）。\n` +
    `文件很多时删除需要数分钟，期间页面会一直显示"删除中"，请不要重复点击。\n\n确认删除？`;
  if (!window.confirm(msg)) return;
  $('cache-stat').textContent = `删除中…（${files} 个文件，可能需要数分钟）`;
  $('cache-clean').disabled = true;
  try {
    const r = await fetch('/api/settings/cache/clean', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    });
    const body = await r.json();
    if (!r.ok) {
      const d = body.detail || body;
      $('cache-stat').textContent = '删除失败: ' + ((d && d.error) || r.status);
      return;
    }
    state.cache = null;
    $('cache-clean').disabled = true;
    $('cache-hint').textContent = '';
    $('cache-stat').textContent =
      `已删除 ${body.removed_count} 个缓存目录，释放 ${body.freed_mb} MB` +
      (body.failed && body.failed.length ? `；${body.failed.length} 个失败` : '');
  } catch (e) {
    $('cache-stat').textContent = '删除失败: ' + e.message;
  }
}

// Generate the camera-anchor alignment table on first open of an unaligned
// session. POST starts an async job; the progress bar polls /align/status.
async function ensureAligned(name) {
  const msg = $('align-status');
  const bar = $('align-progress');
  const fill = $('align-progress-fill');
  const signal = state.frameController.signal;
  const path = '/api/sessions/' + encodeURIComponent(name) + '/align';
  const requestSignal = () => AbortSignal.any([signal, AbortSignal.timeout(15000)]);
  msg.textContent = '正在生成对齐轴（首次打开未对齐会话，自动对齐中）…';
  bar.hidden = false;
  fill.style.width = '0%';
  try {
    const response = await fetch(path, { method: 'POST', signal: requestSignal() });
    const body = await response.json().catch(() => ({}));
    signal.throwIfAborted();
    if (!response.ok) {
      const detail = body.detail;
      const reason =
        detail?.error ||
        (typeof detail === 'string' && detail) ||
        body.error ||
        `${response.status} ${response.statusText}`;
      throw new Error(reason);
    }
    if (body.status === 'already_aligned') return body;
    let failures = 0;
    while (!signal.aborted) {
      await new Promise((resolve) => setTimeout(resolve, 400));
      signal.throwIfAborted();
      let status;
      try {
        status = await api(path + '/status', { signal: requestSignal() });
        if (!['running', 'done', 'error'].includes(status.status))
          throw new Error(status.error || '对齐任务没有运行');
        failures = 0;
      } catch (error) {
        signal.throwIfAborted();
        if (++failures >= 5) throw new Error('无法获取对齐状态: ' + error.message);
        continue;
      }
      signal.throwIfAborted();
      if (status.status === 'done') return status.result;
      if (status.status === 'error') throw new Error(status.error || '对齐失败');
      const percent = status.total ? Math.round((status.current / status.total) * 100) : 0;
      fill.style.width = percent + '%';
      msg.textContent = (status.message || '对齐中') + '… (' + percent + '%)';
    }
    signal.throwIfAborted();
  } finally {
    if (!signal.aborted) {
      msg.textContent = '';
      bar.hidden = true;
    }
  }
}

// Drop every decoded frame + in-flight preload for the current view. Called on
// session switch AND on data-root switch (same session name can resolve to
// different files on another root, so nothing may be reused).
function clearFrameCache() {
  hidePreloadNotice(state.sessionPreload);
  $('align-status').textContent = '';
  $('align-progress').hidden = true;
  state.frameController.abort();
  state.frameController = new AbortController();
  setAlignmentPreview(null);
  for (const cam of Object.keys(state.frameCache)) {
    const c = state.frameCache[cam];
    if (!c) continue;
    for (const im of c.values()) {
      if (im && im._url) URL.revokeObjectURL(im._url);
    }
  }
  state.frameCache = {};
  state.crit = {};
  state.lastDraw = {};
}

function cameraLabel(camera) {
  return CAMERA_LABELS[camera] || camera;
}

function isCameraVisible(camera) {
  return CAMERAS.includes(camera) && !hiddenCameras.has(camera);
}

function saveCameraVisibility() {
  try {
    window.localStorage.setItem(CAMERA_VISIBILITY_KEY, JSON.stringify([...hiddenCameras]));
  } catch {
    /* privacy mode / disabled storage: selection still works for this page */
  }
}

function applyCameraVisibility() {
  let visibleCount = 0;
  for (const camera of CAMERAS) {
    const visible = isCameraVisible(camera);
    const canvas = $(`cam-${CAMERA_SLOTS[camera]}`);
    if (canvas) {
      // A 720p backing store is used for every stream. Non-16:9 sources are
      // letterboxed by drawPreviewFrame rather than cropped or distorted.
      // Reassigning width clears the bitmap, so never resize an already-valid
      // canvas merely because another checkbox changed.
      if (canvas.width !== PREVIEW_WIDTH || canvas.height !== PREVIEW_HEIGHT) {
        canvas.width = PREVIEW_WIDTH;
        canvas.height = PREVIEW_HEIGHT;
        state.lastDraw[camera] = -1;
      }
      canvas.hidden = !visible;
      canvas.setAttribute('aria-label', cameraLabel(camera));
    }
    if (visible) visibleCount++;
  }
  $('views').dataset.visibleCount = String(visibleCount);
  $('camera-empty').hidden = visibleCount > 0;
}

function setCameraVisibility(camera, visible) {
  if (visible) hiddenCameras.delete(camera);
  else hiddenCameras.add(camera);
  saveCameraVisibility();
  applyCameraVisibility();
  if (visible && state.session && state.nRows) {
    state.lastDraw[camera] = -1;
    const pending = state.crit[camera];
    if (pending?.inFlight) pending.refresh = true;
    ensureRowCached(state.row);
  }
}

function renderCameraOptions() {
  const options = $('camera-options');
  options.replaceChildren();
  for (const camera of CAMERAS) {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.checked = isCameraVisible(camera);
    input.dataset.camera = camera;
    input.setAttribute('aria-label', '显示' + cameraLabel(camera));
    input.onchange = () => setCameraVisibility(camera, input.checked);
    label.append(input, document.createTextNode(cameraLabel(camera)));
    options.append(label);
  }
}

function configureCameraViews(info) {
  const views = $('views');
  for (const canvas of views.querySelectorAll('[data-extra-camera]')) canvas.remove();
  CAMERAS = info.sdk_capture
    ? Object.keys(info.cameras).filter((camera) => info.cameras[camera])
    : LEGACY_CAMERAS;
  const used = new Set();
  for (const camera of CAMERAS) {
    let slot = CAMERA_SLOTS[camera];
    if (slot === undefined || slot > 4) {
      slot = 5 + used.size;
      CAMERA_SLOTS[camera] = slot;
      const canvas = document.createElement('canvas');
      Object.assign(canvas, {
        id: 'cam-' + slot,
        className: 'cam',
        width: PREVIEW_WIDTH,
        height: PREVIEW_HEIGHT,
      });
      canvas.dataset.extraCamera = camera;
      views.append(canvas);
    }
    used.add(slot);
  }
  for (let i = 1; i <= 4; i++) $('cam-' + i).hidden = !used.has(i);
  views.classList.toggle('stereo', used.has(4));
  renderCameraOptions();
  applyCameraVisibility();
}

// Back to the "nothing selected" state (data-root switch, or a session that
// could not be opened) — clears the canvases and disables the controls.
function resetSessionView() {
  stopPlay();
  clearFrameCache();
  resetPipeline();
  if (datacollectionRequests) datacollectionRequests.invalidate('session');
  if (datacollectionStore) datacollectionStore.clear();
  const health = $('session-health');
  if (health) health.hidden = true;
  clearTimeout(state.statusTimer);
  state.session = null;
  state.nRows = 0;
  state.row = 0;
  state.annotations = null;
  state.alignmentRevision = 0;
  state.annotationRevision = 0;
  state.stale = null;
  state.qualityOk = true;
  state.gridStepNs = null;
  state.trim = null;
  state.legacyReviewLocked = false;
  state.status = 'pending';
  state.rowStatus = null;
  state.motionRows = [];
  state.motionJoints = {};
  state.motionLayout = [];
  state.motionHoverIndex = -1;
  state.motionHoverArm = null;
  state.motionScrubbing = false;
  for (const cam of CAMERAS) {
    const cv = $(`cam-${CAMERA_SLOTS[cam]}`);
    if (cv) cv.getContext('2d').clearRect(0, 0, cv.width, cv.height);
  }
  configureCameraViews({ sdk_capture: false });
  $('session-name').textContent = '未选择会话';
  $('row-info').textContent = '';
  $('status-label').textContent = '';
  $('curve-bar').hidden = true;
  $('slider').max = 0;
  $('slider').value = 0;
  $('time-info').textContent = '';
  $('trim-info').textContent = '';
  $('btn-in').disabled = $('btn-out').disabled = true;
  $('btn-save').disabled = $('btn-next-session').disabled = true;
  $('status').disabled = true;
  $('arm-tabs').innerHTML = '';
  $('arm-status').innerHTML = '';
  setPipelineEnabled(false);
  document.querySelectorAll('#session-list li').forEach((li) => {
    li.classList.remove('active');
  });
  drawMotion();
  drawTimeRuler();
  renderTimelineTrack();
  window.datacollection?.workbench?.open(null, { discardConfirmed: true });
}

// Re-read everything that depends on the alignment grid after a manual
// revision / undo / redo / activate.  This is the main-page half of the
// `alignment.changed` event emitted by workbench/index.js: images, curve, robot
// status, trim/annotation state and the health badge all come from the new
// grid, so a closed dialog can never leave pre-correction frames on screen.
async function refreshAfterAlignment(reason) {
  const name = state.session;
  if (!name || state.refreshing) return;
  state.refreshing = true;
  const token = datacollectionRequests ? datacollectionRequests.begin('refresh') : null;
  const stillCurrent = () =>
    state.session === name &&
    (!datacollectionRequests || !token || datacollectionRequests.isCurrent(token));
  clearFrameCache();
  for (const cam of CAMERAS) {
    const cv = $(`cam-${CAMERA_SLOTS[cam]}`);
    if (cv) cv.getContext('2d').clearRect(0, 0, cv.width, cv.height);
  }
  try {
    const info = await api(`/api/sessions/${encodeURIComponent(name)}`);
    if (!stillCurrent()) return;
    state.nRows = info.n_rows || 0;
    playbackFps = info.fps || 30;
    configureCameraViews(info);
    state.alignmentRevision = info.alignment_revision || 0;
    state.annotationRevision = info.annotation_revision || 0;
    state.stale = info.stale || null;
    state.qualityOk = info.alignment_quality_ok !== false;
    state.annotations = info.annotations || state.annotations || {};
    state.legacyReviewLocked = !!(info.sdk_capture || info.annotation_revision);
    const trim = state.annotations.trim;
    state.trim =
      !state.legacyReviewLocked &&
      Number.isInteger(trim?.start_row) &&
      Number.isInteger(trim?.end_row)
        ? { ...trim }
        : null;
    state.status = state.annotations.status || state.status;
    state.row = Math.max(0, Math.min(state.row, state.nRows - 1));
    $('slider').max = Math.max(0, state.nRows - 1);
    storeSession(name, info);
    renderSessionHealth(info);
    updateStatusLabel();
    updateTrimInfo();
    if (state.nRows) startSessionPreload(name);
    await loadMotion(token, name);
    if (!stillCurrent()) return;
    showRow(state.row);
    fetchRowStatus(state.row, name);
    loadSessions();
    if (reason !== 'silent') toast('已刷新对齐网格、曲线与机器人状态');
  } catch (error) {
    if (!stillCurrent()) return;
    toast('刷新对齐状态失败: ' + error.message, 'err');
  } finally {
    state.refreshing = false;
  }
}

function refreshAfterAnnotations(document) {
  if (!document) return;
  state.status = document.status || state.status;
  state.annotationRevision = document.revision || state.annotationRevision;
  if (document.schema_version === 2 || document.revision) {
    state.legacyReviewLocked = true;
    state.trim = null;
    $('btn-in').disabled =
      $('btn-out').disabled =
      $('btn-save').disabled =
      $('status').disabled =
        true;
  }
  // The legacy page trim is row-based; a v2 document carries ns intervals.
  // Never copy ns bounds into the row trim UI — the status/revision are what
  // the main page owns here.
  if (
    !state.legacyReviewLocked &&
    Number.isInteger(document.trim?.start_row) &&
    Number.isInteger(document.trim?.end_row)
  ) {
    state.trim = { ...document.trim };
  }
  updateStatusLabel();
  updateTrimInfo();
  const statusSelect = $('status');
  if (statusSelect) statusSelect.value = state.status;
  if (datacollectionStore) {
    datacollectionStore.update({
      status: state.status,
      annotationRevision: state.annotationRevision,
    });
  }
  scheduleRowStatus(state.row);
  loadSessions();
}

async function refreshSessionHealth() {
  const name = state.session;
  if (!name) return;
  try {
    const info = await api(`/api/sessions/${encodeURIComponent(name)}`);
    if (state.session !== name) return;
    state.stale = info.stale || null;
    state.qualityOk = info.alignment_quality_ok !== false;
    state.alignmentRevision = info.alignment_revision || 0;
    state.annotationRevision = info.annotation_revision || 0;
    if (datacollectionStore) {
      datacollectionStore.update({
        stale: state.stale,
        qualityOk: state.qualityOk,
        alignmentRevision: state.alignmentRevision,
        annotationRevision: state.annotationRevision,
      });
    }
    renderSessionHealth(info);
  } catch {
    /* transient list/health refresh failure */
  }
}

function renderGlobalJob(entry) {
  const el = $('global-job');
  if (!el || !datacollectionJobs) return;
  const active = datacollectionJobs.active();
  if (!active.length) {
    el.hidden = true;
    return;
  }
  const job = entry && !entry.terminal ? entry : active[0];
  el.hidden = false;
  el.className = 'pipe-badge global-job busy';
  el.textContent = `任务 ${job.label}…`;
  el.title = `${job.session || ''} ${job.label}${job.cancelRequested ? '（取消中）' : ''}`;
  el.onclick = () => {
    if (job.session && job.session !== state.session) {
      // The job belongs to another session: switch there first, then open the
      // matching workspace so its cancel/result stays reachable.
      selectSession(job.session).then(() => {
        if (state.session === job.session) window.datacollection?.workbench?.focusJob(job);
      });
      return;
    }
    window.datacollection?.workbench?.focusJob(job);
  };
}

function onJobChanged(payload) {
  const entry = payload && payload.entry;
  if (!entry) return;
  renderGlobalJob(entry);
  if (entry.id !== state.pipelineJob) {
    if (entry.terminal) {
      if (['episodes', 'export', 'build', 'video', 'dataset-generate'].includes(entry.kind)) {
        loadSessions();
        refreshSessionHealth();
      }
    }
    return;
  }
  const el = $('pipe-status');
  if (entry.status === 'running') {
    el.textContent = `${entry.label}运行中…`;
    setPipeBadge(`${entry.label} 运行中…`, 'busy');
    return;
  }
  const ok = entry.status === 'done';
  el.textContent = ok
    ? `${entry.label}完成${entry.elapsedS ? ` (${entry.elapsedS}s)` : ''}`
    : `${entry.label}失败${
        entry.exitCode !== null && entry.exitCode !== undefined ? ` (exit ${entry.exitCode})` : ''
      }`;
  setPipeBadge(ok ? `${entry.label} 完成` : `${entry.label} 失败`, ok ? 'ok' : 'err');
  setPipeMsg(ok ? `${entry.label}完成` : `${entry.label}失败（详见日志）`, ok ? 'ok' : 'err');
  state.pipelineJob = null;
  if (state.pipeOpen) {
    showPipeLog(entry.id, true);
  } else {
    toast(
      ok ? `${entry.label}完成` : `${entry.label}失败——打开「流水线」查看日志`,
      ok ? '' : 'err',
    );
  }
  if (ok) {
    loadSessions();
    refreshSessionHealth();
  }
}

async function selectSession(name) {
  if (state.session === name && state.nRows) return;
  if (window.datacollection?.workbench?.canLeave() === false) return;
  const selectedAt = performance.now();
  const token = datacollectionRequests ? datacollectionRequests.begin('session') : null;
  const stillCurrent = () =>
    state.session === name &&
    (!datacollectionRequests || !token || datacollectionRequests.isCurrent(token));
  state.session = name;
  state.nRows = 0;
  window.datacollection?.workbench?.open(name, { discardConfirmed: true });
  state.row = 0;
  state.playing = false;
  stopPlay();
  // invalidate the previous session's preload/cache before loading the new one
  clearFrameCache();
  resetPipeline();
  for (const cam of CAMERAS) {
    const cv = $(`cam-${CAMERA_SLOTS[cam]}`);
    if (cv) cv.getContext('2d').clearRect(0, 0, cv.width, cv.height);
  }
  try {
    let info = await api(`/api/sessions/${encodeURIComponent(name)}`);
    if (!stillCurrent()) return; // a late A response must not touch B
    if (!info.n_rows && !info.sdk_capture) {
      await ensureAligned(name); // on-demand alignment
      if (!stillCurrent()) return;
      info = await api(`/api/sessions/${encodeURIComponent(name)}`);
      if (!stillCurrent()) return;
      if (!info.n_rows) throw new Error('对齐生成后仍无可用的对齐表');
    }
    configureCameraViews(info);
    state.nRows = info.n_rows;
    playbackFps = info.fps || 30;
    state.gridStepNs = info.grid_step_ns || null;
    state.alignmentRevision = info.alignment_revision || 0;
    state.annotationRevision = info.annotation_revision || 0;
    state.stale = info.stale || null;
    state.qualityOk = info.alignment_quality_ok !== false;
    state.annotations = info.annotations || {};
    state.legacyReviewLocked = !!(info.sdk_capture || info.annotation_revision);
    const trim = state.annotations.trim;
    state.trim =
      !state.legacyReviewLocked &&
      Number.isInteger(trim?.start_row) &&
      Number.isInteger(trim?.end_row)
        ? { ...trim }
        : null;
    state.status = state.annotations.status || 'pending';
    $('session-name').textContent = name;
    document.querySelectorAll('#session-list li').forEach((li) => {
      li.classList.toggle('active', li.dataset.session === name);
    });
    $('slider').max = Math.max(0, state.nRows - 1);
    $('slider').value = 0;
    $('btn-in').disabled = $('btn-out').disabled = state.legacyReviewLocked;
    $('btn-save').disabled = state.legacyReviewLocked;
    $('status').disabled = state.legacyReviewLocked;
    $('status').value = state.status;
    $('curve-bar').hidden = false;
    setPipelineEnabled(true);
    storeSession(name, info);
    renderSessionHealth(info);
    state.motionRows = [];
    state.motionJoints = {};
    drawMotion();
    if (state.nRows) {
      startSessionPreload(name, selectedAt);
      showRow(0);
      await loadMotion(token, name);
    } else {
      drawTimeRuler();
      renderTimelineTrack();
    }
    if (!stillCurrent()) return;
    updateStatusLabel();
    updateTrimInfo();
    buildArmTabs();
    loadSessions(); // refresh badge
  } catch (err) {
    if (!stillCurrent()) return; // stale failure: keep B
    alert('无法打开会话: ' + err.message);
    resetSessionView();
    $('session-name').textContent = name + ' (不可用)';
  }
}

async function loadMotion(token, expectedSession) {
  const name = expectedSession || state.session;
  const m = await api(
    `/api/sessions/${encodeURIComponent(name)}/alignment?points=${MOTION_POINTS}`,
  );
  if (
    state.session !== name ||
    (token && datacollectionRequests && !datacollectionRequests.isCurrent(token))
  )
    return;
  state.motionRows = m.rows;
  state.motionJoints = m.joints || {};
  drawMotion();
}

function drawMotion() {
  const cv = $('motion');
  const displayWidth = Math.round(cv.getBoundingClientRect().width);
  if (displayWidth >= 320 && cv.width !== displayWidth) cv.width = displayWidth;
  const ctx = cv.getContext('2d');
  const rows = state.motionRows;
  const showAll = state.curveArm === 'all';
  const selectedArm = 'arm' + state.curveArm;
  const armKeys = showAll
    ? Object.keys(state.motionJoints)
    : state.motionJoints[selectedArm]
      ? [selectedArm]
      : [];
  const jointNames = [
    ...new Set(armKeys.flatMap((arm) => Object.keys(state.motionJoints[arm] || {}))),
  ].sort((a, b) => parseInt(a.split('_')[1], 10) - parseInt(b.split('_')[1], 10));
  state.motionLayout = [];
  if (!rows.length || !armKeys.length || !jointNames.length) {
    if (cv.height !== 80) cv.height = 80;
    ctx.clearRect(0, 0, cv.width, cv.height);
    ctx.font = '12px "Microsoft YaHei", sans-serif';
    ctx.fillStyle = '#8fa3bf';
    ctx.fillText('当前会话没有可显示的关节角数据', 16, 32);
    hideMotionTooltip();
    return;
  }

  // Compact, readable plots: one 200 px panel for a selected arm, 120 px
  // small multiples for all arms. The legend shares the platform's 11–12 px type.
  const compact = showAll && armKeys.length > 1;
  const legendHeight = 34;
  const panelHeight = compact ? 120 : 200;
  const requiredHeight = legendHeight + panelHeight * armKeys.length;
  if (cv.height !== requiredHeight) cv.height = requiredHeight;
  ctx.clearRect(0, 0, cv.width, cv.height);

  ctx.font = '11px "Microsoft YaHei", sans-serif';
  ctx.fillStyle = '#a8b4c2';
  ctx.fillText('关节', 12, 16);
  let legendX = 58;
  jointNames.forEach((joint, index) => {
    const label = 'J' + joint.split('_')[1];
    ctx.fillStyle = JOINT_COLORS[index % JOINT_COLORS.length];
    ctx.fillRect(legendX, 9, 12, 3);
    ctx.fillStyle = '#c5cfdb';
    ctx.fillText(label, legendX + 16, 15);
    legendX += 48;
  });
  ctx.fillStyle = '#8fa3bf';
  ctx.fillText('单位：°', cv.width - 60, 16);

  armKeys.forEach((arm, panelIndex) => {
    const panelTop = legendHeight + panelIndex * panelHeight;
    const plot = {
      left: 60,
      right: cv.width - 12,
      top: panelTop + 25,
      bottom: panelTop + panelHeight - 15,
    };
    ctx.fillStyle = panelIndex % 2 ? '#171b20' : '#14171b';
    ctx.fillRect(0, panelTop, cv.width, panelHeight);
    ctx.font = '12px "Microsoft YaHei", sans-serif';
    ctx.fillStyle = '#d7dee8';
    ctx.fillText(`${arm} · 关节角度 (°)`, 12, panelTop + 17);

    const values = jointNames
      .flatMap((joint) => state.motionJoints[arm][joint] || [])
      .filter(Number.isFinite);
    if (!values.length) return;
    let minimum = Math.min(...values);
    let maximum = Math.max(...values);
    const spread = maximum - minimum;
    const padding = spread > 1e-9 ? spread * 0.08 : Math.max(1, Math.abs(maximum) * 0.02);
    minimum -= padding;
    maximum += padding;
    const range = Math.max(1e-9, maximum - minimum);
    const decimals = range >= 100 ? 0 : range >= 10 ? 1 : 2;
    state.motionLayout.push({ arm, plot, jointNames });

    ctx.font = '11px Consolas, "Microsoft YaHei", sans-serif';
    ctx.textAlign = 'right';
    for (let tick = 0; tick <= 3; tick++) {
      const fraction = tick / 3;
      const y = plot.top + fraction * (plot.bottom - plot.top);
      const value = maximum - fraction * range;
      ctx.strokeStyle = '#2b323b';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(plot.left, y);
      ctx.lineTo(plot.right, y);
      ctx.stroke();
      ctx.fillStyle = '#9eacbd';
      ctx.fillText(value.toFixed(decimals) + '°', plot.left - 7, y + 3);
    }
    ctx.textAlign = 'left';

    jointNames.forEach((joint, jointIndex) => {
      const series = state.motionJoints[arm][joint] || [];
      ctx.strokeStyle = JOINT_COLORS[jointIndex % JOINT_COLORS.length];
      ctx.lineWidth = compact ? 1 : 1.2;
      ctx.beginPath();
      let connected = false;
      for (let i = 0; i < rows.length; i++) {
        const value = series[i];
        if (!Number.isFinite(value)) {
          connected = false;
          continue;
        }
        const x = plot.left + (i / Math.max(1, rows.length - 1)) * (plot.right - plot.left);
        const y = plot.bottom - ((value - minimum) / range) * (plot.bottom - plot.top);
        if (!connected) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
        connected = true;
      }
      ctx.stroke();
    });

    const markers = [];
    if (state.trim && state.nRows > 1) {
      markers.push(
        [state.trim.start_row, 'rgba(120,220,120,0.9)', [4, 3]],
        [state.trim.end_row, 'rgba(240,120,120,0.9)', [4, 3]],
      );
    }
    if (state.row >= 0 && state.nRows > 1) markers.push([state.row, '#ffffff', []]);
    for (const [row, color, dash] of markers) {
      const x = plot.left + (row / (state.nRows - 1)) * (plot.right - plot.left);
      ctx.strokeStyle = color;
      ctx.setLineDash(dash);
      ctx.beginPath();
      ctx.moveTo(x, plot.top);
      ctx.lineTo(x, plot.bottom);
      ctx.stroke();
    }
    ctx.setLineDash([]);

    if (
      state.motionHoverArm === arm &&
      state.motionHoverIndex >= 0 &&
      state.motionHoverIndex < rows.length
    ) {
      const fraction = state.motionHoverIndex / Math.max(1, rows.length - 1);
      const x = plot.left + fraction * (plot.right - plot.left);
      ctx.strokeStyle = '#70d6ff';
      ctx.setLineDash([2, 2]);
      ctx.beginPath();
      ctx.moveTo(x, plot.top);
      ctx.lineTo(x, plot.bottom);
      ctx.stroke();
      ctx.setLineDash([]);
    }
  });
}

function scheduleMotionDraw() {
  if (state.motionDrawRaf) return;
  state.motionDrawRaf = requestAnimationFrame(() => {
    state.motionDrawRaf = null;
    drawMotion();
  });
}

function hideMotionTooltip() {
  const tooltip = $('motion-tooltip');
  if (tooltip) tooltip.hidden = true;
}

function motionEventPoint(event) {
  const cv = $('motion');
  const rect = cv.getBoundingClientRect();
  if (!rect.width || !rect.height || !state.motionRows.length) return null;
  const x = ((event.clientX - rect.left) * cv.width) / rect.width;
  const y = ((event.clientY - rect.top) * cv.height) / rect.height;
  const layout = state.motionLayout.find(
    (item) => y >= item.plot.top - 18 && y <= item.plot.bottom + 10,
  );
  if (!layout || x < layout.plot.left || x > layout.plot.right) return null;
  const fraction = (x - layout.plot.left) / Math.max(1, layout.plot.right - layout.plot.left);
  const index = Math.max(
    0,
    Math.min(state.motionRows.length - 1, Math.round(fraction * (state.motionRows.length - 1))),
  );
  return { layout, index, row: state.motionRows[index] };
}

function updateMotionPointer(event, seek = false) {
  const point = motionEventPoint(event);
  if (!point) {
    if (!state.motionScrubbing) {
      state.motionHoverIndex = -1;
      state.motionHoverArm = null;
      hideMotionTooltip();
      scheduleMotionDraw();
    }
    return;
  }
  state.motionHoverIndex = point.index;
  state.motionHoverArm = point.layout.arm;
  const tooltip = $('motion-tooltip');
  const values = point.layout.jointNames
    .map((joint, index) => {
      const value = (state.motionJoints[point.layout.arm][joint] || [])[point.index];
      const color = JOINT_COLORS[index % JOINT_COLORS.length];
      return `<span><i style="background:${color}"></i>J${esc(joint.split('_')[1])} ${esc(fmt(value, 2))}°</span>`;
    })
    .join('');
  tooltip.innerHTML =
    `<div class="tooltip-title">${esc(point.layout.arm)} · ${esc(fmtTime(point.row))} · row ${point.row}</div>` +
    `<div class="tooltip-values">${values}</div>`;
  tooltip.hidden = false;
  const wrapRect = $('motion-wrap').getBoundingClientRect();
  const left = Math.max(
    4,
    Math.min(event.clientX - wrapRect.left + 12, wrapRect.width - tooltip.offsetWidth - 4),
  );
  const top = Math.max(
    4,
    Math.min(event.clientY - wrapRect.top + 12, wrapRect.height - tooltip.offsetHeight - 4),
  );
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
  scheduleMotionDraw();
  if (seek && point.row !== state.lastScrubRow) {
    state.lastScrubRow = point.row;
    showRow(point.row);
  }
}

// --------------------------------------------------- frame cache + preload
// Keep recent decoded previews per camera so playback and repeated seeks
// can draw from memory.

function frameCache(cam) {
  const preview = state.alignmentPreview;
  const root = preview?.streams?.[cam] ? state.previewFrameCache : state.frameCache;
  let c = root[cam];
  if (!c) {
    c = new Map();
    root[cam] = c;
  }
  return c;
}

function setAlignmentPreview(plan) {
  if (state.alignmentPreview === plan) return;
  for (const cache of Object.values(state.previewFrameCache)) {
    for (const im of cache.values()) {
      if (im?._url) URL.revokeObjectURL(im._url);
    }
  }
  state.alignmentPreview = plan || null;
  state.previewFrameCache = {};
  state.crit = {};
  state.lastDraw = {};
  if (
    plan &&
    plan.session === state.session &&
    state.nRows &&
    (state.row < plan.startRow || state.row > plan.endRow)
  ) {
    showRow(plan.startRow);
  } else if (state.session && state.nRows) {
    ensureRowCached(state.row);
    startRenderLoop();
  }
}

window.datacollection ||= {};
window.datacollection.setAlignmentPreview = setAlignmentPreview;

// ------------------------------------------------------------------ pipeline
// Run the CLI pipeline steps (verify_alignment / Episode build /
// images_to_video) as server-side background jobs, poll status, show the log.
// The controls live in a centred dialog opened from the transport row (next to
// 保存), because the pipeline runs *after* a review is saved.
function openPipeDialog() {
  $('pipe-dialog').hidden = false;
  state.pipeOpen = true;
  $('pipe-session').textContent = state.session || '（未选择会话）';
  if (!state.session) {
    $('pipe-status').textContent = '请先选择一个会话';
  } else if (!state.pipelineJob && !$('pipe-status').textContent) {
    $('pipe-status').textContent = '未运行';
  }
  if (state.pipelineJob) {
    pollPipeline(state.pipelineJob);
  } else if (datacollectionJobs) {
    const running = datacollectionJobs
      .activeFor(state.session)
      .filter((job) => job.kind !== 'adjust-apply');
    if (running.length) {
      state.pipelineJob = running[0].id;
      pollPipeline(running[0].id);
    }
  }
}

function closePipeDialog() {
  $('pipe-dialog').hidden = true;
  state.pipeOpen = false;
}

function setPipelineEnabled(on) {
  for (const id of ['btn-verify', 'btn-build', 'btn-video', 'btn-meta']) {
    $(id).disabled = !on;
  }
  $('btn-pipe').disabled = !on;
}

function resetPipeline() {
  clearTimeout(state.pipelineTimer);
  state.pipelineTimer = null;
  state.pipelineJob = null;
  $('pipe-status').textContent = '';
  $('pipe-log').hidden = true;
  $('meta-form').hidden = true;
  setPipeBadge('');
  setPipeMsg('');
  closePipeDialog();
}

function setPipeBadge(text, kind) {
  const el = $('pipe-badge');
  if (!el) return;
  el.textContent = text || '';
  el.className = 'pipe-badge' + (kind ? ' ' + kind : '');
}

function setPipeMsg(text, kind) {
  const el = $('pipe-msg');
  if (!el) return;
  el.textContent = text || '';
  el.className = 'dialog-msg' + (kind ? ' ' + kind : '');
}

function startPipeline(kind, label) {
  if (!state.session) return;
  // Capture identity before the first await. A late response must stay attached
  // to the session that started it, even if the operator has switched sessions.
  const session = state.session;
  if (state.stale && (state.stale.artifacts || []).length && ['build', 'video'].includes(kind)) {
    if (
      !window.confirm(
        '当前对齐版本已使以下派生产物过期：\n' +
          state.stale.artifacts.join('、') +
          '\n\n继续运行会用最新对齐重建，确认继续？',
      )
    )
      return;
  }
  if (state.pipelineJob) {
    alert('已有流水线任务在运行，请等待完成');
    return;
  }
  openPipeDialog();
  const st = $('pipe-status');
  st.textContent = `${label}启动中…`;
  setPipeBadge(`${label} 启动中…`, 'busy');
  setPipeMsg('');
  $('pipe-log').hidden = true;
  (async () => {
    try {
      let url = `/api/sessions/${session}/pipeline/${kind}`;
      let r = await fetch(url, { method: 'POST' });
      if (r.status === 409) {
        // video export without IN/OUT / pipeline during a recording: ask first
        let body = {};
        try {
          body = await r.json();
        } catch {
          /* ignore */
        }
        const detail = body.detail || body;
        if (detail && detail.warning) {
          if (!window.confirm(detail.message || '确认继续？')) {
            if (state.session === session) {
              st.textContent = '已取消';
              setPipeBadge('');
              setPipeMsg('已取消', '');
            }
            return;
          }
          r = await fetch(url + '?confirm=1&force=1', { method: 'POST' });
        }
      }
      if (!r.ok) {
        let body = {};
        try {
          body = await r.json();
        } catch {
          /* ignore */
        }
        const d = body.detail || body;
        const msg = (d && (d.message || d.error)) || JSON.stringify(d);
        if (state.session === session) {
          st.textContent = `启动失败: ${msg}`;
          setPipeBadge(`${label} 启动失败`, 'err');
          setPipeMsg(`${label} 启动失败: ${msg}`, 'err');
        }
        return;
      }
      const job = await r.json();
      if (job.quality) {
        if (state.session === session) {
          const coverage = Number(job.quality.metrics?.coverage || 0);
          st.textContent = `有效对齐覆盖率 ${(coverage * 100).toFixed(1)}%`;
          setPipeBadge(label + ' 完成', job.quality.ok ? 'ok' : 'err');
        }
        return;
      }
      if (datacollectionJobs) {
        datacollectionJobs.start(job, { label, session, kind });
      }
      if (state.session === session) {
        state.pipelineJob = job.id;
      }
      pollPipeline(job.id, session);
    } catch (e) {
      if (state.session === session) {
        st.textContent = '启动失败: ' + e.message;
        setPipeBadge(`${label} 启动失败`, 'err');
        setPipeMsg(`${label} 启动失败: ${e.message}`, 'err');
      }
    }
  })();
}

function pollPipeline(jobId, session = state.session) {
  if (!jobId) return;
  // One poller for every background task: the global job store keeps running
  // when the pipeline dialog is closed and emits job.changed for the UI.
  if (datacollectionJobs) {
    datacollectionJobs.adopt(jobId, { label: '流水线', session });
  }
}

async function showPipeLog(jobId, force) {
  try {
    const r = await fetch(`/api/pipeline/${jobId}/log`);
    if (!r.ok) return;
    const text = await r.text();
    const pre = $('pipe-log');
    pre.textContent = text;
    if (force || state.pipelineJob === jobId) pre.hidden = false;
  } catch {
    /* ignore */
  }
}

// ------------------------------------------------------- session meta (T8)
async function openMetaForm() {
  const f = $('meta-form');
  if (f.hidden === false) {
    f.hidden = true;
    return;
  } // toggle closed
  try {
    const meta = await api(`/api/sessions/${encodeURIComponent(state.session)}/meta`);
    $('meta-task-instruction').value = meta.task_instruction || '';
    $('meta-task-type').value = meta.task_type || 'other';
    $('meta-operator').value = meta.operator || '';
    $('meta-organ-model').value = meta.organ_model || '';
    $('meta-calibration').value = meta.camera_calibration || '';
    $('meta-notes').value = meta.notes || '';
    const instr = meta.instruments || {};
    $('meta-instruments').value = Object.entries(instr)
      .map(([k, v]) => `${k}=${v}`)
      .join(',');
    f.hidden = false;
  } catch (e) {
    alert('读取元数据失败: ' + e.message);
  }
}

async function saveMeta() {
  const body = {
    task_instruction: $('meta-task-instruction').value,
    task_type: $('meta-task-type').value,
    operator: $('meta-operator').value,
    organ_model: $('meta-organ-model').value,
    camera_calibration: $('meta-calibration').value,
    notes: $('meta-notes').value,
  };
  const instrStr = $('meta-instruments').value.trim();
  const instr = {};
  if (instrStr) {
    for (const pair of instrStr.split(',')) {
      if (pair.includes('=')) {
        const [k, v] = pair.split('=', 2);
        instr[k.trim()] = v.trim();
      }
    }
  }
  body.instruments = instr;
  try {
    const r = await fetch(`/api/sessions/${encodeURIComponent(state.session)}/meta`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      let e = {};
      try {
        e = await r.json();
      } catch {
        /* ignore */
      }
      alert('保存失败: ' + JSON.stringify(e.detail || e));
      return;
    }
    alert('已保存 session_meta.json');
    $('meta-form').hidden = true;
  } catch (e) {
    alert('保存失败: ' + e.message);
  }
}

// ------------------------------------------------------- render loop (rAF)
// Rendering is fully decoupled from fetching: a requestAnimationFrame loop
// draws, for each camera, the cached frame of the current counter row — or,
// when the preload has not caught up yet, the nearest cached row before it.
// The video therefore lags gracefully instead of freezing on cache misses,
// and rendering never blocks on the network.
function drawPreviewFrame(canvas, image) {
  const ctx = canvas.getContext('2d');
  const scale = Math.min(canvas.width / image.naturalWidth, canvas.height / image.naturalHeight);
  const width = image.naturalWidth * scale;
  const height = image.naturalHeight * scale;
  ctx.fillStyle = '#111';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(image, (canvas.width - width) / 2, (canvas.height - height) / 2, width, height);
}

function startRenderLoop() {
  if (state.rafId || document.hidden) return;
  const tick = () => {
    // A queued frame is no longer pending. Only playback explicitly reschedules
    // the next one; seeks and image-load events wake the renderer on demand.
    state.rafId = null;
    if (!state.session || !state.nRows) return;
    for (const cam of CAMERAS) {
      if (!isCameraVisible(cam)) continue;
      const cache = frameCache(cam);
      if (!cache || !cache.size) continue;
      let r = state.row;
      const preview = state.alignmentPreview?.streams?.[cam] ? state.alignmentPreview : null;
      const earliest = Math.max(preview?.startRow || 0, r - PLAYBACK_BUFFER);
      while (r >= earliest && !cache.has(r)) r--;
      if (r < earliest) continue;
      const im = cache.get(r);
      const cv = $(`cam-${CAMERA_SLOTS[cam]}`);
      if (!cv) continue;
      if (!(im.complete && im.naturalWidth > 0)) {
        if (!im._renderLoadRegistered) {
          im._renderLoadRegistered = true;
          im.addEventListener(
            'load',
            () => {
              state.lastDraw[cam] = -1;
              startRenderLoop();
            },
            { once: true },
          );
        }
        continue;
      }
      if (state.lastDraw[cam] === r) continue;
      drawPreviewFrame(cv, im);
      state.lastDraw[cam] = r;
    }
    if (state.playing) startRenderLoop();
  };
  state.rafId = requestAnimationFrame(tick);
}

function stopRenderLoop() {
  if (state.rafId) {
    cancelAnimationFrame(state.rafId);
    state.rafId = null;
  }
}

async function startSessionPreload(name, selectedAt = performance.now()) {
  hidePreloadNotice(state.sessionPreload);
  const preload = {
    controller: new AbortController(),
    poll: null,
  };
  state.sessionPreload = preload;
  const remaining = PRELOAD_NOTICE_MS - (performance.now() - selectedAt);
  preload.timer = setTimeout(() => hidePreloadNotice(preload), Math.max(0, remaining));
  $('preload-bar').hidden = state.playing || remaining <= 0;
  showPreloadProgress({ current: 0, total: 0 });
  const url = `/api/sessions/${encodeURIComponent(name)}/preload`;
  const signal = preload.controller.signal;
  let method = 'POST';
  // The POST starts a separate server job. The timer and playback only hide
  // the notice and stop status polling. The JPEG cache continues to fill.
  try {
    while (state.sessionPreload === preload) {
      const response = await fetch(
        method === 'POST' ? url : url + '/status',
        method === 'POST' ? { method } : { signal },
      );
      if (!response.ok) break;
      const status = await response.json();
      if (state.sessionPreload !== preload || state.playing || status.status !== 'running') break;
      showPreloadProgress(status);
      method = 'GET';
      await new Promise((resolve) => {
        preload.poll = { id: setTimeout(resolve, 400), resolve };
      });
      preload.poll = null;
    }
  } catch {
    /* the player can serve frames even if preload status is unavailable */
  } finally {
    hidePreloadNotice(preload);
  }
}

function showPreloadProgress(status) {
  const percent = Math.floor((100 * status.current) / Math.max(1, status.total));
  $('preload-fill').style.width = percent + '%';
  $('preload-fill').classList.toggle('warming', percent < 50);
  $('preload-track').setAttribute('aria-valuenow', percent);
  $('preload-text').textContent = status.total
    ? `整段预加载 ${percent}%（${status.current}/${status.total} 帧）`
    : `整段预加载 ${percent}%`;
  $('preload-track').title = [
    status.cache_dir ? `缓存：${status.cache_dir}` : '',
    status.log ? `日志：${status.log}` : '',
  ]
    .filter(Boolean)
    .join('\n');
}

function hidePreloadNotice(preload) {
  if (!preload || state.sessionPreload !== preload) return;
  state.sessionPreload = null;
  clearTimeout(preload.timer);
  if (preload.poll) {
    clearTimeout(preload.poll.id);
    preload.poll.resolve();
  }
  preload.controller.abort();
  $('preload-bar').hidden = true;
}

// ------------------------------------------------- binary frame batch fetch
// Uses /frames/batch-bin (raw JPEGs) -> Blob -> object URL -> Image. The
// ArrayBuffer arrives without base64/JSON, so a preload step costs ~1ms on
// the main thread instead of parsing base64 JSON.
async function fetchChunk(cam, rows, sess) {
  if (!isCameraVisible(cam)) return 0;
  const view = state.frameController;
  const signal = view.signal;
  const plan = state.alignmentPreview;
  const previewRows = plan?.session === sess ? plan.streams?.[cam] : null;
  const cache = frameCache(cam);
  const maxWidth = PREVIEW_WIDTH;
  const url = previewRows
    ? `/api/v1/sessions/${encodeURIComponent(sess)}/alignment/preview/batch-bin`
    : `/api/sessions/${encodeURIComponent(sess)}/frames/batch-bin`;
  const payload = previewRows
    ? {
        stream_id: cam,
        frames: rows
          .filter((row) => previewRows[row])
          .map((row) => ({ row, sample_id: previewRows[row] })),
        max_width: maxWidth,
      }
    : { cam, rows, max_width: maxWidth };
  if (previewRows && !payload.frames.length) return 0;
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal,
      body: JSON.stringify(payload),
    });
    if (!r.ok) return 0;
    const buf = new Uint8Array(await r.arrayBuffer());
    // Drop responses from an old session, a hidden camera or an obsolete draft.
    if (
      signal.aborted ||
      view !== state.frameController ||
      state.session !== sess ||
      !isCameraVisible(cam) ||
      (previewRows && plan !== state.alignmentPreview)
    )
      return 0;
    const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
    const count = dv.getInt32(0, true);
    let off = 4,
      added = 0;
    for (let i = 0; i < count; i++) {
      const row = dv.getInt32(off, true);
      const len = dv.getInt32(off + 4, true);
      off += 8;
      const bytes = buf.subarray(off, off + len);
      off += len;
      if (cache.has(row)) continue;
      const url = URL.createObjectURL(new Blob([bytes], { type: 'image/jpeg' }));
      const im = new Image();
      im._url = url; // revoked on eviction
      im.src = url;
      cache.set(row, im);
      startRenderLoop(); // wake an idle renderer when a network frame arrives
      if (cache.size > FRAME_CACHE_LIMIT) {
        const oldest = cache.keys().next().value;
        URL.revokeObjectURL(cache.get(oldest)._url);
        cache.delete(oldest);
      }
      added++;
    }
    return added;
  } catch {
    return 0;
  }
}

// ----------------------------------------- critical-path fetch (per camera)
// A paused seek requests the exact missing row. During playback, keep a
// small buffer ahead. Coalesce rapid seeks to the latest requested row.
function criticalFetch(cam, row) {
  const c = state.crit[cam] || { inFlight: false, target: -1, failStreak: 0 };
  state.crit[cam] = c;
  c.target = row; // latest requested row wins (seek both ways)
  if (c.inFlight) return;
  c.inFlight = true;
  runCritical(cam, c);
}

async function runCritical(cam, c) {
  const sess = state.session;
  const view = state.frameController;
  const row = c.target;
  let added = 0;
  try {
    if (isCameraVisible(cam) && !frameCache(cam).has(row)) {
      added += await fetchChunk(cam, [row], sess);
    }
    if (isCameraVisible(cam) && view === state.frameController && state.playing) {
      const rows = [];
      const target = state.row;
      const preview = state.alignmentPreview?.streams?.[cam] ? state.alignmentPreview : null;
      const end = preview?.endRow ?? state.nRows - 1;
      for (let r = target; r <= Math.min(end, target + PLAYBACK_BUFFER); r++) {
        if (!frameCache(cam).has(r)) rows.push(r);
      }
      if (rows.length) added += await fetchChunk(cam, rows, sess);
    }
  } catch {
    /* preview is best-effort */
  } finally {
    c.inFlight = false;
    if (added > 0) c.failStreak = 0;
    else c.failStreak += 1;
    const refresh = c.refresh === true;
    c.refresh = false;
    const need =
      isCameraVisible(cam) &&
      view === state.frameController &&
      c.failStreak < 8 &&
      c.target === state.row &&
      c.target !== row &&
      !frameCache(cam).has(c.target);
    if (refresh || need) criticalFetch(cam, c.target);
  }
}

function ensureRowCached(row) {
  if (!state.session || !state.nRows) return;
  for (const cam of CAMERAS) {
    if (!isCameraVisible(cam)) continue;
    const cache = frameCache(cam);
    const preview = state.alignmentPreview?.streams?.[cam] ? state.alignmentPreview : null;
    const ahead = Math.min(preview?.endRow ?? state.nRows - 1, row + PLAYBACK_REFILL);
    if (!cache.has(row) || (state.playing && !cache.has(ahead))) {
      criticalFetch(cam, row);
    }
  }
}

// Redraw the motion curve at most every ~3 rows (or 150ms) while playing —
// the marker moves imperceptibly over such a short distance but redrawing
// ~8000 path segments per 33ms tick adds real main-thread cost on a machine
// where the server is concurrently encoding preview frames.
function drawMotionIfNeeded() {
  const now = performance.now();
  if (
    state.playing &&
    Math.abs(state.row - state.lastMotionRow) < 3 &&
    now - state.lastMotionAt < 150
  )
    return;
  state.lastMotionRow = state.row;
  state.lastMotionAt = now;
  drawMotion();
}

// ------------------------------------------------------------------ time axis
// Row index -> MM:SS:FF (frames within the second, 30 fps grid).
function fmtTime(row) {
  row = Math.max(0, row);
  const f = row % playbackFps;
  const s = Math.floor(row / playbackFps) % 60;
  const m = Math.floor(row / (playbackFps * 60));
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}:${String(f).padStart(2, '0')}`;
}

// Tick interval (seconds) so the ruler stays readable (~14 labels max).
function rulerStep(dur) {
  for (const s of [10, 30, 60, 120, 300, 600]) {
    if (dur / s <= 14) return s;
  }
  return 900;
}

// Ruler tick label "M:SS" (no frame component — frame readout is separate).
function fmtTick(t) {
  return `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, '0')}`;
}

// Keep tick labels inside the canvas.  The last label used to be drawn at
// x + 3 past the right edge, so a 602-row (≈0:20) session appeared to end at
// 0:10.  First label left-aligned, middle centered, end right-aligned.
function rulerLabelPlacement(x, textWidth, canvasWidth) {
  if (x + textWidth + 3 > canvasWidth - 2) {
    return { align: 'right', x: canvasWidth - 2 };
  }
  if (x > 16) return { align: 'center', x };
  return { align: 'left', x: x + 3 };
}

// Time ruler above the clip track. Its plot origin matches #track-content so
// every tick, segment and playhead shares exactly the same time coordinate.
function drawTimeRuler() {
  const cv = $('time-ruler');
  if (!cv) return;
  const displayWidth = Math.round(cv.getBoundingClientRect().width);
  if (displayWidth >= 320 && cv.width !== displayWidth) cv.width = displayWidth;
  const ctx = cv.getContext('2d');
  ctx.clearRect(0, 0, cv.width, cv.height);
  const n = state.nRows;
  if (n < 2) return;
  const dur = (n - 1) / playbackFps;
  const step = rulerStep(dur);
  const left = 52,
    right = cv.width - 6;
  const span = right - left;
  ctx.font = '10px "Microsoft YaHei", sans-serif';
  ctx.fillStyle = '#8fa3bf';
  ctx.strokeStyle = '#4a5568';
  for (let t = 0; t <= dur + 1e-9; t += step / 2) {
    const major = Math.abs(t / step - Math.round(t / step)) < 1e-6;
    const x = left + (Math.min(t, dur) / dur) * span;
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, major ? 7 : 4);
    ctx.stroke();
    if (!major) continue;
    const label = fmtTick(t);
    const width = ctx.measureText(label).width;
    const placement = rulerLabelPlacement(x, width, cv.width);
    ctx.textAlign = placement.align;
    ctx.fillText(label, placement.x, 15);
  }
}

// Convert either legacy inclusive row ranges or v2 [start_ns, end_ns) ranges
// to the active display grid. Nanoseconds are never mistaken for row numbers.
function timelineRangeRows(range) {
  if (!range || state.nRows < 1) return null;
  let start, end;
  if (Number.isFinite(range.start_row) && Number.isFinite(range.end_row)) {
    start = range.start_row;
    end = range.end_row;
  } else if (
    state.gridStepNs > 0 &&
    Number.isFinite(Number(range.start_ns)) &&
    Number.isFinite(Number(range.end_ns))
  ) {
    start = Math.floor(Number(range.start_ns) / state.gridStepNs);
    end = Math.ceil(Number(range.end_ns) / state.gridStepNs) - 1;
  } else return null;
  start = Math.max(0, Math.min(state.nRows - 1, Math.round(start)));
  end = Math.max(0, Math.min(state.nRows - 1, Math.round(end)));
  return start <= end ? { start, end } : { start: end, end: start };
}

function renderTimelineTrack() {
  const timeline = $('timeline');
  if (!timeline) return;
  const last = Math.max(1, state.nRows - 1);
  const percent = state.nRows ? Math.max(0, Math.min(100, (state.row / last) * 100)) : 0;
  timeline.classList.toggle('no-data', !state.nRows);
  $('clip-title').textContent = state.session || '未选择会话';
  $('track-label').querySelector('small').textContent = `${playbackFps} Hz`;
  $('playhead').style.left = `${percent}%`;

  const trim = timelineRangeRows(state.trim || (state.annotations && state.annotations.trim));
  const region = $('trim-region');
  region.style.display = trim ? 'block' : 'none';
  if (trim) {
    region.style.left = `${(trim.start / last) * 100}%`;
    region.style.width = `${Math.max(0.15, ((trim.end - trim.start) / last) * 100)}%`;
  }

  const segments =
    state.annotations && Array.isArray(state.annotations.segments)
      ? state.annotations.segments
      : [];
  $('track-segments').innerHTML = segments
    .map((segment, index) => {
      const range = timelineRangeRows(segment);
      if (!range) return '';
      const label =
        segment.instruction ||
        segment.subtask_id ||
        (Array.isArray(segment.path) ? segment.path.join(' / ') : '') ||
        `片段 ${index + 1}`;
      const left = (range.start / last) * 100;
      const width = Math.max(0.15, ((range.end - range.start) / last) * 100);
      return (
        `<div class="track-segment" style="left:${left}%;width:${width}%" ` +
        `title="${esc(label)} · row ${range.start}–${range.end}">${esc(label)}</div>`
      );
    })
    .join('');
}

// Update the playhead: counter, curve marker, cache warming. Rendering is
// handled by the rAF loop, so this never waits on the network.
function showRow(row) {
  row = Math.max(0, Math.min(state.nRows - 1, row));
  state.row = row;
  $('slider').value = row;
  $('row-info').textContent = `row ${row} / ${state.nRows - 1}`;
  const ti = $('time-info');
  if (ti) ti.textContent = fmtTime(row);
  if (datacollectionStore) datacollectionStore.update({ row, nRows: state.nRows });
  drawMotionIfNeeded();
  drawTimeRuler();
  renderTimelineTrack();
  ensureRowCached(row);
  startRenderLoop();
  scheduleRowStatus(row);
  window.datacollection?.workbench?.playhead(row);
}

// -------------------------------------------------------- robot status panel
let rowStatusRequest = 0;
async function fetchRowStatus(row, expectedSession) {
  const name = expectedSession || state.session;
  if (!name || state.session !== name) return;
  const request = ++rowStatusRequest;
  const signal = state.frameController.signal;
  try {
    const payload = await api(`/api/sessions/${encodeURIComponent(name)}/row/${row}`, { signal });
    if (signal.aborted || request !== rowStatusRequest || state.session !== name) return;
    state.rowStatus = payload;
    renderArmStatus();
  } catch {
    /* row may be out of range mid-prefetch; ignore */
  }
}

function scheduleRowStatus(row) {
  clearTimeout(state.statusTimer);
  const name = state.session;
  // the side panel is secondary during playback — refresh less often then
  const delay = state.playing ? 400 : 150;
  state.statusTimer = setTimeout(() => fetchRowStatus(row, name), delay);
}

function buildArmTabs() {
  const tabs = $('arm-tabs');
  tabs.innerHTML = '';
  for (let a = 1; a <= 4; a++) {
    const b = document.createElement('button');
    b.className = 'arm-tab' + (a === state.arm ? ' active' : '');
    b.textContent = `arm${a}`;
    b.onclick = () => {
      state.arm = a;
      renderArmStatus();
    };
    tabs.appendChild(b);
  }
}

function renderArmStatus() {
  document.querySelectorAll('.arm-tab').forEach((b, i) => {
    b.classList.toggle('active', i + 1 === state.arm);
  });
  const box = $('arm-status');
  const rs = state.rowStatus;
  const a = rs && rs.arms ? rs.arms[`arm${state.arm}`] : null;
  if (!a) {
    box.innerHTML = '<span class="v na">暂无数据</span>';
    return;
  }
  const euler = quatToEulerDeg(a.orientation_wxyz);
  const rows = [
    ['位置 (mm)', fmtVec(a.position_mm)],
    ['镜系位置 (mm)', fmtVec(a.scope_position_mm)],
    ['四元数 (wxyz)', fmtVec(a.orientation_wxyz, 4)],
    ['欧拉角 (deg)', euler ? euler.join(', ') : '—'],
    ['夹爪角度', fmt(a.gripper_angle, 2)],
    ['本步位移 (mm)', fmt(a.dpos_mm, 3)],
    ['器械', a.instrument || '—'],
    ['能量状态', fmt(a.energy_instrument_status, 0)],
  ];
  box.innerHTML = rows
    .map(
      ([k, v]) =>
        `<div class="arm-field"><span class="k">${esc(k)}</span><span class="v${v === '—' ? ' na' : ''}">${esc(v)}</span></div>`,
    )
    .join('');
}

function setTrim(which) {
  if (state.legacyReviewLocked || !state.nRows) return;
  if (!Number.isInteger(state.trim?.start_row) || !Number.isInteger(state.trim?.end_row)) {
    state.trim = { start_row: state.row, end_row: state.row };
  }
  if (which === 'in') state.trim.start_row = state.row;
  else state.trim.end_row = state.row;
  if (state.trim.start_row > state.trim.end_row)
    [state.trim.start_row, state.trim.end_row] = [state.trim.end_row, state.trim.start_row];
  updateTrimInfo();
}

function updateTrimInfo() {
  $('trim-info').textContent = state.trim
    ? `IN=${state.trim.start_row} OUT=${state.trim.end_row}`
    : '未设置 IN/OUT';
  drawMotion();
  renderTimelineTrack();
}

function updateStatusLabel() {
  const lbl = $('status-label');
  lbl.textContent = `status: ${state.status}`;
  lbl.className = state.status;
}

async function saveAnnotations() {
  const session = state.session;
  if (!session || state.legacyReviewLocked) return false;
  if (!Number.isInteger(state.trim?.start_row) || !Number.isInteger(state.trim?.end_row)) {
    alert('请先设置 IN/OUT');
    return false;
  }
  const signal = state.frameController.signal;
  const stillCurrent = () => state.session === session && !signal.aborted;
  const ann = {
    version: 1,
    reviewed_by: '',
    reviewed_at: '',
    status: state.status,
    reject_reason:
      state.status === 'rejected' ? state.annotations?.reject_reason || 'rejected in review' : '',
    trim: state.trim,
    segments: Array.isArray(state.annotations?.segments) ? state.annotations.segments : [],
    flags: Array.isArray(state.annotations?.flags) ? state.annotations.flags : [],
    notes: typeof state.annotations?.notes === 'string' ? state.annotations.notes : '',
  };
  try {
    const response = await fetch(`/api/sessions/${encodeURIComponent(session)}/annotations`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(ann),
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !result.saved) {
      const detail = result.detail;
      throw new Error(
        (typeof detail === 'string' ? detail : JSON.stringify(detail)) ||
          `${response.status} ${response.statusText}`,
      );
    }
    if (!stillCurrent()) return false;
    state.annotations = result.saved;
    datacollectionStore?.update({
      annotations: state.annotations,
      annotationRevision: state.annotationRevision,
    });
    emitEvent('annotations.saved', { session, document: result.saved });
    alert('已保存 annotations.json');
    loadSessions();
    return true;
  } catch (error) {
    if (stillCurrent()) alert('保存失败: ' + error.message);
    return false;
  }
}

async function nextSession() {
  // PyQt5 parity (N): save current (if trimmed) then jump to next pending.
  if (state.trim && state.session) {
    const ok = await saveAnnotations();
    if (!ok) return;
  }
  let queue;
  try {
    queue = await api('/api/review/queue');
  } catch {
    alert('无法读取评审队列');
    return;
  }
  const pending = queue.pending || [];
  const rest = pending.filter((n) => n !== state.session);
  if (!rest.length) {
    alert('没有更多待评审会话 (全部 approved/rejected)');
    return;
  }
  await selectSession(rest[0]);
}

function step(delta) {
  const next = Math.max(0, Math.min(state.nRows - 1, state.row + delta));
  if (next !== state.row) showRow(next);
  return next === state.nRows - 1;
}

// Advance by the session's grid rate so playback follows wall time.
function playTick() {
  const now = performance.now();
  const dt = (now - state.playClock) / 1000;
  state.playClock = now;
  state.playAccum += dt * state.speed * playbackFps;
  const stepN = Math.floor(state.playAccum);
  if (stepN < 1) return;
  state.playAccum -= stepN;
  const preview = state.alignmentPreview;
  if (preview?.session === state.session) {
    const length = preview.endRow - preview.startRow + 1;
    const offset = (((state.row - preview.startRow + stepN) % length) + length) % length;
    showRow(preview.startRow + offset);
    return;
  }
  if (step(stepN)) {
    stopPlay();
    showRow(state.nRows - 1); // ensure the final row is fetched and rendered
  }
}

function stopPlay() {
  if (state.playTimer) {
    clearInterval(state.playTimer);
    state.playTimer = null;
  }
  state.playing = false;
  const b = $('btn-play');
  if (b) {
    b.innerHTML = ICONS.play;
    b.setAttribute('aria-label', '播放');
  }
}

function togglePlay() {
  if (!state.nRows) return;
  if (state.playing) {
    const snapRow = state.row;
    stopPlay();
    // the render loop shows the nearest cached frame; make sure the exact
    // paused row is fetched so the picture settles on it (cache hit = no-op)
    if (state.nRows > 0) ensureRowCached(snapRow);
    return;
  }
  const preview = state.alignmentPreview;
  if (
    preview?.session === state.session &&
    (state.row < preview.startRow || state.row > preview.endRow)
  ) {
    showRow(preview.startRow);
  } else if (!preview && state.row >= state.nRows - 1) {
    showRow(0);
  }
  state.playing = true;
  hidePreloadNotice(state.sessionPreload);
  startRenderLoop();
  ensureRowCached(state.row);
  state.playClock = performance.now();
  state.playAccum = 0;
  $('btn-play').innerHTML = ICONS.pause;
  $('btn-play').setAttribute('aria-label', '暂停');
  state.playTimer = setInterval(playTick, 33);
}

// ---- wire up ----
$('btn-in').onclick = () => setTrim('in');
$('btn-out').onclick = () => setTrim('out');
$('btn-prev').onclick = () => step(-1);
$('btn-next').onclick = () => step(1);
$('btn-play').onclick = togglePlay;
$('btn-save').onclick = saveAnnotations;
$('btn-next-session').onclick = nextSession;
// pipeline
$('btn-pipe').onclick = () => {
  if ($('pipe-dialog').hidden) openPipeDialog();
  else closePipeDialog();
};
$('pipe-close').onclick = closePipeDialog;
$('pipe-dialog').onclick = (e) => {
  if (e.target === $('pipe-dialog')) closePipeDialog();
};
$('btn-verify').onclick = () => startPipeline('verify', '验证对齐');
$('btn-build').onclick = () => startPipeline('build', '构建数据集');
$('btn-video').onclick = () => startPipeline('video', '导出预览视频');
$('btn-meta').onclick = openMetaForm;
// data-root picker
$('btn-root').onclick = openRootPicker;
$('root-close').onclick = closeRootPicker;
$('root-use').onclick = () => switchRoot(state.browseTarget || $('root-path-input').value.trim());
$('root-go').onclick = () => browseTo($('root-path-input').value.trim());
$('root-up').onclick = () => {
  if (state.browse && state.browse.parent) browseTo(state.browse.parent);
};
$('root-reveal').onclick = revealCurrentDir;
$('cache-scan').onclick = scanCache;
$('cache-clean').onclick = cleanCache;
$('trash-scan').onclick = loadTrash;
$('trash-empty').onclick = emptyTrash;
$('root-path-input').onkeydown = (e) => {
  if (e.key === 'Enter') browseTo($('root-path-input').value.trim());
};
$('acq-save').onclick = saveAcqDir;
$('acq-use-root').onclick = () => {
  const p = (state.browse && state.browse.path) || $('root-path-input').value.trim();
  if (p) $('acq-dir-input').value = p;
};
$('root-dialog').onclick = (e) => {
  // click the backdrop closes
  if (e.target === $('root-dialog')) closeRootPicker();
};
// acquisition panel
$('btn-acq').onclick = openAcqDialog;
$('acq-close').onclick = closeAcqDialog;
$('acq-dialog').onclick = (e) => {
  if (e.target === $('acq-dialog')) closeAcqDialog();
};
$('acq-config').onchange = async () => {
  renderAcqCameras();
  resetAcqDevices();
  queueAcqTargetCheck();
  setAcqMsg('');
  await runPreflight();
};
$('acq-name').oninput = () => queueAcqTargetCheck('name');
$('acq-reserve').oninput = () => queueAcqTargetCheck('disk');
$('acq-disk-retry').onclick = () => queueAcqTargetCheck('disk');
$('acq-scan').onclick = () => withAcqAction(scanCameras);
$('acq-preview-all').onclick = previewAllCameras;

$('acq-preflight').onclick = runPreflight;
$('acq-start').onclick = startRecording;
$('acq-stop').onclick = stopRecording;
$('acq-kill').onclick = killRecording;
$('acq-log-btn').onclick = () => {
  const pre = $('acq-log');
  pre.hidden = !pre.hidden;
  if (!pre.hidden) pollAcq();
};
$('meta-save').onclick = saveMeta;
$('meta-cancel').onclick = () => {
  $('meta-form').hidden = true;
};
$('btn-pipe-log').onclick = () => {
  if (!state.pipelineJob) return;
  showPipeLog(state.pipelineJob, true);
};
// fixed-size inline SVG icons (no font-glyph tofu, no layout shift on click)
$('btn-play').innerHTML = ICONS.play;
$('btn-prev').innerHTML = ICONS.prev;
$('btn-next').innerHTML = ICONS.next;
// motion-curve arm selector
document.querySelectorAll('.curve-btn').forEach((b) => {
  b.onclick = () => {
    state.curveArm = b.dataset.arm; // 'all' | '1' | '2' | '3' | '4'
    document.querySelectorAll('.curve-btn').forEach((x) => {
      x.classList.toggle('active', x === b);
    });
    drawMotion();
  };
});
$('slider').oninput = (e) => {
  stopPlay();
  showRow(parseInt(e.target.value, 10));
};
$('slider').onpointermove = (e) => {
  const tooltip = $('timeline-tooltip');
  if (!state.nRows) {
    tooltip.hidden = true;
    return;
  }
  const rect = $('track-content').getBoundingClientRect();
  const fraction = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
  const row = Math.round(fraction * (state.nRows - 1));
  tooltip.textContent = `${fmtTime(row)} · row ${row}`;
  tooltip.style.left = `${e.clientX - $('timeline').getBoundingClientRect().left}px`;
  tooltip.hidden = false;
};
$('slider').onpointerleave = $('slider').onblur = () => {
  $('timeline-tooltip').hidden = true;
};
$('speed').onchange = (e) => {
  state.speed = parseFloat(e.target.value);
};
$('status').onchange = (e) => {
  state.status = e.target.value;
  updateStatusLabel();
};
$('motion').onpointerdown = (e) => {
  if (e.button !== 0 || !state.nRows) return;
  e.preventDefault();
  stopPlay();
  state.motionScrubbing = true;
  state.lastScrubRow = -1;
  $('motion').setPointerCapture(e.pointerId);
  updateMotionPointer(e, true);
};
$('motion').onpointermove = (e) => updateMotionPointer(e, state.motionScrubbing);
$('motion').onpointerup = (e) => {
  state.motionScrubbing = false;
  if ($('motion').hasPointerCapture(e.pointerId)) $('motion').releasePointerCapture(e.pointerId);
  updateMotionPointer(e, false);
};
$('motion').onpointercancel = () => {
  state.motionScrubbing = false;
  state.motionHoverIndex = -1;
  state.motionHoverArm = null;
  hideMotionTooltip();
  scheduleMotionDraw();
};
$('motion').onpointerleave = () => {
  if (state.motionScrubbing) return;
  state.motionHoverIndex = -1;
  state.motionHoverArm = null;
  hideMotionTooltip();
  scheduleMotionDraw();
};
window.addEventListener('resize', () => {
  drawMotion();
  drawTimeRuler();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (!$('acq-dialog').hidden) {
      closeAcqDialog();
      return;
    }
    if (!$('pipe-dialog').hidden) {
      closePipeDialog();
      return;
    }
    if (!$('root-dialog').hidden) {
      closeRootPicker();
      return;
    }
  }
  // modal dialogs own the keyboard while open
  if (!$('root-dialog').hidden || !$('acq-dialog').hidden || !$('pipe-dialog').hidden) return;
  if (e.defaultPrevented || e.target.matches('input, select, textarea, button, [contenteditable]'))
    return;
  const jump = Math.max(1, Math.round(state.speed * 5));
  if (e.key === 'ArrowLeft') step(-1);
  else if (e.key === 'ArrowRight') step(1);
  else if (e.key === 'j' || e.key === 'J') {
    stopPlay();
    step(-jump);
  } else if (e.key === 'l' || e.key === 'L') {
    stopPlay();
    step(jump);
  } else if (e.key === ' ') {
    e.preventDefault();
    togglePlay();
  }
});

// Cross-panel events: workbench/index.js emits these after a rebuild/undo/activate
// or an annotation save, so the main page never keeps pre-correction frames,
// curve, robot status or annotation state.
if (datacollectionEvents) {
  datacollectionEvents.on('alignment.changed', (detail) => {
    if (!detail || detail.session === state.session) {
      refreshAfterAlignment((detail && detail.reason) || 'alignment');
    }
  });
  datacollectionEvents.on('annotations.saved', (detail) => {
    if (!detail || detail.session === state.session) {
      refreshAfterAnnotations(detail && detail.document);
    }
  });
  datacollectionEvents.on('job.changed', onJobChanged);
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) stopRenderLoop();
  else startRenderLoop();
});

loadSettings();
loadSessions();
