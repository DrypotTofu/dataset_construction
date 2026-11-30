"""Episode intermediate representation (execution plan section 5.4).

The IR is intentionally richer than any external format: it keeps the source
stream / sample ids, device timestamps, reference timestamps, units, validity
masks and provenance.  Exporters derive flat LeRobot/Open-H arrays from it; the
IR never bends to one exporter's assumptions.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from domain.episode import EpisodeSpec


@dataclass
class FrameRef:
    stream_id: str
    source_sample_id: str
    filename: str
    source_timestamp_ns: int
    reference_timestamp_ns: int
    timestamp_kind: str = ''


@dataclass
class SampleIR:
    index: int
    timeline_timestamp_ns: int
    state: tuple[float, ...]
    action: tuple[float, ...]
    chunk: tuple[tuple[float, ...], ...]
    active_mask: tuple[bool, ...]
    valid: bool = True
    quality_flags: tuple[str, ...] = ()
    frames: dict[str, FrameRef] = field(default_factory=dict)
    instrument_type: tuple[int, ...] | None = None
    robot_source_timestamp_ns: int | None = None


@dataclass
class SignalSpec:
    name: str
    names: tuple[str, ...]
    dtype: str
    units: tuple[str, ...] = ()
    frame: str = ''
    description: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {'name': self.name, 'names': list(self.names), 'dtype': self.dtype,
                'units': list(self.units), 'frame': self.frame,
                'description': self.description}


@dataclass
class EpisodeIR:
    """One episode ready for validation/export."""

    episode_id: str
    session_id: str
    task_id: str
    instruction_id: str
    instruction: str
    start_ns: int
    end_ns: int
    reference_timeline_id: str
    alignment_revision: int = 0
    annotation_revision: int = 0
    parent_session_id: str | None = None
    parent_task_id: str | None = None
    subtask_id: str | None = None
    config_hash: str = ''
    code_version: str = ''
    spec: EpisodeSpec = field(default_factory=EpisodeSpec)
    samples: list[SampleIR] = field(default_factory=list)
    state_spec: SignalSpec | None = None
    action_spec: SignalSpec | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    is_complete_task: bool = False
    vocabulary_lock: dict[str, str] = field(default_factory=dict)

    @property
    def n_samples(self) -> int:
        return len(self.samples)

    @property
    def duration_ns(self) -> int:
        return self.end_ns - self.start_ns

    def states(self) -> list[tuple[float, ...]]:
        return [s.state for s in self.samples]

    def actions(self) -> list[tuple[float, ...]]:
        return [s.action for s in self.samples]

    def to_dict(self, *, include_chunks: bool = True) -> dict[str, Any]:
        samples = []
        for s in self.samples:
            item = {
                'index': s.index,
                'timeline_timestamp_ns': s.timeline_timestamp_ns,
                'output_timestamp_ns': round(s.index * 1_000_000_000 / self.spec.fps),
                'robot_source_timestamp_ns': s.robot_source_timestamp_ns,
                'state': list(s.state),
                'action': list(s.action),
                'active_mask': list(s.active_mask),
                'instrument_type': list(s.instrument_type) if s.instrument_type is not None else None,
                'valid': s.valid,
                'quality_flags': list(s.quality_flags),
                'frames': {k: {'stream_id': f.stream_id,
                               'source_sample_id': f.source_sample_id,
                               'filename': f.filename,
                               'source_timestamp_ns': f.source_timestamp_ns,
                               'reference_timestamp_ns': f.reference_timestamp_ns,
                               **({'timestamp_kind': f.timestamp_kind} if f.timestamp_kind else {})}
                           for k, f in s.frames.items()},
            }
            if include_chunks:
                item['chunk'] = [list(c) for c in s.chunk]
            samples.append(item)
        return {
            'schema_version': 1,
            'episode_id': self.episode_id,
            'session_id': self.session_id,
            'task_id': self.task_id,
            'instruction_id': self.instruction_id,
            'instruction': self.instruction,
            'start_ns': self.start_ns,
            'end_ns': self.end_ns,
            'reference_timeline_id': self.reference_timeline_id,
            'alignment_revision': self.alignment_revision,
            'annotation_revision': self.annotation_revision,
            'parent_session_id': self.parent_session_id,
            'parent_task_id': self.parent_task_id,
            'is_complete_task': self.is_complete_task,
            'vocabulary_lock': dict(self.vocabulary_lock),
            'subtask_id': self.subtask_id,
            'config_hash': self.config_hash,
            'code_version': self.code_version,
            'spec': self.spec.to_dict(),
            'state_spec': self.state_spec.to_dict() if self.state_spec else None,
            'action_spec': self.action_spec.to_dict() if self.action_spec else None,
            'n_samples': self.n_samples,
            'metadata': deepcopy(self.metadata),
            'quality': deepcopy(self.quality),
            'samples': samples,
        }
