"""Read and fingerprint the file-backed inputs to a versioned operation."""
from __future__ import annotations

from pathlib import Path

from infrastructure.persistence.workbench_state import WorkbenchState
from domain.fingerprints import sha256_json
from infrastructure.persistence.alignment_meta import matches_file, matches_files
from infrastructure.persistence.atomic_io import read_json, file_fingerprint, file_fingerprints
from infrastructure.persistence.session_layout import find_per_arm_robot_pose_csvs
from infrastructure.persistence.session_reader import camera_bindings, load_session_json


def capture_fingerprints(session: Path) -> dict:
    raw_files = [session / 'session.json', *find_per_arm_robot_pose_csvs(session).values()]
    for stream_id in camera_bindings(load_session_json(session)):
        raw_files.extend(session / stream_id / name for name in ('metadata.csv', 'clock_sync.csv'))
    return file_fingerprints(session, raw_files)


def input_snapshot(session: Path) -> dict:
    pointer_path = session / 'alignment' / 'current.json'
    try:
        pointer = read_json(pointer_path)
    except (OSError, ValueError) as exc:
        raise ValueError(f'{pointer_path}: cannot read alignment pointer: {exc}') from exc
    if pointer is None and not pointer_path.exists():
        pointer = {}
    if not isinstance(pointer, dict):
        raise ValueError(f'{pointer_path}: expected an alignment pointer object')
    annotation = session / 'annotations' / 'annotations.json'
    snapshot = {'alignment_revision': int(pointer.get('revision', 0)),
                'capture_sha256': capture_fingerprints(session),
                'annotation_sha256': file_fingerprint(annotation)}
    cleaning = WorkbenchState(session).read('cleaning')
    if cleaning is not None:
        snapshot['cleaning_sha256'] = sha256_json(cleaning)
    return snapshot


# LEGACY-COMPAT(remove-after-v2): existing derived-artifact sidecars stored byte hashes.
def snapshot_matches(session: Path, saved: dict | None, current: dict) -> bool:
    if saved == current:
        return True
    if not saved or saved.keys() != current.keys() or saved['alignment_revision'] != current['alignment_revision']:
        return False
    if not matches_files(session, saved['capture_sha256'], current['capture_sha256']):
        return False
    if not matches_file(session / 'annotations' / 'annotations.json', saved['annotation_sha256'],
                        current['annotation_sha256']):
        return False
    if saved.get('cleaning_sha256') == current.get('cleaning_sha256'):
        return True
    old = session / 'annotations' / 'workbench' / 'cleaning.json'
    return (matches_file(old, saved['cleaning_sha256'], file_fingerprint(old))
            and sha256_json(read_json(old)) == current['cleaning_sha256'])


def operation_key(session: Path, kind: str, params: dict, *,
                  config_hash: str, code_version: str) -> str:
    return sha256_json({'session': str(session.resolve()), 'kind': kind,
                        'params': params, 'config_hash': config_hash,
                        'code_version': code_version, 'inputs': input_snapshot(session)})
