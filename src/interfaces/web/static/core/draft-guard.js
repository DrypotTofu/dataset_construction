/* Draft guard for the manual-alignment preview.
 *
 * Every edit of the offset / stream / scope / anchor row bumps `revision` and
 * invalidates the preview.  A preview response is accepted only when the
 * revision it was requested for is still current, so this sequence is safe:
 *
 *   preview 0 ms  ->  user types +10 ms  ->  old response arrives
 *
 * The old response is dropped and "确认并重建" stays disabled until the
 * operator previews the new draft.
 */
(function (global) {
  'use strict';

  class DraftGuard {
    constructor() {
      this.revision = 0;
      this.preview = null;
      this.previewRevision = null;
    }

    /** Mark a user edit: bump revision and drop the preview. */
    touch() {
      this.revision += 1;
      this.preview = null;
      this.previewRevision = null;
      return this.revision;
    }

    /** Replace the draft and reject previews requested for its previous revision. */
    reset() {
      this.revision += 1;
      this.preview = null;
      this.previewRevision = null;
      return this.revision;
    }

    /** Drop the preview but keep the revision (e.g. apply started). */
    invalidatePreview() {
      this.preview = null;
      this.previewRevision = null;
    }

    token() {
      return this.revision;
    }

    /** Accept a preview response only when its draft is still current. */
    accept(revision, payload) {
      if (revision !== this.revision) return false;
      this.preview = payload;
      this.previewRevision = revision;
      return true;
    }

    canApply() {
      return !!this.preview && this.previewRevision === this.revision;
    }

    currentPreview() {
      return this.canApply() ? this.preview : null;
    }
  }

  global.datacollection = global.datacollection || {};
  global.datacollection.DraftGuard = DraftGuard;
})(typeof globalThis !== 'undefined' ? globalThis : window);
