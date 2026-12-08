(() => {
  'use strict';

  const range = (bounds, first, last) => ({ start_ns: bounds[first], end_ns: bounds[last] });
  const reasonKey = (item) => item.start_ns + ':' + item.end_ns;
  const overlap = (a, b) => Math.max(0, Math.min(a[1], b[1]) - Math.max(a[0], b[0]));
  const subtaskLabel = (item) => item?.label_zh || item?.label_en || item?.id;
  const outcomeChoices = [['unknown', '未判定'], ['success', '成功'], ['failure', '失败']];
  const defaultOutcomeKey = 'datacollection.defaultSubtaskOutcome.v1';
  const outcomeOf = (item) => item.outcome || 'unknown';

  function retainedSpans(trim, kept, excluded) {
    const initial = kept.length
      ? kept.map(([start, end]) => [Math.max(start, trim[0]), Math.min(end, trim[1])])
      : [trim];
    let spans = initial.filter(([start, end]) => start < end);
    for (const [lo, hi] of excluded) {
      spans = spans.flatMap(([start, end]) => {
        if (end <= lo || start >= hi) return [[start, end]];
        return [
          [start, lo],
          [hi, end],
        ].filter(([a, b]) => a < b);
      });
    }
    return spans;
  }

  class FragmentEditor {
    constructor(payload, api) {
      this.api = api;
      this.document = structuredClone(payload.document);
      this.baseline = structuredClone(this.document);
      this.base = payload.base_revision;
      this.vocabulary = payload.vocabulary || { tasks: [] };
      this.catalog = payload.catalog || { vocabularies: [], rejected: [] };
      this.suggestions = payload.suggestions || [];
      this.spec = payload.spec;
      this.bounds = payload.boundaries;
      this.indices = new Map(this.bounds.map((ns, index) => [ns, index]));
      this.mode = payload.mode || 'language';
      this.zoom = 1;
      this.undo = [];
      this.redo = [];
      this.selected = null;
      this.splitPoints = null;
      this.selectedSplit = null;
      this.batchSelected = new Set();
      this.lastBatchIndex = null;
      this.batchScrollTop = 0;
      this.defaultSubtaskOutcome = 'unknown';
      try {
        const stored = localStorage.getItem(defaultOutcomeKey);
        if (outcomeChoices.some(([value]) => value === stored)) this.defaultSubtaskOutcome = stored;
      } catch {}
      this.demonstrationOpen = false;
      this.eventName = '';
      this.subtask = this.task?.subtasks?.[0]?.id;
      this.exclusionReason = '人工排除';
      this.snapEnabled = true;
      this.snapRadiusPx = 8;
      this.migrate = false;
      this.document.exclusion_reasons ||= {};
      this.baseline.exclusion_reasons ||= {};
    }

    get dirty() {
      return this.splitPoints !== null || this.migrate ||
        JSON.stringify(this.document) !== JSON.stringify(this.baseline);
    }

    get task() {
      return this.vocabulary.tasks.find((task) => task.id === this.document.task?.task_id);
    }

    get requiresMigration() {
      const old = this.document.vocabulary_lock;
      return !!old && old.sha256 !== this.vocabulary.sha256;
    }

    get last() {
      return this.bounds.length - 1;
    }

    index(ns) {
      const exact = this.indices.get(ns);
      if (exact !== undefined) return exact;
      const target = BigInt(ns);
      let lo = 0,
        hi = this.last;
      while (lo < hi) {
        const middle = Math.floor((lo + hi) / 2);
        if (BigInt(this.bounds[middle]) < target) lo = middle + 1;
        else hi = middle;
      }
      return lo;
    }

    span(item) {
      return item ? [this.index(item.start_ns), this.index(item.end_ns)] : [0, this.last];
    }

    change(update, redraw = true) {
      const previousIds = this.document.segments.map((item) => item.segment_id);
      this.undo.push(structuredClone(this.document));
      this.redo.length = 0;
      update(this.document);
      this.document.segments.sort((a, b) => this.index(a.start_ns) - this.index(b.start_ns));
      this.pruneBatchSelection(previousIds);
      if (redraw) this.api.render();
      else this.api.updateNavigation();
    }

    history(from, to) {
      if (this.splitPoints !== null || !from.length) return;
      to.push(structuredClone(this.document));
      this.document = from.pop();
      this.selected = null;
      this.pruneBatchSelection();
      this.api.render();
    }

    saved(payload) {
      this.document = structuredClone(payload.document);
      this.document.exclusion_reasons ||= {};
      this.baseline = structuredClone(this.document);
      this.base = payload.base_revision;
      this.migrate = false;
      this.undo.length = 0;
      this.redo.length = 0;
      this.pruneBatchSelection();
    }

    pruneBatchSelection(previousIds) {
      const ids = this.document.segments.map((item) => item.segment_id);
      const valid = new Set(ids);
      for (const id of this.batchSelected) if (!valid.has(id)) this.batchSelected.delete(id);
      if (!previousIds || previousIds.length !== ids.length || ids.some((id, index) => id !== previousIds[index]))
        this.lastBatchIndex = null;
    }

    setDefaultSubtaskOutcome(value) {
      this.defaultSubtaskOutcome = value;
      try { localStorage.setItem(defaultOutcomeKey, value); } catch {}
    }

    newSegment(bounds, subtask) {
      const instruction = subtask.instructions[0];
      const item = {...bounds, segment_id: crypto.randomUUID(), subtask_id: subtask.id,
        instruction_id: instruction.id, instruction: instruction.text};
      if (this.defaultSubtaskOutcome !== 'unknown') item.outcome = this.defaultSubtaskOutcome;
      return item;
    }

    candidates() {
      const doc = this.document;
      const trim = this.span(doc.trim);
      const spans = this.retained();
      return spans.map(([start, end]) => {
        const samples = Math.max(0, end - start - this.spec.chunk_steps);
        const seconds = Number(BigInt(this.bounds[end]) - BigInt(this.bounds[start])) / 1e9;
        const coverage =
          doc.segments.reduce((total, item) => total + overlap([start, end], this.span(item)), 0) /
          (end - start);
        const complete =
          spans.length === 1 &&
          !doc.excluded_ranges.some((item) => {
            const [lo, hi] = this.span(item);
            return trim[0] < lo && hi < trim[1];
          });
        return {
          start,
          end,
          seconds,
          coverage,
          complete,
          samples,
          eligible:
            samples > 0 && ((samples - 1) / this.spec.fps) * 1e9 >= this.spec.min_duration_ns,
        };
      });
    }

    retained() {
      return retainedSpans(this.span(this.document.trim),
        this.document.kept_ranges.map((item) => this.span(item)),
        this.document.excluded_ranges.map((item) => this.span(item)));
    }

    beginSplit() {
      const subtasks = this.task?.subtasks || [];
      const spans = this.retained();
      if (!subtasks.length || subtasks.some((subtask) => !subtask.instructions?.length))
        return this.api.message('请先选择含固定指令的 Task');
      if (spans.length !== 1)
        return this.api.message('按顺序分割需要连续的保留范围。当前范围请用手工区间标注。');
      const [start, end] = spans[0];
      if (end - start < subtasks.length)
        return this.api.message('保留帧数少于子任务数，请使用手工区间标注。');
      const points = [];
      let previous = start;
      for (const [i, item] of this.document.segments.entries()) {
        const [lo, hi] = this.span(item);
        if (i >= subtasks.length - 1 || item.subtask_id !== subtasks[i].id ||
            lo !== previous || hi <= lo || hi >= end) break;
        points.push(hi);
        previous = hi;
      }
      this.splitPoints = points;
      this.selectedSplit = null;
      this.selected = null;
      this.api.message('');
      this.api.render();
    }

    splitLimits(index) {
      const [start, end] = this.retained()[0];
      return [(this.splitPoints[index - 1] ?? start) + 1,
        (this.splitPoints[index + 1] ?? end) - 1];
    }

    insertSplitPoint(row) {
      const points = this.splitPoints;
      if (points === null) return;
      const count = points.length;
      const [start, end] = this.retained()[0];
      if (points.includes(row)) return this.api.message('播放头已与现有分割点重合。');
      if (count >= this.task.subtasks.length - 1) return this.api.message('所需分割点已全部添加。');
      if (!Number.isInteger(row) || row <= start || row >= end)
        return this.api.message('播放头必须位于保留范围内部，不能与起点或终点重合。');
      const next = points.findIndex((point) => point > row);
      const position = next < 0 ? count : next;
      points.splice(position, 0, row);
      this.selectedSplit = position;
      const before = position === 0 ? '起点' : `分割点 ${position}`;
      this.api.message(position < count
        ? `已在${before}与原分割点 ${position + 1} 之间插入分割点 ${position + 1}，后续分割点已顺延重编号。`
        : '');
      this.api.render();
    }

    deleteSplitPoint() {
      if (!this.splitPoints?.length) return;
      const index = this.selectedSplit ?? this.splitPoints.length - 1;
      this.splitPoints.splice(index, 1);
      this.selectedSplit = null;
      this.api.message(`已删除分割点 ${index + 1}，剩余分割点已重编号。`);
      this.api.render();
    }

    splitBoundaryLabel(index) {
      const subtasks = this.task.subtasks;
      return `${subtaskLabel(subtasks[index])} 结束 → ${subtaskLabel(subtasks[index + 1])} 起点`;
    }

    setSplitPoint(index, row) {
      const [min, max] = this.splitLimits(index);
      if (!Number.isInteger(row) || row < min || row > max)
        return this.api.message(`分割点 ${index + 1} 必须位于相邻边界之间（${this.api.time(min)} – ${this.api.time(max)}）。`);
      this.splitPoints[index] = row;
      this.selectedSplit = index;
      this.api.message('');
      this.api.render();
    }

    finishSplit() {
      const subtasks = this.task.subtasks;
      if (this.splitPoints.length !== subtasks.length - 1) return;
      const [start, end] = this.retained()[0];
      const edges = [start, ...this.splitPoints, end];
      const existing = new Map(this.document.segments.map((item) => [
        JSON.stringify([item.subtask_id, item.start_ns, item.end_ns]), item,
      ]));
      const next = subtasks.map((subtask, i) => {
        const bounds = range(this.bounds, edges[i], edges[i + 1]);
        const match = existing.get(JSON.stringify([subtask.id, bounds.start_ns, bounds.end_ns]));
        return match || this.newSegment(bounds, subtask);
      });
      if (this.document.segments.some((item) => !next.includes(item)) &&
          !confirm('生成区间将替换边界或任务不同的已有片段，包括这些片段的恢复标记和结果。继续？')) return;
      this.splitPoints = null;
      this.selectedSplit = null;
      this.selected = null;
      this.api.message('已生成 ' + next.length + ' 个子任务区间。');
      this.change((doc) => { doc.segments = next; });
    }

    update(type, index, start, end, text) {
      if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end > this.last)
        return this.api.message('区间超出当前对齐范围');
      if (start >= end) return this.api.message('区间至少需要一帧');
      const spans = range(this.bounds, start, end);
      if (type === 'trim')
        return this.change((doc) => {
          doc.trim = spans;
        });
      const field = type === 'exclude' ? 'excluded_ranges' : 'segments';
      if (
        this.document[field].some(
          (item, i) => i !== index && overlap(this.span(item), [start, end]),
        )
      ) {
        return this.api.message('同一轨道上的区间不能重叠');
      }
      if (
        type === 'segment' &&
        overlap(this.span(this.document.trim), [start, end]) !== end - start
      ) {
        return this.api.message('Subtask 必须位于任务范围内');
      }
      const previous = this.document[field][index];
      if (type === 'exclude') {
        const reason = previous ? this.document.exclusion_reasons[reasonKey(previous)] : text;
        if (!reason?.trim()) return this.api.message('请输入排除原因');
        this.change((doc) => {
          if (previous) delete doc.exclusion_reasons[reasonKey(previous)];
          doc.exclusion_reasons[reasonKey(spans)] = reason;
          if (previous) doc[field][index] = spans;
          else doc[field].push(spans);
          this.selected = {type: 'exclude', id: reasonKey(spans), start, end};
        });
      } else {
        const node = this.task?.subtasks?.find((item) => item.id === this.subtask);
        const instruction = node?.instructions?.[0];
        if (!previous && !instruction) return this.api.message('请先选择 Subtask');
        if (previous?.recovery_start_ns != null) {
          const row = this.index(previous.recovery_start_ns);
          if (row < start || row >= end)
            return this.api.message('区间必须包含已标注的恢复开始帧，请先调整或移除该标记。');
        }
        this.change((doc) => {
          if (previous) {
            if (previous.end_ns !== spans.end_ns) delete previous.outcome;
            Object.assign(previous, spans);
          } else {
            doc[field].push(this.newSegment(spans, node));
          }
          const item = previous || doc[field].at(-1);
          this.selected = {type: 'segment', id: item.segment_id, start, end};
        });
      }
    }

    cut() {
      const segment = this.document.segments.find((item) => item.segment_id === this.selected?.id);
      if (!segment) return;
      const row = this.api.row();
      const [start, end] = this.span(segment);
      if (row <= start || row >= end) return this.api.message('请将播放头移至 Subtask 内部');
      this.change((doc) => {
        const right = {
          ...segment,
          start_ns: this.bounds[row],
          segment_id: crypto.randomUUID(),
        };
        if (segment.recovery_start_ns != null) {
          const side = this.index(segment.recovery_start_ns) < row ? right : segment;
          delete side.recovery_start_ns;
          side.corrective = false;
        }
        delete segment.outcome;
        doc.segments.push(right);
        segment.end_ns = this.bounds[row];
        this.selected = { ...this.selected, start, end: row };
      });
    }

    merge(index) {
      const a = this.document.segments[index],
        b = this.document.segments[index + 1];
      if (!this.canMerge(a, b)) return;
      this.change((doc) => {
        a.end_ns = b.end_ns;
        a.corrective = !!(a.corrective || b.corrective);
        if (b.recovery_start_ns != null) a.recovery_start_ns = b.recovery_start_ns;
        if (b.outcome) a.outcome = b.outcome;
        else delete a.outcome;
        this.selected = {...this.selected, end: this.index(a.end_ns)};
        doc.segments.splice(index + 1, 1);
      });
    }

    canMerge(a, b) {
      return (
        a &&
        b &&
        a.end_ns === b.start_ns &&
        (a.recovery_start_ns == null || b.recovery_start_ns == null) &&
        a.subtask_id === b.subtask_id &&
        a.instruction_id === b.instruction_id
      );
    }

    paintPlayhead(row) {
      const position = (100 * row) / this.last + '%';
      for (const playhead of this.playheads || [this.playhead]) {
        if (playhead) playhead.style.left = position;
      }
    }

    pickSegment(item, seek = false) {
      const [start, end] = this.span(item);
      this.selected = { type: 'segment', id: item.segment_id, start, end };
      this.subtask = item.subtask_id;
      if (seek) this.api.seek(start);
      this.api.render();
    }

    markRecovery(segment) {
      const row = this.api.row();
      const [start, end] = this.span(segment);
      if (row < start || row >= end || !this.retained().some(([a, b]) => a <= row && row < b))
        return this.api.message('请将播放头移至选中子任务的保留范围内。');
      this.change(() => { segment.recovery_start_ns = this.bounds[row]; });
    }

    renderVocabulary(container) {
      const { el, button, select, actions, label, render } = this.api;
      const vocabularyChoices = this.catalog.vocabularies.map((entry) => [
        entry.vocabulary_id,
        `${entry.name} · v${entry.version}`,
      ]);
      if (!vocabularyChoices.some(([id]) => id === this.vocabulary.vocabulary_id)) {
        vocabularyChoices.unshift([
          this.vocabulary.vocabulary_id,
          `${this.vocabulary.vocabulary_id} · locked v${this.vocabulary.version}`,
        ]);
      }
      const vocabulary = select(
        vocabularyChoices,
        this.vocabulary.vocabulary_id,
        '选择词表',
        (id) => this.api.changeVocabulary(id),
      );
      const instructions = this.task?.instructions || [];
      const field = select(
        this.vocabulary.tasks.map((task) => [task.id, task.label_en || task.label_zh || task.id]),
        this.document.task?.task_id,
        '选择 Task',
        (key) => {
          const next = this.vocabulary.tasks.find((task) => task.id === key);
          if (!next) return;
          const firstInstruction = next.instructions?.[0];
          if (!firstInstruction?.id || !firstInstruction?.text) {
            this.api.message('所选 Task 没有固定任务指令');
            render();
            return;
          }
          if (
            this.document.segments.length &&
            !confirm('切换 Task 会清空当前 Subtask 标注。继续？')
          ) {
            render();
            return;
          }
          this.subtask = next.subtasks?.[0]?.id;
          this.selected = null;
          this.change((doc) => {
            doc.task = {
              task_id: key,
              instruction_id: firstInstruction.id,
              instruction: firstInstruction.text,
            };
            doc.segments = [];
          });
        },
      );
      const instruction = select(
        instructions.map((item) => [item.id, item.text]),
        this.document.task?.instruction_id,
        '选择固定指令',
        (id) => {
          const item = instructions.find((entry) => entry.id === id);
          if (item)
            this.change((doc) =>
              Object.assign(doc.task, { instruction_id: id, instruction: item.text }),
            );
        },
      );
      vocabulary.disabled = field.disabled = instruction.disabled = this.splitPoints !== null;
      container.append(
        actions(
          label('词表', vocabulary),
          label('Task', field),
          label('任务指令', instruction),
          el('span', `v${this.vocabulary.version}`),
        ),
      );
      if (this.catalog.rejected.length) {
        const warning = el(
          'p',
          `${this.catalog.rejected.length} 份词表未通过校验，未加入选项`,
          'workbench-warn',
        );
        warning.title = this.catalog.rejected
          .map((item) => `${item.file}: ${item.error}`)
          .join('\n');
        container.append(warning);
      }
      if (this.requiresMigration) {
        const lock = this.document.vocabulary_lock;
        container.append(
          actions(
            el(
              'span',
              `已锁定 ${lock.vocabulary_id} v${lock.version}，` +
                `当前 ${this.vocabulary.vocabulary_id} v${this.vocabulary.version}`,
            ),
            button(
              this.migrate ? '已选择迁移' : '启用词表迁移',
              () => {
                this.migrate = true;
                render();
              },
              this.migrate,
            ),
          ),
        );
      }
    }

    render(container) {
      const { el, button, actions, label } = this.api;
      const cleaning = this.mode === 'clean';
      if (!cleaning) {
        this.renderVocabulary(container);
        this.renderOutcomeControls(container);
      }
      const controls = actions(
        button('撤销', () => this.history(this.undo, this.redo), !this.undo.length || this.splitPoints !== null),
        button('重做', () => this.history(this.redo, this.undo), !this.redo.length || this.splitPoints !== null),
      );
      const zoom = el('input');
      Object.assign(zoom, { type: 'range', min: 1, max: 12, value: this.zoom });
      zoom.oninput = () => {
        this.zoom = Number(zoom.value);
        this.lanes.style.minWidth = 100 * this.zoom + '%';
      };
      controls.append(label('缩放', zoom));
      container.append(controls);
      this.renderLanes(container);
      this.renderActions(container);
      this.paintPlayhead(this.api.row());
      if (cleaning) {
        container.append(
          actions(
            button('保存清洗', () => this.api.save(false)),
            button('保存并进入任务标注', () => this.api.save(true)),
          ),
        );
        return;
      }
      if (this.spec.episode_granularity === 'subtask') {
        const minFrames = this.spec.chunk_steps + 1;
        const retained = this.retained();
        const short = this.document.segments.filter((item) =>
          !retained.some((part) => overlap(part, this.span(item)) >= minFrames));
        if (short.length) container.append(el('p',
          `按子任务生成样本时，有 ${short.length} 个区间不足 ${minFrames} 帧连续保留数据，将被跳过。标注可正常保存。`,
          'workbench-warn'));
      }
      this.renderDemonstration(container);
      const [start, end] = this.span(this.document.trim);
      if (
        this.document.segments.some((item) => {
          const [lo, hi] = this.span(item);
          return lo < start || hi > end;
        })
      )
        container.append(
          el('p', '现有 Subtask 超出新保留范围，请调整边界或删除该标注。', 'workbench-warn'),
        );
      const list = el('div', undefined, 'workbench-candidates');
      for (const [i, entry] of this.candidates().entries()) {
        const selected = this.selected?.id === 'candidate-' + i;
        const text =
          `Episode ${i + 1} · ${entry.complete ? '完整任务' : '连续片段'} · ` +
          `${this.api.time(entry.start)} – ${this.api.time(entry.end)} · ${entry.seconds.toFixed(2)} 秒 · ` +
          `Subtask ${(entry.coverage * 100).toFixed(0)}% · ` +
          (entry.eligible ? `候选 ${entry.samples} 帧` : '1 个问题 · 样本不足，不会导出');
        const item = button(text, () => {
          this.selected = { id: 'candidate-' + i, start: entry.start, end: entry.end };
          this.api.seek(entry.start);
          this.api.render();
        });
        item.setAttribute('aria-pressed', selected);
        list.append(item);
      }
      if (!list.children.length) list.append(el('p', '当前范围没有可保留的样本'));
      container.append(list);
      const saveBlocked = this.splitPoints !== null || this.requiresMigration && !this.migrate;
      container.append(
        actions(
          button('保存标注', () => this.api.save(false), saveBlocked),
          button(
            '保存并进入质量验收',
            () => this.api.save(true),
            saveBlocked,
          ),
        ),
      );
    }

    renderDemonstration(container) {
      const { el, button, actions, label, select } = this.api;
      const panel = el('details', undefined, 'workbench-demonstration');
      panel.open = this.demonstrationOpen;
      panel.ontoggle = () => {
        if (panel.isConnected) this.demonstrationOpen = panel.open;
      };
      panel.append(el('summary', '整段示范记录（可选）'));
      const fields = el('div', undefined, 'workbench-demonstration-fields');
      const standard = this.task?.initial_conditions_zh || this.task?.initial_conditions_en || '';
      if (standard) panel.append(el('p', '标准初始条件 · ' + standard, 'workbench-track-help'));
      for (const [key, title, placeholder] of [
        ['initial_state', '起始状态差异', '例如开始时针已由左手持稳'],
        ['notes', '整段示范备注', '例如最终线结松脱，整段任务未完成'],
      ]) {
        const field = el('textarea');
        field.rows = 2;
        field.placeholder = placeholder;
        field.value = this.document[key] || '';
        let editing = false;
        field.oninput = () => {
          if (editing) {
            this.document[key] = field.value;
            this.api.updateNavigation();
          } else {
            this.change((doc) => {
              doc[key] = field.value;
            }, false);
            editing = true;
          }
        };
        field.onblur = () => {
          editing = false;
        };
        fields.append(label(title, field));
      }
      fields.append(
        this.taskOutcomeField(),
      );
      panel.append(fields);
      const eventLabel = el('input');
      eventLabel.placeholder = '例如最终线结收紧';
      eventLabel.value = this.eventName;
      eventLabel.oninput = () => { this.eventName = eventLabel.value; };
      const events = this.document.events || [];
      panel.append(
        el('p', '关键事件用于记录整段示范中值得回看的某一帧。将播放头移到该帧，再填写名称。', 'workbench-track-help'),
        actions(label('关键事件名称', eventLabel), button('标记当前帧', () => {
          const name = eventLabel.value.trim(),
            row = this.api.row();
          if (!name) return this.api.message('请输入关键事件名称');
          const retained = this.retained();
          if (!retained.some(([start, end]) => start <= row && row < end)) {
            return this.api.message('关键事件必须位于保留范围内');
          }
          this.eventName = '';
          this.change((doc) => {
            doc.events = [...events, { timestamp_ns: this.bounds[row], label: name }];
            doc.events.sort((a, b) => this.index(a.timestamp_ns) - this.index(b.timestamp_ns));
          });
        })),
      );
      for (const [i, event] of events.entries()) {
        const row = this.index(event.timestamp_ns);
        panel.append(
          actions(
            button(`${this.api.time(row)} · ${event.label}`, () => this.api.seek(row)),
            button('删除事件', () => this.change((doc) => doc.events.splice(i, 1))),
          ),
        );
      }
      container.append(panel);
    }

    renderLanes(container) {
      const { el, button } = this.api;
      const scroll = el('div', undefined, 'workbench-lane-scroll');
      this.lanes = el('div', undefined, 'workbench-lanes');
      this.lanes.style.minWidth = 100 * this.zoom + '%';
      const lane = (name) => {
        const row = el('div', undefined, 'workbench-lane');
        const line = el('div', undefined, 'workbench-line');
        line.tabIndex = 0;
        line.setAttribute('aria-label', name);
        line.onkeydown = (event) => {
          if (event.target !== line || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
          event.stopPropagation();
          event.preventDefault();
          this.api.seek(this.api.row() + (event.key === 'ArrowLeft' ? -1 : 1));
        };
        row.append(el('span', name), line);
        this.lanes.append(row);
        return line;
      };
      const fill = (line, start, end, title, type, handler, selected = false) => {
        const item = button(title, handler);
        item.className = 'workbench-interval ' + type;
        item.style.left = (100 * start) / this.last + '%';
        item.style.width = (100 * (end - start)) / this.last + '%';
        item.title = title;
        item.setAttribute('aria-pressed', selected);
        line.append(item);
        return item;
      };
      const clock = lane('参考时间');
      clock.onpointerdown = (e) => {
        if (e.button !== 0) return;
        clock.setPointerCapture(e.pointerId);
        clock.onpointermove = (move) =>
          this.api.seek(this.snapRow(clock, move, this.pointerRow(clock, move), 'seek'));
        const release = () => {
          clock.onpointermove = clock.onpointerup = clock.onpointercancel = null;
          this.clearSnap();
        };
        clock.onpointerup = release;
        clock.onpointercancel = release;
        this.api.seek(this.snapRow(clock, e, this.pointerRow(clock, e), 'seek'));
      };
      const trim = lane('任务范围');
      const [lo, hi] = this.span(this.document.trim);
      const clip = fill(
        trim,
        lo,
        hi,
        '任务范围',
        'trim',
        () => {
          this.selected = { type: 'trim', id: 'trim', start: lo, end: hi };
          this.api.render();
        },
        this.selected?.id === 'trim',
      );
      if (this.mode === 'clean') {
        trim.classList.add('editable-range');
        this.handles(trim, clip, 'trim', 0, lo, hi, false);
      }
      const episodes = lane('Episode');
      for (const [i, candidate] of this.candidates().entries()) {
        fill(
          episodes,
          candidate.start,
          candidate.end,
          `Episode ${i + 1}`,
          'episode',
          () => {
            this.selected = { id: 'candidate-' + i, start: candidate.start, end: candidate.end };
            this.api.seek(candidate.start);
            this.api.render();
          },
          this.selected?.id === 'candidate-' + i,
        );
      }
      for (const [type, title, field, active] of [
        ...(this.mode === 'language' ? [['segment', 'Subtask', 'segments', this.splitPoints === null]] : []),
        ['exclude', '排除区间', 'excluded_ranges', this.mode === 'clean'],
      ]) {
        const line = lane(title);
        if (active) line.classList.add('editable');
        for (const [i, item] of this.document[field].entries()) {
          const [start, end] = this.span(item);
          const id = item.segment_id || reasonKey(item);
          const prefix = [item.outcome === 'success' ? '✓' : item.outcome === 'failure' ? '✗' : '',
            item.corrective ? '↻' : ''].filter(Boolean).join(' ');
          const text = type === 'segment' ? [prefix, item.instruction].filter(Boolean).join(' ')
            : this.document.exclusion_reasons[id] || '排除';
          const block = fill(
            line,
            start,
            end,
            text,
            type,
            () => {
              if (type === 'segment') return this.pickSegment(item);
              this.selected = { type, id, start, end };
              this.api.render();
            },
            this.selected?.id === id,
          );
          if (active) this.handles(line, block, type, i, start, end, true);
        }
        if (active)
          line.onpointerdown = (e) => {
            if (e.button !== 0 || e.target !== line) return;
            const start = this.snapRow(line, e, this.pointerRow(line, e), type);
            this.drag(
              line,
              e,
              (end, moved, pointerEvent) => {
                if (!moved) return this.api.seek(end);
                const snapped = this.snapRow(line, pointerEvent, end, type);
                this.clearSnap();
                const reason =
                  type === 'exclude' ? this.reason?.value || this.exclusionReason : undefined;
                this.update(type, -1, Math.min(start, snapped), Math.max(start, snapped), reason);
              },
              (ghost, end, pointerEvent) => {
                const snapped = this.snapRow(line, pointerEvent, end, type);
                this.place(ghost, Math.min(start, snapped), Math.max(start, snapped));
              },
              type,
            );
          };
      }
      if (this.splitPoints !== null) {
        const line = lane('分割点');
        line.onclick = (event) => {
          if (event.target !== line) return;
          this.selectedSplit = null;
          this.api.seek(this.pointerRow(line, event));
          this.api.render();
        };
        for (const [i, row] of this.splitPoints.entries()) {
          const marker = this.timelineMarker(line, row, String(i + 1), () => {
            this.selectedSplit = i;
            this.api.seek(row);
            this.api.render();
          });
          marker.title = `分割点 ${i + 1}：${this.splitBoundaryLabel(i)} · ${this.api.time(row)}`;
          marker.setAttribute('aria-pressed', this.selectedSplit === i);
          marker.onpointerdown = (event) => {
            const [min, max] = this.splitLimits(i);
            const clamp = (position) => Math.max(min, Math.min(max, position));
            const snap = (position, pointerEvent) => {
              const snapped = this.snapRow(line, pointerEvent, clamp(position), 'split-marker', i);
              if (snapped !== clamp(snapped)) this.clearSnap();
              return clamp(snapped);
            };
            this.drag(marker, event, (position, moved, pointerEvent) => {
              if (!moved) return;
              const next = snap(position, pointerEvent);
              this.clearSnap();
              this.setSplitPoint(i, next);
            }, (ghost, position, pointerEvent) => {
              ghost.style.left = (100 * snap(position, pointerEvent) / this.last) + '%';
            }, 'split-marker', line);
          };
        }
      } else if (this.mode === 'language') {
        const marked = this.document.segments.filter((item) => item.recovery_start_ns != null);
        if (marked.length) {
          const line = lane('恢复开始');
          for (const item of marked) {
            const row = this.index(item.recovery_start_ns);
            this.timelineMarker(line, row, '恢复', () => {
              this.api.seek(row);
              this.pickSegment(item);
            }).title = this.api.time(row);
          }
        }
      }
      this.playheads = [...this.lanes.querySelectorAll('.workbench-line')].map((line) => {
        const cursor = el('span', undefined, 'workbench-cursor');
        line.append(cursor);
        return cursor;
      });
      this.playhead = this.playheads[0];
      scroll.append(this.lanes);
      container.append(scroll);
      scroll.scrollLeft = this.scrollLeft || 0;
      scroll.onscroll = () => {
        this.scrollLeft = scroll.scrollLeft;
      };
    }

    taskOutcomeField() {
      const { label, select } = this.api;
      return label('整段任务结果', select(outcomeChoices, outcomeOf(this.document), null,
        (outcome) => this.change((doc) => { doc.outcome = outcome; })));
    }

    renderOutcomeControls(container) {
      const { actions, button, label, select } = this.api;
      const controls = actions(this.taskOutcomeField(), label('新子任务默认预标记',
        select(outcomeChoices, this.defaultSubtaskOutcome, null,
          (value) => this.setDefaultSubtaskOutcome(value))));
      if (this.document.segments.some((item) => outcomeOf(item) === 'unknown')) {
        for (const [value, title] of outcomeChoices.slice(1)) {
          controls.append(button(`将全部未判定设为${title}`, () =>
            this.tagSegments((item) => outcomeOf(item) === 'unknown', {outcome: value})));
        }
      }
      container.append(controls);
    }

    tagSegments(matches, {outcome, corrective}) {
      const targets = this.document.segments.filter(matches).filter((item) =>
        (outcome !== undefined && outcomeOf(item) !== outcome) ||
        (corrective !== undefined && (!!item.corrective !== corrective ||
          !corrective && item.recovery_start_ns != null)));
      if (!targets.length) return;
      this.change(() => {
        for (const item of targets) {
          if (outcome !== undefined) item.outcome = outcome;
          if (corrective !== undefined) item.corrective = corrective;
          if (corrective === false) delete item.recovery_start_ns;
        }
      });
    }

    toggleBatch(index, checked, extend) {
      const anchor = extend ? this.lastBatchIndex ?? index : index;
      for (const item of this.document.segments.slice(Math.min(anchor, index), Math.max(anchor, index) + 1)) {
        if (checked) this.batchSelected.add(item.segment_id);
        else this.batchSelected.delete(item.segment_id);
      }
      this.lastBatchIndex = index;
      this.api.render();
    }

    renderBatchPanel(container, subtasks) {
      const { actions, button, el } = this.api;
      const segments = this.document.segments;
      if (!segments.length) return;
      const panel = el('section', undefined, 'workbench-batch-panel');
      const hasSelection = this.batchSelected.size > 0;
      const isSelected = (item) => this.batchSelected.has(item.segment_id);
      const selectMatching = (matches) => {
        this.batchSelected = new Set(segments.filter(matches).map((item) => item.segment_id));
        this.lastBatchIndex = null;
        this.api.render();
      };
      const tools = actions(
        el('span', `已选 ${this.batchSelected.size} / ${segments.length}`),
        button('全选', () => selectMatching(() => true)),
        button('反选', () => selectMatching((item) => !isSelected(item))),
        button('仅选未判定', () => selectMatching((item) => outcomeOf(item) === 'unknown')),
        button('清空选择', () => selectMatching(() => false), !hasSelection),
      );
      const tags = actions(...outcomeChoices.map(([value, title]) =>
        button(`设为${title}`, () => this.tagSegments(isSelected, {outcome: value}), !hasSelection)),
        button('标记错误恢复', () => this.tagSegments(isSelected, {corrective: true}), !hasSelection),
        button('取消错误恢复', () => this.tagSegments(isSelected, {corrective: false}), !hasSelection));
      const list = el('ul', undefined, 'workbench-batch-list');
      list.onscroll = () => { this.batchScrollTop = list.scrollTop; };
      this.batchChecks = new Map();
      for (const [index, item] of segments.entries()) {
        const title = `${index + 1}. ${subtaskLabel(subtasks.get(item.subtask_id)) || item.subtask_id}`;
        const checkbox = el('input');
        checkbox.type = 'checkbox';
        checkbox.checked = isSelected(item);
        checkbox.setAttribute('aria-label', `选择 ${title}`);
        this.batchChecks.set(item.segment_id, checkbox);
        checkbox.onclick = (event) => {
          this.batchScrollTop = list.scrollTop;
          this.toggleBatch(index, checkbox.checked, event.shiftKey);
          this.batchChecks.get(item.segment_id)?.focus({preventScroll: true});
        };
        const [start, end] = this.span(item);
        const duration = Number(BigInt(item.end_ns) - BigInt(item.start_ns)) / 1e9;
        const outcome = outcomeOf(item);
        const name = button(title, () => this.pickSegment(item, true));
        name.setAttribute('aria-pressed', this.selected?.id === item.segment_id);
        const row = el('li');
        row.append(checkbox, name, el('span', `${end - start} 帧 / ${duration.toFixed(2)} 秒`),
          el('span', outcomeChoices.find(([value]) => value === outcome)?.[1] || '未判定',
            `workbench-tag ${outcome}`));
        if (item.corrective) row.append(el('span', '含恢复', 'workbench-tag'));
        if (item.recovery_start_ns != null) row.append(el('span', '恢复帧已标', 'workbench-tag'));
        list.append(row);
      }
      panel.append(el('h3', '子任务批量标记'), tools, tags, list);
      container.append(panel);
      list.scrollTop = this.batchScrollTop;
    }

    handles(line, clip, type, index, start, end, move) {
      clip.onpointerdown = (event) => {
        const rect = clip.getBoundingClientRect();
        const edgeSize = Math.min(9, rect.width / 3);
        const edge =
          event.clientX - rect.left <= edgeSize
            ? 'start'
            : rect.right - event.clientX <= edgeSize
              ? 'end'
              : 'move';
        if (edge === 'move' && !move) return;
        event.stopPropagation();
        const anchor = this.pointerRow(line, event);
        const calculate = (row, pointerEvent) => {
          if (edge === 'start') {
            const snapped = this.snapRow(line, pointerEvent, row, type, index);
            return [Math.min(snapped, end - 1), end];
          }
          if (edge === 'end') {
            const snapped = this.snapRow(line, pointerEvent, row, type, index);
            return [start, Math.max(start + 1, snapped)];
          }
          const shift = Math.max(-start, Math.min(this.last - end, row - anchor));
          return this.snapMove(line, pointerEvent, start + shift, end + shift, type, index);
        };
        this.drag(
          clip,
          event,
          (row, moved, pointerEvent) => {
            if (moved) {
              const next = calculate(row, pointerEvent);
              this.clearSnap();
              this.update(type, index, ...next);
            }
          },
          (ghost, row, pointerEvent) => this.place(ghost, ...calculate(row, pointerEvent)),
          type,
          line,
        );
      };
    }

    timelineMarker(line, row, title, click) {
      const marker = this.api.button(title, click);
      marker.className = 'workbench-interval split-marker';
      marker.style.left = (100 * row / this.last) + '%';
      line.append(marker);
      return marker;
    }

    pointerRow(line, event) {
      const rect = line.getBoundingClientRect();
      if (!rect.width) return 0;
      return Math.max(
        0,
        Math.min(this.last, Math.round(((event.clientX - rect.left) / rect.width) * this.last)),
      );
    }

    snapTargets(type, index) {
      const targets = new Set([0, this.last, this.api.row()]);
      const add = (item) => {
        if (!item) return;
        const [start, end] = this.span(item);
        targets.add(start).add(end);
      };
      if (type !== 'trim') add(this.document.trim);
      if (type === 'split-marker') {
        for (const [start, end] of this.retained()) targets.add(start).add(end);
      }
      for (const [field, kind] of [
        ['segments', 'segment'],
        ['excluded_ranges', 'exclude'],
      ]) {
        this.document[field].forEach((item, i) => {
          if (type !== kind || index !== i) add(item);
        });
      }
      for (const item of this.suggestions) add(item);
      return targets;
    }

    snapRow(line, event, row, type, index = -1) {
      if (!this.snapEnabled || event.altKey) {
        this.clearSnap();
        return row;
      }
      const rect = line.getBoundingClientRect();
      if (!rect.width) return row;
      const pointer = event.clientX - rect.left;
      let nearest = null;
      let distance = this.snapRadiusPx + 1;
      for (const target of this.snapTargets(type, index)) {
        const next = Math.abs((target / this.last) * rect.width - pointer);
        if (next < distance) {
          nearest = target;
          distance = next;
        }
      }
      if (nearest === null) {
        this.clearSnap();
        return row;
      }
      this.showSnap(nearest);
      return nearest;
    }

    snapMove(line, event, start, end, type, index) {
      if (!this.snapEnabled || event.altKey) {
        this.clearSnap();
        return [start, end];
      }
      const rect = line.getBoundingClientRect();
      if (!rect.width || !this.last) {
        this.clearSnap();
        return [start, end];
      }
      let best = null;
      for (const target of this.snapTargets(type, index)) {
        for (const [edge, position] of [
          ['start', start],
          ['end', end],
        ]) {
          const distance = (Math.abs(position - target) / this.last) * rect.width;
          if (!best || distance < best.distance) best = { target, edge, distance };
        }
      }
      if (!best || best.distance > this.snapRadiusPx) {
        this.clearSnap();
        return [start, end];
      }
      const rawShift = best.target - (best.edge === 'start' ? start : end);
      const shift = Math.max(-start, Math.min(this.last - end, rawShift));
      this.showSnap(best.target);
      return [start + shift, end + shift];
    }

    showSnap(row) {
      this.clearSnap();
      for (const line of this.lanes.querySelectorAll('.workbench-line')) {
        const guide = this.api.el('span', undefined, 'workbench-snap-guide');
        guide.style.left = (100 * row) / this.last + '%';
        line.append(guide);
      }
      if (this.snapStatus) this.snapStatus.textContent = '已吸附 · ' + this.api.time(row);
    }

    clearSnap() {
      this.lanes?.querySelectorAll('.workbench-snap-guide').forEach((guide) => {
        guide.remove();
      });
      if (this.snapStatus) this.snapStatus.textContent = '';
    }

    place(item, start, end) {
      item.style.left = (100 * start) / this.last + '%';
      item.style.width = (100 * (end - start)) / this.last + '%';
      item.title = `${this.api.time(start)} – ${this.api.time(end)}`;
    }

    drag(owner, event, commit, preview, type, line = owner) {
      if (event.button !== 0) return;
      const origin = event.clientX;
      let ghost = null;
      owner.setPointerCapture(event.pointerId);
      owner.onpointermove = (e) => {
        if (!ghost && Math.abs(e.clientX - origin) < 3) return;
        if (!ghost) {
          ghost = this.api.el('span', undefined, 'workbench-interval ghost ' + type);
          line.append(ghost);
        }
        preview(ghost, this.pointerRow(line, e), e);
      };
      const finish = (e, cancelled) => {
        owner.onpointermove = owner.onpointerup = owner.onpointercancel = null;
        const moved = !!ghost;
        ghost?.remove();
        this.clearSnap();
        if (moved)
          owner.addEventListener('click', (click) => click.stopImmediatePropagation(), {
            once: true,
            capture: true,
          });
        if (!cancelled) commit(this.pointerRow(line, e), moved, e);
      };
      owner.onpointerup = (e) => finish(e, false);
      owner.onpointercancel = (e) => finish(e, true);
    }

    renderActions(container) {
      const { el, button, select, actions, label } = this.api;
      const help =
        this.mode === 'clean'
          ? '拖动任务范围的两端去掉片头和片尾。切掉的范围会同步从四路视频与机器人状态中排除。'
          : this.splitPoints !== null
            ? '逐个把播放头移到下一个子任务的第一帧，再添加分割点。拖动已标点可以调整边界。'
            : '可以按词表顺序打分割点，也可以在 Subtask 轨道拖动创建区间。选择区间可填写结果和恢复标记。';
      container.append(
        el('p', help + ' 靠近参考线自动吸附，按住 Alt 可临时关闭。', 'workbench-track-help'),
      );
      const controls = actions();
      let splitReference = null;
      const snap = el('input');
      snap.type = 'checkbox';
      snap.checked = this.snapEnabled;
      snap.onchange = () => {
        this.snapEnabled = snap.checked;
        this.clearSnap();
      };
      this.snapStatus = el('span', '', 'workbench-snap-status');
      this.snapStatus.setAttribute('aria-live', 'polite');
      controls.append(label('自动吸附', snap), this.snapStatus);
      if (this.mode === 'clean') {
        const [start, end] = this.span(this.document.trim);
        controls.append(
          button('任务起点 = 播放头', () => this.update('trim', 0, this.api.row(), end)),
          button('任务终点 = 播放头后一帧', () =>
            this.update('trim', 0, start, this.api.row() + 1),
          ),
          button('播放保留范围', () => this.api.play(start, end)),
          button('恢复完整范围', () => this.update('trim', 0, 0, this.last)),
        );
        this.reason = el('input');
        this.reason.placeholder = '例如无图像、遮挡、机器人数据缺失';
        this.reason.value = this.exclusionReason || '';
        this.reason.oninput = () => {
          this.exclusionReason = this.reason.value;
        };
        controls.append(label('排除原因', this.reason));
        const index = this.document.excluded_ranges.findIndex(
          (item) => reasonKey(item) === this.selected?.id,
        );
        if (index >= 0)
          controls.append(
            button('移除排除标记并恢复数据', () =>
              this.change((doc) => {
                const [item] = doc.excluded_ranges.splice(index, 1);
                delete doc.exclusion_reasons[reasonKey(item)];
                this.selected = null;
              }),
            ),
          );
        if (this.suggestions.length) {
          const suggestions = el('details');
          suggestions.append(el('summary', '清理建议'));
          for (const item of this.suggestions) {
            const [a, b] = this.span(item);
            suggestions.append(
              actions(
                el('span', `${item.reason} · ${this.api.time(a)} – ${this.api.time(b)}`),
                button('定位', () => this.api.seek(a)),
                button('确认排除', () => this.update('exclude', -1, a, b, item.reason)),
              ),
            );
          }
          controls.append(suggestions);
        }
      } else if (this.splitPoints !== null) {
        const subtasks = this.task.subtasks;
        const count = this.splitPoints.length;
        const required = subtasks.length - 1;
        const selected = Number.isInteger(this.selectedSplit) && this.selectedSplit >= 0 && this.selectedSplit < count;
        const index = selected ? this.selectedSplit : count;
        const status = selected
          ? `分割点 ${index + 1}/${required}（已选中） · ${this.splitBoundaryLabel(index)}`
          : count < required
            ? `分割点 ${count}/${required} · 当前：${count + 1}. ${subtaskLabel(subtasks[count])}（移至结束 / ${count + 2}. ${subtaskLabel(subtasks[count + 1])} 起点处添加分割点 ${count + 1}）`
            : `分割点 ${count}/${required} · 末段：${subtasks.length}. ${subtaskLabel(subtasks.at(-1))}，全部边界已就绪，请点击「生成子任务区间」`;
        controls.append(
          el('span', status),
          button('在播放头添加分割点', () => this.insertSplitPoint(this.api.row()), count === required),
          button('选中点移至播放头', () => this.setSplitPoint(index, this.api.row()), !selected),
          button(selected ? '删除选中分割点' : '删除最后一个分割点', () => this.deleteSplitPoint(), !count),
          button('生成子任务区间', () => this.finishSplit(), count !== required),
          button('退出分割点模式', () => {
            this.splitPoints = null;
            this.selectedSplit = null;
            this.api.message('');
            this.api.render();
          }),
        );
        if (index < required) {
          splitReference = el('div', undefined, 'workbench-split-reference');
          for (const [item, title, boundary] of [
            [subtasks[index], '结束边界', subtasks[index].end_boundary_zh || subtasks[index].end_boundary_en],
            [subtasks[index + 1], '开始边界', subtasks[index + 1].start_boundary_zh || subtasks[index + 1].start_boundary_en],
          ]) {
            const card = el('section');
            card.append(el('strong', `${subtaskLabel(item)} · ${title}`), el('div', boundary || '—'));
            splitReference.append(card);
          }
        }
      } else {
        const subtasks = this.task?.subtasks || [];
        const create = select(
          subtasks.map((sub) => [sub.id, sub.label_zh || sub.label_en || sub.id]),
          this.subtask,
          '选择子任务',
          (value) => {
            this.subtask = value;
            if (this.selected?.type === 'segment') this.selected = null;
            this.api.render();
            this.creationSelect.focus({ preventScroll: true });
          },
        );
        create.disabled = !subtasks.length;
        this.creationSelect = create;
        const creationField = label('手工新建子任务', create);
        creationField.className = 'workbench-subtask-create';
        controls.append(button('按顺序分割', () => this.beginSplit(), !subtasks.length), creationField);
      }
      if (this.selected && this.selected.type !== 'segment')
        controls.append(
          button('播放选中区间', () => this.api.play(this.selected.start, this.selected.end)),
          el('span', `${this.api.time(this.selected.start)} – ${this.api.time(this.selected.end)}`),
        );
      container.append(controls);
      if (splitReference) container.append(splitReference);
      if (this.mode === 'language' && this.splitPoints === null) this.renderSubtaskPanel(container);
    }

    renderSubtaskPanel(container) {
      const { el, button, select, label } = this.api;
      const subtasks = new Map((this.task?.subtasks || []).map((item) => [item.id, item]));
      const segments = this.document.segments;
      const index = segments.findIndex((item) => item.segment_id === this.selected?.id);
      const segment = segments[index];
      const node = subtasks.get(segment?.subtask_id || this.subtask);

      const panel = el('div', undefined, 'workbench-subtask-panel');
      const reference = el('section', undefined, 'workbench-subtask-ref');
      const heading = el('h3', node?.label_zh || node?.label_en || node?.id || '词表参考');
      heading.title = heading.textContent;
      const guide = el('dl');
      guide.tabIndex = 0;
      guide.setAttribute('aria-label', '子任务词表说明');
      for (const [title, text] of [
        ['描述', node?.description_zh || node?.description_en],
        ['开始边界', node?.start_boundary_zh || node?.start_boundary_en],
        ['结束边界', node?.end_boundary_zh || node?.end_boundary_en],
      ]) {
        guide.append(el('dt', title), el('dd', text || '—'));
      }
      reference.append(heading, guide);

      const editor = el('section', undefined, 'workbench-subtask-edit');
      const selection = select(segments.map((item, i) => {
        const type = subtasks.get(item.subtask_id);
        return [item.segment_id, `${i + 1}. ${type?.label_zh || type?.label_en || item.subtask_id}`];
      }), segment?.segment_id, '从列表或时间轴选择区间', (id) => {
        const item = segments.find((candidate) => candidate.segment_id === id);
        if (item) {
          this.pickSegment(item, true);
          this.segmentSelect.focus({ preventScroll: true });
        }
      });
      selection.disabled = !segments.length;
      this.segmentSelect = selection;
      const duration = segment ? this.span(segment) : null;
      const rangeText = duration
        ? `${this.api.time(duration[0])} – ${this.api.time(duration[1])} · ${duration[1] - duration[0]} 帧`
        : '请选择已标注区间';
      const interval = el('p', rangeText, 'workbench-subtask-status');
      interval.title = rangeText;

      const instruction = select((node?.instructions || []).map((item) => [item.id, item.text]),
        segment?.instruction_id, '选择指令', (id) => {
          const item = node?.instructions?.find((entry) => entry.id === id);
          if (segment && item)
            this.change(() => Object.assign(segment, { instruction_id: id, instruction: item.text }));
        });
      instruction.disabled = !segment;
      instruction.title = segment?.instruction || '';

      const outcome = select(outcomeChoices,
        segment?.outcome || 'unknown', null, (value) => this.change(() => { segment.outcome = value; }));
      outcome.disabled = !segment;
      const corrective = el('input');
      Object.assign(corrective, { type: 'checkbox', checked: !!segment?.corrective, disabled: !segment });
      corrective.onchange = () => this.change(() => {
        segment.corrective = corrective.checked;
        if (!corrective.checked) delete segment.recovery_start_ns;
      });

      const flags = el('div', undefined, 'workbench-subtask-flags');
      flags.append(label('子任务结果', outcome), label('包含错误恢复', corrective));
      const marker = segment?.recovery_start_ns;
      const recoveryText = marker == null ? '恢复开始帧未标记' : '恢复开始帧 · ' + this.api.time(this.index(marker));
      const recovery = el('div', undefined, 'workbench-subtask-recovery');
      const status = el('p', recoveryText, 'workbench-subtask-status');
      status.title = recoveryText;
      recovery.append(
        button('设为当前帧', () => this.markRecovery(segment), !segment?.corrective),
        button('定位标记', () => this.api.seek(this.index(marker)), marker == null),
        button('移除标记', () => this.change(() => { delete segment.recovery_start_ns; }), marker == null),
      );
      const tools = el('div', undefined, 'workbench-subtask-tools');
      tools.append(
        button('播放区间', () => this.api.play(...duration), !segment),
        button('在播放头切割', () => this.cut(), !segment),
        button('与下一段合并', () => this.merge(index), !this.canMerge(segment, segments[index + 1])),
        button('删除区间', () => this.change((doc) => {
          doc.segments.splice(index, 1);
          this.selected = null;
        }), !segment),
      );
      editor.append(label('编辑已标注子任务', selection), interval, label('固定指令', instruction),
        flags, status, recovery, tools);
      panel.append(reference, editor);
      container.append(panel);
      this.renderBatchPanel(container, subtasks);
    }
  }

  window.datacollection.FragmentEditor = FragmentEditor;
})();
