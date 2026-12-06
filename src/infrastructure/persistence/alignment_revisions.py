"""Alignment revision store (execution plan sections 6.4, 6.7, 6.9).

Layout::

    <session>/alignment/
    ├── auto/                         # optional automatic baseline cache
    ├── adjustments.jsonl             # append-only manual adjustment log
    ├── revisions/
    │   ├── v0001/
    │   │   ├── timeline.csv          # long format, one row per (grid, stream)
    │   │   ├── grid.csv              # wide grid with robot state (export input)
    │   │   ├── manifest.json         # provenance of this revision
    │   │   └── quality.json          # quality report / activation gate
    │   └── v0002/ ...
    └── current.json                  # atomic pointer to the active revision

Revision ``0`` means "automatic alignment, no manual adjustment". A session
without ``current.json`` starts at revision 0.
"""
from __future__ import annotations

import csv
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from typing import Any

from domain.alignment.revision import (
    SUPPORTED_GRID_SEMANTICS, RevisionConflict, RevisionError, RevisionInfo,
    RevisionNotFound,
)
from infrastructure.persistence.atomic_io import (
    append_jsonl,
    atomic_text_writer,
    atomic_write_json,
    read_json,
    read_jsonl,
)

_REVISION_RE = re.compile(r'^v(?P<num>\d{4,})$')


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _write_csv_atomic(path: Path, rows: list[dict[str, Any]],
                      fieldnames: list[str] | None = None) -> Path:
    if fieldnames is None:
        fieldnames = list(dict.fromkeys(key for row in rows for key in row))
    with atomic_text_writer(path) as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    return path


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise RevisionNotFound(f'revision file missing: {path}')
    with open(path, encoding='utf-8-sig', newline='') as fh:
        return list(csv.DictReader(fh))


