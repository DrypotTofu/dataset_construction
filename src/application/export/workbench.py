"""Versioned dataset production and Episode acceptance."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from bisect import bisect_left
from dataclasses import replace
from datetime import datetime, timezone
from functools import cached_property
from math import dist, isfinite
from pathlib import Path
from typing import Any, ContextManager, Protocol

import numpy as np


from application.alignment.adjuster import AlignmentAdjuster, ProcessingProfile
from application.annotation.payload import document_payload
from domain.alignment.columns import stream_column_key
from domain.alignment.frame_quality import reused_frame_rows
from domain.alignment.revision import GRID_SEMANTICS
from domain.vocabulary import Vocabulary, VocabularyError
from domain.constants import ARMS, CAMERA_MATCH_GAP_NS
from domain.diagnostics import make_diagnostic
from application.export.base import DatasetExporter
from application.export.profiles import ExportProfile
from application.export.validation import InvalidDataError, scan_invalid, validate_export_shapes
from domain.annotations import AnnotationDocument
from domain.episode import EpisodeSpec
from application.episode.builder import EpisodeBuilder
from application.episode.validator import validate_episode
from domain.fingerprints import sha256_json
from application.jobs.execution import publish_job_output

_CLEANING_FIELDS = ('trim', 'kept_ranges', 'excluded_ranges', 'exclusion_reasons')
_EPISODE_REUSE_LIMIT_PERCENT = 5
_SUBTASK_REUSE_LIMIT_PERCENT = 10
_QUALITY_SCHEMA = 6
_FRAME_REUSE_CHECKS = frozenset(('episode_frame_reuse', 'subtask_frame_reuse'))


class WorkbenchConflict(ValueError):
    """A request refers to a previous workbench state."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


camera_key = stream_column_key


def flag(value) -> bool:
    return str(value).lower() in ('true', '1')


class StateSections(Protocol):
    def read(self, section: str) -> dict | None: ...
    def write(self, section: str, data: dict, *, event: dict, reviewed: bool) -> None: ...


class WorkbenchFiles(Protocol):
    state: StateSections
    def create_adjuster(self, profile: ProcessingProfile) -> AlignmentAdjuster: ...
    def annotation(self, *, timeline=None, vocabulary: Vocabulary | None = None) -> Any: ...
    def input_snapshot(self) -> dict: ...
    def stored_annotation(self) -> dict | None: ...
    def load_vocabulary(self, path: str | Path | None) -> Vocabulary: ...
    def resolve_vocabulary(self, lock: dict) -> Vocabulary: ...
    def create_exporter(self, profile: ExportProfile, *, frame_roots: dict) -> DatasetExporter: ...
    def read_json(self, path: Path) -> Any: ...
    def read_meta(self, directory: Path) -> dict: ...
    def alignment_key(self, directory: Path, inputs: dict) -> str: ...
    def metadata_files(self, directory: Path) -> list[Path]: ...
    def matches_file(self, path: Path, expected, stamp) -> bool: ...
    def lock(self, path: Path) -> ContextManager: ...
    def fingerprint(self, path: Path) -> dict | None: ...
    def inspect_frame(self, path: Path, *, metrics: bool): ...
    def image_size(self, path: Path) -> tuple[int, int]: ...
    def read_grid(self, path: Path) -> list[dict]: ...


