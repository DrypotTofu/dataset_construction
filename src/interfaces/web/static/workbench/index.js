(() => {
  'use strict';

  const app = window.datacollection;
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const body = document.getElementById('workbench-body');
  const notice = document.getElementById('workbench-message');
  const captureAudit = document.getElementById('workbench-capture-audit');
  const steps = [...document.querySelectorAll('[data-stage]')];
  const jobPanel = document.getElementById('workbench-job');
  const managedJobs = ['alignment-auto', 'adjust-apply', 'episode-quality', 'dataset-generate'];
  const names = {
    unreviewed: '未验收',
    passed: '已通过',
    rework: '返工',
    excluded: '排除',
    stale: '需要重新验收',
  };
  const exportBlockers = {
    empty_episode: '系统未能构建可导出的帧',
    system_error: '仍有阻止导出的系统错误',
    stale: '来源已变更，需要重新运行系统检查',
    rework: 'Episode 正在返工',
    excluded: 'Episode 已排除',
    unreviewed: 'Episode 尚未验收',
  };
  const diagnosticStreams = new Map([
    ['endoscope.left', '左目内窥镜'], ['endoscope.right', '右目内窥镜'],
    ['wrist.action', '腕部相机'], ['wrist.arm_1', '机械臂 1 腕部相机'],
    ['wrist.arm_3', '机械臂 3 腕部相机'], ['robot.state', '机器人状态'],
    ['robot.action', '机器人动作'], ['PC → PLC', '采集电脑 → 机器人控制器'],
  ]);

  function renderDiagnosticItem(entry, {seekFn, formatTime} = {}) {
    const status = ['fail', 'warn', 'pass'].includes(entry.status) ? entry.status : 'warn';
    const card = el('article', undefined, `diag-card ${status}`);
    const header = el('div', undefined, 'diag-header');
    const badge = status === 'pass' ? '通过' : entry.error_code ? `[${entry.error_code}]` :
      status === 'fail' ? '错误' : '警告';
    header.append(el('span', badge, 'diag-code'), el('strong', entry.title || badge));
    if (entry.stream) header.append(el('span', diagnosticStreams.get(entry.stream) || entry.stream));
    if (entry.count != null) {
      const unit = entry.category === 'video' || entry.code === 'near_match_limit' ? '帧' : '项';
      header.append(el('span', `共 ${entry.count} ${unit}`));
    }
    card.append(header);
    if (entry.message) card.append(el('p', entry.message));
    const metric = (text, raw) => text ?? (typeof raw === 'number' || typeof raw === 'string' ? raw : null);
    const actual = metric(entry.actual_text, entry.actual);
    const threshold = metric(entry.threshold_text, entry.threshold);
    const metrics = [];
    if (actual != null) metrics.push(`实际：${actual}`);
    if (threshold != null) metrics.push(`阈值：${threshold}`);
    if (metrics.length) card.append(el('p', metrics.join(' · '), 'diag-metrics'));
    if (entry.suggestion) card.append(el('p', `处理建议：${entry.suggestion}`, 'diag-suggestion'));

    if (typeof seekFn === 'function') {
      const locations = (entry.samples || []).filter((sample) => sample.start_ns != null).slice(0, 5);
      if (!locations.length && entry.start_ns != null) locations.push(entry);
      if (locations.length) {
        const jumps = el('div', undefined, 'diag-jumps');
        locations.forEach((sample, index) => {
          const timeLabel = formatTime ? formatTime(sample.start_ns) : `${sample.start_ns} ns`;
          const jump = el('button', `${sample === entry ? `定位 #${index + 1}` : sample.label || `定位 #${index + 1}`} (${timeLabel})`);
          jump.type = 'button';
          jump.onclick = () => seekFn(sample.start_ns);
          jumps.append(jump);
        });
        card.append(jumps);
      }
    }

    const technical = el('details', undefined, 'diag-tech');
    const {code, error_code, start_ns, end_ns, detail} = entry;
    technical.append(el('summary', '技术详情'), el('pre', JSON.stringify({
      code, error_code, start_ns, end_ns, actual: entry.actual, threshold: entry.threshold, detail,
      samples: entry.samples,
    }, null, 2)));
    card.append(technical);
    return card;
  }

  app.renderDiagnosticItem = renderDiagnosticItem;

  function diagnosticList(entries, current, compact = false) {
    const list = el('div', undefined, compact ? 'diag-list compact' : 'diag-list');
    const editor = current.editor || current.cleaner;
    const options = editor ? {seekFn: (ns) => seek(editor.index(ns)),
                              formatTime: (ns) => fmtTime(editor.index(ns))} : {};
    list.append(...entries.map((entry) => renderDiagnosticItem(entry, options)));
    return list;
  }

  function setCaptureAudit(session, audit) {
    if (!captureAudit || model?.session !== session) return;
    const issues = audit?.issues || [];
    captureAudit.hidden = !issues.length;
    const key = JSON.stringify([session, issues]);
    if (captureAudit.dataset?.audit === key) return;
    if (captureAudit.dataset) captureAudit.dataset.audit = key;
    captureAudit.replaceChildren();
    captureAudit.open = audit?.ok === false;
    if (!issues.length) return;
    const summary = el('summary', `采后数据完整度审查（${audit.error_count} 项错误，${audit.warning_count} 项警告）`,
      audit.ok ? 'warn' : 'err');
    const list = el('div', undefined, 'diag-list compact');
    list.append(...issues.map((issue) => renderDiagnosticItem(issue)));
    captureAudit.append(summary, list);
  }

  function alignmentDiagnostics(container, current, quality, warnings) {
    const issues = (quality?.issues || []).filter((entry) => entry.title && entry.status !== 'pass');
    if (issues.length) container.append(diagnosticList(issues, current, true));
    const shown = new Set(issues.map((entry) => entry.message));
    for (const warning of warnings || []) {
      if (!shown.has(warning)) container.append(el('p', warning, 'workbench-warn'));
    }
  }

  let model,
    playEnd = null;

  function message(text) {
    notice.textContent = text;
  }

  function button(text, action, disabled = false) {
    const node = el('button', text);
    node.type = 'button';
    node.disabled = disabled;
    node.onclick = async () => {
      const current = model;
      try {
        await action();
      } catch (error) {
        if (model === current) message(error.message);
      }
    };
    return node;
  }

  function actions(...items) {
    const section = el('div', undefined, 'workbench-actions');
    section.append(...items);
    return section;
  }

  function label(text, node) {
    const control = el('label', text + ' ');
    control.append(node);
    return control;
  }

  function select(choices, value, placeholder, update) {
    const node = el('select');
    if (placeholder) {
      const option = new Option(placeholder, '');
      option.disabled = true;
      node.append(option);
    }
    for (const [key, text] of choices) node.append(new Option(text, key));
    if (value !== null && value !== undefined) node.value = value;
    else if (placeholder) node.value = '';
    if (node.selectedIndex < 0) node.selectedIndex = 0;
    node.onchange = () => update(node.value);
    return node;
  }

  function input(value, placeholder = '') {
    const field = el('input');
    field.value = value || '';
    field.placeholder = placeholder;
    return field;
  }

  const root = (current) => '/api/v1/sessions/' + encodeURIComponent(current.session);
  const alive = (current) => current === model;

  async function request(current, path, data, method = data === undefined ? 'GET' : 'POST') {
    const response = await fetch(root(current) + path, {
      method,
      headers: data === undefined ? {} : { 'Content-Type': 'application/json' },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    const text = await response.text();
    let result = null;
    if (text) {
      try {
        result = JSON.parse(text);
      } catch {
        if (response.ok) throw new Error('服务器返回了无效的 JSON 响应');
        result = text;
      }
    }
    if (!response.ok) {
      const detail = result && typeof result === 'object' ? result.detail || result : result;
      const reason =
        typeof detail === 'string' ? detail : detail && (detail.error || JSON.stringify(detail));
      throw new Error(`请求失败（HTTP ${response.status}）${reason ? '：' + reason : ''}`);
    }
    return result;
  }

  function time(row) {
    const bounds = (model?.cleaner || model?.editor)?.bounds;
    if (!bounds?.length) return fmtTime(row);
    const ns = BigInt(bounds[Math.max(0, Math.min(row, bounds.length - 1))]) - BigInt(bounds[0]);
    return `${(Number(ns) / 1e9).toFixed(3)} 秒（行 ${row}）`;
  }

  function seek(row) {
    if (!state.nRows) return;
    playEnd = null;
    stopPlay();
    showRow(row);
  }

  function play(start, end) {
    seek(start);
    playEnd = end - 1;
    if (end - start > 1) togglePlay();
  }

  const editorApi = {
    el,
    button,
    select,
    actions,
    label,
    message,
    render,
    time,
    seek,
    play,
    updateNavigation,
    row: () => state.row,
    save: saveAnnotations,
    changeVocabulary,
  };
  const cleanerApi = { ...editorApi, save: saveCleaning };

  function busy(current, ...kinds) {
    return app.jobs.activeFor(current.session).some((entry) => kinds.includes(entry.kind));
  }

  function dirty(current) {
    return current?.offsetDirty || current?.cleaner?.dirty || current?.editor?.dirty;
  }

  function canLeave() {
    if (model?.pendingWrite) {
      message('正在提交，请等待操作完成');
      return false;
    }
    return !dirty(model) || confirm('当前会话有未保存修改。放弃修改并切换？');
  }

  function updateNavigation() {
    const current = model;
    const available = {
      alignment: !!current?.session,
      cleaning: !!current?.alignment?.reviewed && !current.offsetDirty && !current.editor?.dirty,
      annotations:
        !!current?.alignment?.reviewed &&
        !!current.cleaning?.ready &&
        !current.offsetDirty &&
        !current.cleaner?.dirty,
      quality: !!current?.annotationsReady && !dirty(current),
      export: !!current?.annotationsReady && !dirty(current),
    };
    for (const node of steps) {
      node.disabled = !available[node.dataset.stage];
      if (node.dataset.stage === current?.stage) node.setAttribute('aria-current', 'step');
      else node.removeAttribute('aria-current');
    }
    document.getElementById('workbench-dirty').textContent = dirty(current) ? '有未保存修改' : '';
  }

  async function loadAlignment(current, versions = false) {
    const [alignment, revisions] = await Promise.all([
      request(current, '/workbench/alignment'),
      versions ? request(current, '/alignment/revisions') : Promise.resolve(null),
    ]);
    if (!alive(current)) return;
    const keyChanged = current.alignment && current.alignment.key !== alignment.key;
    if (keyChanged) {
      current.annotationsReady = false;
      current.cleaner = null;
      current.cleaning = null;
      current.editor = null;
      current.reports = [];
      current.export = null;
    }
    current.alignment = alignment;
    if (revisions) current.revisions = revisions;
    const available = alignmentStreams(current);
    const stream = available.some((item) => item.id === current.stream)
      ? current.stream : available[0]?.id;
    if (keyChanged || stream !== current.stream) resetOffset(current);
    current.stream = stream;
  }

  async function loadCleaning(current) {
    const data = await request(current, '/workbench/cleaning');
    if (!alive(current)) return;
    current.cleaning = data.cleaning;
    current.cleaner = new app.FragmentEditor(
      { ...data, mode: 'clean', base_revision: data.cleaning.revision },
      cleanerApi,
    );
  }

  async function loadEditor(current, vocabularyId = null) {
    const query = new URLSearchParams();
    if (vocabularyId) query.set('vocabulary', vocabularyId);
    const suffix = query.size ? '?' + query : '';
    const [data, catalog] = await Promise.all([
      request(current, '/workbench/annotations' + suffix),
      request(current, '/workbench/vocabularies'),
    ]);
    if (!alive(current)) return;
    current.vocabularies = catalog;
    current.editor = new app.FragmentEditor({ ...data, catalog }, editorApi);
    current.annotationsReady =
      data.annotations_ready &&
      data.cleaning.key === current.cleaning?.key &&
      data.document.vocabulary_lock?.sha256 === data.vocabulary.sha256;
  }

  async function changeVocabulary(vocabularyId) {
    const current = model;
    if (!current?.editor || vocabularyId === current.editor.vocabulary.vocabulary_id) return;
    if (
      current.editor.dirty &&
      !confirm('切换词表会重新载入 Task 和指令，并放弃当前未保存修改。继续？')
    ) {
      render();
      return;
    }
    try {
      await loadEditor(current, vocabularyId);
      if (!alive(current)) return;
      message('已切换词表；已有锁定标注需要选择新 Task，并显式启用词表迁移后保存');
      render();
    } catch (error) {
      if (alive(current)) message(error.message);
    }
  }

  async function loadReports(current) {
    const data = await request(current, '/workbench/quality');
    if (!alive(current)) return;
    current.reports = data.episodes;
    if (!data.episodes.some((item) => item.episode_id === current.qualitySelection)) {
      current.qualitySelection = data.episodes[0]?.episode_id;
    }
  }

  async function loadExport(current) {
    const data = await request(current, '/workbench/export');
    if (!alive(current)) return;
    const prior = current.export;
    if (prior?.source_key !== data.source_key || !current.exportSelection) {
      current.exportSelection = new Set(data.episodes.map((item) => item.episode_id));
    } else {
      const known = new Set(prior.episodes.map((item) => item.episode_id));
      const selected = current.exportSelection;
      current.exportSelection = new Set(
        data.episodes
          .map((item) => item.episode_id)
          .filter((id) => selected.has(id) || !known.has(id)),
      );
    }
    const schemeFields = ['format', 'format_version', 'episode_granularity',
      'instruction_level', 'video_codec', 'on_invalid'];
    const matches = data.schemes.filter((scheme) => schemeFields.every((field) => scheme[field] === data.profile[field]));
    const preferred = `${data.profile.format}_${data.profile.episode_granularity}`;
    const defaultScheme = (matches.find((scheme) => scheme.id === preferred) || matches[0])?.id || '';
    const available = new Set(data.schemes.map((scheme) => scheme.id));
    if (!defaultScheme) available.add('');
    const previous = current.exportOptions;
    const schemes = previous?.defaultScheme === defaultScheme
      ? new Set([...previous.schemes].filter((id) => available.has(id))) : new Set([defaultScheme]);
    current.exportOptions = {
      defaultScheme,
      schemes,
      custom: previous?.custom || false,
      outRoot: previous && previous.outRoot !== previous.defaultRoot ? previous.outRoot : data.export_root,
      defaultRoot: data.export_root,
    };
    current.export = data;
  }

  async function changeStage(stage) {
    const current = model;
    if (!current?.session || current.pendingWrite || current.stage === stage) return;
    if (current.offsetDirty && stage !== 'alignment') {
      message('请先应用或放弃当前对齐草稿');
      return;
    }
    if (current.cleaner?.dirty && ['annotations', 'quality', 'export'].includes(stage)) {
      message('请先保存视频清洗');
      return;
    }
    if (current.editor?.dirty && ['cleaning', 'quality', 'export'].includes(stage)) {
      message('请先保存任务标注');
      return;
    }
    const transition = ++current.transition;
    message('');
    if (stage === 'cleaning' && !current.cleaner) await loadCleaning(current);
    if (stage === 'annotations') {
      if (!current.cleaning?.ready) return;
      if (!current.editor) await loadEditor(current);
    }
    if (stage === 'quality') await loadReports(current);
    if (stage === 'export') await loadExport(current);
    if (!alive(current) || transition !== current.transition) return;
    current.stage = stage;
    render();
  }

  for (const node of steps)
    node.onclick = async () => {
      const current = model;
      try {
        await changeStage(node.dataset.stage);
      } catch (error) {
        if (alive(current)) message(error.message);
      }
    };

  async function open(session, { discardConfirmed = false } = {}) {
    if (!discardConfirmed && !canLeave()) return;
    app.setAlignmentPreview(null);
    const current = {
      session,
      stage: 'alignment',
      reports: [],
      filter: 'all',
      transition: 0,
      previewSeq: 0,
      delta: 0,
    };
    model = current;
    setCaptureAudit(session, null);
    playEnd = null;
    message('');
    render();
    if (!session) return;
    try {
      const tasks = await request(current, '/workbench/jobs');
      if (!alive(current)) return;
      for (const job of tasks.filter((item) => managedJobs.includes(item.kind))) {
        app.jobs.start(job, { session, kind: job.kind, label: job.label });
      }
      await loadAlignment(current, true);
      if (!alive(current)) return;
      if (current.alignment.reviewed) {
        await loadCleaning(current);
        if (alive(current) && current.cleaning?.ready) await loadEditor(current);
      }
      if (alive(current)) render();
    } catch (error) {
      if (alive(current)) message(error.message);
    }
  }

  function alignmentStreams(current) {
    const status = current.alignment;
    if (!status) return [];
    return status.streams.filter((stream) => status.adjustable_stream_ids?.includes(stream.id));
  }

  function activeStream(current) {
    return alignmentStreams(current)[0];
  }

  function resetOffset(current) {
    clearTimeout(current.previewTimer);
    current.previewTimer = null;
    current.offsetDirty = false;
    current.delta = 0;
    current.preview = null;
    current.comparison = null;
    current.previewSeq += 1;
    app.setAlignmentPreview(null);
  }

  function offsetMicroseconds(delta) {
    return Math.sign(delta) * Math.round(Math.abs(delta) * 1000);
  }

  function formatOffset(delta) {
    return (offsetMicroseconds(delta) / 1000 || 0).toFixed(3).replace(/\.?0+$/, '');
  }

  function setOffset(current, delta, updateField) {
    clearTimeout(current.previewTimer);
    current.previewTimer = null;
    current.delta = Number.isFinite(delta) ? delta : 0;
    current.offsetDirty = offsetMicroseconds(current.delta) !== 0;
    current.preview = current.comparison = null;
    current.previewSeq += 1;
    app.setAlignmentPreview(null);
    if (updateField) current.offsetInput.value = formatOffset(current.delta);
    message('');
    paintOffset(current);
    paintOffsetComparison(current);
    updateNavigation();
  }

  function paintOffset(current) {
    const delta = offsetMicroseconds(current.delta) / 1000;
    const target = '双目内窥镜';
    const direction = delta < 0 ? '提前' : delta > 0 ? '延后' : '无新增偏移';
    if (!current.offsetText) return;
    const text = delta ? `${target} ${direction} ${Math.abs(delta).toFixed(3)} ms` : direction;
    current.offsetText.textContent = text;
    current.offsetText.title = text;
    const running = busy(current, 'alignment-auto', 'adjust-apply');
    const locked = !!current.pendingWrite || running;
    current.alignmentStateLabel.textContent = alignmentStateLabel(current, running);
    if (current.apply) {
      current.apply.disabled = !current.preview || locked;
      current.apply.textContent = current.comparison?.can_force && !current.comparison.can_apply
        ? '强制应用当前调整' : '应用当前调整';
    }
    if (current.autoAlign) current.autoAlign.disabled = running || !!current.alignment.revision || current.offsetDirty;
    if (current.discardOffset) current.discardOffset.disabled = !current.offsetDirty || locked;
    if (current.reviewAlignment) current.reviewAlignment.disabled =
      locked || current.offsetDirty || !current.alignment.gate_ok || current.alignment.reviewed;
  }

  function paintOffsetComparison(current) {
    const { comparisonRange, comparisonDetails, comparison: result } = current;
    comparisonRange.hidden = comparisonDetails.hidden = !result;
    comparisonDetails.replaceChildren();
    if (!result) {
      comparisonDetails.open = false;
      return;
    }
    comparisonRange.textContent =
      `预览范围：第 ${result.window_rows[0].row}–${result.window_rows.at(-1).row} 行。` +
      '使用主视频区播放按钮连续循环检查，机器人曲线与状态随时间行同步。';
    comparisonDetails.append(el('summary', '查看前后对比与详细指标'), comparison(current));
  }

  function previewPlan(current, payload) {
    const streams = {};
    const affected = payload.affected_stream_ids;
    const affectedSet = Array.isArray(affected) && affected.length ? new Set(affected) : null;
    const robotRows = {};
    const {window_rows: rows} = payload;
    const joints = {};
    let hasJointData = false;
    for (const [index, row] of rows.entries()) {
      if (row.arms) {
        robotRows[row.row] = { arms: row.arms };
        for (const [arm, state] of Object.entries(row.arms)) {
          if (!state.joint_angles_deg) continue;
          hasJointData = true;
          for (const [joint, value] of Object.entries(state.joint_angles_deg)) {
            joints[arm] ||= {};
            joints[arm][joint] ||= Array(rows.length).fill(null);
            joints[arm][joint][index] = value;
          }
        }
      }
      for (const [id, match] of Object.entries(row.streams)) {
        if (affectedSet && !affectedSet.has(id)) continue;
        if (!streams[id]) streams[id] = {};
        streams[id][row.row] = match.sample_id || null;
      }
    }
    return {
      session: current.session,
      startRow: rows[0].row,
      endRow: rows.at(-1).row,
      streams,
      robotRows,
      motion: hasJointData ? { rows: rows.map((row) => row.row), joints } : null,
    };
  }

  function gateSummary(gate) {
    if (!gate) return '';
    const percent = (value) => (100 * value).toFixed(1) + '%';
    const details = [];
    if (gate.failures?.includes('robot_coverage') && Number.isFinite(gate.pose_coverage)) {
      details.push(`机器人覆盖率 ${percent(gate.pose_coverage)}（要求 ${percent(gate.min_robot_coverage)}）`);
    }
    if (Number.isFinite(gate.coverage)) {
      const label = '整段覆盖率';
      const baseline = Number.isFinite(gate.base_coverage)
        ? `（基线 ${percent(gate.base_coverage)}，允许下降 ${percent(gate.max_coverage_drop)}）`
        : '';
      details.push(label + ' ' + percent(gate.coverage) + baseline);
    }
    return details.join('，');
  }

  function requestForceReason(warning) {
    return prompt(warning + '\n请输入强制激活的理由。', '')?.trim();
  }

  async function forceActivate(current, revision) {
    if (current.pendingWrite || busy(current, 'alignment-auto', 'adjust-apply')) return;
    const reason = requestForceReason(`版本 ${revision} 未通过覆盖率门禁。激活后会保留质量未达标标记。`);
    if (!reason) return;
    current.pendingWrite = true;
    try {
      await request(current, `/alignment/revisions/${revision}/activate`, {
        force: true,
        force_reason: reason,
        base_revision: current.alignment.revision,
      }, 'POST');
      if (!alive(current)) return;
      resetOffset(current);
      await refreshAlignment(current);
    } finally {
      current.pendingWrite = false;
      if (alive(current)) render();
    }
  }

  async function previewOffset(current) {
    if (!current.offsetDirty || !Number.isFinite(current.delta)) return;
    const microseconds = offsetMicroseconds(current.delta);
    if (!Number.isSafeInteger(microseconds)) throw new Error('偏移超出可处理范围');
    const sequence = ++current.previewSeq;
    const at = state.row;
    const isCurrent = () => alive(current) && sequence === current.previewSeq;
    message('正在生成对齐预览，请稍候…');
    const grid = await request(current, '/alignment/row/' + at);
    if (!isCurrent()) return;
    const stream = activeStream(current);
    const match = grid.frame.streams[stream?.id];
    const pairTime = grid.frame.endoscope_reference_timestamp_ns;
    if (!match?.sample_id || !pairTime) {
      throw new Error('此行没有匹配的内窥镜帧对，请换一帧');
    }
    if (grid.revision !== current.alignment.revision)
      throw new Error('对齐版本已变化，请重新打开当前会话');
    const target = BigInt(pairTime) + BigInt(microseconds) * 1000n;
    const draft = {
      base_revision: grid.revision,
      scope: 'stereo_group',
      stage: 'camera',
      stream_id: stream.id,
      group_id: null,
      anchor_sample_id: match.sample_id,
      target_robot_timestamp_ns: target.toString(),
      created_by: 'operator',
      workbench_key: current.alignment.key,
    };
    const payload = await request(current, '/alignment/adjustments/preview', draft);
    if (!isCurrent()) return;
    if (!payload?.window_rows?.length) throw new Error('预览未返回可播放帧，请换一帧重试');
    const {gate, metrics} = payload.quality || {};
    const allowed = payload.can_apply === true || (gate && payload.can_force === true);
    current.comparison = payload;
    current.preview = allowed && payload.preview_proof ? { ...draft, preview_proof: payload.preview_proof } : null;
    app.setAlignmentPreview(previewPlan(current, payload));
    message(
      current.preview && payload.can_apply
        ? '调整后预览已载入主视频区。确认无误后可应用当前调整。'
        : !gate
          ? '已载入局部预览。当前服务未返回整段质量判定，请重启 Web 服务后重新预览。'
          : (current.preview ? '整段质量未达标，可修正偏移或填写理由后强制应用。'
            : '当前预览无法应用，请调整偏移后重新预览。')
            + ' ' + gateSummary({...gate, pose_coverage: metrics?.pose_coverage}),
    );
    if (current.stage === 'alignment' && current.offsetInput?.isConnected) {
      paintOffset(current);
      paintOffsetComparison(current);
    }
  }

  function runPreview(current) {
    clearTimeout(current.previewTimer);
    current.previewTimer = null;
    const request = previewOffset(current);
    const sequence = current.previewSeq;
    return request.catch((error) => {
      if (alive(current) && sequence === current.previewSeq) message(error.message);
    });
  }

  async function job(current, path, data) {
    if (current.pendingWrite) return;
    let result;
    current.pendingWrite = true;
    try {
      result = await request(current, path, data, 'POST');
    } finally {
      current.pendingWrite = false;
    }
    if (!alive(current)) return;
    current.lastJob = result.id;
    app.jobs.start(result, { session: current.session });
    render();
  }

  function comparison(current) {
    const result = current.comparison;
    const panel = el('div', undefined, 'workbench-comparison');
    if (!result) return panel;
    panel.append(
      el(
        'p',
        `预览播放位置有效率 ${(result.coverage_before * 100).toFixed(1)}% → ${(result.coverage_after * 100).toFixed(1)}%`,
      ),
    );
    const {gate, metrics} = result.quality || {};
    if (gate) panel.append(el('p', '整段门禁 · ' + gateSummary({...gate, pose_coverage: metrics?.pose_coverage})));
    if (Number.isFinite(metrics?.pose_coverage))
      panel.append(el('p', `整段机器人状态有效率 ${(metrics.pose_coverage * 100).toFixed(1)}%`));
    for (const [id, rate] of Object.entries(metrics?.camera_coverage || {})) {
      const baseline = metrics?.base_camera_coverage?.[id];
      const before = Number.isFinite(baseline) ? `${(baseline * 100).toFixed(1)}% → ` : '';
      panel.append(el('p', `${id} · ${before}${(rate * 100).toFixed(1)}%`));
    }
    const grid = el('div', undefined, 'workbench-preview-grid');
    for (const key of ['before', 'after']) {
      const col = el('div');
      const frame = result.frame[key];
      col.append(el('strong', key === 'before' ? '调整前' : '调整后'));
      for (const id of result.affected_stream_ids) {
        const match = frame.streams[id];
        if (!match?.sample_id) continue;
        const photo = el('img');
        photo.alt = id;
        photo.src =
          root(current) +
          '/alignment/image?' +
          new URLSearchParams({ stream_id: id, sample_id: match.sample_id });
        const figure = el('figure');
        const error = match.camera_error_ms;
        figure.append(
          photo,
          el(
            'figcaption',
            `${id} · 距腕机参考时刻 ` +
              (Number.isFinite(error) ? error.toFixed(3) : '—') +
              ' ms',
          ),
        );
        col.append(figure);
      }
      grid.append(col);
    }
    panel.append(grid);
    if (result.over_gap_count || result.out_of_range_ranges.length) {
      panel.append(
        el(
          'p',
          `新增超差位置 ${result.over_gap_count} · 超差、缺失或越界区间 ${result.out_of_range_ranges.length}`,
          'workbench-warn',
        ),
      );
    }
    alignmentDiagnostics(panel, current, result.quality, result.warnings);
    return panel;
  }

  function alignmentStateLabel(current, running) {
    const status = current.alignment;
    return running
      ? '重建中'
      : !status.ready
        ? '未分析'
        : !status.gate_ok
          ? '需要处理'
          : current.preview
            ? (current.comparison?.can_apply ? '可以应用' : '可强制应用')
            : current.offsetDirty
              ? '调整中'
              : status.reviewed
                ? '已生效'
                : '待复核';
  }

  function renderAlignment(current) {
    current.apply = current.discardOffset = current.reviewAlignment = current.autoAlign = null;
    const status = current.alignment;
    if (!status) return body.append(el('p', '正在载入对齐状态'));
    const running = busy(current, 'alignment-auto', 'adjust-apply');
    current.alignmentStateLabel = el('strong', alignmentStateLabel(current, running));
    const referenceLabel = status.ready ? '参考时间 · 双腕曝光中点' : '';
    body.append(actions(current.alignmentStateLabel, el('span', referenceLabel)));
    if (!status.ready) {
      if (state.nRows > 0) {
        body.append(el('p', '当前会话已有对齐网格，但未通过当前规则校验。若网格由旧版规则生成，请点击「开始自动对齐」重新生成。' +
          '若浏览器仍连接更新前的 Web 服务，请关闭旧启动窗口，重新启动 Web 平台，并刷新新端口的页面。', 'workbench-warn'));
      }
      body.append(
        button('开始自动对齐', () => job(current, '/workbench/alignment/auto', {}), running),
      );
      return;
    }
    if (!status.gate_ok) {
      const mixedVersion = status.quality?.ok && status.quality?.gate?.stage &&
        typeof status.forced !== 'boolean';
      const warning = mixedVersion
        ? '当前 Web 服务使用旧版对齐规则。请关闭旧启动窗口并重新启动，再完成时间对齐。'
        : status.forced ? '当前版本已强制激活，质量未达标。处理后再提交对齐复核。'
          : '对齐版本或质量报告需重新处理';
      body.append(el('p', warning, 'workbench-warn'));
    }
    alignmentDiagnostics(body, current, status.quality, status.quality?.warnings);

    if (!activeStream(current)) {
      body.append(el('p', '当前会话没有可调整的内窥镜帧对'));
      return;
    }
    body.append(el('p', '自动对齐以双腕曝光中点为参考。人工调整会一起移动两路内窥镜，再重新匹配帧对。负值提前，正值延后。'));

    const offsetInput = input(formatOffset(current.delta));
    Object.assign(offsetInput, {
      type: 'number',
      step: '0.001',
      disabled: running,
      title: '输入相对当前版本的毫秒偏移，停顿后自动预览',
    });
    offsetInput.oninput = () => {
      setOffset(current, Number(offsetInput.value), false);
      if (current.offsetDirty) current.previewTimer = setTimeout(() => {
        if (alive(current)) runPreview(current);
      }, 450);
    };
    offsetInput.onchange = () => {
      if (current.previewTimer != null) runPreview(current);
    };
    offsetInput.onkeydown = (event) => {
      if (event.key === 'Enter' && current.previewTimer != null) {
        event.preventDefault();
        runPreview(current);
      }
    };
    current.offsetInput = offsetInput;
    current.offsetText = el('span', undefined, 'workbench-offset-status');
    body.append(
      actions(
        label('偏移 (ms)', offsetInput),
        current.offsetText,
        ...[-10, -1, 1, 10].map((value) =>
          button(
            (value > 0 ? '+' : '') + value + ' ms',
            () => {
              setOffset(current, current.delta + value, true);
              runPreview(current);
            },
            running,
          ),
        ),
        ...[-1, 1].map((value) =>
          button(
            (value > 0 ? '+' : '') + value + ' 帧',
            () => {
              setOffset(current, current.delta + (value * 1e3) / (status.fps || playbackFps), true);
              runPreview(current);
            },
            running,
          ),
        ),
        button('上一变化点', () => jumpChange(current, -1), running),
        button('下一变化点', () => jumpChange(current, 1), running),
      ),
    );
    current.comparisonRange = el('p');
    body.append(current.comparisonRange);
    current.apply = button('应用当前调整', async () => {
      const draft = current.preview;
      if (!draft) return;
      if (current.comparison?.can_force && !current.comparison.can_apply) {
        const reason = requestForceReason('整段对齐覆盖下降超过阈值。强制应用后，新版本仍会标记为质量未达标。');
        if (!reason) return;
        await job(current, '/alignment/adjustments?background=true', {...draft, force: true, force_reason: reason});
        return;
      }
      const linkage = '，同时应用到内窥镜左右目';
      if (!confirm(current.offsetText.textContent + linkage + '。重建并应用这个调整？')) return;
      await job(current, '/alignment/adjustments?background=true', draft);
    });
    current.discardOffset = button('放弃调整', () => {
      resetOffset(current);
      message('');
      render();
    });
    body.append(actions(current.discardOffset, current.apply));
    current.comparisonDetails = el('details');
    body.append(current.comparisonDetails);

    const revisions = current.revisions?.revisions || [];
    const version = select(
      [
        ['0', '自动版本'],
        ...revisions
          .filter((item) => item.quality_ok || item.forced || item.can_force)
          .map((item) => [String(item.revision), '版本 ' + item.revision
            + (item.quality_ok ? '' : item.forced ? '（已强制激活过）' : '（质量未达标）')]),
      ],
      String(status.revision),
      null,
      () => {},
    );
    async function switchVersion(suffix) {
      if (current.offsetDirty && !confirm('放弃当前偏移草稿并切换对齐版本？')) return;
      await request(current, '/alignment/' + suffix, {}, 'POST');
      if (!alive(current)) return;
      resetOffset(current);
      await refreshAlignment(current);
    }
    async function activateSelected() {
      const item = revisions.find((entry) => String(entry.revision) === version.value);
      if (item?.can_force && !item.quality_ok && !item.forced) {
        await forceActivate(current, item.revision);
        return;
      }
      await switchVersion('revisions/' + version.value + '/activate');
    }
    current.autoAlign = button('重新自动对齐', () => job(current, '/workbench/alignment/auto', {}));
    const advanced = el('details');
    advanced.append(
      el('summary', '高级操作'),
      actions(
        current.autoAlign,
        button(
          '刷新状态',
          async () => {
            await open(current.session);
          },
          running,
        ),
        label('对齐版本', version),
        button(
          '切换版本',
          activateSelected,
          running,
        ),
        button('撤销', () => switchVersion('undo'), running || !status.revision),
        button('重做', () => switchVersion('redo'), running),
      ),
    );
    body.append(advanced);

    const metrics = el('div', undefined, 'workbench-streams');
    const poseCoverage = status.quality?.metrics?.pose_coverage;
    if (Number.isFinite(poseCoverage))
      metrics.append(el('p', `整段机器人状态有效率 ${(poseCoverage * 100).toFixed(1)}%`));
    for (const entry of alignmentStreams(current)) {
      const metric = entry.camera_error_ms;
      const offset = entry.camera_offset_ns;
      const error = Number(metric?.p95 ?? metric?.p95_ms);
      const direction = offset < 0 ? '提前' : offset > 0 ? '延后' : '偏移';
      metrics.append(
        el(
          'p',
          `${entry.id} · 有效覆盖 ${(100 * (entry.coverage || 0)).toFixed(1)}% · ` +
            `${direction} ${(Math.abs(Number(offset)) / 1e6).toFixed(3)} ms` +
            (Number.isFinite(error)
              ? ` · P95 距腕机参考时刻 ${error.toFixed(3)} ms`
              : ''),
        ),
      );
    }
    const review = async () => {
      if (!alive(current) || current.pendingWrite) return;
      if (current.offsetDirty || busy(current, 'alignment-auto', 'adjust-apply')) {
        throw new Error('请先应用或放弃当前对齐调整');
      }
      current.pendingWrite = true;
      body.inert = true;
      try {
        const result = await request(current, '/workbench/alignment', {
          key: status.key,
          streams: status.streams.map((item) => item.id),
        });
        if (!alive(current)) return;
        current.alignment = result;
        if (result.reviewed && !current.cleaner) await loadCleaning(current);
      } finally {
        current.pendingWrite = false;
        if (alive(current)) render();
      }
    };
    current.reviewAlignment = button('完成时间对齐', review);
    body.append(metrics, actions(current.reviewAlignment));
    paintOffset(current);
    paintOffsetComparison(current);
  }

  async function jumpChange(current, direction) {
    const result = await request(
      current,
      '/workbench/alignment/change-point?' +
        new URLSearchParams({
          row: state.row,
          direction,
        }),
    );
    if (!alive(current)) return;
    if (result.row === null) message('这个方向没有更多变化点');
    else seek(result.row);
  }

  async function refreshAlignment(current) {
    if (!alive(current)) return;
    await loadAlignment(current, true);
    if (!alive(current)) return;
    app.events.emit('alignment.changed', { session: current.session, reason: 'workbench' });
    if (!current.alignment.reviewed) current.stage = 'alignment';
    render();
  }

  async function saveCleaning(complete) {
    const current = model;
    const cleaner = current.cleaner;
    if (current.pendingWrite) return;
    current.pendingWrite = true;
    render();
    try {
      if (cleaner.dirty || !current.cleaning.ready) {
        const { kept_ranges, excluded_ranges, exclusion_reasons } = cleaner.document;
        const [start, end] = cleaner.span(cleaner.document.trim);
        const trim = { start_ns: cleaner.bounds[start], end_ns: cleaner.bounds[end] };
        const data = await request(
          current,
          '/workbench/cleaning',
          {
            key: current.alignment.key,
            base_revision: cleaner.base,
            trim,
            kept_ranges,
            excluded_ranges,
            exclusion_reasons,
          },
          'PUT',
        );
        if (!alive(current)) return;
        if (current.cleaning.key !== data.key) {
          current.annotationsReady = false;
          current.editor = null;
          current.reports = [];
          current.export = null;
        }
        current.cleaning = data;
        cleaner.saved({ document: { ...cleaner.document, trim }, base_revision: data.revision });
        message('已保存视频清洗范围');
      }
    } finally {
      current.pendingWrite = false;
      if (alive(current)) render();
    }
    if (complete && alive(current)) await changeStage('annotations');
  }

  async function saveAnnotations(complete) {
    const current = model;
    const editor = current.editor;
    if (current.pendingWrite) return;
    if (editor.splitPoints != null) throw new Error('请先生成子任务区间或退出分割点模式');
    if (!editor.document.task) throw new Error('请先选择 Task 及指令');
    current.pendingWrite = true;
    render();
    try {
      if (editor.dirty || !current.annotationsReady) {
        const data = await request(
          current,
          '/workbench/annotations',
          {
            key: current.alignment.key,
            cleaning_key: current.cleaning?.key,
            base_revision: editor.base,
            document: editor.document,
            vocabulary_id: editor.vocabulary.vocabulary_id,
            migrate_vocabulary: editor.migrate,
          },
          'PUT',
        );
        if (!alive(current)) return;
        editor.saved(data);
        current.annotationsReady = true;
        current.export = null;
        current.reports = [];
        app.events.emit('annotations.saved', { session: current.session, document: data.document });
        message('已保存标注版本 ' + editor.base);
      }
    } finally {
      current.pendingWrite = false;
      if (alive(current)) render();
    }
    if (complete && alive(current)) {
      await changeStage('quality');
      if (
        alive(current) &&
        (!current.reports.length || current.reports.every((item) => item.status === 'stale'))
      ) {
        await job(current, '/workbench/quality', {});
      }
    }
  }

  function renderQuality(current) {
    const statuses = [
      ['all', '全部'],
      ['fail', '有错误'],
      ['warn', '有警告'],
      ['human_passed', '人工审核通过'],
      ...Object.entries(names),
    ];
    const controls = actions(
      label(
        '筛选',
        select(statuses, current.filter, null, (key) => {
          current.filter = key;
          render();
        }),
      ),
      button(
        '运行系统检查',
        () => job(current, '/workbench/quality', {}),
        busy(current, 'episode-quality'),
      ),
    );
    body.append(controls);
    const filtered = current.reports.filter(
      (item) =>
        item.status === current.filter ||
        current.filter === 'all' ||
        (current.filter === 'human_passed' && item.human_review?.passed) ||
        item.checks.some((check) => check.status === current.filter),
    );
    const section = el('div', undefined, 'workbench-quality');
    const list = el('div', undefined, 'workbench-candidates');
    for (const [i, entry] of current.reports.entries()) {
      if (!filtered.includes(entry)) continue;
      const errors = entry.checks.filter((check) => check.status === 'fail').length;
      const item = button(
        `Episode ${i + 1} · ${names[entry.status]} · ${entry.n_samples} 帧 · ${errors} 个错误` +
          (entry.human_review?.passed ? ' · 人工审核通过' : ''),
        () => {
          current.qualitySelection = entry.episode_id;
          seek(current.editor.index(entry.start_ns));
          render();
        },
      );
      item.setAttribute('aria-pressed', entry.episode_id === current.qualitySelection);
      list.append(item);
    }
    if (!list.children.length) list.append(el('p', '当前筛选没有 Episode'));
    section.append(list);
    const item =
      filtered.find((entry) => entry.episode_id === current.qualitySelection) || filtered[0];
    if (!item) return body.append(section);
    const detail = el('div', undefined, 'workbench-quality-detail');
    const start = current.editor.index(item.start_ns),
      end = current.editor.index(item.end_ns);
    detail.append(
      actions(
        el('strong', names[item.status]),
        ...(item.human_review?.passed ? [el('span', '人工审核通过')] : []),
        el('span', item.is_complete_task ? '完整任务' : '连续片段'),
        button('开头', () => seek(start)),
        button('中间', () => seek(Math.floor((start + end) / 2))),
        button('结尾', () => seek(end - 1)),
        button('连续播放', () => play(start, end)),
      ),
    );
    for (const [status, title] of [
      ['fail', '错误'],
      ['warn', '警告'],
      ['pass', '通过项'],
    ]) {
      const checks = item.checks.filter((check) => check.status === status);
      if (!checks.length) continue;
      const group = el('details');
      group.open = status !== 'pass';
      group.append(el('summary', `${title}（${checks.length}）`));
      group.append(diagnosticList(checks, current));
      detail.append(group);
    }
    const source = el('details');
    source.append(
      el('summary', '来源与验收记录'),
      el('pre', JSON.stringify({ source: item.source, decisions: item.decisions || [],
        human_review: item.human_review }, null, 2)),
    );
    const acknowledge = el('input');
    acknowledge.type = 'checkbox';
    const reason = input('', '返工或排除原因');
    const stage = select(
      [
        ['alignment', '时间对齐'],
        ['cleaning', '视频清洗'],
        ['annotations', '任务标注'],
      ],
      null,
      '返回阶段',
      () => {},
    );
    const actionsDisabled = item.status === 'stale' || dirty(current);
    const humanReview = button(item.human_review?.passed ? '撤销人工审核通过' : '标记人工审核通过',
      async () => {
        if (!alive(current) || current.pendingWrite) return;
        current.pendingWrite = true;
        body.inert = true;
        try {
          await request(current, '/workbench/quality/human-review', {
            key: item.source_key,
            episode_id: item.episode_id,
            passed: !item.human_review?.passed,
          }, 'PUT');
          if (alive(current)) await loadReports(current);
        } finally {
          current.pendingWrite = false;
          if (alive(current)) render();
        }
      }, actionsDisabled);
    async function decide(decision) {
      if (!alive(current) || current.pendingWrite) return;
      const reworkStage = stage.value;
      if (decision === 'rework' && !reworkStage) return;
      current.pendingWrite = true;
      body.inert = true;
      try {
        await request(current, '/workbench/quality/decision', {
          key: item.source_key,
          episode_id: item.episode_id,
          decision,
          reason: reason.value,
          stage: reworkStage,
          acknowledge: acknowledge.checked,
        });
        if (!alive(current)) return;
        await loadReports(current);
      } finally {
        current.pendingWrite = false;
        if (alive(current)) body.inert = false;
      }
      if (!alive(current)) return;
      if (decision === 'rework') await changeStage(reworkStage);
      render();
    }
    const rework = button('返工', () => decide('rework'), actionsDisabled || !stage.value);
    stage.onchange = () => {
      rework.disabled = actionsDisabled || !stage.value;
    };
    const warns = item.checks.some((check) => check.status === 'warn');
    const fails = item.checks.some((check) => check.status === 'fail');
    const pass = button(
      '通过当前 Episode',
      () => decide('passed'),
      fails || warns || actionsDisabled || item.status === 'excluded' || item.status === 'passed',
    );
    acknowledge.onchange = () => {
      pass.disabled =
        !acknowledge.checked ||
        fails ||
        actionsDisabled ||
        item.status === 'excluded' ||
        item.status === 'passed';
    };
    detail.append(source);
    if (item.human_review?.passed && item.export_eligibility?.blocker)
      detail.append(el('p', exportBlockers[item.export_eligibility.blocker]));
    if (warns) detail.append(label('我已知悉当前 Episode 的警告', acknowledge));
    detail.append(
      actions(
        humanReview,
        pass,
        reason,
        stage,
        rework,
        item.status === 'excluded'
          ? button('取消排除', () => decide('unreviewed'), actionsDisabled)
          : button('排除 Episode', () => decide('excluded'), actionsDisabled),
      ),
    );
    section.append(detail);
    body.append(
      section,
      button(
        '进入生成数据集',
        () => changeStage('export'),
        !current.reports.some((entry) => entry?.export_eligibility?.method || entry?.human_review?.passed),
      ),
    );
  }

  function renderExport(current) {
    const data = current.export;
    if (!data) return;
    const selection = current.exportSelection;
    const list = el('div', undefined, 'workbench-candidates');
    for (const [i, entry] of data.episodes.entries()) {
      const box = el('input');
      box.type = 'checkbox';
      box.checked = selection.has(entry.episode_id);
      box.onchange = () => {
        if (box.checked) selection.add(entry.episode_id);
        else selection.delete(entry.episode_id);
        render();
      };
      list.append(
        label(
          `Episode ${i + 1} · ${entry.is_complete_task ? '完整任务' : '连续片段'} · ${entry.n_samples} 帧` +
            (entry.export_eligibility?.method === 'human_review' ? ' · 人工审核通过' : ''),
          box,
        ),
      );
    }
    const selected = data.episodes.filter((item) => selection.has(item.episode_id));
    const frames = selected.reduce((total, item) => total + item.n_samples, 0);
    const complete = selected.filter((item) => item.is_complete_task).length;
    body.append(
      el(
        'p',
        `${selected.length} 个 Episode · ${frames} 帧 · ${(frames / data.fps).toFixed(2)} 秒 · ` +
          `${complete} 个完整任务 / ${selected.length - complete} 个连续片段`,
      ),
      list,
    );
    if (!data.episodes.length) body.append(el('p', '当前版本没有可生成的 Episode'));
    for (const entry of data.blocked_human_episodes || []) {
      const eligibility = entry?.export_eligibility;
      if (!eligibility) continue;
      const details = el('details');
      const blocker = eligibility.blocker;
      details.append(el('summary', `人工审核通过 · ${entry.n_samples} 帧 · ${exportBlockers[blocker]}`));
      const issues = entry.export_diagnostics || eligibility.blocking_checks || [];
      if (issues.length) details.append(diagnosticList(issues, current));
      details.append(button('查看质量验收', async () => {
        current.filter = 'all';
        current.qualitySelection = entry.episode_id;
        await changeStage('quality');
      }));
      body.append(details);
    }
    const p = data.profile;
    body.append(
      el(
        'p',
        `目标 ${data.target} · LeRobot v${p.format_version} · ${data.fps} Hz · ${p.video_codec} · 无效值策略 ${p.on_invalid}`,
      ),
    );
    const sizes = Object.entries(p.image_sizes).map(
      ([id, [height, width]]) => `${id} ${width}×${height}`,
    );
    if (sizes.length) body.append(el('p', sizes.join(' · ')));
    const estimate =
      ((frames / data.fps) * data.estimated_video_mbps_per_stream * sizes.length) / 8;
    body.append(
      el('p', `预计编码视频约 ${estimate.toFixed(1)} MB · 保留 Episode IR 与 state/action 数据`),
    );
    const options = current.exportOptions;
    const schemeList = el('div', undefined, 'export-schemes');
    const schemes = options.defaultScheme ? data.schemes : [
      { ...p, id: '', name: '会话当前方案', description: '沿用当前会话配置写入版本目录。' },
      ...data.schemes,
    ];
    const boxes = new Map();
    for (const scheme of schemes) {
      const option = app.exportSchemeOption(scheme, options.schemes.has(scheme.id), (checked) => {
        if (checked) {
          if (scheme.id) options.schemes.delete('');
          else options.schemes.clear();
          options.schemes.add(scheme.id);
        } else options.schemes.delete(scheme.id);
        updateDestination();
      });
      boxes.set(scheme.id, option.querySelector('input'));
      schemeList.append(option);
    }
    const destination = el('select');
    destination.append(new Option(`会话目录（默认 ${data.target}）`, 'session'), new Option('自定义导出目录', 'custom'));
    destination.onchange = () => {
      options.custom = destination.value === 'custom';
      updateDestination();
    };
    body.append(el('p', '导出方案（可多选）'), schemeList, actions(label('输出目标', destination)));
    const outRoot = el('input', undefined, 'export-root-input');
    outRoot.type = 'text';
    outRoot.spellcheck = false;
    outRoot.value = options.outRoot;
    outRoot.setAttribute('aria-label', '自定义导出目录');
    const customRoot = actions(el('span', '导出根目录'), outRoot);
    const customHint = el('p', '指定方案时，输出到导出根目录下的「会话名 / 批次名」；会话版本目录仅适用于当前默认方案。');
    body.append(customRoot, customHint);
    const latestOut = current.lastExportOut || data.last_export?.out;
    if (latestOut) body.append(el('p', `最近生成目录：${latestOut}`, 'export-path'));
    if (data.last_export) {
      const last = data.last_export;
      const detail = el('details');
      detail.append(
        el('summary', last.stale ? '最近生成已过期' : '最近生成已通过官方回读'),
        el('pre', JSON.stringify(last, null, 2)),
      );
      body.append(detail);
    }
    const generate = button('生成数据集', () => {
      const requestBody = { key: data.source_key, episodes: selected.map((item) => item.episode_id) };
      if (destination.value === 'custom') {
        requestBody.schemes = [...options.schemes];
        requestBody.out_root = options.outRoot.trim();
      }
      return job(current, '/workbench/export', requestBody);
    });
    function updateDestination() {
      for (const [id, box] of boxes) box.checked = options.schemes.has(id);
      const legacy = options.schemes.size === 1 && options.schemes.has(options.defaultScheme);
      const profileOnly = options.schemes.has('');
      const custom = !profileOnly && (!legacy || options.custom);
      destination.options[0].disabled = !legacy;
      destination.options[1].disabled = profileOnly;
      destination.value = custom ? 'custom' : 'session';
      customRoot.hidden = customHint.hidden = !custom;
      generate.disabled = !selected.length || !options.schemes.size || dirty(current) ||
        busy(current, 'dataset-generate') || (custom && !options.outRoot.trim());
    }
    outRoot.oninput = () => {
      options.outRoot = outRoot.value;
      updateDestination();
    };
    updateDestination();
    body.append(generate);
  }

  function renderJob(current) {
    jobPanel.replaceChildren();
    if (!current?.session) return;
    const entry =
      app.jobs.get(current.lastJob) ||
      app.jobs.activeFor(current.session).find((item) => managedJobs.includes(item.kind));
    if (!entry) return;
    const result = entry.alignment;
    const blocked = entry.status === 'done' && result?.qualityOk === false;
    const active = result?.revision != null && result.revision === current.alignment?.revision;
    const status = blocked
      ? [
          '重建完成，质量未达标',
          gateSummary(result.summary),
          result.revision == null ? '' : `版本 ${result.revision} ${active
            ? '已强制激活' : result.activated ? '已切离' : '未激活'}`,
        ].filter(Boolean).join(' · ')
      :
      entry.status === 'done'
        ? '已完成'
        : entry.terminal
          ? [entry.stage, entry.error || '失败'].filter(Boolean).join(' · ')
          : (entry.stage || '运行中') + (entry.progress == null ? '' : ` ${entry.progress}%`);
    const details = el('details');
    details.open = !!current.logOpen;
    const log = el('pre', current.logText || '');
    details.append(el('summary', '任务日志'), log);
    details.ontoggle = async () => {
      if (!alive(current) || !details.isConnected) return;
      current.logOpen = details.open;
      if (!details.open) return;
      try {
        const text = await app.jobs.log(entry.id);
        if (alive(current) && details.isConnected && details.open)
          log.textContent = current.logText = text;
      } catch (error) {
        if (alive(current) && details.isConnected && details.open)
          log.textContent = '无法读取任务日志: ' + error.message;
      }
    };
    jobPanel.append(
      actions(
        el('span', entry.label + ' · ' + status),
        button(
          '取消任务',
          () => app.jobs.cancel(entry.id),
          entry.terminal || entry.cancelRequested,
        ),
        ...(blocked && result.canForce && !result.activated && !active
          ? [button('仍要激活', () => forceActivate(current, result.revision),
            current.pendingWrite || busy(current, 'alignment-auto', 'adjust-apply'))] : []),
      ),
      ...(entry.status === 'done' && entry.out ? [el('p', `输出目录：${entry.out}`, 'export-path')] : []),
      details,
    );
  }

  function render() {
    const current = model;
    updateNavigation();
    body.replaceChildren();
    if (current?.session) {
      if (current.stage === 'alignment') renderAlignment(current);
      else if (current.stage === 'cleaning')
        current.cleaner?.render(body, current.alignment.streams);
      else if (current.stage === 'annotations')
        current.editor?.render(body, current.alignment.streams);
      else if (current.stage === 'quality') renderQuality(current);
      else renderExport(current);
      body.inert = !!current.pendingWrite;
    } else {
      body.inert = false;
      body.append(el('p', '请选择 Session'));
    }
    renderJob(current);
  }

  app.events.on('job.changed', ({ entry, terminal }) => {
    const current = model;
    if (!current?.session || entry.session !== current.session || !managedJobs.includes(entry.kind))
      return;
    if (!current.lastJob || !terminal) current.lastJob = entry.id;
    if (!terminal) return renderJob(current);
    if (entry.kind === 'dataset-generate' && entry.status === 'done') current.lastExportOut = entry.out;
    renderJob(current);
    (async () => {
      if (entry.status === 'done') {
        if (entry.kind === 'adjust-apply' && entry.alignment && !entry.alignment.activated) {
          await loadAlignment(current, true);
          if (alive(current)) message(entry.alignment.qualityOk
            ? '重建完成，当前版本保持不变' : '重建完成，质量未达标，新版本未激活');
        } else if (['adjust-apply', 'alignment-auto'].includes(entry.kind)) {
          resetOffset(current);
          await refreshAlignment(current);
        } else if (entry.kind === 'episode-quality') {
          await loadReports(current);
          if (alive(current) && current.stage === 'export') await loadExport(current);
        } else if (current.stage === 'export') await loadExport(current);
      }
      if (alive(current)) render();
    })().catch((error) => {
      if (alive(current)) message(error.message);
    });
  });

  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented || event.isComposing ||
        document.querySelector('dialog[open], #batch-export-dialog:not([hidden]), #pipe-dialog:not([hidden]), #root-dialog:not([hidden]), #acq-dialog:not([hidden])')) return;
    if (event.target.closest?.('input, select, textarea, [contenteditable]')) return;
    const editor =
      model?.stage === 'cleaning'
        ? model.cleaner
        : model?.stage === 'annotations'
          ? model.editor
          : null;
    if (!editor) return;
    const key = event.key.toLowerCase();
    if (model.stage === 'annotations' && editor.splitPoints !== null &&
        !event.ctrlKey && !event.metaKey && !event.altKey && (key === 'm' || key === 'backspace')) {
      event.preventDefault();
      if (event.repeat) return;
      if (key === 'm') editor.insertSplitPoint(editor.api.row());
      else editor.deleteSplitPoint();
      return;
    }
    if (!event.ctrlKey) return;
    if (key === 'z' || key === 'y') {
      event.preventDefault();
      const redo = key === 'y' || event.shiftKey;
      editor.history(redo ? editor.redo : editor.undo, redo ? editor.undo : editor.redo);
    }
  });

  window.addEventListener('beforeunload', (event) => {
    if (dirty(model)) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  app.workbench = {
    open,
    canLeave,
    setCaptureAudit,
    focusJob(entry) {
      model.lastJob = entry.id;
      model.logOpen = true;
      renderJob(model);
      jobPanel.scrollIntoView({ block: 'nearest' });
    },
    playhead(row) {
      if (playEnd !== null && row >= playEnd) {
        const end = playEnd;
        playEnd = null;
        stopPlay();
        if (row !== end) showRow(end);
      }
      if (model?.stage === 'cleaning') model.cleaner?.paintPlayhead(row);
      else if (model?.stage === 'annotations') model.editor?.paintPlayhead(row);
    },
  };
  open(null);
})();
