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
from domain.streams import StreamSpec


class AdjustmentError(ValueError):
    """Invalid manual adjustment."""


class ScopeError(AdjustmentError):
    """Invalid or ambiguous adjustment scope."""


class StereoLockedError(AdjustmentError):
    """A single eye of a hardware-synchronised stereo group was targeted."""


class AlignmentStage:
    """The two manual-alignment stages used by the workbench."""

    CAMERA = 'camera'
    ROBOT = 'robot'
    ALL = (CAMERA, ROBOT)


class AdjustmentScope:
    STREAM = 'stream'
    STEREO_GROUP = 'stereo_group'
    SOURCE_GROUP = 'source_group'
    WRIST_GROUP = 'wrist_group'
    CAMERA_GROUP = 'camera_group'
    ALL = (STREAM, STEREO_GROUP, SOURCE_GROUP, WRIST_GROUP, CAMERA_GROUP)


def calculate_offset(auto_timestamp_ns: int,
                     target_robot_timestamp_ns: int) -> int:
    """``delta = target - auto`` (positive = move into the future)."""
    if not isinstance(auto_timestamp_ns, int) or not isinstance(
            target_robot_timestamp_ns, int):
        raise AdjustmentError('timestamps must be integer nanoseconds')
    return int(target_robot_timestamp_ns) - int(auto_timestamp_ns)


@dataclass(frozen=True)
class ScopeResolution:
    """Streams affected by an adjustment scope."""

    scope: str
    stream_ids: tuple[str, ...]
    group_id: str | None = None
    stereo_sync_broken: bool = False
    warnings: tuple[str, ...] = ()


def resolve_scope(manifest: SessionManifest, scope: str, *,
                  stream_id: str | None = None,
                  group_id: str | None = None,
                  allow_individual_stereo_adjustment: bool = False
                  ) -> ScopeResolution:
    """Resolve an adjustment scope to the complete set of affected streams.

    Stereo rules (plan section 6.2): both eyes move together by default; a
    single-eye adjustment must be explicitly unlocked and is flagged.
    ``wrist_group`` moves both simultaneously triggered wrists in stage one;
    ``camera_group`` moves every image as one rigid group for stage two.
    """
    if scope not in AdjustmentScope.ALL:
        raise ScopeError(f'unknown scope {scope!r}; expected one of '
                         f'{list(AdjustmentScope.ALL)}')
    warnings: list[str] = []

    if scope == AdjustmentScope.STREAM:
        if not stream_id:
            raise ScopeError('scope=stream requires stream_id')
        spec = manifest.require(stream_id)
        if spec.stereo_group:
            siblings = [s for s in manifest.stereo_groups().get(
                spec.stereo_group, ()) if s.stream_id != spec.stream_id]
            if siblings and not allow_individual_stereo_adjustment:
                raise StereoLockedError(
                    f'{spec.stream_id} belongs to stereo_group '
                    f'{spec.stereo_group!r} ({len(siblings) + 1} streams); '
                    'adjust the group or explicitly unlock individual stereo '
                    'adjustment')
            if siblings:
                warnings.append(
                    f'stereo_sync_broken: only {spec.stream_id} is adjusted; '
                    f'partner(s) {[s.stream_id for s in siblings]} keep their '
                    'offset')
                return ScopeResolution(scope, (spec.stream_id,),
                                      stereo_sync_broken=True,
                                      warnings=tuple(warnings))
        return ScopeResolution(scope, (spec.stream_id,))

    if scope == AdjustmentScope.WRIST_GROUP:
        members = tuple(s.stream_id for s in manifest.streams_of_role('wrist'))
        if len(members) < 2:
            raise ScopeError(
                'wrist_group requires at least two wrist streams; '
                f'found {list(members)}')
        return ScopeResolution(scope, members)

    if scope == AdjustmentScope.CAMERA_GROUP:
        members = tuple(s.stream_id for s in manifest.image_streams)
        if not members:
            raise ScopeError('camera_group requires at least one image stream')
        return ScopeResolution(scope, members)

    if not group_id:
        raise ScopeError(f'scope={scope} requires group_id')
    if scope == AdjustmentScope.STEREO_GROUP:
        groups = manifest.stereo_groups()
        if group_id not in groups:
            raise ScopeError(
                f'no stereo_group {group_id!r} in manifest '
                f'(known: {sorted(groups)})')
        members = groups[group_id]
        if len(members) < 2:
            warnings.append(
                f'incomplete_stereo: group {group_id!r} has '
                f'{len(members)} stream(s)')
        return ScopeResolution(scope,
                               tuple(s.stream_id for s in members),
                               group_id=group_id,
                               warnings=tuple(warnings))

    groups = manifest.source_groups()
    if group_id not in groups:
        raise ScopeError(
            f'no source_group {group_id!r} in manifest '
            f'(known: {sorted(groups)})')
    members = groups[group_id]
    if len(members) < 2:
        warnings.append(
            f'source_group {group_id!r} has {len(members)} stream(s)')
    return ScopeResolution(scope, tuple(s.stream_id for s in members),
                           group_id=group_id, warnings=tuple(warnings))


