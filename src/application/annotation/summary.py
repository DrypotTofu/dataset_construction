"""Small annotation summary used by the baseline/status tools."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

LEGACY_REL = Path('annotations.json')
V2_REL = Path('annotations') / 'annotations.json'


def _read(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def summarize_annotations(session_dir: str | Path) -> dict[str, Any]:
    session = Path(session_dir)
    out: dict[str, Any] = {'legacy': None, 'v2': None}
    legacy = _read(session / LEGACY_REL)
    if legacy is not None:
        out['legacy'] = {
            'version': legacy.get('version'),
            'status': legacy.get('status'),
            'trim': legacy.get('trim'),
            'segments': len(legacy.get('segments') or ()),
        }
    v2 = _read(session / V2_REL)
    if v2 is not None:
        segments = v2.get('segments') or ()
        out['v2'] = {
            'schema_version': v2.get('schema_version'),
            'revision': v2.get('revision'),
            'alignment_revision': v2.get('alignment_revision'),
            'reference_timeline_id': v2.get('reference_timeline_id'),
            'status': v2.get('status'),
            'task': (v2.get('task') or {}).get('task_id'),
            'segments': len(segments),
            'span_ns': ([segments[0].get('start_ns'),
                         segments[-1].get('end_ns')] if segments else None),
        }
    return out
