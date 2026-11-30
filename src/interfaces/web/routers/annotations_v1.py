"""``/api/v1/sessions/{id}/annotations`` — v2 annotation API (plan P4-02)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from infrastructure.persistence.session_reader import build_session_manifest
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.annotations import AnnotationConflict, AnnotationRepository
from infrastructure.config.vocabulary import load_vocabulary
from infrastructure.config.profiles import build_effective_profile
from application.annotation.payload import document_payload
from domain.annotations import AnnotationDocument, AnnotationError


class AnnotationSaveIn(BaseModel):
    base_revision: int = Field(ge=0)
    document: dict
    reviewed_by: str = ''
    reviewed_at: str = ''


class MigrateIn(BaseModel):
    write: bool = False


def create_router(index, profile=None) -> APIRouter:
    router = APIRouter(prefix='/api/v1', tags=['annotations-v1'])
    merged_profile = profile or build_effective_profile()
    try:
        vocabulary = load_vocabulary()
    except Exception:  # noqa: BLE001 - vocabulary is optional
        vocabulary = None

    def context(name: str):
        try:
            session = index.session_dir(name)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        manifest = build_session_manifest(session)
        adjuster = create_alignment_adjuster(session, manifest=manifest,
                                     profile=merged_profile)
        timeline = adjuster.timeline_for_revision()
        repo = AnnotationRepository(session, timeline=timeline,
                                    vocabulary=vocabulary)
        return adjuster, repo, timeline

    @router.get('/sessions/{name}/annotations/v2')
    def get_v2(name: str, precision_strings: bool = False, editor: bool = False):
        _, repo, timeline = context(name)
        try:
            doc, report = repo.read_or_migrate(write=False)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if doc is None:
            if not editor:
                raise HTTPException(404, 'no annotations (legacy or v2)')
            doc = AnnotationDocument(timeline.reference_timeline_id,
                                     alignment_revision=timeline.alignment_revision,
                                     status='draft')
        bounds = timeline.time_range()
        return {
            'document': document_payload(doc, precision_strings),
            'base_revision': repo.current_revision(),
            'migration': report,
            'validation': repo.validate(doc, require_task=True).to_dict(),
            'timeline': {'reference_timeline_id': timeline.reference_timeline_id,
                         'alignment_revision': timeline.alignment_revision,
                         'rows': timeline.row_count,
                         'start_ns': str(bounds.start_ns), 'end_ns': str(bounds.end_ns)},
        }

    @router.put('/sessions/{name}/annotations/v2')
    def put_v2(name: str, body: AnnotationSaveIn, precision_strings: bool = False):
        _, repo, _ = context(name)
        try:
            document = AnnotationDocument.from_dict(body.document)
            previous = repo.read()
            if document.vocabulary_lock or (previous and previous.vocabulary_lock):
                raise HTTPException(409, 'use the dataset workbench for vocabulary-locked annotations')
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, {'error': str(exc)}) from exc
        try:
            if vocabulary is None and (document.task or document.segments):
                raise HTTPException(503, 'task vocabulary unavailable')
            saved = repo.save(document, base_revision=body.base_revision,
                              reviewed_by=body.reviewed_by,
                              reviewed_at=body.reviewed_at)
        except AnnotationConflict as exc:
            raise HTTPException(409, {'error': str(exc),
                                      'code': 'revision_conflict'}) from exc
        except AnnotationError as exc:
            raise HTTPException(422, {'error': str(exc)}) from exc
        return {'document': document_payload(saved, precision_strings),
                'base_revision': saved.revision,
                'validation': repo.validate(
                    saved, require_task=saved.status == 'approved').to_dict()}

    @router.post('/sessions/{name}/annotations/v2/migrate')
    def migrate(name: str, body: MigrateIn):
        _, repo, _ = context(name)
        try:
            doc, report = repo.migrate(write=body.write)
        except AnnotationConflict as exc:
            raise HTTPException(409, {'error': str(exc),
                                      'code': 'revision_conflict'}) from exc
        except Exception as exc:  # noqa: BLE001 - migration refuses on purpose
            raise HTTPException(422, {'error': str(exc)}) from exc
        if doc is None:
            raise HTTPException(404, 'no legacy annotations to migrate')
        return {'document': doc.to_dict(), 'migration': report}

    @router.get('/vocabulary')
    def get_vocabulary():
        if vocabulary is None:
            raise HTTPException(503, 'task vocabulary unavailable')
        return {'version': vocabulary.version, 'status': vocabulary.status,
                'placeholder': vocabulary.placeholder,
                'tasks': vocabulary.task_ids(),
                'hierarchy': [task.to_dict() for task in vocabulary.tasks],
                'paths': vocabulary.all_paths(),
                'labels': {'/'.join(p): vocabulary.label_for_path(p)
                           for p in vocabulary.all_paths()}}

    return router
