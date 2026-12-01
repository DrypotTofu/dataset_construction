"""Stream-level data contract (``StreamSpec``, schema v2).

Every downstream component (web, alignment, annotation, export) identifies a
logical data stream by ``stream_id`` instead of guessing from a directory name
such as ``camera_arm_2`` (execution plan section 5.1).

A stream spec is an immutable description: it points at raw data, it never owns
it.  ``path`` is relative to the session directory so a session can be moved or
copied without rewriting the manifest.
"""
from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from domain.paths import session_relative_path

SIDES = frozenset({'left', 'right'})
IMAGE_MODALITIES = frozenset({'image', 'video', 'depth'})
#: Well-known roles; the contract stays extensible (a new rig may invent new
#: roles), these are the ones the shipped platform understands.
KNOWN_ROLES = ('endoscope', 'wrist', 'robot_state', 'robot_action', 'sensor',
               'audio', 'depth')
CLOCK_DOMAINS = ('host_pc', 'plc', 'device', 'unknown')


class StreamSpecError(ValueError):
    """Invalid stream description."""


@dataclass(frozen=True)
class StreamSpec:
    """One logical data stream of a session.

    Parameters
    ----------
    stream_id:
        Stable logical id (``endoscope.left``, ``wrist.arm_1``,
        ``robot.state``).  Never a directory name.
    modality:
        ``image`` / ``depth`` / ``video`` / ``robot_state`` / ``sensor`` ...
    role:
        Semantic role used by the UI and exporters (``endoscope``, ``wrist``,
        ``robot_state``...).
    source_type:
        Acquisition source type that produced the raw data.
    path:
        Session-relative path of the raw data (camera directory or the
        ``robot_pose`` root).
    clock_domain:
        Clock the *raw* timestamps belong to (``host_pc`` / ``plc`` /
        ``device``).  The automatic clock fit maps it onto the reference
        timeline.
    fps, frame_count, start_timestamp_ns, end_timestamp_ns:
        Sampling summary.  Optional because a stream may be empty or unknown.
    stereo_group, side:
        Stereo pairing.  Hardware-synchronised eyes share ``stereo_group`` and
        differ by ``side``.
    arm_id:
        Robot arm a wrist camera is mounted on.
    source_group:
        Acquisition-device group (``source_group`` scope of a manual
        adjustment, e.g. both eyes of one capture card).
    robot_profile, calibration_ref:
        References to robot / calibration profiles, never inline data.
    quality_flags:
        Machine-readable caveats (``missing_wrist_camera``,
        ``incomplete_stereo``...).
    metadata:
        Adapter-specific extras.  Never interpreted by the core.
    """

    stream_id: str
    modality: str
    role: str
    source_type: str = 'unknown'
    path: str = ''
    clock_domain: str = 'host_pc'
    fps: float | None = None
    frame_count: int | None = None
    start_timestamp_ns: int | None = None
    end_timestamp_ns: int | None = None
    stereo_group: str | None = None
    side: str | None = None
    arm_id: int | None = None
    source_group: str | None = None
    robot_profile: str | None = None
    calibration_ref: str | None = None
    quality_flags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    # -- convenience ------------------------------------------------------
    @property
    def id(self) -> str:
        """Alias used by the execution plan's JSON examples."""
        return self.stream_id

    @property
    def is_image(self) -> bool:
        return self.modality in IMAGE_MODALITIES

    @property
    def is_robot(self) -> bool:
        return self.modality in ('robot_state', 'robot_action')

    @property
    def duration_ns(self) -> int | None:
        if self.start_timestamp_ns is None or self.end_timestamp_ns is None:
            return None
        return int(self.end_timestamp_ns) - int(self.start_timestamp_ns)

    # -- validation -------------------------------------------------------
    def __post_init__(self) -> None:
        for name in ('stream_id', 'modality', 'role'):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise StreamSpecError(f'{name} must be a non-empty string')
        try:
            session_relative_path(self.path)
        except ValueError as exc:
            raise StreamSpecError(f'{self.stream_id}: {exc}') from exc
        if self.side is not None:
            if self.side not in SIDES:
                raise StreamSpecError(
                    f'{self.stream_id}: side must be one of {sorted(SIDES)}, '
                    f'got {self.side!r}')
            if self.stereo_group is None:
                raise StreamSpecError(
                    f'{self.stream_id}: side={self.side!r} requires stereo_group')
        if self.clock_domain not in CLOCK_DOMAINS:
            raise StreamSpecError(
                f'{self.stream_id}: clock_domain must be one of {CLOCK_DOMAINS}, '
                f'got {self.clock_domain!r}')
        if self.fps is not None and (
                type(self.fps) not in (int, float) or not 0 < self.fps < math.inf):
            raise StreamSpecError(f'{self.stream_id}: fps must be positive and finite')
        if self.frame_count is not None and (
                type(self.frame_count) is not int or self.frame_count < 0):
            raise StreamSpecError(
                f'{self.stream_id}: frame_count must be a non-negative int')
        for name in ('start_timestamp_ns', 'end_timestamp_ns'):
            value = getattr(self, name)
            if value is not None and type(value) is not int:
                raise StreamSpecError(f'{self.stream_id}: {name} must be int ns')
        if (self.start_timestamp_ns is not None
                and self.end_timestamp_ns is not None
                and self.end_timestamp_ns < self.start_timestamp_ns):
            raise StreamSpecError(
                f'{self.stream_id}: end_timestamp_ns < start_timestamp_ns')
        if self.arm_id is not None and (type(self.arm_id) is not int
                                        or self.arm_id <= 0):
            raise StreamSpecError(f'{self.stream_id}: arm_id must be a positive int')
        if not isinstance(self.metadata, dict):
            raise StreamSpecError(f'{self.stream_id}: metadata must be a dict')
        if not isinstance(self.quality_flags, (list, tuple)):
            raise StreamSpecError(f'{self.stream_id}: quality_flags must be a sequence')
        if any(not isinstance(flag, str) or not flag for flag in self.quality_flags):
            raise StreamSpecError(f'{self.stream_id}: quality_flags must contain non-empty strings')
        object.__setattr__(self, 'quality_flags', tuple(self.quality_flags))

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'stream_id': self.stream_id,
            'modality': self.modality,
            'role': self.role,
            'source_type': self.source_type,
            'path': self.path,
            'clock_domain': self.clock_domain,
            'quality_flags': list(self.quality_flags),
            'metadata': deepcopy(self.metadata),
        }
        optional = {
            'fps': self.fps,
            'frame_count': self.frame_count,
            'start_timestamp_ns': self.start_timestamp_ns,
            'end_timestamp_ns': self.end_timestamp_ns,
            'stereo_group': self.stereo_group,
            'side': self.side,
            'arm_id': self.arm_id,
            'source_group': self.source_group,
            'robot_profile': self.robot_profile,
            'calibration_ref': self.calibration_ref,
        }
        for key, value in optional.items():
            if value is not None:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, strict: bool = True) -> 'StreamSpec':
        if not isinstance(data, dict):
            raise StreamSpecError(f'StreamSpec expects an object, got {type(data)!r}')
        raw = dict(data)
        # Accept the plan's ``id`` spelling as an alias of ``stream_id``.
        if 'id' in raw:
            alias = raw.pop('id')
            if raw.setdefault('stream_id', alias) != alias:
                raise StreamSpecError('id and stream_id disagree')
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        unknown = set(raw) - known
        if unknown and strict:
            raise StreamSpecError(f'unknown stream fields: {sorted(unknown)}')
        flags = raw.get('quality_flags')
        metadata = raw.get('metadata')
        if metadata is not None and not isinstance(metadata, dict):
            raise StreamSpecError('metadata must be a mapping')
        missing = {'stream_id', 'modality', 'role'} - raw.keys()
        if missing:
            raise StreamSpecError(f'missing stream fields: {sorted(missing)}')
        return cls(
            stream_id=raw['stream_id'],
            modality=raw['modality'],
            role=raw['role'],
            source_type=raw.get('source_type', 'unknown'),
            path=raw.get('path', ''),
            clock_domain=raw.get('clock_domain', 'host_pc'),
            fps=raw.get('fps'),
            frame_count=raw.get('frame_count'),
            start_timestamp_ns=raw.get('start_timestamp_ns'),
            end_timestamp_ns=raw.get('end_timestamp_ns'),
            stereo_group=raw.get('stereo_group'),
            side=raw.get('side'),
            arm_id=raw.get('arm_id'),
            source_group=raw.get('source_group'),
            robot_profile=raw.get('robot_profile'),
            calibration_ref=raw.get('calibration_ref'),
            quality_flags=() if flags is None else flags,
            metadata=deepcopy(metadata) if metadata is not None else {},
        )