class DatasetWorkbench:
    def __init__(self, adjuster: AlignmentAdjuster, files: WorkbenchFiles,
                 vocabulary: Vocabulary | None = None):
        self.adjuster = adjuster
        self.files = files
        self.session = self.adjuster.session_dir
        self._vocabulary = vocabulary
        self.revision = self.adjuster.current_revision()
        self.root = self.session / 'annotations' / 'workbench'
        self.cameras = self.adjuster.manifest.image_streams
        dataset = self.adjuster.profile.dataset
        self.spec = EpisodeSpec(
            episode_granularity=dataset['episode_granularity'],
            instruction_level=dataset['instruction_level'],
            fps=self.adjuster._grid_fps() or self.adjuster.profile.alignment['target_fps'],
            on_invalid=dataset['on_invalid'],
            min_duration_ns=round(dataset['min_duration_s'] * 1e9),
            preserve_source_timestamps=dataset['preserve_source_timestamps'],
            camera_streams=tuple(stream.id for stream in self.cameras))

    def _refresh(self, vocabulary: Vocabulary | None = None) -> DatasetWorkbench:
        return DatasetWorkbench(self.files.create_adjuster(self.adjuster.profile),
                                self.files, vocabulary)

    @cached_property
    def stored_vocabulary_lock(self) -> dict | None:
        data = self.files.stored_annotation() or {}
        lock = data.get('vocabulary_lock')
        return lock if isinstance(lock, dict) and lock else None

    def configured_vocabulary(self) -> Vocabulary:
        return self.files.load_vocabulary(
            self.adjuster.profile.dataset.get('vocabulary_path') or None)

    @cached_property
    def vocabulary(self) -> Vocabulary:
        if self._vocabulary is not None:
            return self._vocabulary
        lock = self.stored_vocabulary_lock
        if lock:
            try:
                return self.files.resolve_vocabulary(lock)
            except VocabularyError:
                # Tests and offline jobs may intentionally use a Profile-local
                # vocabulary outside the shared catalog.  Its exact lock is safe.
                configured = self.configured_vocabulary()
                if configured.lock() == lock:
                    return configured
                raise
        return self.configured_vocabulary()

    @cached_property
    def grid_path(self) -> Path:
        base = (self.adjuster.store.revision_dir(self.revision) if self.revision
                else self.session / 'alignment' / 'auto')
        return base / 'grid.csv'

    @cached_property
    def snapshot(self) -> dict:
        return self.files.input_snapshot()

    @cached_property
    def alignment_inputs(self) -> dict:
        snapshot = self.snapshot
        derived = self.files.metadata_files(self.grid_path.parent)
        return {
            'revision': snapshot['alignment_revision'],
            'capture': snapshot['capture_sha256'],
            'grid': self.files.fingerprint(self.grid_path),
            'derived': {path.name: self.files.fingerprint(path) for path in derived},
            'activation': self.files.read_json(self.adjuster.store.current_path) or {},
            'profile': self.adjuster.config_hash,
        }

    @cached_property
    def alignment_key(self) -> str:
        return self.files.alignment_key(self.grid_path.parent, self.alignment_inputs)

    @cached_property
    def rows(self) -> list[dict]:
        if self.revision:
            self.adjuster.store.require_usable(self.revision)
            return self.adjuster.reference_rows(self.revision)
        return self.adjuster.review_camera_matches(self.files.read_grid(self.grid_path))

    @cached_property
    def timeline(self):
        from domain.timeline import Timeline, TimelineSample

        times = self.timestamps
        if any(b <= a for a, b in zip(times, times[1:])):
            raise ValueError('reference grid timestamps are not strictly increasing')
        reference = self.adjuster.profile.alignment['reference_stream']
        samples = tuple(TimelineSample(ts, reference, str(i), ts, ts)
                        for i, ts in enumerate(times))
        return Timeline('robot-reference-v1', self.revision, samples, len(times))

    @cached_property
    def timestamps(self) -> tuple[int, ...]:
        return tuple(int(row['timeline_timestamp_ns']) for row in self.rows)

    @cached_property
    def grid_step_ns(self) -> int:
        return round(1e9 / self.spec.fps)

    @cached_property
    def repo(self):
        return self.files.annotation(timeline=self.timeline, vocabulary=self.vocabulary)

    def alignment(self) -> dict:
        review = self.files.state.read('alignment_review') or {}
        meta = self.files.read_meta(self.grid_path.parent)
        quality, manifest = meta['quality'], meta['manifest']
        ready = bool(manifest.get('grid_semantics') == GRID_SEMANTICS
                     and self.alignment_inputs['grid'] and quality)
        gate_ok = (ready and bool(quality.get('ok'))
                   and self.adjuster.matches_alignment_config(manifest)
                   and self.adjuster.store.matches_capture(manifest, self.alignment_inputs['capture'])
                   and self.files.matches_file(self.grid_path, self._expected_grid(manifest),
                                               self.alignment_inputs['grid']))
        reviewed = review.get('streams', {}) if review.get('key') == self.alignment_key else {}
        offsets = self.adjuster.current_offsets()
        metrics = quality.get('metrics', {}).get('camera_error_ms', {})
        camera_metrics = quality.get('metrics', {}).get('camera_to_anchor_error_ms', {})
        streams = []
        for stream in self.cameras:
            key = camera_key(stream.id)
            covered = sum(flag(row.get(f'{key}.in_range')) and flag(row.get(f'{key}.gap_ok'))
                          for row in self.rows) if ready else 0
            streams.append({'id': stream.id, 'role': stream.role,
                            'stereo_group': stream.stereo_group,
                            'source_group': stream.source_group, 'offset_ns': offsets.get(stream.id, 0),
                            'camera_offset_ns': offsets.get(stream.id, 0),
                            'coverage': covered / len(self.rows) if ready and self.rows else None,
                            'error_ms': metrics.get(stream.id),
                            'camera_error_ms': camera_metrics.get(stream.id),
                            'review': reviewed.get(stream.id)})
        gate = quality.get('gate', {})
        if gate.get('stage') in (None, 'auto'):
            gate_ok = gate_ok and all(s['coverage'] is not None and s['coverage'] >=
                                      gate.get('min_coverage', 0.0) for s in streams)
        active = self.adjuster.store.current()
        return {'revision': self.revision, 'key': self.alignment_key, 'ready': ready,
                'gate_ok': gate_ok, 'quality': quality, 'streams': streams, 'fps': self.spec.fps,
                'forced': bool(active and active.forced),
                'grid_semantics': manifest.get('grid_semantics'),
                'anchor_stream_id': self.adjuster.anchor_stream_id,
                'reference_stream_ids': self.adjuster.wrists,
                'adjustable_stream_ids': self.adjuster.eyes,
                'reviewed': bool(streams and gate_ok and all(s['review'] for s in streams))}

    def _expected_grid(self, manifest):
        # LEGACY-COMPAT(remove-after-v2): old auto grids had a digest; manual grids had none.
        return manifest.get('grid_fingerprint', manifest.get('grid_sha256', self.alignment_inputs['grid']))

    def change_point(self, row: int, direction: int) -> int | None:
        if not 0 <= row < len(self.rows) or direction not in (-1, 1):
            return None
        changes = self._motion_edges
        index = int(changes.searchsorted(row, side='right'))
        if direction > 0:
            return int(changes[index]) if index < len(changes) else None
        return int(changes[index - 1]) - 1 if index else None

    @cached_property
    def _motion_edges(self):
        thresholds = self.adjuster.profile.data['cleaning']['auto_static_detection']
        keys = [f'arm{arm}_{name}' for arm in ARMS for name in
                ('scope_position_x', 'scope_position_y', 'scope_position_z', 'gripper_angle')]
        raw = [[row.get(key) for key in keys] for row in self.rows]
        # Non-numeric positions suppress the jaw test for that arm. Numeric
        # NaNs, however, merely fail the distance comparison.
        try:
            if any(None in row for row in raw):
                raise ValueError
            values = np.asarray(raw, dtype=float)
        except (ValueError, TypeError):
            def numeric(value):
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return np.nan
            values = np.asarray([[numeric(v) for v in row] for row in raw])
        values = values.reshape(-1, len(ARMS), 4)
        with np.errstate(invalid='ignore', over='ignore'):
            delta = np.abs(np.diff(values, axis=0))
            distance = np.hypot(np.hypot(delta[..., 0], delta[..., 1]), delta[..., 2])
            limit = thresholds['position_threshold_mm']
            moved = ((distance >= limit) | (delta[..., 3] >= thresholds['jaw_change_threshold_deg'])).any(axis=1)
        # Use the original correctly rounded math.dist at threshold ties and
        # for malformed/non-finite coordinates with special comparison rules.
        ambiguous = (~np.isfinite(distance) | np.isclose(distance, limit, rtol=1e-14, atol=0)).any(axis=1)
        for i in np.flatnonzero(ambiguous):
            moved[i] = self.motion_changed(self.rows[i], self.rows[i + 1], thresholds)
        return np.flatnonzero(moved) + 1

    @staticmethod
    def motion_changed(a: dict, b: dict, thresholds: dict) -> bool:
        for arm in ARMS:
            keys = [f'arm{arm}_scope_position_{axis}' for axis in 'xyz']
            jaw = f'arm{arm}_gripper_angle'
            try:
                if dist([float(a[key]) for key in keys], [float(b[key]) for key in keys]
                        ) >= thresholds['position_threshold_mm']:
                    return True
                if abs(float(a[jaw]) - float(b[jaw])) >= thresholds['jaw_change_threshold_deg']:
                    return True
            except (KeyError, TypeError, ValueError):
                continue
        return False

    def confirm_alignment(self, key: str, streams: set[str], reviewer: str) -> dict:
        if not reviewer:
            raise ValueError('reviewer is required')
        with self.adjuster._revision_lock():
            current = self._refresh(self._vocabulary)
            status = current.alignment()
            if key != status['key']:
                raise WorkbenchConflict('alignment changed before review')
            if not status['gate_ok']:
                raise ValueError('alignment quality gate failed')
            known = {s['id'] for s in status['streams']}
            if not streams or not streams <= known:
                raise ValueError('select valid streams to review')
            entries = {s['id']: s['review'] for s in status['streams'] if s['review']}
            for stream in streams:
                entries[stream] = {'reviewer': reviewer, 'reviewed_at': now()}
            record = {'key': key, 'revision': current.revision, 'streams': entries}
            self.files.state.write('alignment_review', record, event={'key': key, 'reviewer': reviewer},
                                   reviewed=known == entries.keys())
            return current.alignment()

    @cached_property
    def document(self) -> AnnotationDocument | None:
        return self.files.annotation().read()

    @cached_property
    def cleaning_record(self) -> dict | None:
        return self.files.state.read('cleaning')

    def cleaning_status(self) -> dict:
        record = self.cleaning_record
        if record is None:
            return {'key': None, 'revision': 0, 'ready': False}
        return {'key': sha256_json(record), 'revision': record['revision'],
                'ready': record['alignment_key'] == self.alignment_key}

    def with_cleaning(self, document: AnnotationDocument | None) -> AnnotationDocument:
        doc = document or AnnotationDocument(self.timeline.reference_timeline_id, status='draft')
        fields = doc.to_dict()
        record = self.cleaning_record or {}
        for field in _CLEANING_FIELDS:
            fields.pop(field, None)
            if field in record:
                fields[field] = record[field]
        return AnnotationDocument.from_dict(fields)

    def cleaning_editor(self) -> dict:
        doc = self.with_cleaning(None)
        return {'document': document_payload(doc, True), 'cleaning': self.cleaning_status(),
                'boundaries': [str(value) for value in (*self.timestamps, self.timeline.time_range().end_ns)],
                'spec': self.spec.to_dict(), 'suggestions': self.static_suggestions()}

    def save_cleaning(self, fields: dict, alignment_key: str, base_revision: int) -> dict:
        with self.adjuster._revision_lock():
            current = self._refresh()
            status = current.alignment()
            if status['key'] != alignment_key or not status['reviewed']:
                raise WorkbenchConflict('review the current alignment before saving cleaning')
            record = current.cleaning_record
            revision = record['revision'] if record else 0
            if base_revision != revision:
                raise WorkbenchConflict('cleaning has changed; reload its latest revision')
            candidate = AnnotationDocument.from_dict({
                'schema_version': 2, 'reference_timeline_id': current.timeline.reference_timeline_id,
                **{field: fields[field] for field in _CLEANING_FIELDS if field in fields},
            })
            problems = candidate.validate(timeline=current.timeline)
            intervals = [candidate.trim, *candidate.kept_ranges, *candidate.excluded_ranges]
            if candidate.trim is None or any(
                    endpoint not in current.boundaries for interval in intervals if interval
                    for endpoint in (interval.start_ns, interval.end_ns)):
                problems.append('cleaning requires a retained range on the reference grid')
            if any(not str(candidate.exclusion_reasons.get(
                    f'{interval.start_ns}:{interval.end_ns}', '')).strip()
                   for interval in candidate.excluded_ranges):
                problems.append('every excluded range requires a reason')
            if not EpisodeBuilder.retained_ranges(current.timeline.time_range(), candidate):
                problems.append('cleaning must retain at least one frame')
            if problems:
                raise ValueError('; '.join(problems))
            values = candidate.to_dict()
            updated = {'alignment_key': alignment_key,
                       **{field: values.get(field, {}) for field in _CLEANING_FIELDS},
                       'revision': revision}
            if updated != record:
                updated['revision'] += 1
                self.files.state.write('cleaning', updated, event={'revision': updated['revision']}, reviewed=True)
            return {'key': sha256_json(updated), 'revision': updated['revision'], 'ready': True}

    def editor(self) -> dict:
        doc = self.with_cleaning(self.document)
        cleaning = self.cleaning_status()
        bounds = self.timeline.time_range()
        return {'document': document_payload(doc, True), 'base_revision': self.repo.current_revision(),
                'cleaning': cleaning, 'annotations_ready': bool(doc.task and cleaning['ready']
                    and doc.alignment_review_key == self.alignment_key
                    and (doc.cleaning_key or None) == cleaning['key']),
                'boundaries': [str(value) for value in (*self.timeline.grid_timestamps_ns, bounds.end_ns)],
                'spec': self.spec.to_dict(), 'vocabulary': self.vocabulary.to_dict(),
                'suggestions': self.static_suggestions()}

    def static_suggestions(self) -> list[dict]:
        thresholds = self.adjuster.profile.data['cleaning']['auto_static_detection']
        if not thresholds['enabled']:
            return []
        bounds = (*self.timestamps, self.timeline.time_range().end_ns)
        changes = self._motion_edges
        minimum = thresholds['min_duration_s'] * 1e9
        edges = [0, *changes, len(self.rows)]
        return [{'start_ns': str(bounds[a]), 'end_ns': str(bounds[b]),
                 'reason': '低运动区间，待人工确认'}
                for a, b in zip(edges, edges[1:]) if bounds[b] - bounds[a] >= minimum]

    def save(self, body: dict, base: int, key: str, *, migrate: bool = False,
             cleaning_key: str | None = None) -> AnnotationDocument:
        with self.adjuster._revision_lock():
            current = self._refresh(self.vocabulary)
            status = current.alignment()
            if key != status['key'] or not status['reviewed']:
                raise WorkbenchConflict('review the current alignment before saving fragments')
            previous = current.document
            cleaning = current.cleaning_status()
            if not cleaning['ready'] or cleaning['key'] != cleaning_key:
                raise WorkbenchConflict('save or reload the current cleaning before annotating')
            retained = current.with_cleaning(previous).to_dict()
            body = {**body, **{field: retained.get(field, {}) for field in _CLEANING_FIELDS}}
            if previous and previous.vocabulary_lock and previous.vocabulary_lock != self.vocabulary.lock():
                if not migrate:
                    raise WorkbenchConflict('vocabulary changed; explicit migration is required')
                if (previous.vocabulary_lock.get('vocabulary_id') == self.vocabulary.vocabulary_id
                        and previous.vocabulary_lock.get('version') == self.vocabulary.version):
                    raise WorkbenchConflict('vocabulary hash changed without a version upgrade')
            doc = AnnotationDocument.from_dict({
                **body, 'vocabulary_lock': self.vocabulary.lock(),
                'alignment_review_key': key, 'alignment_revision': current.revision,
                'cleaning_key': cleaning_key or '',
                'status': 'draft', 'reject_reason': '',
            })
            if any(ns not in current.boundaries for interval in
                   [*doc.ranges(), *doc.kept_ranges, *doc.excluded_ranges, *([doc.trim] if doc.trim else [])]
                   for ns in (interval.start_ns, interval.end_ns)):
                raise ValueError('fragment endpoint must be on the reference grid')
            if any(event['timestamp_ns'] not in current.boundaries for event in doc.events):
                raise ValueError('event timestamp must be on the reference grid')
            if any(s.recovery_start_ns is not None and s.recovery_start_ns not in current.boundaries
                   for s in doc.segments):
                raise ValueError('recovery start must be on the reference grid')
            validation = current.repo.validate(doc, require_task=True)
            if not validation.ok:
                raise ValueError('; '.join(validation.problems))
            saved = current.repo.save(doc, base_revision=base)
            event = {'revision': saved.revision}
            if migrate and previous is not None:
                event.update(previous=previous.vocabulary_lock, current=saved.vocabulary_lock)
            self.files.state.write('vocabulary_migration' if migrate else 'annotation', {},
                                   event=event, reviewed=True)
            return saved

    @cached_property
    def boundaries(self) -> set[int]:
        return {*self.timeline.grid_timestamps_ns, self.timeline.time_range().end_ns}

    def require_fragments(self) -> AnnotationDocument:
        doc = self.document
        if not doc or not doc.vocabulary_lock or doc.alignment_review_key != self.alignment_key:
            raise WorkbenchConflict('save fragments against the reviewed alignment')
        if not self.alignment()['reviewed']:
            raise WorkbenchConflict('alignment review is missing or expired')
        cleaning = self.cleaning_status()
        if not cleaning['ready'] or (doc.cleaning_key or None) != cleaning['key']:
            raise WorkbenchConflict('save annotations against the current cleaning')
        validation = self.repo.validate(doc, require_task=True)
        if not validation.ok:
            raise ValueError('; '.join(validation.problems))
        return doc

    @cached_property
    def source(self) -> dict:
        metadata = {stream.id: self.files.fingerprint(self.session / stream.path / 'metadata.csv')
                    for stream in self.cameras}
        return {'quality_schema': _QUALITY_SCHEMA, 'alignment': self.alignment_key,
                'annotation': sha256_json(self.snapshot['annotation_sha256']),
                'vocabulary': self.vocabulary.lock(), 'config': self.adjuster.config_hash,
                'code': self.adjuster.code_version, 'images': sha256_json(metadata)}

    @cached_property
    def source_key(self) -> str:
        return sha256_json(self.source)

    @cached_property
    def built(self):
        document = self.require_fragments()
        builder = EpisodeBuilder(self.spec, config_hash=self.adjuster.config_hash,
                                 code_version=self.adjuster.code_version,
                                 required_robot_signals=self.adjuster.required_robot_signals,
                                 robot_stream_id=self.adjuster.profile.alignment['reference_stream'])
        return builder.build(self.rows, session_id=self.adjuster.manifest.session_id,
                             document=document, alignment_revision=self.revision,
                             grid_step_ns=self.grid_step_ns, allow_unapproved=True,
                             allow_empty=True)

    @cached_property
    def image_sizes(self) -> dict:
        configured = self.adjuster.profile.dataset.get('image_sizes') or {}
        sizes = {}
        for stream in self.cameras:
            metadata = stream.metadata or {}
            if stream.id in configured:
                sizes[stream.id] = tuple(configured[stream.id])
            elif metadata.get('height') and metadata.get('width'):
                sizes[stream.id] = (int(metadata['height']), int(metadata['width']))
        return sizes

    def _reuse_checks(self, start_ns: int, end_ns: int) -> list[dict]:
        camera_ids = [camera.id for camera in self.cameras]
        checks = []

        def measure(code: str, label: str, start: int, end: int, limit: int) -> None:
            rows = self.rows[bisect_left(self.timestamps, start):bisect_left(self.timestamps, end)]
            if not rows:
                return
            times = [int(row['timeline_timestamp_ns']) for row in reused_frame_rows(rows, camera_ids)]
            repeated = len(times)
            percent = 100 * repeated / len(rows)
            failed = 100 * repeated > limit * len(rows)
            checks.append(make_diagnostic(
                code, status='fail' if failed else 'pass',
                title=None if failed else '复用帧比例检查通过',
                message=f'{label}复用帧比例 {percent:.2f}%（{repeated}/{len(rows)} 行，上限 {limit}%）',
                start_ns=times[0] if times else start, end_ns=times[-1] if times else end,
                count=repeated, samples=({'start_ns': time} for time in times),
                actual=percent, threshold=limit, actual_text=f'{percent:.2f}%',
                threshold_text=f'{limit}%'))

        measure('episode_frame_reuse', 'Episode ', start_ns, end_ns, _EPISODE_REUSE_LIMIT_PERCENT)
        task = self.vocabulary.task(self.document.task.task_id)
        labels = {subtask.id: subtask.label_zh or subtask.label_en or subtask.id
                  for subtask in task.subtasks} if task else {}
        for segment in self.document.segments:
            start = max(segment.start_ns, start_ns)
            end = min(segment.end_ns, end_ns)
            if start < end:
                name = labels.get(segment.subtask_id, segment.subtask_id)
                measure('subtask_frame_reuse', f'子任务「{name}」', start, end, _SUBTASK_REUSE_LIMIT_PERCENT)
        return checks

    def _inspect_video(self, path, metrics):
        stamp = self.files.fingerprint(path)
        if stamp is None:
            raise FileNotFoundError(path)
        size, measurements = self.files.inspect_frame(path, metrics=metrics)
        return size, measurements, stamp, self.files.fingerprint(path)

    def _video_checks(self, stream, rows, episode, hashes, image_quality, warn_fraction):
        session_root = self.session.resolve()
        root = (session_root / stream.path).resolve()
        key = camera_key(stream.id)
        expected = self.image_sizes.get(stream.id)
        limit_ms = CAMERA_MATCH_GAP_NS / 1e6
        groups = {}
        inspections = {}
        references = []

        def record(code, timestamp, **metrics):
            if code not in groups:
                groups[code] = make_diagnostic(code, stream=stream.id, start_ns=timestamp,
                                               count=0, samples=[], **metrics)
            entry = groups[code]
            entry['count'] += 1
            entry['end_ns'] = str(timestamp)
            if len(entry['samples']) < 5:
                entry['samples'].append({'start_ns': str(timestamp), 'end_ns': str(timestamp),
                                         'label': f'定位 #{len(entry["samples"]) + 1}'})

        def size_text(size):
            height, width = size
            return f'{width}×{height}'

        def reference(row):
            name = row.get(f'{key}.filename')
            path = None
            if isinstance(name, str) and name:
                if name not in paths:
                    try:
                        paths[name] = (root / name).resolve()
                    except (OSError, RuntimeError, ValueError):
                        paths[name] = None
                path = paths[name]
            if path is None or not root.is_relative_to(session_root) or not path.is_relative_to(root):
                return 'video_ref_missing', {'actual': name}
            if not flag(row.get(f'{key}.in_range')):
                return 'video_out_of_range', {'actual': name}
            try:
                error_ms = abs(float(row.get(f'{key}.match_error_ms')))
            except (TypeError, ValueError):
                error_ms = float('nan')
            finite = isfinite(error_ms)
            if not finite or error_ms > limit_ms or not flag(row.get(f'{key}.gap_ok')):
                return 'video_match_gap', {
                    'actual': error_ms if finite else None, 'threshold': limit_ms,
                    'actual_text': f'{error_ms:.1f} ms' if finite else '时间误差无效',
                    'threshold_text': f'{limit_ms:.1f} ms',
                }
            return None, (name, path, error_ms)

        paths = {}
        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            for row in rows:
                failure, data = reference(row)
                if failure is None:
                    _, path, _ = data
                    if path not in inspections:
                        inspections[path] = pool.submit(self._inspect_video, path, image_quality['enabled'])
                references.append((int(row['timeline_timestamp_ns']), failure, data))

            for timestamp, failure, data in sorted(references, key=lambda item: item[0]):
                if failure:
                    record(failure, timestamp, **data)
                    continue
                name, path, error_ms = data
                try:
                    size, measurements, stamp, final_stamp = inspections[path].result()
                except (FileNotFoundError, NotADirectoryError):
                    record('video_file_missing', timestamp, actual=name)
                    continue
                except (OSError, ValueError) as exc:
                    record('video_decode_failed', timestamp, actual={'file': name, 'decode_error': str(exc)})
                    continue
                if stamp != final_stamp:
                    record('video_changed_during_check', timestamp, actual=final_stamp, threshold=stamp,
                           actual_text='指纹已变化', threshold_text='指纹应保持不变')
                    continue
                expected = expected or size
                if size != expected:
                    record('video_size_mismatch', timestamp, actual=size, threshold=expected,
                           actual_text=size_text(size), threshold_text=size_text(expected))
                else:
                    hashes[f'{stream.id}/{name}'] = stamp
                    if error_ms > limit_ms * warn_fraction:
                        record('near_match_limit', timestamp, actual=error_ms, threshold=limit_ms,
                               actual_text=f'{error_ms:.1f} ms', threshold_text=f'{limit_ms:.1f} ms')
                if measurements is not None:
                    mean, blur = measurements
                    dark = image_quality['black_mean_max']
                    bright = image_quality['overexposed_mean_min']
                    sharp = image_quality['blur_variance_min']
                    for code, value, limit, unit, flagged in (
                        ('dark_frame', mean, dark, '亮度', mean < dark),
                        ('bright_frame', mean, bright, '亮度', mean > bright),
                        ('blur', blur, sharp, '清晰度', blur < sharp),
                    ):
                        if flagged:
                            record(code, timestamp, actual=value, threshold=limit,
                                   actual_text=f'{unit} {value:.1f}', threshold_text=f'{unit} {limit:.1f}')
        for entry in groups.values():
            entry.setdefault('actual_text', f'{entry["count"]} 帧受影响')
            entry.setdefault('threshold_text', '0 帧异常')
        if rows and not any(entry['status'] == 'fail' for entry in groups.values()):
            groups['video_ok'] = make_diagnostic(
                'video_ok', stream=stream.id, count=len(rows), start_ns=episode.start_ns,
                end_ns=episode.end_ns, actual={'frames': len(rows), 'size': expected},
                actual_text=f'{len(rows)} 帧 · {size_text(expected)}')
        return list(groups.values())

    def episode_report(self, episode) -> dict:
        checks = []

        def check(code, **fields):
            checks.append(make_diagnostic(code, start_ns=episode.start_ns,
                                          end_ns=episode.end_ns, **fields))

        validation = validate_episode(episode)
        diagnostics = validation.diagnostics
        try:
            validate_export_shapes(episode)
        except InvalidDataError as exc:
            if not any(entry['code'] in ('array_shapes', 'empty_episode') for entry in diagnostics):
                check('array_shapes', stream='robot.state', actual={'validation_error': str(exc)})
        else:
            invalid = scan_invalid(episode, include_marked_invalid=False)
            if invalid:
                diagnostics = [entry for entry in diagnostics if entry['code'] != 'non_finite']
                timestamps = {sample.index: sample.timeline_timestamp_ns for sample in episode.samples}
                times = sorted(timestamps[sample.index] for sample in invalid)
                checks.append(make_diagnostic(
                    'non_finite', stream='robot.state', count=len(times),
                    start_ns=times[0], end_ns=times[-1],
                    samples=({'start_ns': time} for time in times),
                    actual=[sample.to_dict() for sample in invalid[:5]], threshold=0,
                    actual_text=f'{len(times)} 个异常样本', threshold_text='0 个异常样本'))
            if episode.spec.on_invalid != 'reject':
                marked = sum(not sample.valid for sample in episode.samples)
                if marked:
                    check('invalid_samples_present', stream='robot.state', count=marked,
                          actual_text=f'{marked} 个样本', threshold_text='0 个样本')
        checks.extend({'start_ns': str(episode.start_ns), 'end_ns': str(episode.end_ns), **entry}
                      for entry in diagnostics)
        if not any(entry['status'] == 'fail' for entry in checks):
            check('signals_ok', actual=validation.metrics, actual_text=f'{episode.n_samples} 个样本')
        if not episode.is_complete_task:
            check('partial_task')
        dataset = self.adjuster.profile.dataset
        activity = validation.metrics.get('active_ratio')
        if activity is not None and activity < dataset['warn_active_ratio_below']:
            limit = dataset['warn_active_ratio_below']
            check('low_motion', stream='robot.state', actual=activity, threshold=limit,
                  actual_text=f'{activity:.1%}', threshold_text=f'{limit:.1%}')
        if episode.spec.on_invalid == 'keep_with_mask':
            check('invalid_policy')
        start = bisect_left(self.timestamps, episode.start_ns)
        end = bisect_left(self.timestamps, episode.end_ns)
        rows = self.rows[start:end]
        checks.extend(self._reuse_checks(episode.start_ns, episode.end_ns))
        stereo_limit = self.adjuster.profile.get('alignment', 'manual', 'max_stereo_offset_ms')
        offsets = self.adjuster.current_offsets()
        for group, members in self.adjuster.manifest.stereo_groups().items():
            values = [offsets.get(stream.id, 0) for stream in members]
            relative_ms = (max(values) - min(values)) / 1e6
            if relative_ms > stereo_limit:
                check('stereo_offset_mismatch', stream=group, actual=relative_ms, threshold=stereo_limit,
                      actual_text=f'{relative_ms:.1f} ms', threshold_text=f'{stereo_limit:.1f} ms')
        row_times = [int(row['timeline_timestamp_ns']) for row in rows]
        row_positions = {timestamp: pos for pos, timestamp in enumerate(row_times)}
        observation_rows = [rows[row_positions[sample.timeline_timestamp_ns]]
                            for sample in episode.samples if sample.timeline_timestamp_ns in row_positions]
        steps = self.spec.chunk_steps
        grid_ok = self.spec.chunk_steps == 1 or all(
            abs(b - a - 1e9 / self.spec.fps) <= 1 for a, b in zip(row_times, row_times[1:]))
        windows_ok = bool(episode.samples) and grid_ok and all(
            len(sample.chunk) == steps
            and row_positions.get(sample.timeline_timestamp_ns, len(rows)) + steps < len(rows)
            for sample in episode.samples)
        check('frame_action' if windows_ok else 'frame_action_mismatch',
              actual=len(rows), threshold=steps + 1,
              actual_text=f'{len(rows)} 行参考数据', threshold_text=f'窗口至少 {steps + 1} 行')
        path = [episode.task_id]
        if episode.spec.instruction_level == 'subtask' and episode.metadata.get('segment'):
            path.append(episode.subtask_id)
        language_ok = (episode.vocabulary_lock == self.vocabulary.lock()
                       and self.vocabulary.resolve_instruction(path, episode.instruction_id)
                       == episode.instruction)
        check('language' if language_ok else 'language_mismatch')
        source_ok = (episode.alignment_revision == self.revision
                     and episode.annotation_revision == self.document.revision
                     and episode.reference_timeline_id == self.document.reference_timeline_id
                     and episode.config_hash == self.source['config'])
        check('source' if source_ok else 'source_mismatch')
        video_hashes = {}
        image_quality = self.adjuster.profile.data['cleaning']['image_quality']
        for stream in self.cameras:
            checks.extend(self._video_checks(stream, observation_rows, episode, video_hashes,
                                             image_quality, dataset['warn_match_gap_fraction']))
        covered_ns = sum(int(s['end_ns']) - int(s['start_ns']) for s in episode.metadata['segments'])
        return {'episode_id': episode.episode_id, 'session_id': episode.session_id,
                'subtask_id': episode.subtask_id if episode.metadata.get('segment') else None,
                'start_ns': str(episode.start_ns), 'end_ns': str(episode.end_ns),
                'n_samples': episode.n_samples, 'is_complete_task': episode.is_complete_task,
                'subtask_coverage': covered_ns / episode.duration_ns,
                'checks': checks, 'frame_sha256': sha256_json(video_hashes),
                'source': self.source, 'source_key': self.source_key,
                'alignment_revision': self.revision, 'annotation_revision': self.document.revision,
                'generated_at': now(), 'status': 'unreviewed'}

    @staticmethod
    def _human_review_scope(report: dict) -> dict:
        source = report['source']
        return {**({'frames': report.get('frame_sha256')} if source.get('quality_schema', 0) >= 5 else {}),
                'alignment': source['alignment'], 'annotation': source['annotation'],
                'images': source.get('images'), 'subtask_id': report.get('subtask_id'),
                'start_ns': str(report['start_ns']), 'end_ns': str(report['end_ns'])}

    def _with_human_reviews(self, reports: list[dict]) -> list[dict]:
        return self.decorate_reports(reports, self.files.state.read('human_reviews') or {})

    @classmethod
    def decorate_reports(cls, reports: list[dict], reviews: dict) -> list[dict]:
        result = []
        for report in reports:
            review = reviews.get(sha256_json(cls._human_review_scope(report))) if reviews else None
            entry = {**report, 'human_review': review}
            entry['export_eligibility'] = cls._export_eligibility(entry)
            result.append(entry)
        return result

    @staticmethod
    def _blocking_export_checks(report: dict, *, human_review: bool) -> list[dict]:
        return [check for check in report['checks'] if check['status'] == 'fail'
                and (not human_review or check['code'] not in _FRAME_REUSE_CHECKS)]

    @classmethod
    def _export_eligibility(cls, report: dict) -> dict:
        status = report['status']
        human_review = (report.get('human_review') or {}).get('passed') is True
        checks = cls._blocking_export_checks(report, human_review=human_review and status != 'passed')
        if status in ('stale', 'rework', 'excluded'):
            blocker = status
        elif not report['n_samples'] or not report.get('frame_sha256'):
            blocker = 'empty_episode'
        elif checks:
            blocker = 'system_error'
        elif status == 'passed':
            return {'method': 'acceptance', 'blocker': None}
        elif status == 'unreviewed' and human_review:
            return {'method': 'human_review', 'blocker': None}
        else:
            blocker = 'unreviewed'
        return {'method': None, 'blocker': blocker,
                'blocking_checks': checks if blocker in ('empty_episode', 'system_error') else []}

    def set_human_review(self, episode_id: str, key: str, passed: bool, reviewer: str) -> dict:
        with self.adjuster._revision_lock(), self.files.lock(self.repo.path):
            current = self._refresh(self.vocabulary)
            current.require_fragments()
            data = self.files.state.read('quality') or {}
            if key != current.source_key or key != data.get('key'):
                raise WorkbenchConflict('quality report inputs changed; rerun the checks')
            report = next((entry for entry in data['reports'] if entry['episode_id'] == episode_id), None)
            if not report:
                raise ValueError('unknown Episode')
            scope = self._human_review_scope(report)
            entry = {**scope, 'quality_source_key': key, 'passed': passed,
                     'reviewer': reviewer, 'reviewed_at': now()}
            reviews = self.files.state.read('human_reviews') or {}
            reviews[sha256_json(scope)] = entry
            self.files.state.write('human_reviews', reviews, event={'episode_id': episode_id}, reviewed=True)
        return entry

    def reports(self, *, refresh: bool = False) -> list[dict]:
        current = self.files.state.read('quality') or {}
        saved = [report for report in current.get('reports', [])
                 if (report.get('source') or {}).get('quality_schema') == _QUALITY_SCHEMA]
        try:
            self.require_fragments()
        except (OSError, ValueError):
            if refresh:
                raise
            return self._with_human_reviews(
                [{**report, 'status': 'stale'} for report in saved])
        if not refresh and current.get('key') == self.source_key:
            return self._with_human_reviews(saved)
        if not refresh:
            return self._with_human_reviews(
                [{**report, 'status': 'stale'} for report in saved])
        reports = [self.episode_report(episode) for episode in self.built.episodes]
        for i, skipped in enumerate(self.built.skipped):
            interval = skipped['interval']
            reason = skipped['reason']
            if 'min_duration_ns' in reason:
                detail = '片段时长短于最小要求。'
            elif 'max_duration_ns' in reason:
                detail = '片段时长超过最大限制。'
            elif reason == 'outside retained session ranges':
                detail = '标注片段不在清洗保留范围内。'
            elif reason == 'alignment rows are not a contiguous output grid':
                detail = '片段内的对齐网格不连续。'
            elif (reason.startswith(('only ', 'no sample ', 'no valid rows', 'no alignment rows'))
                  or 'invalid row(s)' in reason):
                detail = '有效样本不足或片段内仍有无效数据，无法形成连续动作窗口。'
            else:
                detail = '片段未能转换为有效的状态和动作样本。'
            reports.append({
                'episode_id': f'skipped-{i}-{interval["start_ns"]}',
                'subtask_id': skipped.get('subtask_id'),
                'session_id': self.adjuster.manifest.session_id, 'generated_at': now(),
                'source': self.source, 'source_key': self.source_key, 'status': 'unreviewed',
                'start_ns': str(interval['start_ns']), 'end_ns': str(interval['end_ns']),
                'n_samples': 0, 'is_complete_task': False, 'subtask_coverage': 0,
                'checks': [
                    make_diagnostic('episode_build_failed', detail=detail,
                                    start_ns=interval['start_ns'], end_ns=interval['end_ns'],
                                    actual={'build_reason': reason}),
                    *self._reuse_checks(interval['start_ns'], interval['end_ns']),
                ],
            })
        with self.adjuster._revision_lock(), self.files.lock(self.repo.path):
            fresh = self._refresh(self.vocabulary)
            if fresh.source_key != self.source_key:
                raise WorkbenchConflict('production inputs changed during quality checks')
            latest = self.files.state.read('quality') or {}
            if latest.get('key') == self.source_key:
                old = {report['episode_id']: report for report in latest['reports']}
                for index, report in enumerate(reports):
                    previous = old.get(report['episode_id'])
                    if (previous and previous.get('frame_sha256') == report.get('frame_sha256')
                            and sha256_json(previous['checks']) == sha256_json(report['checks'])):
                        reports[index] = previous
            with publish_job_output():
                self.files.state.write(
                    'quality', {'key': self.source_key, 'source': self.source, 'reports': reports},
                    event={'key': self.source_key}, reviewed=True)
        return self._with_human_reviews(reports)

    def decide(self, episode_id: str, key: str, decision: str,
               reviewer: str, reason: str, stage: str, acknowledge: bool) -> dict:
        if decision not in ('passed', 'rework', 'excluded', 'unreviewed'):
            raise ValueError(f'invalid quality decision: {decision!r}')
        if not reviewer:
            raise ValueError('reviewer is required')
        with self.adjuster._revision_lock(), self.files.lock(self.repo.path):
            current = self._refresh(self.vocabulary)
            current.require_fragments()
            data = self.files.state.read('quality') or {}
            if key != current.source_key or key != data.get('key'):
                raise WorkbenchConflict('quality report inputs changed; rerun the checks')
            report = next((entry for entry in data['reports'] if entry['episode_id'] == episode_id), None)
            if not report:
                raise ValueError('unknown Episode')
            checks = {check['status'] for check in report['checks']}
            if decision == 'passed' and ('fail' in checks or ('warn' in checks and not acknowledge)):
                raise ValueError('blocking errors or unacknowledged warnings')
            if report['status'] == 'excluded' and decision not in ('excluded', 'unreviewed'):
                raise ValueError('restore the excluded Episode before changing its decision')
            if decision in ('rework', 'excluded') and not reason.strip():
                raise ValueError('reason is required')
            if decision == 'rework' and stage not in ('alignment', 'fragments', 'cleaning', 'annotations'):
                raise ValueError('select a rework stage')
            if decision == 'unreviewed' and report['status'] != 'excluded':
                raise ValueError('only an excluded Episode can be restored')
            entry = {'status': decision, 'reviewer': reviewer, 'reviewed_at': now(),
                     'reason': reason, 'stage': stage, 'acknowledged': acknowledge}
            report.setdefault('decisions', []).append(entry)
            report.update(entry)
            self.files.state.write('quality', data, event={'episode_id': episode_id, 'decision': decision},
                                   reviewed=True)
        return report

    def export_plan(self) -> dict:
        reports = self.reports()
        ready = [report for report in reports if report['export_eligibility']['method']]
        blocked_human = [report for report in reports
                         if (report.get('human_review') or {}).get('passed')
                         and report['export_eligibility']['blocker']]
        for report in blocked_human:
            eligibility = report['export_eligibility']
            code = {'empty_episode': 'empty_episode', 'stale': 'stale_report',
                    'system_error': 'export_blocked_system'}.get(eligibility['blocker'])
            report['export_diagnostics'] = (eligibility.get('blocking_checks') or
                                            ([make_diagnostic(code)] if code else []))
        return {'episodes': ready, 'source_key': ready[0]['source_key'] if ready else None,
                'blocked_human_episodes': blocked_human,
                'fps': self.spec.fps, 'profile': self.export_profile.to_dict(),
                'target': 'dataset_export/<version>',
                'estimated_video_mbps_per_stream':
                    self.adjuster.profile.dataset['estimated_video_mbps_per_stream'],
                'roundtrip_samples': self.adjuster.profile.dataset['roundtrip_samples']}

    @cached_property
    def export_profile(self) -> ExportProfile:
        dataset = dict(self.adjuster.profile.dataset)
        dataset.update(episode_granularity=self.spec.episode_granularity,
                       instruction_level=self.spec.instruction_level,
                       fps=self.spec.fps, on_invalid=self.spec.on_invalid,
                       image_sizes=self.image_sizes)
        # The effective processing Profile also contains build/quality knobs;
        # pass every actual export field through without leaking those knobs
        # into ExportProfile's strict schema.
        allowed = set(ExportProfile.__dataclass_fields__)  # type: ignore[attr-defined]
        return ExportProfile.from_dict(
            {key: value for key, value in dataset.items() if key in allowed})

    def _frame_digest(self, episode) -> str:
        stamps = {}
        session = self.session.resolve()
        for stream in self.cameras:
            root = (session / stream.path).resolve()
            if not root.is_relative_to(session):
                raise WorkbenchConflict(f'{stream.id}: frame root escapes the session')
            for sample in episode.samples:
                frame = sample.frames.get(stream.id)
                name = frame.filename if frame else None
                key = f'{stream.id}/{name}'
                if key in stamps:
                    continue
                path = (root / name).resolve() if name else root
                stamp = self.files.fingerprint(path) if name and path.is_relative_to(root) else None
                if not stamp:
                    raise WorkbenchConflict(f'{key}: missing or invalid frame')
                stamps[key] = stamp
        return sha256_json(stamps)

    def selected(self, key: str, ids: list[str], *, verify: bool = False):
        if verify:
            return self.verified_selection(key, ids)[1]
        return self._select_current(key, ids, False)

    def verified_selection(self, key, ids):
        current = self._refresh()
        return current, current._select_current(key, ids, True)

    def _select_current(self, key: str, ids: list[str], verify: bool):
        self.require_fragments()
        approved = {report['episode_id']: report for report in self.reports()
                    if report['export_eligibility']['method']}
        if key != self.source_key or not ids or len(set(ids)) != len(ids) or not set(ids) <= approved.keys():
            raise WorkbenchConflict('select Episodes with a current acceptance decision')
        if not verify:
            return [approved[item] for item in ids]
        available = {episode.episode_id: episode for episode in self.built.episodes}
        result = []
        for item in ids:
            episode = available.get(item)
            if episode is None:
                raise WorkbenchConflict(f'{item}: no buildable Episode remains')
            report = approved[item]
            method = report['export_eligibility']['method']
            if self._frame_digest(episode) != report['frame_sha256']:
                raise WorkbenchConflict(f'{item}: video changed or quality checks failed')
            acceptance = {**report, 'status': 'passed', 'quality_status': report['status'],
                          'acceptance_method': method}
            result.append(replace(episode, metadata={
                **episode.metadata, 'episode_acceptance': acceptance,
            }))
        return result

    def exporter(self, episodes) -> DatasetExporter:
        if not any(episode.samples for episode in episodes):
            raise ValueError('export requires at least one episode sample')
        sizes = dict(self.image_sizes)
        roots = {stream.id: self.session / stream.path for stream in self.cameras}
        for stream, root in roots.items():
            if stream not in sizes:
                frame = next((sample.frames[stream] for episode in episodes
                              for sample in episode.samples if stream in sample.frames), None)
                if frame is None:
                    raise ValueError(f'no episode sample contains a frame for stream {stream!r}')
                sizes[stream] = self.files.image_size(root / frame.filename)
        return self.files.create_exporter(replace(self.export_profile, image_sizes=sizes),
                               frame_roots=roots)
