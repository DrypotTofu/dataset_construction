"""Derived-artifact lineage and staleness (execution plan sections 6.4, 8.3).

Every derived artifact (alignment revision, episode, exported dataset, preview
video) records the session, alignment revision, annotation revision, config
hash and code version it was built from.  When an input changes, dependent
artifacts are marked stale instead of being silently mixed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from infrastructure.persistence.atomic_io import atomic_write_json, read_json
from infrastructure.persistence.input_snapshot import input_snapshot, snapshot_matches
from infrastructure.persistence.alignment_meta import read_meta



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


def write_lineage(path: str | Path, record: ArtifactRecord,
                  parents: list[ArtifactRecord] | None = None) -> Path:
    data = LineageRecord(record.session_id, record, list(parents or [])).to_dict()
    for entry in [data['artifact'], *data['parents']]:
        for key in ('job_id', 'created_at', 'code_version', 'config_hash', 'annotation_revision'):
            if not entry[key]:
                del entry[key]
    return atomic_write_json(path, data, compact=True)


def write_lineage_index(path: Path, version: Path) -> Path:
    if version.resolve().parent != path.parent.resolve():
        raise ValueError('lineage index must point to a sibling version')
    return atomic_write_json(path, {'version': version.name}, compact=True)


def read_lineage(path: str | Path) -> LineageRecord | None:
    path = Path(path)
    if path.name == 'lineage.json' and (path.parent / 'meta.json').is_file():
        data = read_meta(path.parent)['lineage']
    else:
        data = read_json(path)
    if data and 'version' in data:
        target = (path.parent / data['version']).resolve()
        if target.parent != path.parent.resolve():
            raise ValueError('invalid lineage index target')
        data = read_json(target / 'lineage.json')
    return LineageRecord.from_dict(data) if data else None


def read_stale(session_dir: str | Path) -> dict[str, Any] | None:
    root = Path(session_dir).resolve()
    pointer = read_json(root / 'alignment' / 'current.json') or {}
    data = pointer.get('stale') or {}
    marked = {name for name in (data.get('artifacts') or ()) if isinstance(name, str)}
    current = input_snapshot(root)
    pending = []
    for name in sorted(marked | {'episodes', 'dataset_export'}):
        relative = Path(name)
        if not relative.parts or relative.anchor or '..' in relative.parts:
            continue
        artifact = root / relative
        try:
            if not artifact.resolve().is_relative_to(root):
                continue
            sidecar = (artifact / 'lineage.json'
                       if name in ('episodes', 'dataset_export') or artifact.is_dir()
                       else artifact.with_suffix(artifact.suffix + '.lineage.json'))
            if not sidecar.resolve().is_relative_to(root):
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        lineage = read_lineage(sidecar)
        if name not in ('episodes', 'dataset_export'):
            if lineage:
                if (lineage.artifact.alignment_revision != current['alignment_revision']
                        or not snapshot_matches(root, lineage.artifact.extra.get('inputs'), current)):
                    pending.append(name)
            elif artifact.exists():
                pending.append(name)
            continue
        if lineage is None:
            if name in marked and artifact.exists():
                pending.append(name)
        elif not snapshot_matches(root, lineage.artifact.extra.get('inputs'), current):
            pending.append(name)
    if not pending:
        return None
    return {'reason': 'derived artifact inputs changed', **data,
            'alignment_revision': current['alignment_revision'], 'artifacts': pending}
