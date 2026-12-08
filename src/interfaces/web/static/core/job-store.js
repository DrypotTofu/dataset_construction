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

  function alignmentResult(job) {
    if (typeof job.quality_ok !== 'boolean') return null;
    return {
      revision: job.revision,
      activated: job.activated,
      qualityOk: job.quality_ok,
      forced: job.forced,
      canForce: job.can_force,
      summary: job.quality_summary,
    };
  }

  function start(job, meta) {
    meta = meta || {};
    const id = job && job.id;
    if (!id) throw new Error('job id missing');
    let entry = entries.get(id);
    const startedAt = job.started_at == null || job.started_at === '' ? NaN : Number(job.started_at);
    const hasStartedAt = Number.isFinite(startedAt);
    const nextRun = entry?.terminal && job.status === 'running' &&
      (!hasStartedAt || startedAt >= entry.startedAt);
    if (!entry || nextRun) {
      entry = {
        id,
        label: meta.label || labelFor(job),
        session: meta.session || null,
        kind: meta.kind || (job && job.kind) || 'job',
        status: job.status || 'running',
        terminal: job.status === 'done' || job.status === 'error',
        startedAt: hasStartedAt ? startedAt : Date.now() / 1000,
        elapsedS: job.elapsed_s || null,
        stage: job.stage,
        progress: job.progress,
        out: job.out ?? null,
        exitCode: job.exit_code ?? null,
        alignment: alignmentResult(job),
        error: nextRun ? null : (job.error ?? null),
        log: '',
        cancelRequested: false,
        pollErrors: 0,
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
      const response = await fetch(endpoint(id, 'status'));
      if (entries.get(id) !== entry) return;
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
        if (entries.get(id) !== entry) return;
        entry.pollErrors = 0;
        entry.label = status.label || entry.label;
        entry.elapsedS = status.elapsed_s;
        entry.stage = status.stage;
        entry.progress = status.progress;
        entry.out = status.out ?? entry.out;
        entry.exitCode = status.exit_code;
        entry.alignment = alignmentResult(status);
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
      if (entries.get(id) !== entry) return;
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
      schedule(id);
    }
  }

  const POLL_DELAY_MS = 700;
  const MAX_POLL_DELAY_MS = 8000;

  function endpoint(id, action) {
    return '/api/pipeline/' + encodeURIComponent(id) + '/' + action;
  }

  function schedule(id) {
    if (!entries.has(id) || entries.get(id).terminal || timers.has(id) || polling.has(id)) return;
    timers.set(
      id,
      setTimeout(() => {
        timers.delete(id);
        poll(id);
      }, Math.min(MAX_POLL_DELAY_MS, POLL_DELAY_MS * 2 ** (entries.get(id).pollErrors || 0))),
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
    const entry = entries.get(id);
    try {
      const response = await fetch(endpoint(id, 'cancel'), { method: 'POST' });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      if (entry) {
        entry.cancelRequested = true;
        entry.cancelError = null;
        emit(entry);
      }
      return true;
    } catch (error) {
      const message = '任务无法取消：' + error.message;
      if (entry) {
        entry.cancelError = message;
        emit(entry);
      }
      throw new Error(message, { cause: error });
    }
  }

  async function log(id) {
    const response = await fetch(endpoint(id, 'log'));
    if (!response.ok) return '';
    return response.text();
  }

  global.datacollection = global.datacollection || {};
  global.datacollection.jobs = { start, adopt, get, active, activeFor, cancel, log };
})(typeof globalThis !== 'undefined' ? globalThis : window);