@dataclass(frozen=True)
class ManualAdjustment:
    """One versioned adjustment in the camera or robot alignment stage.

    ``target_robot_timestamp_ns`` keeps its original name for schema
    compatibility.  In the camera stage it contains the target timestamp on
    the endoscope-anchor timeline instead.
    """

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
    reason: str = 'manual visual synchronization'
    created_by: str = ''
    created_at: str = ''
    schema_version: int = 1
    stereo_sync_broken: bool = False
    stage: str = AlignmentStage.ROBOT

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise AdjustmentError(
                f'unsupported adjustment schema_version {self.schema_version!r}')
        if self.scope not in AdjustmentScope.ALL:
            raise AdjustmentError(f'unknown scope {self.scope!r}')
        if self.stage not in AlignmentStage.ALL:
            raise AdjustmentError(f'unknown alignment stage {self.stage!r}')
        if self.stage == AlignmentStage.CAMERA and self.scope not in (
                AdjustmentScope.STREAM, AdjustmentScope.WRIST_GROUP):
            raise AdjustmentError(
                'camera-stage adjustment requires scope=wrist_group '
                '(scope=stream is accepted only for legacy revisions)')
        if self.scope == AdjustmentScope.WRIST_GROUP \
                and self.stage != AlignmentStage.CAMERA:
            raise AdjustmentError('scope=wrist_group requires stage=camera')
        if self.scope == AdjustmentScope.CAMERA_GROUP and self.stage != AlignmentStage.ROBOT:
            raise AdjustmentError('scope=camera_group requires stage=robot')
        if not isinstance(self.stream_ids, tuple):
            object.__setattr__(self, 'stream_ids', tuple(self.stream_ids))
        if not self.stream_ids:
            raise AdjustmentError('stream_ids must not be empty')
        if len(set(self.stream_ids)) != len(self.stream_ids):
            raise AdjustmentError('stream_ids contains duplicates')
        if self.anchor_stream_id not in self.stream_ids:
            raise AdjustmentError(
                f'anchor_stream_id {self.anchor_stream_id!r} is not one of '
                f'stream_ids {list(self.stream_ids)}')
        if self.scope == AdjustmentScope.STEREO_GROUP and not self.group_id:
            raise AdjustmentError('scope=stereo_group requires group_id')
        if self.scope == AdjustmentScope.SOURCE_GROUP and not self.group_id:
            raise AdjustmentError('scope=source_group requires group_id')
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
               reason: str = 'manual visual synchronization',
               created_by: str = '', created_at: str | None = None,
               stereo_sync_broken: bool = False,
               stage: str = AlignmentStage.ROBOT) -> 'ManualAdjustment':
        if stage == AlignmentStage.CAMERA and scope != AdjustmentScope.WRIST_GROUP:
            raise AdjustmentError(
                'new camera-stage adjustments require scope=wrist_group')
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
            stereo_sync_broken=stereo_sync_broken,
            stage=stage,
        )

    @property
    def delta_ms(self) -> float:
        return self.delta_ns / 1_000_000

    def offsets(self, previous: dict[str, int] | None = None
                ) -> dict[str, int]:
        """Final absolute offsets after applying this adjustment.

        Stage two replaces only the common robot offset.  The relative camera
        offsets calibrated in stage one are preserved for every image stream.
        """
        out = dict(previous or {})
        if self.scope == AdjustmentScope.CAMERA_GROUP:
            old_common = int(out.get(self.anchor_stream_id, 0))
            for stream_id in self.stream_ids:
                relative = int(out.get(stream_id, old_common)) - old_common
                out[stream_id] = self.delta_ns + relative
        else:
            for stream_id in self.stream_ids:
                out[stream_id] = self.delta_ns
        return out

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
            'stereo_sync_broken': bool(self.stereo_sync_broken),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'ManualAdjustment':
        anchor = data.get('anchor') or {}
        return cls(
            scope=str(data['scope']),
            stream_ids=tuple(data['stream_ids']),
            anchor_stream_id=str(anchor.get('stream_id',
                                            data.get('anchor_stream_id', ''))),
            anchor_sample_id=str(anchor.get('sample_id',
                                            data.get('anchor_sample_id', ''))),
            auto_timestamp_ns=int(anchor.get('auto_timestamp_ns',
                                             data.get('auto_timestamp_ns'))),
            target_robot_timestamp_ns=int(
                anchor.get('target_robot_timestamp_ns',
                           data.get('target_robot_timestamp_ns'))),
            delta_ns=int(data['delta_ns']),
            base_revision=int(data.get('base_revision', 0)),
            revision=int(data.get('revision', 0)),
            group_id=data.get('group_id'),
            reason=str(data.get('reason', '')),
            created_by=str(data.get('created_by', '')),
            created_at=str(data.get('created_at', '')),
            schema_version=int(data.get('schema_version', 1)),
            stereo_sync_broken=bool(data.get('stereo_sync_broken', False)),
            stage=str(data.get('stage', AlignmentStage.ROBOT)),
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
        }


