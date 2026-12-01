"""``SessionManifest`` — the v2 session contract (execution plan section 5.1).

The manifest is the single source of truth for *what streams exist* and *what
they mean*.  Readers (v1 directory layout, future v2 recordings) only produce
manifests; consumers never inspect directory names.
"""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterator

from domain.streams import StreamSpec, StreamSpecError

SCHEMA_VERSION = 2


class ManifestError(ValueError):
    """Invalid session manifest."""


@dataclass
class SessionManifest:
    """Logical description of one recorded session."""

    session_id: str
    streams: tuple[StreamSpec, ...]
    schema_version: int = SCHEMA_VERSION
    reference_stream_id: str | None = None
    source_schema: str = 'v1'
    created_at: str = ''
    notes: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ManifestError('session_id must be a non-empty string')
        if self.schema_version != SCHEMA_VERSION:
            raise ManifestError(
                f'unsupported schema_version {self.schema_version!r} '
                f'(expected {SCHEMA_VERSION})')
        if not isinstance(self.streams, tuple):
            object.__setattr__(self, 'streams', tuple(self.streams))
        if not self.streams:
            raise ManifestError(f'{self.session_id}: manifest has no streams')
        seen: set[str] = set()
        for spec in self.streams:
            if not isinstance(spec, StreamSpec):
                raise ManifestError(f'streams must be StreamSpec, got {type(spec)!r}')
            if spec.stream_id in seen:
                raise ManifestError(f'duplicate stream_id {spec.stream_id!r}')
            seen.add(spec.stream_id)
        if self.reference_stream_id is None:
            ref = next((s for s in self.streams if s.modality == 'robot_state'), None)
            ref = ref or self.streams[0]
            self.reference_stream_id = ref.stream_id
        elif not isinstance(self.reference_stream_id, str) or self.reference_stream_id not in seen:
            raise ManifestError(
                f'reference_stream_id {self.reference_stream_id!r} not in streams')
        for name in ('source_schema', 'created_at'):
            if not isinstance(getattr(self, name), str):
                raise ManifestError(f'{name} must be a string')
        if not isinstance(self.notes, dict):
            raise ManifestError('notes must be a dict')

    # -- lookups ----------------------------------------------------------
    @property
    def stream_ids(self) -> tuple[str, ...]:
        return tuple(s.stream_id for s in self.streams)

    @property
    def image_streams(self) -> tuple[StreamSpec, ...]:
        return tuple(s for s in self.streams if s.is_image)

    @property
    def robot_stream(self) -> StreamSpec | None:
        return next((s for s in self.streams if s.modality == 'robot_state'), None)

    @property
    def reference_stream(self) -> StreamSpec:
        assert self.reference_stream_id is not None
        return self.require(self.reference_stream_id)

    def get(self, stream_id: str) -> StreamSpec | None:
        return next((s for s in self.streams if s.stream_id == stream_id), None)

    def require(self, stream_id: str) -> StreamSpec:
        spec = self.get(stream_id)
        if spec is None:
            raise ManifestError(
                f'{self.session_id}: unknown stream {stream_id!r} '
                f'(known: {list(self.stream_ids)})')
        return spec

    def stereo_groups(self) -> dict[str, tuple[StreamSpec, ...]]:
        groups: dict[str, list[StreamSpec]] = {}
        for spec in self.streams:
            if spec.stereo_group:
                groups.setdefault(spec.stereo_group, []).append(spec)
        return {name: tuple(sorted(items, key=lambda s: s.side or ''))
                for name, items in groups.items()}

    def source_groups(self) -> dict[str, tuple[StreamSpec, ...]]:
        groups: dict[str, list[StreamSpec]] = {}
        for spec in self.streams:
            if spec.source_group:
                groups.setdefault(spec.source_group, []).append(spec)
        return {name: tuple(items) for name, items in groups.items()}

    def by_arm(self) -> dict[int, StreamSpec]:
        return {s.arm_id: s for s in self.streams
                if s.arm_id is not None and s.role == 'wrist'}

    def streams_of_role(self, role: str) -> tuple[StreamSpec, ...]:
        return tuple(s for s in self.streams if s.role == role)

    # -- construction -----------------------------------------------------
    def with_stream(self, spec: StreamSpec) -> 'SessionManifest':
        if self.get(spec.stream_id) is not None:
            raise ManifestError(f'duplicate stream_id {spec.stream_id!r}')
        return SessionManifest(
            session_id=self.session_id,
            streams=self.streams + (spec,),
            schema_version=self.schema_version,
            reference_stream_id=self.reference_stream_id,
            source_schema=self.source_schema,
            created_at=self.created_at,
            notes=dict(self.notes),
        )

    def __iter__(self) -> Iterator[StreamSpec]:
        return iter(self.streams)

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'session_id': self.session_id,
            'source_schema': self.source_schema,
            'created_at': self.created_at,
            'reference_stream_id': self.reference_stream_id,
            'streams': [s.to_dict() for s in self.streams],
            'notes': deepcopy(self.notes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, strict: bool = True) -> 'SessionManifest':
        if not isinstance(data, dict):
            raise ManifestError(f'manifest expects an object, got {type(data)!r}')
        known = {'schema_version', 'session_id', 'streams', 'reference_stream_id',
                 'source_schema', 'created_at', 'notes'}
        unknown = set(data) - known
        if unknown and strict:
            raise ManifestError(f'unknown manifest fields: {sorted(unknown)}')
        raw_streams = data.get('streams', ())
        if not isinstance(raw_streams, (list, tuple)):
            raise ManifestError('streams must be a sequence of stream mappings')
        version = data.get('schema_version', SCHEMA_VERSION)
        if isinstance(version, str) and version == str(SCHEMA_VERSION):
            version = SCHEMA_VERSION
        if type(version) is not int:
            raise ManifestError('schema_version must be an integer')
        notes = data.get('notes')
        if notes is not None and not isinstance(notes, dict):
            raise ManifestError('notes must be a dict')
        try:
            streams = tuple(StreamSpec.from_dict(s, strict=strict) for s in raw_streams)
        except StreamSpecError as exc:
            raise ManifestError(str(exc)) from exc
        return cls(
            session_id=data.get('session_id', ''),
            streams=streams,
            schema_version=version,
            reference_stream_id=data.get('reference_stream_id'),
            source_schema=cls.source_schema if data.get('source_schema') is None else data['source_schema'],
            created_at='' if data.get('created_at') is None else data['created_at'],
            notes=dict(notes) if notes is not None else {},
        )

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)
