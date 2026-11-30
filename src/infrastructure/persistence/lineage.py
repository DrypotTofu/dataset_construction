"""Derived-artifact lineage and staleness (execution plan sections 6.4, 8.3).

Every derived artifact (alignment revision, episode, exported dataset, preview
video) records the session, alignment revision, annotation revision, config
hash and code version it was built from.  When an input changes, dependent
artifacts are marked stale instead of being silently mixed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from infrastructure.persistence.atomic_io import atomic_write_json, read_json
from infrastructure.persistence.input_snapshot import input_snapshot

STALE_FILENAME = 'stale.json'


@dataclass
class ArtifactRecord:
    """One output produced from a session state."""

    path: str
    kind: str
    session_id: str
    alignment_revision: int = 0
    annotation_revision: int = 0
    config_hash: str = ''
    code_version: str = ''
    job_id: str | None = None
    created_at: str = ''
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = {
            'path': self.path,
            'kind': self.kind,
            'session_id': self.session_id,
            'alignment_revision': self.alignment_revision,
            'annotation_revision': self.annotation_revision,
            'config_hash': self.config_hash,
            'code_version': self.code_version,
            'job_id': self.job_id,
            'created_at': self.created_at,
        }
        if self.extra:
            data['extra'] = self.extra
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'ArtifactRecord':
        return cls(
            path=str(data['path']),
            kind=str(data['kind']),
            session_id=str(data['session_id']),
            alignment_revision=int(data.get('alignment_revision', 0)),
            annotation_revision=int(data.get('annotation_revision', 0)),
            config_hash=str(data.get('config_hash', '')),
            code_version=str(data.get('code_version', '')),
            job_id=data.get('job_id'),
            created_at=str(data.get('created_at', '')),
            extra=dict(data.get('extra') or {}),
        )


@dataclass
class LineageRecord:
    """Lineage of one derived artifact."""

    session_id: str
    artifact: ArtifactRecord
    parents: list[ArtifactRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {'session_id': self.session_id,
                'artifact': self.artifact.to_dict(),
                'parents': [p.to_dict() for p in self.parents]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'LineageRecord':
        return cls(session_id=str(data['session_id']),
                   artifact=ArtifactRecord.from_dict(data['artifact']),
                   parents=[ArtifactRecord.from_dict(p)
                            for p in data.get('parents', ())])


def is_stale(record: ArtifactRecord, *, alignment_revision: int,
             annotation_revision: int, config_hash: str = '') -> tuple[bool, list[str]]:
    """Return ``(stale, reasons)`` for an artifact vs current inputs."""
    reasons: list[str] = []
    if record.alignment_revision != alignment_revision:
        reasons.append(
            f'alignment revision {record.alignment_revision} != current '
            f'{alignment_revision}')
    if record.annotation_revision != annotation_revision:
        reasons.append(
            f'annotation revision {record.annotation_revision} != current '
            f'{annotation_revision}')
    if config_hash and record.config_hash != config_hash:
        reasons.append('config hash changed')
    return bool(reasons), reasons


def write_lineage(path: str | Path, record: ArtifactRecord,
                  parents: list[ArtifactRecord] | None = None) -> Path:
    return atomic_write_json(path, LineageRecord(
        session_id=record.session_id, artifact=record,
        parents=list(parents or [])).to_dict())


def read_lineage(path: str | Path) -> LineageRecord | None:
    data = read_json(path)
    return LineageRecord.from_dict(data) if data else None


def mark_stale(session_dir: str | Path, *, reason: str,
               artifacts: list[str], alignment_revision: int = 0) -> Path:
    """Write ``<session>/stale.json`` listing derived outputs to rebuild."""
    p = Path(session_dir) / STALE_FILENAME
    payload = {
        'marked_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'reason': reason,
        'alignment_revision': alignment_revision,
        'artifacts': artifacts,
    }
    atomic_write_json(p, payload)
    return p


def read_stale(session_dir: str | Path) -> dict[str, Any] | None:
    root = Path(session_dir)
    pointer = read_json(root / 'alignment' / 'current.json') or {}
    data = pointer.get('stale') if 'stale' in pointer else read_json(root / STALE_FILENAME)
    marked = set((data or {}).get('artifacts', ()))
    current = input_snapshot(root)
    pending = []
    for name in sorted(marked | {'episodes', 'dataset_export'}):
        if name not in ('episodes', 'dataset_export'):
            artifact = root / name
            sidecar = (artifact / 'lineage.json' if artifact.is_dir()
                       else artifact.with_suffix(artifact.suffix + '.lineage.json'))
            lineage = read_lineage(sidecar)
            if lineage:
                if (lineage.artifact.alignment_revision != current['alignment_revision']
                        or lineage.artifact.extra.get('inputs') != current):
                    pending.append(name)
            elif (data and 'stale' not in pointer) or artifact.exists():
                pending.append(name)
            continue
        lineage = read_lineage(root / name / 'lineage.json')
        if lineage is None:
            if name in marked and (root / name).exists():
                pending.append(name)
        elif lineage.artifact.extra.get('inputs') != current:
            pending.append(name)
    if not pending:
        return None
    return {'reason': 'derived artifact inputs changed', **(data or {}),
            'alignment_revision': current['alignment_revision'] if pointer else
            (data or {}).get('alignment_revision', 0), 'artifacts': pending}


def clear_stale(session_dir: str | Path) -> None:
    try:
        (Path(session_dir) / STALE_FILENAME).unlink()
    except OSError:
        pass
