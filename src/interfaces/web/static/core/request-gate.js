/* Request sequencing for session-scoped async work.
 *
 * The main page and the review dialog both load several resources for a
 * session.  Without a gate, a delayed response for session A can overwrite the
 * page after the operator switched to session B (or reopened the dialog for B).
 *
 *   const token = datacollection.requests.begin('session');
 *   const data = await fetch(url);
 *   if (!datacollection.requests.isCurrent(token)) return;   // drop the stale response
 *
 * `invalidate(scope)` bumps the generation without keeping a token, e.g. when
 * a dialog closes or the data root changes.
 */
(function (global) {
  'use strict';
  const generations = new Map();

  function current(scope) {
    return generations.get(scope) || 0;
  }

  function begin(scope) {
    scope = scope || 'global';
    const seq = current(scope) + 1;
    generations.set(scope, seq);
    return { scope, seq };
  }

  function isCurrent(token) {
    return !!token && current(token.scope) === token.seq;
  }

  function invalidate(scope) {
    scope = scope || 'global';
    generations.set(scope, current(scope) + 1);
  }

  class StaleResponse extends Error {
    constructor(scope) {
      super('stale response for ' + (scope || 'global'));
      this.name = 'StaleResponse';
      this.stale = true;
    }
  }

  async function json(url, token, options) {
    const response = await fetch(url, options);
    if (!isCurrent(token)) throw new StaleResponse(token && token.scope);
    const data = await response.json();
    if (!isCurrent(token)) throw new StaleResponse(token && token.scope);
    if (!response.ok) {
      const detail = data && (data.detail || data.error);
      throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail || data));
    }
    return data;
  }

  global.datacollection = global.datacollection || {};
  global.datacollection.requests = { begin, isCurrent, invalidate, current, json, StaleResponse };
})(typeof globalThis !== 'undefined' ? globalThis : window);
