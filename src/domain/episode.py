"""Episode specification contract (execution plan sections 5.4 and 10).

The internal episode model must not be shaped by LeRobot's flat arrays.  This
module only defines *policy and identity*; the full observation/action payload
lives in :mod:`domain.episode_ir`.
"""
from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any


class EpisodeSpecError(ValueError):
    """Invalid episode specification."""


GRANULARITIES = ('task', 'subtask')
INSTRUCTION_LEVELS = ('task', 'subtask')
INVALID_POLICIES = ('reject', 'quarantine', 'keep_with_mask')


@dataclass(frozen=True)
class EpisodeSpec:
    """How a session/annotation revision becomes one or more episodes."""

    episode_granularity: str = 'task'
    instruction_level: str = 'task'
    fps: float = 30.0
    on_invalid: str = 'reject'
    min_duration_ns: int = 0
    max_duration_ns: int | None = None
    chunk_steps: int = 60
    include_subtask_metadata: bool = True
    preserve_source_timestamps: bool = True
    camera_streams: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.episode_granularity not in GRANULARITIES:
            raise EpisodeSpecError(
                f'episode_granularity must be one of {GRANULARITIES}')
        if self.instruction_level not in INSTRUCTION_LEVELS:
            raise EpisodeSpecError(
                f'instruction_level must be one of {INSTRUCTION_LEVELS}')
        if self.on_invalid not in INVALID_POLICIES:
            raise EpisodeSpecError(f'on_invalid must be one of {INVALID_POLICIES}')
        if type(self.fps) not in (int, float) or not 0 < self.fps < math.inf:
            raise EpisodeSpecError('fps must be positive and finite')
        if type(self.chunk_steps) is not int or self.chunk_steps < 1:
            raise EpisodeSpecError('chunk_steps must be an integer >= 1')
        if type(self.min_duration_ns) is not int or self.min_duration_ns < 0:
            raise EpisodeSpecError('min_duration_ns must be an integer >= 0')
        if self.max_duration_ns is not None:
            if type(self.max_duration_ns) is not int:
                raise EpisodeSpecError('max_duration_ns must be an integer')
            if self.max_duration_ns < self.min_duration_ns:
                raise EpisodeSpecError('max_duration_ns < min_duration_ns')
        for name in ('include_subtask_metadata', 'preserve_source_timestamps'):
            if not isinstance(getattr(self, name), bool):
                raise EpisodeSpecError(f'{name} must be a boolean')
        if not isinstance(self.camera_streams, (list, tuple)):
            raise EpisodeSpecError('camera_streams must be a sequence of stream IDs')
        if not isinstance(self.camera_streams, tuple):
            object.__setattr__(self, 'camera_streams',
                               tuple(self.camera_streams))

    def to_dict(self) -> dict[str, Any]:
        return {
            'episode_granularity': self.episode_granularity,
            'instruction_level': self.instruction_level,
            'fps': self.fps,
            'on_invalid': self.on_invalid,
            'min_duration_ns': self.min_duration_ns,
            'max_duration_ns': self.max_duration_ns,
            'chunk_steps': self.chunk_steps,
            'include_subtask_metadata': self.include_subtask_metadata,
            'preserve_source_timestamps': self.preserve_source_timestamps,
            'camera_streams': list(self.camera_streams),
            'extra': deepcopy(self.extra),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'EpisodeSpec':
        if not isinstance(data, dict):
            raise EpisodeSpecError('episode spec must be a mapping')
        streams = data.get('camera_streams')
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        unknown = set(data) - known
        if unknown:
            raise EpisodeSpecError(f'unknown episode spec fields: {sorted(unknown)}')
        extra = data.get('extra')
        if extra is not None and not isinstance(extra, dict):
            raise EpisodeSpecError('extra must be a mapping')
        def integer(name: str, default: int | None) -> int | None:
            value = data.get(name, default)
            if isinstance(value, str):
                try:
                    return int(value)
                except ValueError as exc:
                    raise EpisodeSpecError(f'{name} must be an integer') from exc
            return value

        fps = data.get('fps', 30.0)
        try:
            if isinstance(fps, str):
                fps = float(fps)
        except ValueError as exc:
            raise EpisodeSpecError('fps must be numeric') from exc
        return cls(
            episode_granularity=str(data.get('episode_granularity', 'task')),
            instruction_level=str(data.get('instruction_level', 'task')),
            fps=fps,
            on_invalid=str(data.get('on_invalid', 'reject')),
            min_duration_ns=integer('min_duration_ns', 0),
            max_duration_ns=integer('max_duration_ns', None),
            chunk_steps=integer('chunk_steps', 60),
            include_subtask_metadata=data.get('include_subtask_metadata', True),
            preserve_source_timestamps=data.get('preserve_source_timestamps', True),
            camera_streams=() if streams is None else streams,
            extra=deepcopy(extra) if extra is not None else {},
        )


@dataclass
class EpisodeSummary:
    """Lightweight description of a built episode (no arrays)."""

    episode_id: str
    session_id: str
    start_ns: int
    end_ns: int
    instruction: str
    instruction_id: str
    task_id: str
    n_samples: int
    parent_session_id: str | None = None
    parent_task_id: str | None = None
    subtask_id: str | None = None
    alignment_revision: int = 0
    annotation_revision: int = 0
    quality: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'episode_id': self.episode_id,
            'session_id': self.session_id,
            'start_ns': self.start_ns,
            'end_ns': self.end_ns,
            'instruction': self.instruction,
            'instruction_id': self.instruction_id,
            'task_id': self.task_id,
            'n_samples': self.n_samples,
            'parent_session_id': self.parent_session_id,
            'parent_task_id': self.parent_task_id,
            'subtask_id': self.subtask_id,
            'alignment_revision': self.alignment_revision,
            'annotation_revision': self.annotation_revision,
            'quality': self.quality,
            'metadata': self.metadata,
        }
