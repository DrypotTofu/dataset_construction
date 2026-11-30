/* PR-style fragment track interaction and magnetic snapping checks. */
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '..', '..');
const source = readFileSync(
  resolve(root, 'src/interfaces/web/static/workbench/fragments.js'),
  'utf8',
);
const context = { console, structuredClone, crypto: globalThis.crypto };
context.window = context;
context.datacollection = {};
vm.createContext(context);
vm.runInContext(source, context, { filename: 'workbench/fragments.js' });

let ok = true;
function check(label, condition, detail = '') {
  ok = ok && !!condition;
  console.log(`  [${condition ? 'PASS' : 'FAIL'}] ${label}${detail ? ' — ' + detail : ''}`);
}

const bounds = Array.from({ length: 101 }, (_, i) => String(i * 1_000_000_000));
const payload = {
  document: {
    task: { task_id: 'suturing', instruction_id: 'complete_task', instruction: 'Suture.' },
    trim: { start_ns: bounds[10], end_ns: bounds[90] },
    kept_ranges: [],
    excluded_ranges: [],
    exclusion_reasons: {},
    segments: [
      {
        segment_id: 'one',
        subtask_id: 'position',
        instruction_id: 'default',
        instruction: 'Position.',
        start_ns: bounds[20],
        end_ns: bounds[30],
      },
    ],
  },
  base_revision: 0,
  vocabulary: {
    vocabulary_id: 'surgical_basic',
    version: '1',
    sha256: 'abc',
    tasks: [
      {
        id: 'suturing',
        label_en: 'Suturing',
        instructions: [{ id: 'complete_task', text: 'Suture.' }],
        subtasks: [
          {
            id: 'position',
            label_en: 'Position',
            instructions: [{ id: 'default', text: 'Position.' }],
          },
        ],
      },
    ],
  },
  catalog: { vocabularies: [], rejected: [] },
  suggestions: [],
  spec: { chunk_steps: 2, fps: 30, min_duration_ns: 0 },
  boundaries: bounds,
  legacy_available: false,
};
const api = {
  row: () => 50,
  time: (row) => `${row}.000 s`,
  render() {},
  seek() {},
  message() {},
  el: () => ({ style: {} }),
};
const editor = new context.datacollection.FragmentEditor(payload, api);
editor.lanes = { querySelectorAll: () => [] };
const line = { getBoundingClientRect: () => ({ left: 100, width: 1000 }) };
const moveLine = { getBoundingClientRect: () => ({ left: 100, width: 500 }) };

check(
  'nearby frame snaps to an existing segment edge',
  editor.snapRow(line, { clientX: 405, altKey: false }, 31, 'exclude') === 30,
);
check(
  'outside the 8 px magnetic radius remains on the pointer frame',
  editor.snapRow(line, { clientX: 650, altKey: false }, 55, 'exclude') === 55,
);
check(
  'Alt temporarily bypasses magnetic snapping',
  editor.snapRow(line, { clientX: 405, altKey: true }, 31, 'exclude') === 31,
);
check(
  'the playhead is a magnetic target',
  editor.snapRow(line, { clientX: 604, altKey: false }, 50, 'exclude') === 50,
);
check(
  'moving a clip snaps its nearest edge and preserves duration',
  JSON.stringify(editor.snapMove(moveLine, { altKey: false }, 49, 54, 'exclude')) === '[50,55]',
);
check(
  'Alt also preserves an unsnapped whole-clip move',
  JSON.stringify(editor.snapMove(line, { altKey: true }, 49, 54, 'exclude')) === '[49,54]',
);
check(
  'editing a clip does not snap to its own edges',
  !editor.snapTargets('segment', 0).has(20) && !editor.snapTargets('segment', 0).has(30),
);
check(
  'new clips can still use every existing segment edge',
  editor.snapTargets('segment', -1).has(20) && editor.snapTargets('segment', -1).has(30),
);
check(
  'pointer conversion clamps to the reference grid',
  editor.pointerRow(line, { clientX: -100 }) === 0 &&
    editor.pointerRow(line, { clientX: 2000 }) === 100,
);

let guides = 0;
const guideLines = [
  {
    append() {
      guides += 1;
    },
  },
  {
    append() {
      guides += 1;
    },
  },
];
editor.lanes = {
  querySelectorAll: (selector) => (selector === '.workbench-line' ? guideLines : []),
};
editor.snapStatus = { textContent: '' };
editor.showSnap(50);
check(
  'snapping paints a guide on every track and announces the target',
  guides === 2 && editor.snapStatus.textContent.includes('已吸附'),
  String(guides),
);

check(
  'editable tracks create directly without a separate add-tool state',
  source.includes("line.classList.add('editable')") && !source.includes('this.tool'),
);
check('playhead is mirrored across all tracks', source.includes('this.playheads ='));
check(
  'automatic snapping can be disabled and Alt is documented',
  source.includes("label('自动吸附', snap)") && source.includes('Alt'),
);

function element(text) {
  return {
    text,
    children: [],
    style: {},
    classList: { add() {} },
    setAttribute() {},
    append(...items) {
      this.children.push(...items);
    },
    querySelectorAll: () => [],
  };
}
const renderApi = {
  ...api,
  el: (_tag, text) => element(text),
  label: (text, node) => ({ ...element(text), children: [node] }),
  button: (text, onclick) => ({ ...element(text), onclick }),
  select: () => element(),
  actions: (...children) => ({ ...element(), children }),
};
function contains(node, text) {
  return node.text === text || node.children.some((child) => contains(child, text));
}
const cleaningPanel = element();
const cleaningEditor = new context.datacollection.FragmentEditor(
  {
    ...structuredClone(payload),
    mode: 'clean',
    vocabulary: undefined,
  },
  renderApi,
);
const streams = ['endoscope.left', 'endoscope.right', 'wrist.arm_1', 'wrist.arm_3'].map((id) => ({
  id,
}));
cleaningEditor.render(cleaningPanel, streams);
check(
  'video cleaning offers timeline trim and its own save, without annotation fields',
  contains(cleaningPanel, '任务起点 = 播放头') &&
    contains(cleaningPanel, '保存清洗') &&
    !contains(cleaningPanel, 'Task') &&
    !contains(cleaningPanel, '在播放头添加关键事件'),
);
check(
  'video cleaning omits the five read-only camera and robot tracks',
  !contains(cleaningPanel, '锁定') &&
    !contains(cleaningPanel, '机器人参考') &&
    streams.every((stream) => !contains(cleaningPanel, stream.id)) &&
    contains(cleaningPanel, '参考时间') &&
    contains(cleaningPanel, '任务范围') &&
    contains(cleaningPanel, 'Episode 1') &&
    contains(cleaningPanel, '排除区间'),
);

const annotationPanel = element();
const annotationEditor = new context.datacollection.FragmentEditor(
  structuredClone(payload),
  renderApi,
);
annotationEditor.render(annotationPanel, []);
check(
  'annotation offers task, metadata, and events without active trim controls',
  contains(annotationPanel, 'Task') &&
    contains(annotationPanel, '初始状态') &&
    contains(annotationPanel, '在播放头添加关键事件') &&
    contains(annotationPanel, '保存标注') &&
    !contains(annotationPanel, '任务起点 = 播放头'),
);

console.log('RESULT:', ok ? 'PASS' : 'FAIL');
process.exit(ok ? 0 : 1);
