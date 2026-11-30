/* Frontend state/race regression checks (no browser needed).
 *
 * Loads the shipped core modules into a small VM context and exercises the
 * invariants the review asked for:
 *   - request gate drops responses for a superseded session/open;
 *   - draft guard refuses a preview produced for an older offset;
 *   - session store emits a consistent snapshot;
 *   - the job store keeps polling without a dialog and reaches a terminal state;
 * plus structural checks that workbench/app.js actually use them.
 *
 * Usage: node tools/probes/check_frontend_state.mjs
 */
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '..', '..');
const staticDir = resolve(root, 'src/interfaces/web/static');
const read = (name) => readFileSync(resolve(staticDir, name), 'utf8');

let ok = true;
function check(label, cond, extra = '') {
  ok = ok && !!cond;
  console.log(`  [${cond ? 'PASS' : 'FAIL'}] ${label}${extra ? ' — ' + extra : ''}`);
}

// ---------------------------------------------------------------- VM context
const timers = [];
const responses = [];
const context = {
  console,
  Date,
  JSON,
  Map,
  Set,
  Error,
  Promise,
  URLSearchParams,
  setTimeout: (fn) => {
    timers.push(fn);
    return timers.length;
  },
  clearTimeout: () => {},
  fetch: async () => {
    const next = responses.shift();
    if (!next) throw new Error('no stub response');
    return next;
  },
};
context.globalThis = context;
context.window = context;
vm.createContext(context);
for (const file of [
  'core/events.js',
  'core/request-gate.js',
  'core/draft-guard.js',
  'core/session-store.js',
  'core/job-store.js',
]) {
  vm.runInContext(read(file), context, { filename: file });
}

const V = context.datacollection;

// ------------------------------------------------------------------ events
let hits = 0;
const off = V.events.on('x', () => {
  hits += 1;
  throw new Error('boom');
});
V.events.on('x', () => {
  hits += 1;
});
V.events.emit('x');
check('event bus isolates a throwing listener', hits === 2, String(hits));
off();
V.events.emit('x');
check('event unsubscribe works', hits === 3, String(hits));

// ------------------------------------------------------------ request gate
const t1 = V.requests.begin('session');
check('fresh token is current', V.requests.isCurrent(t1));
V.requests.invalidate('session');
check('invalidate makes an old token stale', !V.requests.isCurrent(t1));
const t2 = V.requests.begin('session');
check('new token is current after invalidate', V.requests.isCurrent(t2));
check('scopes are independent', V.requests.isCurrent(V.requests.begin('review')));

// --------------------------------------------------------------- draft guard
const draft = new V.DraftGuard();
const d0 = draft.token();
check('no preview before a request', !draft.canApply());
check('accepts matching draft', draft.accept(d0, { delta: 0 }));
check('preview can be applied while draft is unchanged', draft.canApply());
draft.touch(); // operator types +10 ms
check('edit drops the old preview', !draft.canApply());
check('stale preview is refused', !draft.accept(d0, { delta: 0 }));
draft.accept(draft.token(), { delta: 10 });
check('new preview applies', draft.canApply());

// ------------------------------------------------------------ session store
let change = null;
V.events.on('session.changed', (detail) => {
  change = detail;
});
V.sessionStore.setSession('s1', {
  nRows: 600,
  fps: 30,
  alignmentRevision: 2,
  annotationRevision: 4,
  qualityOk: true,
  stale: { artifacts: ['episodes'] },
});
const snap = V.sessionStore.snapshot();
check(
  'session store keeps identity and revisions',
  snap.session === 's1' &&
    snap.nRows === 600 &&
    snap.alignmentRevision === 2 &&
    snap.annotationRevision === 4,
  JSON.stringify(snap),
);
check(
  'session store emits session.changed',
  !!change && change.reason === 'set' && change.session === 's1',
);
V.sessionStore.clear();
check('session store clears on root/session reset', V.sessionStore.snapshot().session === null);

