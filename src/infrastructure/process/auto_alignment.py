"""Run Web-triggered automatic alignment against a fixed session path."""
from __future__ import annotations

import threading
from pathlib import Path

from infrastructure.persistence import session_layout as sl
from infrastructure.persistence.session_reader import build_session_manifest, load_session_json
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.legacy_alignment import (
    build_camera_anchor_alignment, write_alignment_tables,
)
from application.alignment.jobs import AlignmentJobs
from infrastructure.persistence.session_index import SessionIndex, row_count
from infrastructure.persistence.jobs import JobStore
from infrastructure.runtime_paths import job_state_dir

ANCHOR = 'camera_arm_2'
OTHER_CAMERAS = ('camera_arm_1', 'camera_arm_3')
INCLUDE_JOINTS = False


def alignment_jobs_for(session: Path) -> AlignmentJobs:
    session = session.resolve()
    return AlignmentJobs(session, JobStore.for_data_root(session.parent, 'alignment'))


def start_alignment(index: SessionIndex, name: str) -> dict:
    """Start (async) alignment generation for ``name`` if needed.

    Returns immediately:
      - {'status': 'already_aligned', 'n_rows': int}   table already exists
      - {'status': 'started'}                          job spawned (or already
                                                       running for this session)

    Raises ValueError with a user-facing Chinese message for missing robot
    data or missing anchor-camera metadata (checked synchronously so the
    frontend gets an immediate 422).
    """
    with index.mutation_lock:
        session = index.session_dir(name)
        out_path = index.alignment_path(name)
        if out_path.is_file() and (n_rows := row_count(out_path)) > 0:
            return {'status': 'already_aligned', 'n_rows': n_rows}

        jobs = alignment_jobs_for(session)
        if jobs.status()['status'] == 'running':
            return {'status': 'started'}
        if not _robot_arms_available(session):
            raise ValueError('无法生成对齐：会话没有机器人数据')
        versioned = bool(load_session_json(session).get('capture_streams'))
        if versioned:
            build_session_manifest(session)
        else:
            meta = sl.camera_metadata_path(session, ANCHOR)
            if not meta.is_file():
                raise ValueError(f'无法生成对齐：锚点相机元数据缺失 ({meta})')

        job, created = jobs.start(versioned)
        if not created:
            return {'status': 'started'}
        worker = threading.Thread(target=_run_job, args=(index, session, job.id), daemon=True)
        try:
            worker.start()
        except RuntimeError as exc:
            jobs.fail(job.id, str(exc))
            raise
    return {'status': 'started'}


def alignment_status(session: Path) -> dict:
    """Current durable progress of the alignment job for ``session`` (or idle)."""
    return alignment_jobs_for(session).status()


def running_alignments(root: Path | None = None) -> list[Path]:
    if root is None or not job_state_dir(root, 'alignment').is_dir():
        return []
    store = JobStore.for_data_root(root, 'alignment')
    store.recover()
    return [Path(job.session) for job in store.active() if job.session]


def _run_job(index: SessionIndex, session: Path, job_id: str) -> None:
    jobs = alignment_jobs_for(session)
    job = jobs.store.get(job_id)
    if job is None:
        return
    started_epoch = float(job.params['started_epoch'])
    versioned = bool(job.params['versioned'])

    def cb(stage: str, done: int, total: int) -> None:
        jobs.progress(job_id, stage, done, total)

    with jobs.heartbeats(job_id):
        try:
            if versioned:
                adjuster = create_alignment_adjuster(session)
                adjuster.materialize_auto()
                stats = adjuster.auto_result().stats
                index.invalidate_path(session)
                jobs.finish(job_id, {
                    'n_rows': stats['evaluated_rows'],
                    'pose_valid_rows': stats['pose_valid_rows'],
                    'valid_rows': stats['valid_rows'],
                }, started_epoch)
                return
            df, stats = build_camera_anchor_alignment(
                session, ANCHOR, list(OTHER_CAMERAS), INCLUDE_JOINTS,
                progress_cb=cb, require_other_cameras=False)
            out_path = sl.alignment_path(session)
            valid = write_alignment_tables(df, out_path, session / sl.ALIGNMENT_VALID_REL)
            index.invalidate_path(session)
            jobs.finish(job_id, {
                'n_rows': int(len(df)),
                'pose_valid_rows': int(stats['pose_valid_rows']),
                'valid_rows': int(len(valid)),
                'drift_ms': {k: float(v) for k, v in stats['drift'].items()},
            }, started_epoch)
        except Exception as e:  # noqa: BLE001 — surface any failure to the UI
            jobs.fail(job_id, str(e))


def _robot_arms_available(session_dir: Path) -> bool:
    csvs = sl.find_per_arm_robot_pose_csvs(session_dir)
    if csvs:
        return any(p.is_file() and p.stat().st_size > 0 for p in csvs.values())
    return sl.legacy_robot_pose_path(session_dir) is not None
