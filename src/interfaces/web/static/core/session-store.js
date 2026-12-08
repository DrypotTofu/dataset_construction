/* Session-scoped state used for cross-workspace consistency.
 *
 * app.js remains the owner of playback/cache internals, but every piece of
 * session metadata that other panels depend on (revision, annotations,
 * quality, stale artifacts, active jobs) is mirrored here.  Panels read
 * `snapshot()` and listen to `session.changed` instead of keeping their own
 * copy — closing or switching a dialog therefore cannot leave a stale status
 * on the main page.
 */
(function (global) {
  'use strict';
  const createDefaultState = () => ({
    session: null,
    nRows: 0,
    row: 0,
    fps: 30,
    alignmentRevision: 0,
    annotationRevision: 0,
    annotations: null,
    qualityOk: true,
    stale: null,
    dirty: false,
  });
  const state = createDefaultState();
  let warnedMissingBus = false;

  function snapshot() {
    // The payload objects are read-only views owned by the caller.
    return { ...state };
  }

  function emit(reason) {
    const bus = global.datacollection?.events;
    if (!bus) {
      if (!warnedMissingBus) console.warn('Session store event bus is unavailable');
      warnedMissingBus = true;
      return;
    }
    bus.emit('session.changed', { reason, ...snapshot() });
  }

  function setSession(name, info) {
    Object.assign(state, createDefaultState());
    state.session = name || null;
    applyPatch(info);
    state.dirty = false;
    emit('set');
  }

  function applyPatch(patch) {
    for (const [key, value] of Object.entries(patch || {})) {
      if (key === 'session' || !Object.hasOwn(state, key)) continue;
      if (key === 'fps' && !(Number.isFinite(value) && value > 0)) continue;
      if (['row', 'nRows', 'alignmentRevision', 'annotationRevision'].includes(key)
          && !(Number.isInteger(value) && value >= 0)) continue;
      state[key] = value;
    }
  }

  function update(patch) {
    applyPatch(patch);
    emit('update');
  }

  function clear() {
    Object.assign(state, createDefaultState());
    emit('clear');
  }

  function markDirty(dirty) {
    state.dirty = !!dirty;
    emit('dirty');
  }

  global.datacollection = global.datacollection || {};
  global.datacollection.sessionStore = {
    state,
    get session() {
      return state.session;
    },
    snapshot,
    setSession,
    update,
    clear,
    markDirty,
  };
})(typeof globalThis !== 'undefined' ? globalThis : window);
