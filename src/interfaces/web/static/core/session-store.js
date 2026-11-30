/* Session-scoped state used for cross-workspace consistency.
 *
 * app.js remains the owner of playback/cache internals, but every piece of
 * session metadata that other panels depend on (revision, annotations, trim,
 * quality, stale artifacts, active jobs) is mirrored here.  Panels read
 * `snapshot()` and listen to `session.changed` instead of keeping their own
 * copy — closing or switching a dialog therefore cannot leave a stale status
 * on the main page.
 */
(function (global) {
  'use strict';
  const bus = (global.datacollection && global.datacollection.events) || { emit() {} };

  const state = {
    session: null,
    nRows: 0,
    row: 0,
    fps: 30,
    gridStepNs: null,
    alignmentRevision: 0,
    annotationRevision: 0,
    annotations: null,
    trim: null,
    qualityOk: true,
    stale: null,
    dirty: false,
  };

  function snapshot() {
    return {
      ...state,
      annotations: state.annotations,
      trim: state.trim,
      stale: state.stale,
    };
  }

  function emit(reason) {
    bus.emit('session.changed', { session: state.session, reason, ...snapshot() });
  }

  function setSession(name, info) {
    Object.assign(state, {
      session: name || null,
      nRows: (info && info.nRows) || 0,
      row: (info && info.row) || 0,
      fps: (info && info.fps) || 30,
      gridStepNs: (info && info.gridStepNs) || null,
      alignmentRevision: (info && info.alignmentRevision) || 0,
      annotationRevision: (info && info.annotationRevision) || 0,
      annotations: (info && info.annotations) || null,
      trim: (info && info.trim) || null,
      qualityOk: info && info.qualityOk !== undefined ? !!info.qualityOk : true,
      stale: (info && info.stale) || null,
      dirty: false,
    });
    emit('set');
  }

  function update(patch) {
    Object.assign(state, patch || {});
    emit('update');
  }

  function clear() {
    Object.assign(state, {
      session: null,
      nRows: 0,
      row: 0,
      fps: 30,
      gridStepNs: null,
      alignmentRevision: 0,
      annotationRevision: 0,
      annotations: null,
      trim: null,
      qualityOk: true,
      stale: null,
      dirty: false,
    });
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