// ----------------------------------------------------------------- job store
responses.push({
  status: 200,
  ok: true,
  json: async () => ({ id: 'j1', status: 'done', label: '重建对齐', elapsed_s: 1.2, exit_code: 0 }),
});
let jobEvent = null;
V.events.on('job.changed', (payload) => {
  jobEvent = payload;
});
const entry = V.jobs.start(
  { id: 'j1', label: '重建对齐' },
  { session: 's1', kind: 'adjust-apply' },
);
check('job is registered immediately', !!entry && entry.status === 'running');
check('job poll is scheduled even without a dialog', timers.length >= 1);
const poll = timers.shift();
poll();
await new Promise((resolve) => setImmediate(resolve));
const done = V.jobs.get('j1');
check(
  'job reaches terminal state',
  done && done.terminal && done.status === 'done',
  JSON.stringify(done),
);
check(
  'terminal job emits job.changed',
  !!jobEvent && jobEvent.terminal === true && jobEvent.entry.id === 'j1',
);
check('terminal job leaves the active set', V.jobs.active().length === 0);

// ---------------------------------------------------- shipped-source wiring
const app = read('app.js');
const html = read('index.html');
const mainScriptPosition = html.indexOf('src="app.js"');
check(
  'core modules are loaded before app.js',
  mainScriptPosition >= 0 &&
    ['events', 'request-gate', 'draft-guard', 'session-store', 'job-store'].every((module) => {
      const position = html.indexOf(`src="core/${module}.js"`);
      return position >= 0 && position < mainScriptPosition;
    }),
);
check('main page listens for alignment.changed', app.includes("'alignment.changed'"));
check('main page has a single refresh path', app.includes('function refreshAfterAlignment'));
check(
  'session loads carry a request token',
  /begin\('session'\)/.test(app) && app.includes('stillCurrent()'),
);
check('row status is session-scoped', app.includes('fetchRowStatus(row, name)'));
const selectSessionSource = app.match(/async function selectSession\([\s\S]*?\n\}/)?.[0] || '';
const showRowSource = app.match(/function showRow\([\s\S]*?\n\}/)?.[0] || '';
check(
  'session preload starts before loading the motion graph and only once per selection',
  selectSessionSource.includes('startSessionPreload(name, selectedAt)') &&
    selectSessionSource.indexOf('startSessionPreload') <
      selectSessionSource.indexOf('await loadMotion') &&
    !/Preload/.test(showRowSource),
);
check(
  'whole-session progress is overlaid on the camera views without changing layout',
  /<section id="views">[\s\S]*?id="preload-bar"[\s\S]*?<\/section>/.test(html) &&
    /#preload-bar\s*\{\s*position:\s*absolute/.test(read('style.css')),
);

const preloadHelpers = ['startSessionPreload', 'showPreloadProgress', 'hidePreloadNotice'];
const preloadSource = preloadHelpers
  .map((name) => app.match(new RegExp(`(?:async )?function ${name}\\([\\s\\S]*?\\n\\}`))?.[0])
  .join('\n');
