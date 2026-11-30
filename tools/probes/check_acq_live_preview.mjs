/* Acquisition preview policy tests; no browser or camera required. */
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '..', '..');
const app = readFileSync(resolve(root, 'src/interfaces/web/static/app.js'), 'utf8');
let ok = true;
function check(label, condition) {
  ok = ok && !!condition;
  console.log(`  [${condition ? 'PASS' : 'FAIL'}] ${label}`);
}

class Node {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.className = '';
    this.textContent = '';
    this.hidden = false;
  }
  replaceChildren(...nodes) {
    this.children = [...nodes];
  }
}

const grid = new Node();
const dialog = new Node();
grid.hidden = true;
dialog.hidden = false;
const timers = new Map();
const requests = [];
const state = {
  acqStatus: { state: 'recording', recording: true, session: 'session-one' },
  acqLiveTimer: 17,
  acqLiveRequest: 0,
  acqLiveInFlight: true,
  acqLiveSignature: 'session-one|four-cameras',
};
timers.set(17, () => {});
const context = vm.createContext({
  console,
  state,
  $: (id) => (id === 'acq-preview-grid' ? grid : dialog),
  acqRunning: () =>
    ['starting', 'recording', 'stopping'].includes(state.acqStatus?.state) ||
    !!state.acqStatus?.recording,
  clearTimeout(id) {
    timers.delete(id);
  },
  fetch(url) {
    requests.push(url);
  },
});
const start = app.indexOf('function stopAcqLivePreview');
const end = app.indexOf('async function previewAllCameras');
vm.runInContext(app.slice(start, end), context, { filename: 'app.js acquisition preview' });
const closeSource = app.match(/function closeAcqDialog\(\) \{[\s\S]*?\n\}/)?.[0];
vm.runInContext(closeSource, context, { filename: 'app.js close acquisition' });

grid.replaceChildren(new Node('figure'));
grid.hidden = false;
context.syncAcqLivePreview();
check(
  'recording clears and hides every live camera card',
  grid.hidden && grid.children.length === 0,
);
check(
  'recording cancels pending preview work without scheduling another poll',
  timers.size === 0 &&
    state.acqLiveTimer === null &&
    !state.acqLiveInFlight &&
    state.acqLiveSignature === '',
);
context.syncAcqLivePreview();
check(
  'repeated recording status polls never request live-preview frames',
  requests.length === 0 && timers.size === 0,
);

state.acqStatus = { state: 'idle', recording: false };
const staticCard = new Node('figure');
staticCard.textContent = 'pre-recording SDK preview';
grid.replaceChildren(staticCard);
grid.hidden = false;
context.syncAcqLivePreview();
check(
  'idle status polls preserve the on-demand pre-recording camera preview',
  !grid.hidden &&
    grid.children.length === 1 &&
    grid.children[0] === staticCard &&
    state.acqLiveTimer === null,
);

state.acqStatus = { state: 'recording', recording: true, session: 'session-two' };
context.closeAcqDialog();
check(
  'closing the acquisition dialog still clears all preview state',
  dialog.hidden && timers.size === 0 && grid.hidden && grid.children.length === 0,
);
check(
  'setAcqState and closeAcqDialog both enforce the no-live-preview policy',
  /function setAcqState\([\s\S]*?syncAcqLivePreview\(\);/.test(app) &&
    closeSource.includes('stopAcqLivePreview()'),
);
check(
  'the recording preview polling implementation and endpoint are removed',
  !app.slice(start, end).includes('/api/acquisition/live-preview') &&
    !app.includes('function pollAcqLivePreview') &&
    !app.includes('function updateAcqLiveFrame'),
);
const staticPreview = app.match(/async function previewCamera\([\s\S]*?\n\}/)?.[0] || '';
check(
  'the original pre-recording SDK preview remains available',
  staticPreview.includes('/api/acquisition/cameras/preview'),
);

console.log('RESULT:', ok ? 'PASS' : 'FAIL');
process.exit(ok ? 0 : 1);
