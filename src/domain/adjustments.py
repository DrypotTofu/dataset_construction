"""Manual time adjustment contract (execution plan section 6).

A manual adjustment is a **stream-level global translation** applied *after*
the automatic clock fit and *before* robot/camera matching::

    t_final(s, i) = t_auto(s, i) + delta_s

Sign convention: **a positive delta moves a stream into the future**, a
negative delta moves it into the past.  The UI shows both the millisecond value
and "advance/delay" wording so "drag forward" can never be ambiguous.

``delta_ns`` is the *final absolute offset* for every stream in
``stream_ids`` — not an increment.  Re-applying the same adjustment is
idempotent; the append-only log records the previous value for auditing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from domain.session import SessionManifest
from domain.timeline import MIN_TIMESTAMP_NS, MAX_TIMESTAMP_NS

DEFAULT_ADJUSTMENT_REASON = 'manual visual synchronization'

class AdjustmentError(ValueError):
    """Invalid manual adjustment."""


class ScopeError(AdjustmentError):
    """Invalid or ambiguous adjustment scope."""


class AlignmentStage:
    CAMERA = 'camera'


class AdjustmentScope:
    STEREO_GROUP = 'stereo_group'


def calculate_offset(auto_timestamp_ns: int,
                     target_robot_timestamp_ns: int) -> int:
    """``delta = target - auto`` (positive = move into the future)."""
    if type(auto_timestamp_ns) is not int or type(target_robot_timestamp_ns) is not int:
        raise AdjustmentError('timestamps must be integer nanoseconds')
    if any(not MIN_TIMESTAMP_NS <= value <= MAX_TIMESTAMP_NS
           for value in (auto_timestamp_ns, target_robot_timestamp_ns)):
        raise AdjustmentError('timestamp is outside the signed 64-bit nanosecond range')
    offset = target_robot_timestamp_ns - auto_timestamp_ns
    if not MIN_TIMESTAMP_NS <= offset <= MAX_TIMESTAMP_NS:
        raise AdjustmentError('adjustment is outside the signed 64-bit nanosecond range')
    return offset


@dataclass(frozen=True)
class ManualAdjustment:
    """A shared endoscope offset relative to the fixed wrist-pair timeline."""

    scope: str
    stream_ids: tuple[str, ...]
    anchor_stream_id: str
    anchor_sample_id: str
    auto_timestamp_ns: int
    target_robot_timestamp_ns: int
    delta_ns: int
    base_revision: int = 0
    revision: int = 0
    group_id: str | None = None
    reason: str = DEFAULT_ADJUSTMENT_REASON
    created_by: str = ''
    created_at: str = ''
    schema_version: int = 1
    stage: str = AlignmentStage.CAMERA

    def override_reason(self, explicit: str) -> str:
        reason = self.reason.strip()
        return explicit.strip() or (reason if reason != DEFAULT_ADJUSTMENT_REASON else '')

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise AdjustmentError(
                f'unsupported adjustment schema_version {self.schema_version!r}')
        if self.scope != AdjustmentScope.STEREO_GROUP or self.stage != AlignmentStage.CAMERA:
            raise ScopeError('manual alignment only permits a shared endoscope offset')
        if len(self.stream_ids) != 2 or len(set(self.stream_ids)) != 2 or not self.group_id:
            raise ScopeError('manual alignment requires two endoscope streams in one stereo group')
        if self.anchor_stream_id not in self.stream_ids:
            raise ScopeError('the adjustment sample must belong to the endoscope pair')
        expected = calculate_offset(self.auto_timestamp_ns,
                                    self.target_robot_timestamp_ns)
        if self.delta_ns != expected:
            raise AdjustmentError(
                f'delta_ns {self.delta_ns} != target - auto ({expected})')
        if self.revision < 0 or self.base_revision < 0:
            raise AdjustmentError('revisions must be >= 0')
        if self.revision and self.revision <= self.base_revision:
            raise AdjustmentError(
                f'revision {self.revision} must be > base_revision '
                f'{self.base_revision}')

    # -- construction -----------------------------------------------------
    @classmethod
    def create(cls, *, scope: str, stream_ids: tuple[str, ...],
               anchor_stream_id: str, anchor_sample_id: str,
               auto_timestamp_ns: int, target_robot_timestamp_ns: int,
               base_revision: int = 0, revision: int = 0,
               group_id: str | None = None,
               reason: str = DEFAULT_ADJUSTMENT_REASON,
               created_by: str = '', created_at: str | None = None,
               stage: str = AlignmentStage.CAMERA) -> 'ManualAdjustment':
        return cls(
            scope=scope,
            stream_ids=tuple(stream_ids),
            anchor_stream_id=anchor_stream_id,
            anchor_sample_id=str(anchor_sample_id),
            auto_timestamp_ns=int(auto_timestamp_ns),
            target_robot_timestamp_ns=int(target_robot_timestamp_ns),
            delta_ns=calculate_offset(auto_timestamp_ns,
                                      target_robot_timestamp_ns),
            base_revision=int(base_revision),
            revision=int(revision),
            group_id=group_id,
            reason=reason,
            created_by=created_by,
            created_at=created_at or datetime.now().astimezone().isoformat(
                timespec='seconds'),
            stage=stage,
        )

    @property
    def delta_ms(self) -> float:
        return self.delta_ns / 1_000_000

    def offsets(self) -> dict[str, int]:
        return dict.fromkeys(self.stream_ids, self.delta_ns)

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'revision': self.revision,
            'base_revision': self.base_revision,
            'scope': self.scope,
            'group_id': self.group_id,
            'stream_ids': list(self.stream_ids),
            'stage': self.stage,
            'anchor': {
                'stream_id': self.anchor_stream_id,
                'sample_id': self.anchor_sample_id,
                'auto_timestamp_ns': self.auto_timestamp_ns,
                'target_robot_timestamp_ns': self.target_robot_timestamp_ns,
            },
            'delta_ns': self.delta_ns,
            'reason': self.reason,
            'created_by': self.created_by,
            'created_at': self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'ManualAdjustment':
        anchor = data['anchor']
        return cls(
            scope=str(data['scope']),
            stream_ids=tuple(data['stream_ids']),
            anchor_stream_id=str(anchor['stream_id']),
            anchor_sample_id=str(anchor['sample_id']),
            auto_timestamp_ns=int(anchor['auto_timestamp_ns']),
            target_robot_timestamp_ns=int(anchor['target_robot_timestamp_ns']),
            delta_ns=int(data['delta_ns']),
            base_revision=int(data.get('base_revision', 0)),
            revision=int(data.get('revision', 0)),
            group_id=data.get('group_id'),
            reason=str(data.get('reason', '')),
            created_by=str(data.get('created_by', '')),
            created_at=str(data.get('created_at', '')),
            schema_version=int(data.get('schema_version', 1)),
            stage=str(data['stage']),
        )


@dataclass
class AdjustmentPreview:
    """Result of a non-destructive preview (plan section 6.4)."""

    delta_ns: int
    affected_stream_ids: tuple[str, ...]
    anchor: dict[str, Any]
    frame: dict[str, Any]
    window_rows: list[dict[str, Any]] = field(default_factory=list)
    coverage_before: float = 0.0
    coverage_after: float = 0.0
    over_gap_count: int = 0
    out_of_range_ranges: list[dict[str, int]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    residual_drift: dict[str, Any] | None = None
    quality: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'delta_ns': self.delta_ns,
            'delta_ms': self.delta_ns / 1_000_000,
            'affected_stream_ids': list(self.affected_stream_ids),
            'anchor': self.anchor,
            'frame': self.frame,
            'window_rows': self.window_rows,
            'coverage_before': self.coverage_before,
            'coverage_after': self.coverage_after,
            'over_gap_count': self.over_gap_count,
            'out_of_range_ranges': self.out_of_range_ranges,
            'warnings': self.warnings,
            'residual_drift': self.residual_drift,
            'quality': self.quality,
            'can_apply': self.quality.get('ok', False),
            'can_force': self.quality.get('gate', {}).get('can_force', False),
        }
