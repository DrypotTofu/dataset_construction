"""``/api/v1/sessions/{id}/alignment`` — manual adjustment API (plan 6.9).

The router is a thin protocol adapter: it validates the request, calls
:class:`application.alignment.adjuster.AlignmentAdjuster`, and maps domain errors to
HTTP status codes.  No matching or offset arithmetic lives here.
"""
from __future__ import annotations

import logging
import hmac
import secrets
from collections import OrderedDict
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from infrastructure.persistence.session_reader import build_session_manifest
from application.alignment.adjuster import AlignmentAdjuster, _row_summary
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.alignment_inputs import camera_sample_lookup, load_camera_track
from infrastructure.persistence.alignment_revisions import RevisionConflict, RevisionError
from infrastructure.config.profiles import default_processing_profile
from application.jobs.execution import report_job_result
from domain.adjustments import DEFAULT_ADJUSTMENT_REASON, AdjustmentError
from domain.fingerprints import sha256_json
from domain.paths import path_component
from domain.timeline import MIN_TIMESTAMP_NS, MAX_TIMESTAMP_NS
from infrastructure.process.job_execution import run_operation
from infrastructure.persistence.lineage import read_stale
from infrastructure.video.frames import FrameService

logger = logging.getLogger(__name__)
_preview_secret = secrets.token_bytes(32)
TimestampNs = Annotated[int, Field(ge=MIN_TIMESTAMP_NS, le=MAX_TIMESTAMP_NS)]


class AdjustmentIn(BaseModel):
    base_revision: int = Field(ge=0)
    scope: str = 'stereo_group'
    stage: str = 'camera'
    group_id: str | None = None
    stream_id: str
    anchor_sample_id: str
    target_robot_timestamp_ns: TimestampNs
    window_ns: int | None = Field(default=None, ge=1, le=60_000_000_000)
    anchor_targets: list[tuple[str, TimestampNs]] = Field(default_factory=list, max_length=16)
    reason: str = DEFAULT_ADJUSTMENT_REASON
    created_by: str = 'operator'
    workbench_key: str | None = None
    preview_proof: str | None = None
    force: bool = False
    force_reason: str = Field(default='', max_length=1000)


class ActivationIn(BaseModel):
    force: bool = False
    force_reason: str = Field(default='', max_length=1000)
    created_by: str = 'operator'
    base_revision: int | None = Field(default=None, ge=0)


class PreviewFrameIn(BaseModel):
    row: int = Field(ge=0)
    sample_id: str = Field(min_length=1, max_length=512)


class PreviewBatchIn(BaseModel):
    stream_id: str
    frames: list[PreviewFrameIn] = Field(min_length=1, max_length=128)
    max_width: int = Field(default=640, ge=32, le=1280)


