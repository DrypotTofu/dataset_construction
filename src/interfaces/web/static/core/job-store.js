/* Global background-job registry.
 *
 * The review dialog used to own `jobId` and stop polling as soon as it closed,
 * while the main pipeline kept a second `pipelineJob` variable.  Jobs now live
 * here for the lifetime of the page: closing/reopening a dialog neither loses
 * the job nor leaves two sources of truth.  Every mutation emits
 * `job.changed`; the main page renders a compact global indicator and each
 * panel reads the same entry.
 *
 * The server contract is the existing `/api/pipeline/{id}/status` endpoint
 * (status: running|done|error, label, started_at, elapsed_s, exit_code, error).
 */
(function (global) {
  'use strict';
  const bus = (global.datacollection && global.datacollection.events) || { emit() {} };
  const entries = new Map();
  const timers = new Map();
  const polling = new Set();

  function labelFor(job) {
    return (job && (job.label || job.kind)) || '后台任务';
  }

  function start(job, meta) {
    meta = meta || {};
    const id = job && job.id;
    if (!id) throw new Error('job id missing');
    let entry = entries.get(id);
    if (!entry) {
      entry = {
        id,
        label: meta.label || labelFor(job),
        session: meta.session || null,
        kind: meta.kind || (job && job.kind) || 'job',
        status: 'running',
        terminal: false,
        startedAt: Number(job.started_at) || Date.now() / 1000,
        elapsedS: job.elapsed_s || null,
        exitCode: null,
        error: null,
        log: '',
        cancelRequested: false,
        seenAt: Date.now(),
      };
      entries.set(id, entry);
    } else {
      if (meta.label) entry.label = meta.label;
      if (meta.session) entry.session = meta.session;
      if (meta.kind) entry.kind = meta.kind;
    }
    emit(entry);
    schedule(id);
    return entry;
  }

  function adopt(id, meta) {
    const existing = entries.get(id);
    if (existing) {
      if (meta && meta.session) existing.session = meta.session;
      schedule(id);
      return existing;
    }
    return start({ id, label: meta && meta.label }, meta);
  }

  async function poll(id) {
    const entry = entries.get(id);
    if (!entry || entry.terminal || polling.has(id)) return;
    polling.add(id);
    try {
      const response = await fetch('/api/pipeline/' + encodeURIComponent(id) + '/status');
      if (response.status === 404) {
        entry.pollErrors = (entry.pollErrors || 0) + 1;
        if (entry.pollErrors >= 4) {
          entry.status = 'error';
          entry.terminal = true;
          entry.error = '任务不存在或服务已重启';
          emit(entry);
          return;
        }
      } else if (!response.ok) {
        throw new Error('status ' + response.status);
      } else {
        const status = await response.json();
        entry.pollErrors = 0;
        entry.label = status.label || entry.label;
        entry.elapsedS = status.elapsed_s;
        entry.stage = status.stage;
        entry.progress = status.progress;
        entry.exitCode = status.exit_code;
        entry.error = status.error || null;
        if (status.status === 'running') {
          entry.status = 'running';
        } else if (status.status === 'done') {
          entry.status = 'done';
          entry.terminal = true;
        } else {
          entry.status = 'error';
          entry.terminal = true;
        }
        emit(entry);
        if (entry.terminal) return;
      }
    } catch (error) {
      entry.pollErrors = (entry.pollErrors || 0) + 1;
      if (entry.pollErrors >= 5) {
        entry.status = 'error';
        entry.terminal = true;
        entry.error = '状态查询失败: ' + error.message;
        emit(entry);
        return;
      }
    } finally {
      polling.delete(id);
    }
    schedule(id);
  }

  function schedule(id) {
    if (!entries.has(id) || entries.get(id).terminal || timers.has(id) || polling.has(id)) return;
    timers.set(
      id,
      setTimeout(() => {
        timers.delete(id);
        poll(id);
      }, 700),
    );
  }

  function emit(entry) {
    bus.emit('job.changed', { entry: { ...entry }, terminal: !!entry.terminal });
  }

  function get(id) {
    const entry = entries.get(id);
    return entry ? { ...entry } : null;
  }

  function active() {
    return [...entries.values()].filter((entry) => !entry.terminal).map((entry) => ({ ...entry }));
  }

  function activeFor(session) {
    return active().filter((entry) => !session || entry.session === session);
  }

  async function cancel(id) {
    const response = await fetch('/api/pipeline/' + encodeURIComponent(id) + '/cancel', {
      method: 'POST',
    });
    const entry = entries.get(id);
    if (entry) {
      entry.cancelRequested = response.ok;
      emit(entry);
    }
    if (!response.ok) throw new Error('任务无法取消');
    return true;
  }

  async function log(id) {
    const response = await fetch('/api/pipeline/' + encodeURIComponent(id) + '/log');
    if (!response.ok) return '';
    return response.text();
  }

  function clearFinished() {
    for (const [id, entry] of entries) {
      if (entry.terminal) entries.delete(id);
    }
  }

  global.datacollection = global.datacollection || {};
  global.datacollection.jobs = { start, adopt, get, active, activeFor, cancel, log, clearFinished };
})(typeof globalThis !== 'undefined' ? globalThis : window);
