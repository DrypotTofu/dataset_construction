"""Dataset workbench API."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from infrastructure.persistence.alignment_revisions import RevisionError
from infrastructure.config.vocabulary_catalog import VocabularyCatalog
from infrastructure.config.exporters import list_export_schemes, resolve_export_schemes
from infrastructure.persistence.batch_export import batch_name
from infrastructure.persistence.annotations import AnnotationConflict
from infrastructure.persistence.export_report import read_export_report
from infrastructure.persistence.lineage import read_lineage
from domain.fingerprints import sha256_json
from application.export.workbench import DatasetWorkbench, WorkbenchConflict
from infrastructure.persistence.workbench import create_dataset_workbench
from infrastructure.process.acquisition import _acquisition
from infrastructure.process.pipeline import _pipeline
from application.annotation.payload import document_payload


class AlignmentReview(BaseModel):
    key: str
    streams: list[str]
    reviewer: str = 'operator'


class FragmentSave(BaseModel):
    key: str
    base_revision: int = Field(ge=0)
    document: dict
    vocabulary_id: str | None = None
    migrate_vocabulary: bool = False
    cleaning_key: str | None = None


class CleaningSave(BaseModel):
    key: str
    base_revision: int = Field(ge=0)
    trim: dict
    kept_ranges: list[dict] = Field(default_factory=list)
    excluded_ranges: list[dict] = Field(default_factory=list)
    exclusion_reasons: dict[str, str] = Field(default_factory=dict)


class QualityDecision(BaseModel):
    key: str
    episode_id: str
    decision: Literal['passed', 'rework', 'excluded', 'unreviewed']
    reviewer: str = 'operator'
    reason: str = ''
    stage: str = ''
    acknowledge: bool = False


class HumanReview(BaseModel):
    key: str
    episode_id: str
    passed: bool
    reviewer: str = 'operator'


class ExportRequest(BaseModel):
    key: str
    episodes: list[str]
    schemes: list[str] | None = Field(default=None, min_length=1)
    out_root: str | None = None


def create_router(index, profile=None, *, settings=None) -> APIRouter:
    router = APIRouter(prefix='/api/v1/sessions/{name}/workbench', tags=['workbench'])

    def export_root():
        return settings.effective_export_root() if settings else str(index.root / '_exports')

    @contextmanager
    def context(name, vocabulary_id=None):
        try:
            session = index.session_dir(name)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            selected = VocabularyCatalog().resolve(vocabulary_id) if vocabulary_id else None
            yield create_dataset_workbench(session, profile, selected)
        except (WorkbenchConflict, AnnotationConflict) as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, KeyError, TypeError, ValueError, RevisionError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get('/alignment')
    def alignment(name: str):
        with context(name) as workbench:
            return workbench.alignment()

    @router.get('/alignment/change-point')
    def change_point(name: str, row: int, direction: Literal[-1, 1]):
        with context(name) as workbench:
            return {'row': workbench.change_point(row, direction)}

    @router.post('/alignment/auto', status_code=202)
    def automatic(name: str):
        with index.mutation_lock, context(name) as workbench:
            if _acquisition.running():
                raise HTTPException(409, '采集期间无法运行自动对齐')
            if workbench.revision and workbench.alignment()["ready"]:
                raise HTTPException(409, '请先切换至自动对齐版本')
            key = sha256_json(['alignment-auto', str(workbench.session), workbench.alignment_key])
            return _pipeline.start(
                'alignment-auto', '自动对齐',
                ['interfaces.cli', 'adjust', 'auto', '--session', str(workbench.session)],
                data_root=index.root, session=workbench.session,
                idempotency_key=key, reuse_succeeded=False, profile=workbench.adjuster.profile.data)

    @router.post('/alignment')
    def review(name: str, body: AlignmentReview):
        with context(name) as workbench:
            return workbench.confirm_alignment(body.key, set(body.streams),
                                               body.reviewer.strip() or 'operator')

    @router.get('/vocabularies')
    def vocabularies(name: str):
        with context(name) as workbench:
            return VocabularyCatalog().payload(workbench.vocabulary.lock())

    @router.get('/cleaning')
    def cleaning(name: str):
        with context(name) as workbench:
            return workbench.cleaning_editor()

    @router.put('/cleaning')
    def save_cleaning(name: str, body: CleaningSave):
        with index.mutation_lock, context(name) as workbench:
            return workbench.save_cleaning(body.model_dump(), body.key, body.base_revision)

    @router.get('/annotations')
    def annotations(name: str, vocabulary: str | None = None):
        with context(name, vocabulary) as workbench:
            return workbench.editor()

    @router.put('/annotations')
    def save_annotations(name: str, body: FragmentSave):
        with index.mutation_lock, context(name, body.vocabulary_id) as workbench:
            doc = workbench.save(body.document, body.base_revision, body.key,
                                 migrate=body.migrate_vocabulary, cleaning_key=body.cleaning_key)
            return {'document': document_payload(doc, True), 'base_revision': doc.revision,
                    'vocabulary': workbench.vocabulary.lock()}

    @router.get('/quality')
    def quality(name: str):
        with context(name) as workbench:
            return {'episodes': workbench.reports()}

    @router.post('/quality', status_code=202)
    def check_quality(name: str):
        with index.mutation_lock, context(name) as workbench:
            workbench.require_fragments()
            already = next((job for job in _pipeline.running_jobs(data_root=index.root)
                            if job['kind'] == 'episode-quality'
                            and job['session'] == str(workbench.session)), None)
            if already:
                return already
            return _pipeline.start(
                'episode-quality', '检查 Episode',
                ['interfaces.cli', 'dataset', 'check', '--session', str(workbench.session)],
                data_root=index.root, session=workbench.session, profile=workbench.adjuster.profile.data)

    @router.post('/quality/decision')
    def decide(name: str, body: QualityDecision):
        with context(name) as workbench:
            return workbench.decide(body.episode_id, body.key, body.decision,
                                    body.reviewer.strip() or 'operator', body.reason,
                                    body.stage, body.acknowledge)

    @router.put('/quality/human-review')
    def human_review(name: str, body: HumanReview):
        with index.mutation_lock, context(name) as workbench:
            return workbench.set_human_review(body.episode_id, body.key, body.passed,
                                              body.reviewer.strip() or 'operator')

    @router.get('/export')
    def export_plan(name: str):
        with context(name) as workbench:
            info = workbench.export_plan()
            info.update(schemes=[scheme.public() for scheme in list_export_schemes()], export_root=export_root())
            group = workbench.session / 'dataset_export'
            lineage = read_lineage(group / 'lineage.json')
            if lineage:
                report = read_export_report(Path(lineage.artifact.path) / 'export_report.json')
                if (isinstance(report, dict)
                        and isinstance(report.get('source_key'), str)
                        and isinstance(report.get('episode_ids'), list)
                        and all(isinstance(item, str) for item in report['episode_ids'])):
                    approved = {item['episode_id']: item for item in info['episodes']}
                    digests = lineage.artifact.extra.get('frame_digests')
                    frames_changed = digests is not None and digests != [
                        approved.get(episode_id, {}).get('frame_sha256') for episode_id in report['episode_ids']]
                    info['last_export'] = {
                        **report, 'stale': (report['source_key'] != info['source_key']
                                            or frames_changed or not set(report['episode_ids']) <= approved.keys())}
            return info

    @router.post('/export', status_code=202)
    def export(name: str, body: ExportRequest):
        with index.mutation_lock, context(name) as workbench:
            if _acquisition.running():
                raise HTTPException(409, '采集期间无法生成数据集')
            workbench.selected(body.key, body.episodes)
            argv = ['interfaces.cli', 'dataset', 'generate', '--session', str(workbench.session),
                    '--source-key', body.key, *[f'--episode={item}' for item in body.episodes]]
            if body.schemes:
                argv.extend(f'--scheme={scheme.id}' for scheme in resolve_export_schemes(body.schemes))
            if body.out_root is not None and not body.out_root.strip():
                raise ValueError('导出路径不能为空')
            if body.out_root or body.schemes:
                target = Path(body.out_root or export_root()).expanduser().resolve() / name / batch_name()
                argv.extend(['--out', str(target)])
            key = sha256_json(['dataset-generate', str(workbench.session), body.key,
                               sorted(set(body.episodes)), body.schemes, body.out_root])
            return _pipeline.start('dataset-generate', '生成数据集', argv, data_root=index.root,
                                   session=workbench.session, config_hash=workbench.adjuster.config_hash,
                                   idempotency_key=key, reuse_succeeded=False,
                                   profile=workbench.adjuster.profile.data)

    @router.get('/jobs')
    def jobs(name: str):
        with context(name) as workbench:
            return [job for job in _pipeline.running_jobs(data_root=index.root)
                    if job['session'] == str(workbench.session)]

    return router
