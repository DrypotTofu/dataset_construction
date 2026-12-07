"""Versioned annotation storage and optimistic concurrency."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from application.annotation.validation import ValidationResult, validate_document
from domain.vocabulary import Vocabulary
from domain.annotations import (
    AnnotationDocument,
    AnnotationError,
)
from domain.timeline import Timeline
from infrastructure.persistence.atomic_io import atomic_write_json, file_lock

V2_REL = Path('annotations') / 'annotations.json'
HISTORY_DIR = Path('annotations') / 'history'


class AnnotationConflict(RuntimeError):
    """The annotation document changed since the caller read it."""


class AnnotationRepository:
    """Read/write/validate one session's v2 annotation document."""

    def __init__(self, session_dir: str | Path, *,
                 timeline: Timeline | None = None,
                 vocabulary: Vocabulary | None = None):
        self.session_dir = Path(session_dir)
        self.timeline = timeline
        self.vocabulary = vocabulary

    # -- paths ------------------------------------------------------------
    @property
    def path(self) -> Path:
        return self.session_dir / V2_REL

    @property
    def history_dir(self) -> Path:
        return self.session_dir / HISTORY_DIR

    # -- reading ----------------------------------------------------------
    def exists(self) -> bool:
        return self.path.is_file()

    def read(self) -> AnnotationDocument | None:
        if not self.path.is_file():
            return None
        data = json.loads(self.path.read_text(encoding='utf-8'))
        return AnnotationDocument.from_dict(data)

    def current_revision(self) -> int:
        doc = self.read()
        return doc.revision if doc is not None else 0

    # -- writing ----------------------------------------------------------
    def save(self, doc: AnnotationDocument, *,
             base_revision: int | None = None,
             reviewed_by: str = '', reviewed_at: str = '') -> AnnotationDocument:
        """Persist ``doc`` as the next revision with optimistic concurrency.

        ``base_revision`` is the revision the caller edited; when it does not
        match the stored revision the save fails instead of overwriting another
        operator's work (plan P2-05 / P4-02).
        """
        with file_lock(self.path):
            return self._save_locked(doc, base_revision, reviewed_by, reviewed_at)

    def _save_locked(self, doc: AnnotationDocument, base_revision: int | None,
                     reviewed_by: str, reviewed_at: str) -> AnnotationDocument:
        validation = self.validate(doc, require_task=doc.status == 'approved')
        problems = validation.problems
        if problems:
            raise AnnotationError('invalid annotation document:\n  '
                                  + '\n  '.join(problems))
        current = self.current_revision()
        previous = self.read() if current else None
        if previous and previous.vocabulary_lock and not doc.vocabulary_lock:
            raise AnnotationError('cannot remove an existing vocabulary lock')
        if base_revision is not None and int(base_revision) != current:
            raise AnnotationConflict(
                f'base_revision {base_revision} != current {current}')
        new_revision = current + 1
        saved = replace(
            doc,
            revision=new_revision,
            reviewed_by=reviewed_by or doc.reviewed_by,
            reviewed_at=reviewed_at or doc.reviewed_at or datetime.now()
            .astimezone().isoformat(timespec='seconds'),
        )
        if current > 0 and self.path.is_file():
            self.history_dir.mkdir(parents=True, exist_ok=True)
            target = self.history_dir / f'v{current:04d}.json'
            if not target.exists():
                atomic_write_json(target, json.loads(
                    self.path.read_text(encoding='utf-8')), compact=True)
        atomic_write_json(self.path, saved.to_dict(), compact=True)
        snapshots = sorted((path for path in self.history_dir.glob('v*.json')
                            if re.fullmatch(r'v\d{4,}\.json', path.name)),
                           key=lambda path: int(path.stem[1:]))
        for path in snapshots[:-5]:
            path.unlink()
        return saved

    # -- validation -------------------------------------------------------
    def validate(self, doc: AnnotationDocument, *,
                 require_task: bool = True,
                 require_full_coverage: bool = False) -> ValidationResult:
        return validate_document(
            doc, timeline=self.timeline, vocabulary=self.vocabulary,
            require_task=require_task,
            require_full_coverage=require_full_coverage)
