"""Merge session metadata on disk under the session file lock."""
from pathlib import Path

import json

from infrastructure.persistence.atomic_io import atomic_write_json, file_lock


def merge_into_session_json(session_dir: Path, meta: dict) -> None:
    path = session_dir / 'session.json'
    with file_lock(path):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            print('  WARNING: session.json not found, skip merge')
            return
        if not isinstance(data, dict):
            raise ValueError(f'{path}: expected a session object')
        stored = data.get('session_meta')
        if stored is not None and not isinstance(stored, dict):
            raise ValueError(f'{path}: session_meta must be an object')
        data['session_meta'] = {**(stored or {}), **meta}
        atomic_write_json(path, data)
    print(f'  merged into {path}')