const preloadConstant = app.match(/^const PRELOAD_NOTICE_MS = \d+;/m)?.[0];
if (!preloadConstant) throw new Error('PRELOAD_NOTICE_MS declaration missing from app.js');
const preloadState = { sessionPreload: null, playing: false };
const preloadNodes = new Map();
const preloadTimers = new Map();
const preloadRequests = [];
let resolvePreload;
let nextTimerId = 0;
const preloadNode = (id) => {
  if (!preloadNodes.has(id))
    preloadNodes.set(id, {
      style: {},
      classList: { toggle() {} },
      attributes: {},
      setAttribute(name, value) {
        this.attributes[name] = String(value);
      },
    });
  return preloadNodes.get(id);
};
const preloadContext = vm.createContext({
  AbortController,
  state: preloadState,
  performance: { now: () => 100 },
  $: preloadNode,
  setTimeout(fn, ms) {
    preloadTimers.set(++nextTimerId, { fn, ms });
    return nextTimerId;
  },
  clearTimeout(timer) {
    preloadTimers.delete(timer);
  },
  fetch(url, options) {
    preloadRequests.push({ url, options });
    return new Promise((resolve) => {
      resolvePreload = resolve;
    });
  },
});
vm.runInContext(preloadConstant + '\n' + preloadSource, preloadContext);
const pendingPreload = preloadContext.startSessionPreload('session');
const initialPreload = preloadState.sessionPreload;
check(
  'selection immediately requests the entire session and limits the notice to 5 seconds',
  preloadRequests[0].url === '/api/sessions/session/preload' &&
    preloadRequests[0].options.method === 'POST' &&
    !preloadRequests[0].options.signal &&
    preloadTimers.get(initialPreload.timer).ms <= 5000 &&
    preloadNode('preload-bar').hidden === false,
);
preloadTimers.get(initialPreload.timer).fn();
resolvePreload({ ok: true, json: async () => ({ status: 'running', current: 80, total: 200 }) });
await pendingPreload;
check(
  'hiding the notice leaves the server job running without further polling',
  preloadNode('preload-bar').hidden && preloadRequests.length === 1,
);
const playingPreload = preloadContext.startSessionPreload('session');
check(
  'starting playback can hide the current notice without reissuing preload',
  preloadNode('preload-bar').hidden === false &&
    /function togglePlay\(\)[\s\S]*?hidePreloadNotice\(state.sessionPreload\)/.test(app),
);
preloadContext.hidePreloadNotice(preloadState.sessionPreload);
resolvePreload({ ok: true, json: async () => ({ status: 'running' }) });
await playingPreload;
check(
  'the progress notice stays hidden after an in-flight response during playback',
  preloadNode('preload-bar').hidden && preloadRequests.length === 2,
);

