"""Annotation repository: v2 storage, optimistic concurrency, v1 migration.

v2 documents live at ``<session>/annotations/annotations.json`` (plan section
6.7).  The legacy root ``annotations.json`` stays untouched for the existing
PyQt5/Web-v0 reviewers, so the migration is non-destructive and reversible.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from infrastructure.persistence import session_layout as sl
from infrastructure.persistence.alignment_table import session_row_timestamps
from application.annotation.validation import ValidationResult, validate_document
from domain.vocabulary import Vocabulary
from domain.annotations import (
    AnnotationDocument,
    AnnotationError,
    TaskRef,
    migrate_legacy_annotation,
)
from domain.timeline import Timeline
from infrastructure.persistence.atomic_io import atomic_write_json, file_lock, read_json, sha256_file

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

    @property
    def legacy_path(self) -> Path:
        return sl.annotations_path(self.session_dir)

    # -- reading ----------------------------------------------------------
    def exists(self) -> bool:
        return self.path.is_file()

    def read(self) -> AnnotationDocument | None:
        if not self.path.is_file():
            return None
        data = json.loads(self.path.read_text(encoding='utf-8'))
        return AnnotationDocument.from_dict(data)

    def read_legacy(self) -> dict[str, Any] | None:
        if not self.legacy_path.is_file():
            return None
        data = json.loads(self.legacy_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise AnnotationError(f'{self.legacy_path}: legacy annotations must be an object')
        return data

    def current_revision(self) -> int:
        doc = self.read()
        return doc.revision if doc is not None else 0

    # -- migration --------------------------------------------------------
    def session_task(self) -> TaskRef | None:
        meta = read_json(self.session_dir / 'session_meta.json', default={}) or {}
        task_instruction = str(meta.get('task_instruction') or '').strip()
        task_type = str(meta.get('task_type') or '').strip()
        task_id = task_type
        if not task_id and not task_instruction:
            return None
        instruction = task_instruction
        if not instruction:
            node = self.vocabulary.task(task_id) if self.vocabulary else None
            instruction = (node.label_en or node.label_zh) if node else task_id
        return TaskRef(task_id=task_id or 'unknown',
                       instruction_id=f'{task_id or "unknown"}.task',
                       instruction=instruction)

    def migrate(self, *, write: bool = False) -> tuple[AnnotationDocument | None,
                                                       dict[str, Any]]:
        """Explicitly convert the legacy row-based document (or report none)."""
        legacy = self.read_legacy()
        if legacy is None:
            return None, {'source': 'none', 'written': False}
        if legacy.get('alignment_revision', 0) not in (None, 0):
            raise AnnotationError('legacy annotations require their original alignment table')
        grid_hash = sha256_file(sl.alignment_path(self.session_dir))
        if legacy.get('alignment_sha256') not in (None, grid_hash):
            raise AnnotationError('legacy annotation grid hash does not match the source table')
        rows = session_row_timestamps(self.session_dir)
        task = self.session_task()
        doc, report = migrate_legacy_annotation(
            legacy,
            row_timestamps_ns=rows,
            alignment_revision=0,
            reference_timeline_id='robot-reference-v1',
            task=task,
            instruction_id_for=(self.vocabulary.instruction_id_for
                                if self.vocabulary is not None else None),
        )
        report['source'] = 'v1'
        report['source_grid_sha256'] = grid_hash
        doc.migrated_from['source_grid_sha256'] = grid_hash
        report['written'] = False
        if write:
            if report.get('trim_unmapped'):
                raise AnnotationError('; '.join(report['warnings']))
            saved = self.save(doc, base_revision=0)
            report['written'] = True
            report['saved_revision'] = saved.revision
            report['path'] = str(self.path)
            return saved, report
        return doc, report

    def read_or_migrate(self, *, write: bool = False) -> tuple[
            AnnotationDocument | None, dict[str, Any]]:
        doc = self.read()
        if doc is not None:
            # Early v2 migrations only reported trim and lost it on write.
            if doc.migrated_from and 'trim' not in doc.migrated_from and doc.trim is None:
                legacy, report = self.migrate(write=False)
                if legacy is None:
                    raise AnnotationError('original legacy annotations required to recover trim')
                doc = replace(doc, trim=legacy.trim, migrated_from={
                    **doc.migrated_from,
                    'trim': report.get('trim'),
                    'trim_unmapped': report.get('trim_unmapped', False),
                    'warnings': report['warnings'],
                })
                if write:
                    doc = self.save(doc, base_revision=doc.revision)
                    report.update(written=True, saved_revision=doc.revision, path=str(self.path))
                return doc, report
            return doc, {'source': 'v2', 'written': False,
                         'revision': doc.revision}
        return self.migrate(write=write)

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
        if (doc.migrated_from or {}).get('trim_unmapped') and doc.trim is None:
            problems.append('legacy trim is unresolved')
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
                    self.path.read_text(encoding='utf-8')))
        atomic_write_json(self.path, saved.to_dict())
        return saved

    # -- validation -------------------------------------------------------
    def validate(self, doc: AnnotationDocument, *,
                 require_task: bool = True,
                 require_full_coverage: bool = False) -> ValidationResult:
        return validate_document(
            doc, timeline=self.timeline, vocabulary=self.vocabulary,
            require_task=require_task,
            require_full_coverage=require_full_coverage)
