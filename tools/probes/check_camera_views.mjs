/* Camera selector / preview sizing regression checks (no browser needed). */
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
  constructor(tag = 'div', id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.classList = { toggle() {} };
  }
  append(...children) {
    for (const child of children) {
      this.children.push(child);
      child.parent = this;
    }
  }
  remove() {
    if (!this.parent) return;
    this.parent.children = this.parent.children.filter((child) => child !== this);
  }
  replaceChildren() {
    this.children = [];
  }
  querySelectorAll(selector) {
    return selector === '[data-extra-camera]'
      ? this.children.filter((child) => child.dataset.extraCamera)
      : [];
  }
  setAttribute(name, value) {
    this[name] = value;
  }
}

const nodes = new Map();
for (const id of ['views', 'camera-options', 'camera-empty']) nodes.set(id, new Node('div', id));
for (let i = 1; i <= 4; i++) {
  const canvas = new Node('canvas', `cam-${i}`);
  canvas.width = i % 2 ? 320 : 640;
  canvas.height = i % 2 ? 240 : 360;
  nodes.set(canvas.id, canvas);
  nodes.get('views').append(canvas);
}
const stored = new Map();
const context = {
  console,
  document: {
    createElement: (tag) => new Node(tag),
    createTextNode: (text) => ({ textContent: text }),
  },
  $: (id) => nodes.get(id),
  state: { session: null, nRows: 0, lastDraw: {}, crit: {} },
  ensureRowCached() {},
};
context.window = context;
context.localStorage = {
  getItem: (key) => stored.get(key) || null,
  setItem: (key, value) => stored.set(key, value),
};
vm.createContext(context);
const constantsEnd = app.indexOf('const PRELOAD_NOTICE_MS');
vm.runInContext(app.slice(app.indexOf('const LEGACY_CAMERAS'), constantsEnd), context);
const helpersEnd = app.indexOf('// Back to the "nothing selected" state');
vm.runInContext(app.slice(app.indexOf('function cameraLabel'), helpersEnd), context);

const info = {
  sdk_capture: true,
  cameras: {
    'endoscope.left': true,
    'endoscope.right': true,
    'wrist.arm_1': true,
    'wrist.arm_3': true,
  },
};
context.configureCameraViews(info);
check(
  'four SDK streams get individual checkboxes',
  nodes.get('camera-options').children.length === 4,
);
check(
  'every fixed canvas has a 1280x720 backing store',
  [1, 2, 3, 4].every((i) => {
    const canvas = nodes.get(`cam-${i}`);
    return canvas.width === 1280 && canvas.height === 720 && !canvas.hidden;
  }),
);
check(
  'four visible canvases use the two-column grid',
  nodes.get('views').dataset.visibleCount === '4',
);

const options = nodes.get('camera-options').children;
options[1].children[0].checked = false;
options[1].children[0].onchange();
check(
  'unchecking hides only the selected camera',
  nodes.get('cam-4').hidden &&
    !nodes.get('cam-2').hidden &&
    !nodes.get('cam-1').hidden &&
    !nodes.get('cam-3').hidden,
);
check(
  'three visible canvases remain in the grid',
  nodes.get('views').dataset.visibleCount === '3' && nodes.get('camera-empty').hidden,
);
check(
  'visibility selection is persisted',
  (stored.get('datacollection.hiddenCameras.v1') || '').includes('endoscope.right'),
);

context.setCameraVisibility('endoscope.left', false);
context.setCameraVisibility('wrist.arm_1', false);
context.setCameraVisibility('wrist.arm_3', false);
check(
  'an empty selection shows a helpful empty state',
  nodes.get('views').dataset.visibleCount === '0' && !nodes.get('camera-empty').hidden,
);

context.setCameraVisibility('endoscope.left', true);
context.setCameraVisibility('wrist.arm_1', true);
context.configureCameraViews({
  sdk_capture: true,
  cameras: {
    'endoscope.left': true,
    'endoscope.right': true,
    'wrist.arm_1': true,
    'wrist.arm_4': true,
  },
});
check(
  'new streams default to visible while previous choices survive',
  nodes.get('cam-4').hidden &&
    context.isCameraVisible('wrist.arm_4') &&
    context.isCameraVisible('wrist.arm_1'),
);

const drawSource = app.match(/function drawPreviewFrame\([\s\S]*?\n\}/)?.[0];
check('aspect-preserving frame renderer found', !!drawSource);
if (drawSource) {
  const calls = [];
  const drawContext = {
    fillRect: (...args) => calls.push(['fill', ...args]),
    drawImage: (...args) => calls.push(['draw', ...args]),
  };
  const draw = vm.runInNewContext(`(${drawSource})`, {});
  const canvas = { width: 1280, height: 720, getContext: () => drawContext };
  draw(canvas, { naturalWidth: 640, naturalHeight: 480 });
  const imageCall = calls.find((call) => call[0] === 'draw');
  check(
    '4:3 sources are fully contained without cropping or distortion',
    imageCall &&
      imageCall[2] === 160 &&
      imageCall[3] === 0 &&
      imageCall[4] === 960 &&
      imageCall[5] === 720,
  );
}

check(
  'frame requests use the common 1280 pixel width',
  app.includes('const maxWidth = PREVIEW_WIDTH;'),
);
check(
  'hidden cameras are excluded from critical fetches and drawing',
  /function ensureRowCached[\s\S]*?if \(!isCameraVisible\(cam\)\) continue;/.test(app) &&
    /function startRenderLoop[\s\S]*?if \(!isCameraVisible\(cam\)\) continue;/.test(app),
);

console.log('RESULT:', ok ? 'PASS' : 'FAIL');
process.exit(ok ? 0 : 1);
