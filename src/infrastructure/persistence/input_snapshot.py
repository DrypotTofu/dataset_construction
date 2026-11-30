"""Read and fingerprint the file-backed inputs to a versioned operation."""
from __future__ import annotations

from pathlib import Path

from application.jobs.execution import CLEANING_REL
from domain.fingerprints import sha256_json
from infrastructure.persistence.atomic_io import read_json, sha256_file
from infrastructure.persistence.session_layout import find_per_arm_robot_pose_csvs
from infrastructure.persistence.session_reader import discover_camera_dirs


def input_snapshot(session: Path) -> dict:
    pointer = read_json(session / 'alignment' / 'current.json') or {}
    annotation = session / 'annotations' / 'annotations.json'
    if not annotation.is_file():
        annotation = session / 'annotations.json'
    raw_files = [session / 'session.json', *find_per_arm_robot_pose_csvs(session).values()]
    if session.is_dir():
        for camera in discover_camera_dirs(session):
            raw_files.extend(camera / name for name in ('metadata.csv', 'clock_sync.csv'))
    raw_hashes = {p.relative_to(session).as_posix(): sha256_file(p)
                  for p in raw_files if p.is_file()}
    snapshot = {'alignment_revision': int(pointer.get('revision', 0)),
                'capture_sha256': raw_hashes,
                'annotation_sha256': sha256_file(annotation) if annotation.is_file() else None}
    cleaning = session / CLEANING_REL
    if cleaning.is_file():
        snapshot['cleaning_sha256'] = sha256_file(cleaning)
    return snapshot


def operation_key(session: Path, kind: str, params: dict, *,
                  config_hash: str, code_version: str) -> str:
    return sha256_json({'session': str(session.resolve()), 'kind': kind,
                        'params': params, 'config_hash': config_hash,
                        'code_version': code_version, 'inputs': input_snapshot(session)})
