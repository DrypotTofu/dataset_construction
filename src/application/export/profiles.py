"""Dataset export profiles (execution plan sections 9 and 10)."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from math import isfinite
from typing import Any

FORMATS = ('lerobot', 'open_h')


class ExportProfileError(ValueError):
    """Invalid export profile."""


@dataclass(frozen=True)
class ExportProfile:
    format: str = 'lerobot'
    format_version: str = '3.0'
    episode_granularity: str = 'task'
    instruction_level: str = 'task'
    fps: float = 30.0
    video_codec: str = 'libx264'
    on_invalid: str = 'reject'
    repo_id: str = 'datacollection/local-surgical'
    robot_type: str = 'datacollection-4arm-surgical'
    image_sizes: dict[str, tuple[int, int]] = field(default_factory=dict)
    action_layout: str = 'per_arm'
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.format not in FORMATS:
            raise ExportProfileError(f'format must be one of {FORMATS}')
        if self.episode_granularity not in ('task', 'subtask'):
            raise ExportProfileError('invalid episode_granularity')
        if self.instruction_level not in ('task', 'subtask'):
            raise ExportProfileError('invalid instruction_level')
        if self.on_invalid not in ('reject', 'quarantine', 'keep_with_mask'):
            raise ExportProfileError('invalid on_invalid')
        if self.action_layout != 'per_arm':
            raise ExportProfileError('action_layout must be per_arm')
        if type(self.fps) not in (int, float) or not isfinite(self.fps) or self.fps <= 0:
            raise ExportProfileError('fps must be positive and finite')
        if not isinstance(self.extra, dict):
            raise ExportProfileError('extra must be a mapping')

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'ExportProfile':
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        unknown = set(data) - known
        if unknown:
            raise ExportProfileError(f'unknown export fields: {sorted(unknown)}')
        sizes = data.get('image_sizes')
        if sizes is None:
            sizes = {}
        if not isinstance(sizes, dict):
            raise ExportProfileError('image_sizes must be a mapping')
        for stream, size in sizes.items():
            if (not isinstance(stream, str) or not isinstance(size, (tuple, list)) or len(size) != 2
                    or any(type(n) is not int or n <= 0 for n in size)):
                raise ExportProfileError(f'image_sizes[{stream!r}] must contain two positive integers')
        raw_fps = data.get('fps', 30.0)
        try:
            fps = float(raw_fps) if isinstance(raw_fps, str) else raw_fps
        except ValueError as exc:
            raise ExportProfileError('fps must be numeric') from exc
        return cls(
            format=str(data.get('format', 'lerobot')),
            format_version=str(data.get('format_version', '3.0')),
            episode_granularity=str(data.get('episode_granularity', 'task')),
            instruction_level=str(data.get('instruction_level', 'task')),
            fps=fps,
            video_codec=str(data.get('video_codec', 'libx264')),
            on_invalid=str(data.get('on_invalid', 'reject')),
            repo_id=str(data.get('repo_id', 'datacollection/local-surgical')),
            robot_type=str(data.get('robot_type', 'datacollection-4arm-surgical')),
            image_sizes={key: tuple(size) for key, size in sizes.items()},
            action_layout=str(data.get('action_layout', 'per_arm')),
            extra=deepcopy(data['extra']) if data.get('extra') is not None else {},
        )

    @classmethod
    def from_effective(cls, dataset_section: dict[str, Any]) -> 'ExportProfile':
        return cls.from_dict(dataset_section)

    def to_dict(self) -> dict[str, Any]:
        return {
            'format': self.format,
            'format_version': self.format_version,
            'episode_granularity': self.episode_granularity,
            'instruction_level': self.instruction_level,
            'fps': self.fps,
            'video_codec': self.video_codec,
            'on_invalid': self.on_invalid,
            'repo_id': self.repo_id,
            'robot_type': self.robot_type,
            'image_sizes': {k: list(v) for k, v in self.image_sizes.items()},
            'action_layout': self.action_layout,
            'extra': deepcopy(self.extra),
        }
