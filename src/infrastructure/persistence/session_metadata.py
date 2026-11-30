"""Merge session metadata on disk under the session file lock."""
from pathlib import Path

import json

from infrastructure.persistence.atomic_io import atomic_write_json, file_lock


def merge_into_session_json(session_dir: Path, meta: dict) -> None:
    path = session_dir / 'session.json'
    if not path.exists():
        print('  WARNING: session.json not found, skip merge')
        return
    with file_lock(path):
        data = json.loads(path.read_text(encoding='utf-8'))
        data.setdefault('session_meta', {}).update(meta)
        atomic_write_json(path, data)
    print(f'  merged into {path}')
