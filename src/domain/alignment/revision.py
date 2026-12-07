"""Alignment revision contracts and timeline projections."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from domain.alignment.columns import stream_column_key
from domain.timeline import parse_ns


GRID_SEMANTICS = 'wrist-exposure-pair-reference-v1'
SUPPORTED_GRID_SEMANTICS = frozenset((GRID_SEMANTICS,))


class RevisionError(ValueError):
    """Invalid revision operation."""


class RevisionConflict(RevisionError):
    """``base_revision`` no longer matches the active revision."""


class RevisionNotFound(RevisionError):
    pass


@dataclass
class RevisionInfo:
    revision: int
    path: Path
    manifest: dict[str, Any]
    quality: dict[str, Any]
    created_at: str = ''
    is_current: bool = False
    forced: bool = False

    @property
    def offsets_ns(self) -> dict[str, int]:
        return {str(k): int(v) for k, v in
                (self.manifest.get('offsets_ns') or {}).items()}

    @property
    def quality_ok(self) -> bool:
        return self.quality.get('ok') is True

    @property
    def can_force(self) -> bool:
        if self.quality_ok:
            return False
        gate = self.quality.get('gate', {})
        if 'can_force' in gate:
            return gate['can_force'] is True
        # Older reports recorded a coverage regression only as a warning.
        metrics = self.quality.get('metrics', {})
        return bool(metrics.get('valid_rows', 0)
                    and metrics.get('coverage', 0) >= gate.get('min_coverage', 0.5)
                    and any(warning.startswith('coverage dropped from ')
                            for warning in self.quality.get('warnings', ())))

    def rebuild_result(self) -> dict[str, Any]:
        gate = self.quality.get('gate', {})
        return {
            'revision': self.revision, 'activated': self.is_current,
            'quality_ok': self.quality_ok, 'forced': self.forced, 'can_force': self.can_force,
            'quality_summary': {
                'stage': gate.get('stage'),
                'metric': gate.get('metric', 'coverage'),
                'coverage': gate.get('coverage', self.quality.get('metrics', {}).get('coverage')),
                'base_coverage': gate.get('base_coverage'),
                'max_coverage_drop': gate.get('max_coverage_drop'),
                'pose_coverage': self.quality.get('metrics', {}).get('pose_coverage'),
                'min_robot_coverage': gate.get('min_robot_coverage'),
                'failures': gate.get('failures', []),
                'warnings': self.quality.get('warnings', []),
            },
            'offsets_ns': self.offsets_ns, 'quality': self.quality,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            'revision': self.revision,
            'path': str(self.path),
            'created_at': self.created_at,
            'is_current': self.is_current,
            'quality_ok': self.quality_ok,
            'forced': self.forced,
            'can_force': self.can_force,
            'offsets_ns': self.offsets_ns,
            'manifest': self.manifest,
            'quality': self.quality,
        }


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes')
    return bool(value)


def timeline_rows_from_grid(grid_rows: Iterable[dict[str, Any]],
                            stream_ids: Iterable[str]) -> list[dict[str, Any]]:
    """Convert wide alignment rows into long ``TimelineSample`` rows."""
    return list(iter_timeline_rows(grid_rows, stream_ids))


def iter_timeline_rows(grid_rows: Iterable[dict[str, Any]], stream_ids: Iterable[str]):
    columns = [(stream_id, stream_column_key(stream_id)) for stream_id in stream_ids]
    for row in grid_rows:
        timestamp = row.get('timeline_timestamp_ns')
        if timestamp in (None, ''):
            continue
        ts = parse_ns(timestamp)
        flags = str(row.get('quality_flags') or '')
        valid = _as_bool(row.get('valid'))
        for stream_id, key in columns:
            source_sample_id = row.get(f'{key}.source_sample_id')
            if source_sample_id in (None, ''):
                continue
            source = row.get(f'{key}.source_timestamp_ns')
            auto = row.get(f'{key}.auto_timestamp_ns')
            offset = row.get(f'{key}.manual_offset_ns')
            aligned = row.get(f'{key}.aligned_timestamp_ns')
            if any(value in (None, '') for value in (source, auto, aligned)):
                continue
            yield {
                'timeline_timestamp_ns': ts,
                'stream_id': stream_id,
                'source_sample_id': str(source_sample_id),
                'source_timestamp_ns': parse_ns(source),
                'auto_timestamp_ns': parse_ns(auto),
                'manual_offset_ns': parse_ns(offset or 0),
                'aligned_timestamp_ns': parse_ns(aligned),
                'alignment_error_ms': round(float(row.get(f'{key}.match_error_ms') or 0.0), 6),
                'interpolation_method': row.get(f'{key}.interpolation', 'nearest'),
                'valid': 'true' if (_as_bool(row.get(f'{key}.in_range', valid))
                                    and _as_bool(row.get(f'{key}.gap_ok', valid))) else 'false',
                'quality_flags': flags,
            }
