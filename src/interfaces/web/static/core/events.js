/* Tiny synchronous event bus shared by the vanilla-JS frontend.
 *
 * It is deliberately dependency-free and loads before app.js.  Events are the
 * contract between the review dialog and the main page, so closing a dialog
 * cannot leave the page showing pre-correction frames:
 *
 *   alignment.changed   {session, reason}  grid/revision/images are stale
 *   annotations.saved   {session, document} annotation state changed
 *   job.changed         {entry, terminal}   any background job changed
 *   session.changed     {session, ...}      sessionStore snapshot changed
 */
(function (global) {
  'use strict';
  const listeners = new Map();

  function on(type, handler) {
    if (typeof handler !== 'function') return () => {};
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(handler);
    return () => off(type, handler);
  }

  function off(type, handler) {
    const set = listeners.get(type);
    if (!set) return;
    set.delete(handler);
    if (!set.size) listeners.delete(type);
  }

  function emit(type, detail) {
    const set = listeners.get(type);
    if (!set) return;
    for (const handler of [...set]) {
      try {
        handler(detail ?? {});
      } catch (error) {
        // One broken listener must not prevent the others (or the caller).
        if (global.console && global.console.error) {
          global.console.error('[events] ' + type + ' handler failed', error);
        }
      }
    }
  }

  global.datacollection = global.datacollection || {};
  global.datacollection.events = { on, off, emit };
})(typeof globalThis !== 'undefined' ? globalThis : window);