class RevisionStore:
    """Read/write alignment revisions for one session."""

    def __init__(self, session_dir: str | Path):
        self.session_dir = Path(session_dir)
        self.root = self.session_dir / 'alignment'
        self.revisions_dir = self.root / 'revisions'
        self.current_path = self.root / 'current.json'
        self.adjustments_path = self.root / 'adjustments.jsonl'

    # -- discovery --------------------------------------------------------
    @staticmethod
    def revision_number(path: Path) -> int | None:
        match = _REVISION_RE.match(path.name)
        return int(match.group('num')) if match else None

    def revision_dir(self, revision: int) -> Path:
        if revision < 1:
            raise RevisionError(f'revision must be >= 1, got {revision}')
        return self.revisions_dir / f'v{revision:04d}'

    def list_revisions(self) -> list[int]:
        if not self.revisions_dir.is_dir():
            return []
        out = []
        for path in self.revisions_dir.iterdir():
            num = self.revision_number(path)
            if num is not None and (path / 'manifest.json').is_file():
                out.append(num)
        return sorted(out)

    def current_revision(self) -> int:
        data = read_json(self.current_path)
        if not data:
            return 0
        return int(data.get('revision', 0))

    def current(self) -> RevisionInfo | None:
        revision = self.current_revision()
        if revision <= 0:
            return None
        info = self.read_info(revision)
        info.is_current = True
        return info

    def read_info(self, revision: int) -> RevisionInfo:
        path = self.revision_dir(revision)
        manifest = read_json(path / 'manifest.json')
        if not manifest:
            raise RevisionNotFound(f'revision v{revision:04d} has no manifest')
        quality = read_json(path / 'quality.json', default={}) or {}
        forced = quality.get('ok') is not True and any(
            event.get('revision') == revision and event.get('forced') is True
            and event.get('event') in ('apply', 'force_activate')
            for event in self.adjustments())
        return RevisionInfo(revision=revision, path=path, manifest=manifest,
                            quality=quality,
                            created_at=str(manifest.get('created_at', '')),
                            is_current=(revision == self.current_revision()), forced=forced)

    def next_revision(self) -> int:
        reserved = (self.revision_number(path) for path in self.revisions_dir.iterdir()
                    ) if self.revisions_dir.is_dir() else ()
        used = [number for number in reserved if number is not None]
        deleted = [int(event['revision']) for event in self.adjustments()
                   if event.get('event') == 'delete_failed']
        return max([0, *used, *deleted]) + 1

    def delete_failed(self, revision: int) -> None:
        info = self.read_info(revision)
        if info.is_current or info.quality_ok or info.forced:
            raise RevisionError('only inactive revisions without a successful quality review or override can be deleted')
        path = info.path.resolve()
        root = self.revisions_dir.resolve()
        if path.parent != root or not root.is_relative_to(self.session_dir.resolve()):
            raise RevisionError('revision directory is outside the session')
        self.append_adjustment({'event': 'delete_failed', 'revision': revision,
                                'created_at': _now()})
        shutil.rmtree(path)

    # -- writing ----------------------------------------------------------
    def write_revision(self, revision: int, *,
                       grid_rows: list[dict[str, Any]],
                       timeline_rows: list[dict[str, Any]],
                       manifest: dict[str, Any],
                       quality: dict[str, Any]) -> RevisionInfo:
        if not grid_rows or not timeline_rows:
            raise RevisionError('refusing to write an empty revision')
        path = self.revision_dir(revision)
        if path.exists():
            raise RevisionError(f'revision v{revision:04d} already exists')
        path.parent.mkdir(parents=True, exist_ok=True)
        timeline_fields = ['timeline_timestamp_ns', 'stream_id',
                           'source_sample_id', 'source_timestamp_ns',
                           'auto_timestamp_ns', 'manual_offset_ns',
                           'aligned_timestamp_ns', 'alignment_error_ms',
                           'interpolation_method', 'valid', 'quality_flags']
        manifest = dict(manifest)
        manifest.setdefault('created_at', _now())
        if manifest.setdefault('revision', revision) != revision:
            raise RevisionError(f'manifest revision does not match v{revision:04d}')
        manifest.setdefault('reference_timeline_id', 'robot-reference-v1')
        manifest.setdefault('grid_size', len(grid_rows))
        manifest.setdefault('timeline_rows', len(timeline_rows))
        with tempfile.TemporaryDirectory(prefix=f'.{path.name}.', dir=path.parent) as temp:
            staged = Path(temp) / 'revision'
            _write_csv_atomic(staged / 'grid.csv', grid_rows)
            _write_csv_atomic(staged / 'timeline.csv', timeline_rows, timeline_fields)
            atomic_write_json(staged / 'quality.json', quality)
            atomic_write_json(staged / 'manifest.json', manifest)
            os.rename(staged, path)
        return RevisionInfo(revision=revision, path=path, manifest=manifest,
                            quality=quality,
                            created_at=str(manifest['created_at']))

    def append_adjustment(self, record: dict[str, Any]) -> Path:
        return append_jsonl(self.adjustments_path, record)

    def adjustments(self) -> list[dict[str, Any]]:
        return read_jsonl(self.adjustments_path)

    def last_adjustment(self) -> dict[str, Any] | None:
        records = self.adjustments()
        return records[-1] if records else None

    # -- reading ----------------------------------------------------------
    def read_grid(self, revision: int) -> list[dict[str, str]]:
        directory = self.revision_dir(revision) if revision else self.root / 'auto'
        return _read_csv(directory / 'grid.csv')

    def read_timeline_rows(self, revision: int) -> list[dict[str, str]]:
        return _read_csv(self.revision_dir(revision) / 'timeline.csv')

    def read_quality(self, revision: int) -> dict[str, Any]:
        return read_json(self.revision_dir(revision) / 'quality.json',
                         default={}) or {}

    # -- activation -------------------------------------------------------
    def require_usable(self, revision: int) -> RevisionInfo:
        info = self.read_info(revision)
        if not (info.quality_ok or info.forced):
            raise RevisionError(
                f'revision v{revision:04d} failed quality validation')
        if info.manifest.get('grid_semantics') not in SUPPORTED_GRID_SEMANTICS:
            raise RevisionError(
                f'revision v{revision:04d} has an unsupported reference grid; rebuild it')
        return info

    def redo_history(self) -> list[int]:
        return list((read_json(self.current_path) or {}).get('redo', ()))

    def switch_current(self, revision: int, *, redo: list[int],
                       stale: dict[str, Any] | None) -> RevisionInfo | None:
        """Commit the pointer, history and staleness in one atomic write."""
        info = self.require_usable(revision) if revision else None
        atomic_write_json(self.current_path, {
            'schema_version': 2,
            'revision': revision,
            'quality_ok': info.quality_ok if info else True,
            'forced': info.forced if info else False,
            'activated_at': _now(),
            'activation_id': uuid4().hex,
            'path': f'revisions/v{revision:04d}' if revision else 'auto',
            'redo': redo,
            'stale': stale,
        })
        if info is not None:
            info.is_current = True
        return info

    # -- comparison -------------------------------------------------------
    def compare(self, from_revision: int, to_revision: int) -> dict[str, Any]:
        a = self.read_info(from_revision)
        b = self.read_info(to_revision)
        offsets_a = a.offsets_ns
        offsets_b = b.offsets_ns
        keys = sorted(set(offsets_a) | set(offsets_b))
        offset_changes = {k: {'from': offsets_a.get(k, 0),
                              'to': offsets_b.get(k, 0),
                              'delta': offsets_b.get(k, 0) - offsets_a.get(k, 0)}
                          for k in keys
                          if offsets_a.get(k, 0) != offsets_b.get(k, 0)}
        metrics_a = a.quality.get('metrics', {})
        metrics_b = b.quality.get('metrics', {})

        def metric(key: str) -> dict[str, Any]:
            return {'from': metrics_a.get(key), 'to': metrics_b.get(key)}

        return {
            'from': {'revision': a.revision, 'created_at': a.created_at,
                     'grid_size': a.manifest.get('grid_size'),
                     'quality_ok': a.quality_ok},
            'to': {'revision': b.revision, 'created_at': b.created_at,
                   'grid_size': b.manifest.get('grid_size'),
                   'quality_ok': b.quality_ok},
            'offset_changes': offset_changes,
            'coverage': metric('coverage'),
            'valid_rows': metric('valid_rows'),
            'invalid_rows': metric('invalid_rows'),
            'camera_error_ms': {'from': metrics_a.get('camera_error_ms', {}),
                                'to': metrics_b.get('camera_error_ms', {})},
            'warnings': (b.quality.get('warnings') or []),
        }