check(
  'camera labels have one canonical declaration',
  (app.match(/function cameraLabel\(/g) || []).length === 1 &&
    app.includes('return CAMERA_LABELS[camera] || camera;'),
);
const renderSource = ['drawPreviewFrame', 'startRenderLoop', 'stopRenderLoop']
  .map((name) => app.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n\\}`))?.[0])
  .join('\n');
const renderFrames = new Map();
let renderFrameId = 0;
const renderImage = {
  complete: false,
  naturalWidth: 0,
  naturalHeight: 0,
  listeners: [],
  addEventListener(type, handler) {
    this.listeners.push({ type, handler });
  },
};
const renderState = {
  session: null,
  nRows: 10,
  row: 0,
  playing: false,
  rafId: null,
  lastDraw: {},
  alignmentPreview: null,
};
let renderDraws = 0;
const renderContext = vm.createContext({
  CAMERAS: ['camera'],
  CAMERA_SLOTS: { camera: 1 },
  PLAYBACK_BUFFER: 60,
  state: renderState,
  document: { hidden: false },
  frameCache: () => new Map([[0, renderImage]]),
  isCameraVisible: () => true,
  $: () => ({
    width: 1280,
    height: 720,
    getContext: () => ({
      fillRect() {},
      drawImage() {
        renderDraws += 1;
      },
    }),
  }),
  requestAnimationFrame(fn) {
    renderFrames.set(++renderFrameId, fn);
    return renderFrameId;
  },
  cancelAnimationFrame(id) {
    renderFrames.delete(id);
  },
});
vm.runInContext(renderSource, renderContext);
const runRenderFrame = () => {
  const next = renderFrames.entries().next().value;
  if (!next) return;
  renderFrames.delete(next[0]);
  next[1]();
};
renderContext.startRenderLoop();
runRenderFrame();
check(
  'render loop does not run continuously without a session',
  renderFrames.size === 0 && renderState.rafId === null,
);
renderState.session = 'session';
renderContext.startRenderLoop();
runRenderFrame();
renderContext.startRenderLoop();
runRenderFrame();
check(
  'an unfinished image registers only one load callback',
  renderImage.listeners.length === 1 && renderFrames.size === 0,
);
renderImage.complete = true;
renderImage.naturalWidth = 640;
renderImage.naturalHeight = 480;
renderImage.listeners[0].handler();
runRenderFrame();
check(
  'image load wakes the renderer once and idle rendering stops',
  renderDraws === 1 && renderFrames.size === 0,
);
renderState.playing = true;
renderContext.startRenderLoop();
runRenderFrame();
check(
  'playback keeps exactly one render frame scheduled',
  renderFrames.size === 1 && renderState.rafId !== null,
);
renderContext.stopRenderLoop();
check(
  'stopping the renderer cancels the outstanding animation frame',
  renderFrames.size === 0 && renderState.rafId === null,
);
check(
  'row changes, playback and network arrivals explicitly wake the renderer',
  /function showRow\([\s\S]*?startRenderLoop\(\);/.test(app) &&
    /function togglePlay\([\s\S]*?startRenderLoop\(\);/.test(app) &&
    /cache\.set\(row, im\);\s*startRenderLoop\(\);/.test(app) &&
    !/loadSessions\(\);\s*startRenderLoop\(\);/.test(app),
);
check(
  'timeline labels are clamped at the right edge',
  app.includes("align: 'right'") && app.includes('canvasWidth - 2'),
);
check(
  'motion chart renders source joint angles instead of dpos',
  app.includes('state.motionJoints = m.joints || {}') &&
    app.includes('关节角度 (°)') &&
    !app.includes('arm1 dpos'),
);
check(
  'joint chart uses compact single-arm and all-arm panels',
  html.includes('id="motion" width="960" height="200"') &&
    html.includes('curve-btn active" data-arm="1"') &&
    app.includes('const panelHeight = compact ? 120 : 200') &&
    app.includes("ctx.font = '11px"),
);
check(
  'joint chart supports scaled hover, click and drag scrubbing',
  app.includes('function motionEventPoint(event)') &&
    app.includes('getBoundingClientRect()') &&
    app.includes("$('motion').onpointerdown") &&
    app.includes('setPointerCapture(e.pointerId)') &&
    app.includes('updateMotionPointer(e, true)'),
);
check(
  'video track has clip, segments, trim, playhead and live updates',
  html.includes('id="track-clip"') &&
    html.includes('id="track-segments"') &&
    html.includes('id="trim-region"') &&
    html.includes('id="playhead"') &&
    /function showRow\([\s\S]*?renderTimelineTrack\(\);/.test(app),
);
const armStatusCss = read('style.css');
check(
  'arm status uses two columns with labels above values',
  app.includes('<div class="arm-field"><span class="k">') &&
    /#arm-status\s*\{[^}]*grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)/.test(
      armStatusCss,
    ) &&
    /#arm-status \.arm-field\s*\{[^}]*flex-direction:\s*column/.test(armStatusCss),
);
check(
  'workbench shares the compact application typography',
  /#dataset-workbench\s*\{[^}]*font-size:\s*12px/.test(armStatusCss) &&
    /#dataset-workbench :is\(button, input, select, textarea\)\s*\{[^}]*font:\s*inherit/.test(
      armStatusCss,
    ),
);
const workbenchSource = read('workbench/index.js');
check(
  'offset description has a fixed width and cannot push adjustment buttons sideways',
  workbenchSource.includes(
    "current.offsetText = el('span', undefined, 'workbench-offset-status')",
  ) &&
    workbenchSource.includes('current.offsetText.title = text') &&
    /\.workbench-offset-status\s*\{[^}]*flex:\s*0 0 22rem/.test(armStatusCss) &&
    /\.workbench-offset-status\s*\{[^}]*text-overflow:\s*ellipsis/.test(armStatusCss),
);

const motionPointFn = app.match(/function motionEventPoint\([\s\S]*?\n\}/);
check('motionEventPoint helper found', !!motionPointFn);
if (motionPointFn) {
  const motionContext = {
    state: {
      motionRows: [0, 30, 60],
      motionLayout: [{ arm: 'arm1', plot: { left: 60, right: 948, top: 59, bottom: 219 } }],
    },
    $: () => ({
      width: 960,
      height: 234,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 480, height: 117 }),
    }),
  };
  vm.createContext(motionContext);
  vm.runInContext(motionPointFn[0], motionContext);
  const point = motionContext.motionEventPoint({ clientX: 252, clientY: 60 });
  check(
    'motion hover maps CSS-scaled coordinates to the correct sampled row',
    point && point.index === 1 && point.row === 30,
    JSON.stringify(point),
  );
}

const timelineRangeFn = app.match(/function timelineRangeRows\([\s\S]*?\n\}/);
check('timelineRangeRows helper found', !!timelineRangeFn);
if (timelineRangeFn) {
  const rangeContext = { state: { nRows: 601, gridStepNs: 33333333 } };
  vm.createContext(rangeContext);
  vm.runInContext(timelineRangeFn[0], rangeContext);
  const legacy = rangeContext.timelineRangeRows({ start_row: 30, end_row: 60 });
  const nanoseconds = rangeContext.timelineRangeRows({ start_ns: 1000000000, end_ns: 2000000000 });
  check(
    'timeline renders legacy rows and converts nanoseconds without mixing units',
    legacy.start === 30 && legacy.end === 60 && nanoseconds.start === 30 && nanoseconds.end === 60,
    JSON.stringify({ legacy, nanoseconds }),
  );
}

// The reported 602-row session: duration 20.07 s, last tick "0:20" at the
// right edge must be right-aligned inside the 960 px canvas.
const placementFn = app.match(/function rulerLabelPlacement\([\s\S]*?\n\}/);
check('rulerLabelPlacement helper found', !!placementFn);
if (placementFn) {
  const placement = vm.runInNewContext('(' + placementFn[0] + ')', {});
  const x = 2 + (20 / (602 / 30)) * (960 - 4);
  const last = placement(x, 20, 960);
  check(
    '602-row end label stays inside the canvas',
    last.align === 'right' && last.x <= 960 && last.x - 20 >= 0,
    JSON.stringify(last),
  );
  const first = placement(2, 20, 960);
  check('first tick label is left-aligned', first.align === 'left');
}
// Exercise the acquisition controls and network decisions using the shipped functions.
const elements = new Map();
const element = (id) => {
  if (!elements.has(id)) elements.set(id, { querySelectorAll: () => [] });
  return elements.get(id);
};
Object.assign(element('acq-reserve'), { validity: { valid: true }, valueAsNumber: 2 });
element('acq-config').value = 'default';
element('acq-name').value = 'test_auto';
element('acq-log').hidden = true;
const hardware = [{ id: 'robot', status: 'fail' }];
const captureState = {
  acqConfigs: [{ path: 'default', exists: true, cameras: [], base_dir: 'sessions' }],
  acqHardware: hardware,
  acqNameCheck: { id: 'name', status: 'ok' },
  acqTargetRequest: 0,
  acqPollRequest: 0,
};
const captureRequests = [];
const captureMessages = [];
let stopResponse;
let recordingStatus;
let sessionRefreshes = 0;
let pendingTarget;
const captureContext = vm.createContext({
  $: element,
  state: captureState,
  clearTimeout() {},
  setTimeout(fn) {
    pendingTarget = fn;
  },
  setAcqMsg(text, kind) {
    captureMessages.push({ text, kind });
  },
  syncAcqLivePreview() {},
  renderAcqChecks() {},
  loadSessions() {
    sessionRefreshes += 1;
  },
  loadAcqConfigs() {},
  async acqJson(url, options) {
    captureRequests.push([url, options?.body ? JSON.parse(options.body) : null]);
    if (url.endsWith('/start')) {
      throw Object.assign(new Error('failed'), {
        body: { preflight: { checks: hardware, disk: { ok: true } } },
      });
    }
    if (url.endsWith('/stop')) return stopResponse;
    if (url.endsWith('/status')) return recordingStatus;
    return { checks: [], disk: { ok: true, available_minutes: 8 } };
  },
});
for (const [start, end] of [
  ['function currentAcqConfig', 'function renderAcqCameras'],
  ['function applyAcqPreflight', 'async function killRecording'],
  ['function acqRunning', 'async function revealCurrentDir'],
]) {
  const first = app.indexOf(start);
  const last = app.indexOf(end, first + start.length);
  if (first < 0 || last <= first)
    throw new Error(`Missing app.js extraction bounds: ${start} / ${end}`);
  vm.runInContext(app.slice(first, last), captureContext);
}
captureContext.queueAcqTargetCheck('disk');
await pendingTarget();
check(
  'duration change only requests the disk check and preserves device failure',
  captureRequests.length === 1 &&
    captureRequests[0][1].target === 'disk' &&
    captureRequests[0][1].check_cameras === false &&
    captureRequests[0][1].check_robot === false &&
    captureState.acqHardware === hardware &&
    element('acq-start').disabled,
);
await captureContext.startRecording();
check('known device failure prevents a start request', captureRequests.length === 1);
captureState.acqHardware = [];
captureContext.updateAcqControls();
await captureContext.startRecording();
check(
  'first start uses the server gate and blocks further starts on failure',
  captureRequests.length === 2 &&
    captureRequests[1][0].endsWith('/start') &&
    captureRequests[1][1].reserve_minutes === 2 &&
    element('acq-start').disabled &&
    !element('acq-preflight').hidden,
);

check(
  'configuration table removes duplicate per-stream previews',
  app.includes("['视频流', '机械臂', '设备', '分辨率/FPS']") && !app.includes('dataset.acqPreview'),
);
const openAcqFn = app.match(/async function openAcqDialog\([\s\S]*?\n\}/);
check(
  'opening acquisition automatically runs the full preflight only while idle',
  !!openAcqFn && openAcqFn[0].includes('if (!acqRunning()) await runPreflight()'),
);
check(
  'changing acquisition configuration also reruns the full preflight',
  /\$acq-config[^\n]*[\s\S]*?onchange = async[\s\S]*?await runPreflight\(\);/.test(app) ||
    /\$\('acq-config'\)\.onchange = async[\s\S]*?await runPreflight\(\);/.test(app),
);
captureRequests.length = 0;
captureState.acqHardware = [];
captureState.acqStatus = { state: 'idle', recording: false };
await captureContext.runPreflight();
const fullPreflight = captureRequests[0]?.[1];
check(
  'automatic preflight keeps camera, ADS, disk and name checks enabled',
  captureRequests.length === 1 &&
    captureRequests[0][0].endsWith('/preflight') &&
    fullPreflight.check_cameras === undefined &&
    fullPreflight.check_robot === undefined &&
    fullPreflight.target === undefined &&
    fullPreflight.reserve_minutes === 2,
);

recordingStatus = { state: 'recording', recording: true, elapsed_s: 9, bytes_written: 500 };
await captureContext.pollAcq();
check(
  'live recording replaces the transient waiting-for-start message',
  captureMessages.at(-1).kind === 'ok' &&
    captureMessages.at(-1).text.includes('正在录制') &&
    !captureMessages.at(-1).text.includes('等待录制开始'),
);
captureContext.setAcqState(recordingStatus);
let finishStop;
stopResponse = new Promise((resolve) => {
  finishStop = resolve;
});
const stop = captureContext.stopRecording();
await captureContext.stopRecording();
await captureContext.pollAcq();
check(
  'stop sends one request without a browser prompt and remains disabled while saving',
  captureRequests.filter(([url]) => url.endsWith('/stop')).length === 1 &&
    element('acq-state').textContent === '正在保存' &&
    element('acq-stop').textContent === '正在保存…' &&
    element('acq-stop').disabled &&
    element('acq-start').disabled,
);
recordingStatus = {
  state: 'idle',
  recording: false,
  last_run: {
    state: 'done',
    exit_code: 0,
    session: 'test_auto',
    bytes_written: 500,
    mb_written: 0.01,
  },
};
finishStop({ state: 'done' });
await stop;
await captureContext.pollAcq();
check(
  'saved feedback and list refresh happen once after confirmed normal exit',
  sessionRefreshes === 1 &&
    captureMessages.at(-1).kind === 'ok' &&
    captureMessages.at(-1).text.includes('已保存 test_auto') &&
    element('acq-stop').disabled &&
    element('acq-stop').textContent === '停止并保存',
);

recordingStatus = { state: 'recording', recording: true };
captureContext.setAcqState(recordingStatus);
stopResponse = { error: 'stop flag unavailable' };
await captureContext.stopRecording();
check(
  'failed stop is reported and recording can be stopped again',
  captureMessages.at(-1).kind === 'err' &&
    captureMessages.at(-1).text.includes('stop flag unavailable') &&
    !element('acq-stop').disabled,
);

recordingStatus = { state: 'stopping', recording: false };
stopResponse = { still_running: true, waited_s: 90 };
await captureContext.stopRecording();
check(
  'server still flushing keeps the saving state',
  element('acq-state').textContent === '正在保存' &&
    element('acq-stop').disabled &&
    captureMessages.at(-1).text.includes('仍在保存'),
);
recordingStatus = {
  state: 'idle',
  recording: false,
  last_run: {
    state: 'error',
    exit_code: 1,
    error: 'worker crashed',
  },
};
await captureContext.pollAcq();
check(
  'abnormal exit never looks like a successful save',
  captureMessages.at(-1).kind === 'err' && captureMessages.at(-1).text.includes('worker crashed'),
);
check(
  'pipeline jobs retain the session captured before the first await',
  app.includes('const session = state.session;') &&
    app.includes('/api/sessions/${session}/pipeline/${kind}') &&
    /datacollectionJobs\.start\(job, \{\s*label, session, kind\s*\}\)/.test(app) &&
    app.includes('pollPipeline(job.id, session)'),
);
check(
  'a late pipeline response cannot replace the current session job',
  /if \(state\.session === session\) \{\s*state\.pipelineJob = job\.id;/.test(app),
);
check(
  'pipeline adoption does not reread a newly selected session',
  app.includes('function pollPipeline(jobId, session = state.session)') &&
    /datacollectionJobs\.adopt\(jobId, \{\s*label: '流水线', session\s*\}\)/.test(app),
);

const workbench = read('workbench/index.js');
check(
  'camera-stage drafts always target the linked wrist group',
  workbench.includes("scope: cameraStage ? 'wrist_group' : 'camera_group'"),
);
check(
  'camera stage removes the single-wrist picker and shows both wrist ids',
  workbench.includes('同时调整两台腕部相机') &&
    workbench.includes('双腕相机（') &&
    workbench.includes('双腕保持相同偏移，双目保持锁定') &&
    !workbench.includes('分别调整腕部相机') &&
    !workbench.includes('放弃当前偏移草稿并切换视频流') &&
    !workbench.includes("label('调整腕部相机'"),
);
check(
  'applying a camera adjustment confirms that both wrists are changed',
  workbench.includes('同时应用到两台腕部相机'),
);
check(
  'alignment uses numeric/frame controls instead of pointer dragging',
  workbench.includes("step: '0.001'") &&
    workbench.includes("+ ' 帧'") &&
    !workbench.includes('onpointerdown') &&
    !workbench.includes('workbench-align-tracks'),
);
check(
  'alignment preview stays applicable while the main player advances',
  !workbench.includes('previewRow') &&
    workbench.includes('app.setAlignmentPreview(previewPlan') &&
    app.includes('function setAlignmentPreview(plan)') &&
    app.includes('preview.endRow - preview.startRow + 1'),
);
check(
  'temporary preview frames use an isolated cache and batch endpoint',
  app.includes('state.previewFrameCache') &&
    app.includes('/alignment/preview/batch-bin') &&
    app.includes('plan !== state.alignmentPreview'),
);
check(
  'alignment and quality review do not ask for a reviewer name',
  !workbench.includes('reviewerInput') &&
    !workbench.includes('请填写验收人') &&
    !workbench.includes('reviewer: reviewer('),
);
const offsetHelpers = workbench.match(
  /  function normaliseOffset\([\s\S]*?\n  \}\n\n  function formatOffset\([\s\S]*?\n  \}/,
);
check('offset normalization helpers found', !!offsetHelpers);
if (offsetHelpers) {
  const offsetContext = vm.createContext({});
  vm.runInContext(offsetHelpers[0], offsetContext);
  let delta = 0;
  for (let i = 0; i < 2; i += 1) delta = offsetContext.normaliseOffset(delta - 1e3 / 30);
  check(
    'frame offsets never expose floating-point tails',
    delta === -66.666 &&
      offsetContext.formatOffset(delta) === '-66.666' &&
      offsetContext.formatOffset(offsetContext.normaliseOffset(-2e3 / 30)) === '-66.667' &&
      offsetContext.formatOffset(offsetContext.normaliseOffset(1)) === '1' &&
      workbench.includes('current.offsetInput.value = formatOffset(current.delta)'),
  );
}
const requestFn = workbench.match(/  async function request\([\s\S]*?\n  \}/);
check('workbench request helper found', !!requestFn);
if (requestFn) {
  let httpResponse;
  const requestContext = vm.createContext({
    fetch: async () => httpResponse,
  });
  vm.runInContext(
    'const root = current => "/api/v1/sessions/" + current.session;\n' + requestFn[0],
    requestContext,
  );
  const current = { session: 'test' };
  httpResponse = { ok: false, status: 500, text: async () => 'Internal Server Error' };
  let plainError;
  try {
    await requestContext.request(current, '/workbench/alignment/auto', {});
  } catch (error) {
    plainError = error.message;
  }
  check(
    'plain-text server failures retain HTTP status and response body',
    plainError === '请求失败（HTTP 500）：Internal Server Error',
    plainError,
  );
  httpResponse = {
    ok: false,
    status: 409,
    text: async () => '{"detail":"请先切换至自动对齐版本"}',
  };
  let jsonError;
  try {
    await requestContext.request(current, '/workbench/alignment/auto', {});
  } catch (error) {
    jsonError = error.message;
  }
  check(
    'JSON API failures keep their actionable detail',
    jsonError === '请求失败（HTTP 409）：请先切换至自动对齐版本',
    jsonError,
  );
  httpResponse = { ok: true, status: 202, text: async () => '{"id":"job-1"}' };
  const accepted = await requestContext.request(current, '/workbench/alignment/auto', {});
  check('successful JSON responses are still decoded', accepted.id === 'job-1');
  httpResponse = { ok: true, status: 200, text: async () => 'not JSON' };
  let invalidSuccess;
  try {
    await requestContext.request(current, '/workbench/jobs');
  } catch (error) {
    invalidSuccess = error.message;
  }
  check(
    'invalid successful responses report a protocol error',
    invalidSuccess === '服务器返回了无效的 JSON 响应',
    invalidSuccess,
  );
}
const fragments = read('workbench/fragments.js');
check(
  'fragment editor selects an English controlled vocabulary before Task',
  fragments.includes("label('词表', vocabulary)") &&
    fragments.includes('this.api.changeVocabulary(id)') &&
    fragments.includes('task.label_en || task.label_zh || task.id') &&
    workbench.includes('vocabulary_id: editor.vocabulary.vocabulary_id'),
);

console.log('RESULT:', ok ? 'PASS' : 'FAIL');
process.exit(ok ? 0 : 1);