def create_router(index, profile=None) -> APIRouter:
    router = APIRouter(prefix='/api/v1', tags=['alignment-v1'])
    merged_profile = profile or default_processing_profile()
    frames = FrameService(index)
    sample_lookups = OrderedDict()
    sample_lookup_lock = Lock()

    def preview_lookup(session_root, stream_id):
        metadata_path = (session_root / path_component(stream_id) / 'metadata.csv').resolve()
        if not metadata_path.is_relative_to(session_root):
            raise ValueError('camera metadata outside session')
        try:
            stat = metadata_path.stat()
            key = (session_root, stream_id, metadata_path, stat.st_size, stat.st_mtime_ns)
        except OSError:
            key = None
        try:
            manifest_stat = (session_root / 'session.json').stat()
            manifest_stamp = (manifest_stat.st_size, manifest_stat.st_mtime_ns)
        except OSError:
            manifest_stamp = None
        with sample_lookup_lock:
            cached = sample_lookups.get(key)
            if cached is not None and cached[0] == manifest_stamp:
                sample_lookups.move_to_end(key)
                return cached[1]
            try:
                manifest = build_session_manifest(session_root)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            spec = manifest.require(stream_id)
            if spec.modality != 'image' or key is None:
                raise ValueError('camera metadata is unavailable')
            lookup = camera_sample_lookup(session_root, spec)
            sample_lookups[key] = (manifest_stamp, lookup)
            sample_lookups.move_to_end(key)
            if len(sample_lookups) > 64:
                sample_lookups.popitem(last=False)
            return lookup

    def preview_proof(adjuster: AlignmentAdjuster, body: AdjustmentIn) -> str:
        from infrastructure.persistence.workbench import create_dataset_workbench

        current = create_dataset_workbench(adjuster.session_dir, adjuster.profile)
        if body.workbench_key != current.alignment_key:
            raise HTTPException(409, 'alignment changed; reload and preview again')
        args = body.model_dump(exclude={'preview_proof', 'force', 'force_reason'})
        key = sha256_json({'session': str(adjuster.session_dir), 'adjustment': args})
        return hmac.digest(_preview_secret, key.encode('ascii'), 'sha256').hex()

    def adjuster_for(name: str) -> AlignmentAdjuster:
        try:
            session = index.session_dir(name)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            manifest = build_session_manifest(session)
            return create_alignment_adjuster(session, manifest=manifest, profile=merged_profile)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def _adjustment(adjuster: AlignmentAdjuster, body: AdjustmentIn):
        try:
            return adjuster.make_adjustment(
                scope=body.scope,
                anchor_stream_id=body.stream_id,
                anchor_sample_id=body.anchor_sample_id,
                target_robot_timestamp_ns=body.target_robot_timestamp_ns,
                base_revision=body.base_revision,
                group_id=body.group_id,
                reason=body.reason,
                created_by=body.created_by,
                stage=body.stage)
        except RevisionConflict as exc:
            raise HTTPException(409, {'error': str(exc),
                                      'code': 'revision_conflict'}) from exc
        except (AdjustmentError, ValueError) as exc:
            raise HTTPException(422, {'error': str(exc)}) from exc

    @router.get('/sessions/{name}/alignment/revisions')
    def list_revisions(name: str):
        adjuster = adjuster_for(name)
        return {'current': adjuster.current_revision(),
                'revisions': adjuster.revisions_payload(),
                'stale': read_stale(adjuster.session_dir)}

    @router.get('/sessions/{name}/alignment/row/{row}')
    def grid_row(name: str, row: int):
        adjuster = adjuster_for(name)
        revision = adjuster.current_revision()
        try:
            rows = adjuster.reference_rows(revision)
        except (AdjustmentError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if not 0 <= row < len(rows):
            raise HTTPException(422, 'grid row out of range')
        summary = _row_summary(rows[row], adjuster.manifest)
        return {'row': row, 'rows': len(rows), 'revision': revision,
                'anchor_stream_id': adjuster.anchor_stream_id,
                'grid_step_ns': str(adjuster._grid_step_ns(rows)),
                'timestamp_ns': str(summary['timeline_timestamp_ns']),
                'next_timestamp_ns': (str(rows[row + 1]['timeline_timestamp_ns'])
                                      if row + 1 < len(rows) else None),
                'frame': summary,
                'streams': [{'id': s.id, 'stereo_group': s.stereo_group,
                             'source_group': s.source_group}
                            for s in adjuster.manifest.image_streams]}

    @router.get('/sessions/{name}/alignment/image')
    def image(name: str, stream_id: str, sample_id: str):
        adjuster = adjuster_for(name)
        try:
            spec = adjuster.manifest.require(stream_id)
            track = load_camera_track(adjuster.session_dir, spec)
            _, position = adjuster._find_sample(stream_id, sample_id, track=track)
            root = track.path.resolve()
            path = (root / track.filenames[position]).resolve()
        except (KeyError, ValueError) as exc:
            raise HTTPException(404, 'image sample not found') from exc
        if not (root.is_relative_to(adjuster.session_dir.resolve())
                and path.is_relative_to(root) and path.is_file()
                and path.suffix.lower() in ('.jpg', '.jpeg', '.png', '.bmp', '.webp')):
            raise HTTPException(404, 'image sample not found')
        return FileResponse(path)

    @router.post('/sessions/{name}/alignment/preview/batch-bin')
    def preview_batch_bin(name: str, body: PreviewBatchIn):
        """Serve explicitly matched images without changing the active revision."""
        try:
            data_root = index.root.resolve()
            session_root = index.session_dir(name, root=data_root)
            track_root, filenames, frame_positions, filename_positions = preview_lookup(
                session_root, body.stream_id)
            if not track_root.is_relative_to(session_root):
                raise HTTPException(404, 'image sample not found')
            samples = []
            for item in body.frames:
                sample = item.sample_id.strip()
                try:
                    frame_index = int(sample)
                except ValueError:
                    position = filename_positions[sample]
                else:
                    position = frame_positions[frame_index]
                path = (track_root / filenames[position]).resolve()
                if not (path.is_relative_to(track_root) and path.is_file()
                        and path.suffix.lower() in ('.jpg', '.jpeg', '.png', '.bmp', '.webp')):
                    raise HTTPException(404, 'image sample not found')
                samples.append((item.row, path))
            data = frames.sample_batch_bin(name, body.stream_id, samples, body.max_width,
                                           root=data_root)
        except HTTPException:
            raise
        except (KeyError, ValueError, OSError) as exc:
            raise HTTPException(404, 'image sample not found') from exc
        return Response(content=data, media_type='application/octet-stream',
                        headers={'Cache-Control': 'no-store'})

    @router.get('/sessions/{name}/alignment/compare')
    def compare(name: str, from_revision: int, to_revision: int):
        adjuster = adjuster_for(name)
        try:
            return adjuster.compare(from_revision, to_revision)
        except RevisionError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post('/sessions/{name}/alignment/adjustments/preview')
    def preview(name: str, body: AdjustmentIn):
        adjuster = adjuster_for(name)
        adjustment = _adjustment(adjuster, body)
        try:
            result = adjuster.preview(adjustment, window_ns=body.window_ns,
                                      anchor_targets=body.anchor_targets)
        except RevisionConflict as exc:
            raise HTTPException(409, {'error': str(exc),
                                      'code': 'revision_conflict'}) from exc
        except (AdjustmentError, ValueError) as exc:
            raise HTTPException(422, {'error': str(exc)}) from exc
        payload = result.to_dict()
        payload['reference_timestamp_ns'] = str(result.frame['after']['timeline_timestamp_ns'])
        if body.workbench_key is not None and (payload['can_apply'] or payload['can_force']):
            payload['preview_proof'] = preview_proof(adjuster, body)
        return payload

    @router.post('/sessions/{name}/alignment/adjustments')
    def apply_(name: str, body: AdjustmentIn, activate: bool = True,
               background: bool = False):
        adjuster = adjuster_for(name)
        if body.workbench_key is not None:
            if (not body.preview_proof or not body.preview_proof.isascii()
                    or not hmac.compare_digest(preview_proof(adjuster, body), body.preview_proof)):
                raise HTTPException(409, 'applying this draft requires its latest applicable preview')
        adjustment = _adjustment(adjuster, body)
        force_reason = adjustment.override_reason(body.force_reason) if body.force else ''
        if body.force and (not activate or not force_reason):
            raise HTTPException(422, 'forced rebuild requires activation and an explicit reason')
        if background:
            from infrastructure.process.pipeline import _pipeline
            argv = ['interfaces.cli', 'adjust', 'apply', '--session', str(adjuster.session_dir),
                    '--scope', body.scope, '--stage', body.stage, '--stream', body.stream_id,
                    '--sample', body.anchor_sample_id, '--target-ns', str(body.target_robot_timestamp_ns),
                    '--base-revision', str(body.base_revision), f'--reason={body.reason}',
                    f'--operator={body.created_by}']
            if body.group_id is not None:
                argv += ['--group', body.group_id]
            if not activate:
                argv += ['--no-activate']
            if body.force:
                argv += ['--force', f'--force-reason={force_reason}']
            key = sha256_json({'argv': argv, 'profile': adjuster.config_hash,
                               'code': adjuster.code_version})
            job = _pipeline.start('adjust-apply', '重建对齐', argv, data_root=index.root,
                                  session=adjuster.session_dir, idempotency_key=key,
                                  config_hash=adjuster.config_hash, profile=adjuster.profile.data)
            return JSONResponse(job, status_code=202)
        try:
            result = []

            def rebuild():
                info = adjuster.rebuild(adjustment, activate=activate, force=body.force,
                                        force_reason=force_reason)
                report_job_result(info.rebuild_result())
                result.append(info)
                return 0

            run_operation(adjuster.session_dir, 'adjust-apply',
                          body.model_dump(), key=None,
                          config_hash=adjuster.config_hash,
                          code_version=adjuster.code_version, operation=rebuild)
            if not result:
                raise HTTPException(409, 'alignment revision was not rebuilt; reload job status')
            info = result[0]
        except RevisionConflict as exc:
            raise HTTPException(409, {'error': str(exc),
                                      'code': 'revision_conflict'}) from exc
        except (AdjustmentError, ValueError) as exc:
            raise HTTPException(422, {'error': str(exc)}) from exc
        return info.rebuild_result()

    @router.post('/sessions/{name}/alignment/revisions/{revision}/activate')
    def activate(name: str, revision: int, body: ActivationIn | None = None):
        adjuster = adjuster_for(name)
        body = body or ActivationIn()
        try:
            info = adjuster.activate(revision, force=body.force, force_reason=body.force_reason,
                                     operator=body.created_by, base_revision=body.base_revision)
        except RevisionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (AdjustmentError, RevisionError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'revision': info.revision if info else 0,
                'activated': True, 'quality_ok': info.quality_ok if info else True,
                'forced': info.forced if info else False}

    @router.delete('/sessions/{name}/alignment/revisions/{revision}')
    def delete_failed(name: str, revision: int):
        try:
            adjuster_for(name).delete_failed_revision(revision)
        except RevisionError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'deleted': revision}

    @router.post('/sessions/{name}/alignment/undo')
    def undo(name: str):
        adjuster = adjuster_for(name)
        try:
            info = adjuster.undo()
        except RevisionError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'current': adjuster.current_revision(),
                'revision': info.revision if info else 0}

    @router.post('/sessions/{name}/alignment/redo')
    def redo(name: str):
        adjuster = adjuster_for(name)
        try:
            info = adjuster.redo()
        except RevisionError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'revision': info.revision, 'activated': info.is_current}

    return router