def adjustment_from_request(manifest: SessionManifest, *,
                            base_revision: int,
                            scope: str,
                            anchor_stream_id: str,
                            anchor_sample_id: str,
                            auto_timestamp_ns: int,
                            target_robot_timestamp_ns: int,
                            stream_id: str | None = None,
                            group_id: str | None = None,
                            allow_individual_stereo_adjustment: bool = False,
                            reason: str = 'manual visual synchronization',
                            created_by: str = '',
                            stage: str = AlignmentStage.ROBOT,
                            ) -> ManualAdjustment:
    """Resolve scope and build an adjustment from an API/CLI request."""
    resolution = resolve_scope(
        manifest, scope, stream_id=stream_id or anchor_stream_id,
        group_id=group_id,
        allow_individual_stereo_adjustment=allow_individual_stereo_adjustment)
    if anchor_stream_id not in resolution.stream_ids:
        raise ScopeError(
            f'anchor stream {anchor_stream_id!r} is not affected by scope '
            f'{scope!r} ({list(resolution.stream_ids)})')
    return ManualAdjustment.create(
        scope=scope,
        stream_ids=resolution.stream_ids,
        anchor_stream_id=anchor_stream_id,
        anchor_sample_id=anchor_sample_id,
        auto_timestamp_ns=auto_timestamp_ns,
        target_robot_timestamp_ns=target_robot_timestamp_ns,
        base_revision=base_revision,
        group_id=resolution.group_id or group_id,
        reason=reason,
        created_by=created_by,
        stereo_sync_broken=resolution.stereo_sync_broken,
        stage=stage,
    )


def scope_for_stream(spec: StreamSpec) -> str:
    """Default scope for a stream: stereo group when paired, else stream."""
    return AdjustmentScope.STEREO_GROUP if spec.stereo_group \
        else AdjustmentScope.STREAM
