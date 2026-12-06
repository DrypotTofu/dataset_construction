"""Quality flags and reports (execution plan section 5.2 / P1-03).

Flags are short machine-readable strings stored on timeline samples, annotations
and exported episodes.  Reports aggregate them; the wording shown to the
operator is added by the web layer, never stored.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable


class Flags:
    """Canonical quality-flag constants."""

    # alignment / coverage
    OUTSIDE_ROBOT_COVERAGE = 'outside_robot_coverage'
    CAMERA_OUT_OF_RANGE = 'camera_out_of_range'
    UNPAIRED_CAMERA_FRAME = 'unpaired_camera_frame'
    MATCH_GAP_EXCEEDED = 'match_gap_exceeded'
    NON_MONOTONIC = 'non_monotonic'
    CLOCK_FIT_EXTRAPOLATED = 'clock_fit_extrapolated'

    # streams / rig
    MISSING_STREAM = 'missing_stream'
    INCOMPLETE_STEREO = 'incomplete_stereo'
    STEREO_SYNC_BROKEN = 'stereo_sync_broken'
    MISSING_WRIST_CAMERA = 'missing_wrist_camera'

    # data validity
    INVALID_STATE = 'invalid_state'
    INVALID_ACTION = 'invalid_action'
    NAN_VALUE = 'nan_value'
    INF_VALUE = 'inf_value'
    NO_TASK = 'no_task'
    NO_INSTRUCTION = 'no_instruction'

    # provenance
    STALE_DERIVED = 'stale_derived'
    MIGRATED_FROM_V1 = 'migrated_from_v1'
    MIGRATION_UNVERIFIED = 'migration_unverified'

    # manual adjustment
    MANUAL_OFFSET_APPLIED = 'manual_offset_applied'
    RESIDUAL_DRIFT_SUSPECTED = 'residual_drift_suspected'


SEVERITY: dict[str, str] = {
    Flags.OUTSIDE_ROBOT_COVERAGE: 'error',
    Flags.CAMERA_OUT_OF_RANGE: 'error',
    Flags.UNPAIRED_CAMERA_FRAME: 'error',
    Flags.MATCH_GAP_EXCEEDED: 'error',
    Flags.NON_MONOTONIC: 'error',
    Flags.CLOCK_FIT_EXTRAPOLATED: 'warning',
    Flags.MISSING_STREAM: 'warning',
    Flags.INCOMPLETE_STEREO: 'warning',
    Flags.STEREO_SYNC_BROKEN: 'warning',
    Flags.MISSING_WRIST_CAMERA: 'warning',
    Flags.INVALID_STATE: 'error',
    Flags.INVALID_ACTION: 'error',
    Flags.NAN_VALUE: 'error',
    Flags.INF_VALUE: 'error',
    Flags.NO_TASK: 'error',
    Flags.NO_INSTRUCTION: 'error',
    Flags.STALE_DERIVED: 'warning',
    Flags.MIGRATED_FROM_V1: 'info',
    Flags.MIGRATION_UNVERIFIED: 'warning',
    Flags.MANUAL_OFFSET_APPLIED: 'info',
    Flags.RESIDUAL_DRIFT_SUSPECTED: 'warning',
}


def severity(flag: str) -> str:
    return SEVERITY.get(flag, 'warning')


@dataclass(frozen=True)
class QualityIssue:
    """One human-addressable problem."""

    code: str
    message: str
    count: int = 1
    time_ranges: tuple[tuple[int, int], ...] = ()
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {'code': self.code, 'severity': severity(self.code),
                'message': self.message, 'count': self.count}
        if self.time_ranges:
            data['time_ranges'] = [{'start_ns': a, 'end_ns': b}
                                   for a, b in self.time_ranges]
        if self.field:
            data['field'] = self.field
        return data


@dataclass
class QualityReport:
    """Aggregated quality metrics for a timeline / episode / export."""

    ok: bool = True
    metrics: dict[str, float | int] = field(default_factory=dict)
    flags: dict[str, int] = field(default_factory=dict)
    issues: list[QualityIssue] = field(default_factory=list)
    generated_at: str = ''

    def add_flag(self, flag: str, count: int = 1) -> None:
        self.flags[flag] = self.flags.get(flag, 0) + int(count)
        if severity(flag) == 'error':
            self.ok = False

    def add_issue(self, issue: QualityIssue) -> None:
        self.issues.append(issue)
        self.flags[issue.code] = self.flags.get(issue.code, 0) + issue.count
        if severity(issue.code) == 'error':
            self.ok = False

    def error_flags(self) -> dict[str, int]:
        return {f: n for f, n in self.flags.items()
                if severity(f) == 'error' and n > 0}

    def to_dict(self) -> dict[str, Any]:
        return {
            'ok': bool(self.ok),
            'generated_at': self.generated_at,
            'metrics': self.metrics,
            'flags': dict(sorted(self.flags.items())),
            'issues': [i.to_dict() for i in self.issues],
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'QualityReport':
        issues = []
        for item in data.get('issues', ()):
            ranges = tuple((int(r['start_ns']), int(r['end_ns']))
                           for r in item.get('time_ranges', ()))
            issues.append(QualityIssue(
                code=str(item.get('code', 'unknown')),
                message=str(item.get('message', '')),
                count=int(item.get('count', 1)),
                time_ranges=ranges,
                field=item.get('field'),
            ))
        return cls(ok=bool(data.get('ok', True)),
                   metrics=dict(data.get('metrics') or {}),
                   flags=dict(data.get('flags') or {}),
                   issues=issues,
                   generated_at=str(data.get('generated_at', '')))

    @classmethod
    def from_samples(cls, samples: Iterable[Any], *,
                     metrics: dict[str, Any] | None = None) -> 'QualityReport':
        """Aggregate flags from ``TimelineSample``-like objects."""
        report = cls(metrics=dict(metrics or {}))
        total = 0
        invalid = 0
        counts: dict[str, int] = {}
        for sample in samples:
            total += 1
            if not getattr(sample, 'valid', True):
                invalid += 1
            for flag in getattr(sample, 'quality_flags', ()):
                counts[flag] = counts.get(flag, 0) + 1
        for flag, count in counts.items():
            report.add_flag(flag, count)
        report.metrics.setdefault('samples', total)
        report.metrics.setdefault('invalid_samples', invalid)
        report.metrics.setdefault(
            'valid_ratio', (total - invalid) / total if total else 0.0)
        return report
