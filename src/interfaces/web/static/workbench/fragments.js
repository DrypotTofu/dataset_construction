(() => {
  'use strict';

  const range = (bounds, first, last) => ({ start_ns: bounds[first], end_ns: bounds[last] });
  const reasonKey = (item) => item.start_ns + ':' + item.end_ns;
  const overlap = (a, b) => Math.max(0, Math.min(a[1], b[1]) - Math.max(a[0], b[0]));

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
      this.document = payload.document;
      this.baseline = structuredClone(this.document);
      this.base = payload.base_revision;
      this.vocabulary = payload.vocabulary || { tasks: [] };
      this.catalog = payload.catalog || { vocabularies: [], rejected: [] };
      this.legacyAvailable = payload.legacy_available;
      this.suggestions = payload.suggestions || [];
      this.spec = payload.spec;
      this.bounds = payload.boundaries;
      this.indices = new Map(this.bounds.map((ns, index) => [ns, index]));
      this.mode = payload.mode || 'language';
      this.zoom = 1;
      this.undo = [];
      this.redo = [];
      this.selected = null;
      this.subtask = this.task?.subtasks?.[0]?.id;
      this.exclusionReason = '人工排除';
      this.snapEnabled = true;
      this.snapRadiusPx = 8;
      this.migrate = false;
      this.document.exclusion_reasons ||= {};
      this.baseline.exclusion_reasons ||= {};
    }

    get dirty() {
      return this.migrate || JSON.stringify(this.document) !== JSON.stringify(this.baseline);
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
      this.undo.push(structuredClone(this.document));
      this.redo.length = 0;
      update(this.document);
      this.document.segments.sort((a, b) => this.index(a.start_ns) - this.index(b.start_ns));
      if (redraw) this.api.render();
      else this.api.updateNavigation();
    }

    history(from, to) {
      if (!from.length) return;
      to.push(this.document);
      this.document = from.pop();
      this.selected = null;
      this.api.render();
    }

    saved(payload) {
      this.document = payload.document;
      this.document.exclusion_reasons ||= {};
      this.baseline = structuredClone(this.document);
      this.base = payload.base_revision;
      this.migrate = false;
    }

    candidates() {
      const doc = this.document;
      const trim = this.span(doc.trim);
      const spans = retainedSpans(
        trim,
        doc.kept_ranges.map((item) => this.span(item)),
        doc.excluded_ranges.map((item) => this.span(item)),
      );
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
        });
      } else {
        const node = this.task?.subtasks?.find((item) => item.id === this.subtask);
        const instruction = node?.instructions[0];
        if (!previous && !instruction) return this.api.message('请先选择 Subtask');
        this.change((doc) => {
          if (previous) Object.assign(doc[field][index], spans);
          else
            doc[field].push({
              ...spans,
              segment_id: crypto.randomUUID(),
              subtask_id: node.id,
              instruction_id: instruction.id,
              instruction: instruction.text,
            });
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
        doc.segments.push({
          ...segment,
          start_ns: this.bounds[row],
          segment_id: crypto.randomUUID(),
        });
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
        doc.segments.splice(index + 1, 1);
      });
    }

    canMerge(a, b) {
      return (
        a &&
        b &&
        a.end_ns === b.start_ns &&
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
      if (this.legacyAvailable)
        container.append(button('检查旧行号标注迁移', () => this.api.loadLegacy()));
    }

    render(container, streams) {
      const { el, button, actions, label } = this.api;
      const cleaning = this.mode === 'clean';
      if (!cleaning) this.renderVocabulary(container);
      const controls = actions(
        button('撤销', () => this.history(this.undo, this.redo), !this.undo.length),
        button('重做', () => this.history(this.redo, this.undo), !this.redo.length),
      );
      const zoom = el('input');
      Object.assign(zoom, { type: 'range', min: 1, max: 12, value: this.zoom });
      zoom.oninput = () => {
        this.zoom = Number(zoom.value);
        this.lanes.style.minWidth = 100 * this.zoom + '%';
      };
      controls.append(label('缩放', zoom));
      container.append(controls);
      this.renderLanes(container, streams);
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
      container.append(
        actions(
          button('保存标注', () => this.api.save(false), this.requiresMigration && !this.migrate),
          button(
            '保存并进入质量验收',
            () => this.api.save(true),
            this.requiresMigration && !this.migrate,
          ),
        ),
      );
    }

    renderDemonstration(container) {
      const { el, button, actions, label, select } = this.api;
      const fields = actions();
      for (const [key, title, placeholder] of [
        ['initial_state', '初始状态', '例如哪只臂持针、线尾是否可见'],
        ['notes', '结果与恢复备注', '记录验收依据、漏抓、滑脱或重新抓取'],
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
        label(
          '任务结果',
          select(
            [
              ['unknown', '待复核'],
              ['success', '成功'],
              ['failure', '失败'],
            ],
            this.document.outcome || 'unknown',
            null,
            (outcome) =>
              this.change((doc) => {
                doc.outcome = outcome;
              }),
          ),
        ),
      );
      const eventLabel = el('input');
      eventLabel.placeholder = '例如针尖穿出、拉线完成、收紧第 1 结';
      const events = this.document.events || [];
      fields.append(
        label('事件名称', eventLabel),
        button('在播放头添加关键事件', () => {
          const name = eventLabel.value.trim(),
            row = this.api.row();
          if (!name) return this.api.message('请输入关键事件名称');
          const retained = retainedSpans(
            this.span(this.document.trim),
            this.document.kept_ranges.map((item) => this.span(item)),
            this.document.excluded_ranges.map((item) => this.span(item)),
          );
          if (!retained.some(([start, end]) => start <= row && row < end)) {
            return this.api.message('关键事件必须位于保留范围内');
          }
          this.change((doc) => {
            doc.events = [...events, { timestamp_ns: this.bounds[row], label: name }];
            doc.events.sort((a, b) => this.index(a.timestamp_ns) - this.index(b.timestamp_ns));
          });
        }),
      );
      container.append(fields);
      for (const [i, event] of events.entries()) {
        const row = this.index(event.timestamp_ns);
        container.append(
          actions(
            button(`${this.api.time(row)} · ${event.label}`, () => this.api.seek(row)),
            button('删除事件', () => this.change((doc) => doc.events.splice(i, 1))),
          ),
        );
      }
    }

    renderLanes(container, streams) {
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
      clock.onpointerdown = (e) => this.api.seek(this.pointerRow(clock, e));
      if (this.mode !== 'clean') {
        for (const name of [...streams.map((stream) => stream.id), '机器人参考']) {
          const line = lane(name);
          fill(line, 0, this.last, '锁定', 'locked', () => {});
          line.onpointerdown = (e) => this.api.seek(this.pointerRow(line, e));
        }
      }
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
        ...(this.mode === 'language' ? [['segment', 'Subtask', 'segments', true]] : []),
        ['exclude', '排除区间', 'excluded_ranges', this.mode === 'clean'],
      ]) {
        const line = lane(title);
        if (active) line.classList.add('editable');
        for (const [i, item] of this.document[field].entries()) {
          const [start, end] = this.span(item);
          const id = item.segment_id || reasonKey(item);
          const text =
            type === 'segment' ? item.instruction : this.document.exclusion_reasons[id] || '排除';
          const block = fill(
            line,
            start,
            end,
            text,
            type,
            () => {
              this.selected = { type, id, start, end };
              if (type === 'segment') this.subtask = item.subtask_id;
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
              this.selected = null;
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
          : '选择 Subtask 后，在其轨道空白处直接拖动创建；单击片段可选中并修改指令、切割或合并。';
      container.append(
        el('p', help + ' 靠近参考线自动吸附，按住 Alt 可临时关闭。', 'workbench-track-help'),
      );
      const controls = actions();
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
      } else {
        const subtasks = this.task?.subtasks || [];
        controls.append(
          label(
            '新建区间的 Subtask',
            select(
              subtasks.map((sub) => [sub.id, sub.label_en || sub.label_zh || sub.id]),
              this.subtask,
              '选择类型',
              (value) => {
                this.subtask = value;
                this.api.render();
              },
            ),
          ),
        );
        const index = this.document.segments.findIndex(
          (item) => item.segment_id === this.selected?.id,
        );
        const segment = this.document.segments[index];
        if (segment) {
          const corrective = el('input');
          corrective.type = 'checkbox';
          corrective.checked = !!segment.corrective;
          corrective.onchange = () =>
            this.change(() => {
              segment.corrective = corrective.checked;
            });
          const node = subtasks.find((item) => item.id === segment.subtask_id);
          controls.append(
            label('纠正或恢复动作', corrective),
            label(
              '固定指令',
              select(
                (node?.instructions || []).map((item) => [item.id, item.text]),
                segment.instruction_id,
                '选择指令',
                (id) => {
                  const item = node?.instructions.find((entry) => entry.id === id);
                  if (item)
                    this.change(() =>
                      Object.assign(segment, { instruction_id: id, instruction: item.text }),
                    );
                },
              ),
            ),
            button('在播放头切割', () => this.cut()),
            button(
              '与下一段合并',
              () => this.merge(index),
              !this.canMerge(segment, this.document.segments[index + 1]),
            ),
            button('删除语言标注', () =>
              this.change((doc) => {
                doc.segments.splice(index, 1);
                this.selected = null;
              }),
            ),
          );
        }
      }
      if (this.selected)
        controls.append(
          button('播放选中区间', () => this.api.play(this.selected.start, this.selected.end)),
          el('span', `${this.api.time(this.selected.start)} – ${this.api.time(this.selected.end)}`),
        );
      container.append(controls);
    }
  }

  window.datacollection.FragmentEditor = FragmentEditor;
})();
