"""Versioned dataset production and Episode acceptance."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import replace
from datetime import datetime, timezone
from functools import cached_property
from math import dist
from pathlib import Path
from typing import Any, ContextManager, Protocol

import numpy as np


from application.alignment.adjuster import AlignmentAdjuster, ProcessingProfile
from application.annotation.payload import document_payload
from domain.alignment.columns import stream_column_key
from domain.vocabulary import Vocabulary, VocabularyError
from domain.constants import ARMS
from application.export.base import DatasetExporter
from application.export.profiles import ExportProfile
from application.export.validation import InvalidDataError, scan_invalid, validate_export_shapes
from domain.annotations import AnnotationDocument
from domain.episode import EpisodeSpec
from application.episode.builder import EpisodeBuilder
from application.episode.validator import validate_episode
from domain.fingerprints import sha256_json
from application.jobs.execution import CLEANING_REL, publish_job_output

_CLEANING_FIELDS = ('trim', 'kept_ranges', 'excluded_ranges', 'exclusion_reasons')


class WorkbenchConflict(ValueError):
    """A request refers to a previous workbench state."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


camera_key = stream_column_key


def flag(value) -> bool:
    return str(value).lower() in ('true', '1')


class WorkbenchFiles(Protocol):
    def create_adjuster(self, profile: ProcessingProfile) -> AlignmentAdjuster: ...
    def annotation(self, *, timeline=None, vocabulary: Vocabulary | None = None) -> Any: ...
    def input_snapshot(self) -> dict: ...
    def stored_annotation(self) -> dict | None: ...
    def load_vocabulary(self, path: str | Path | None) -> Vocabulary: ...
    def resolve_vocabulary(self, lock: dict) -> Vocabulary: ...
    def create_exporter(self, profile: ExportProfile, *, frame_roots: dict) -> DatasetExporter: ...
    def read_json(self, path: Path) -> Any: ...
    def write_json(self, path: Path, data: dict) -> Path: ...
    def lock(self, path: Path) -> ContextManager: ...
    def sha256_file(self, path: Path) -> str: ...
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
            chunk_steps=dataset['chunk_steps'],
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
    def alignment_inputs(self) -> dict:
        snapshot = self.files.input_snapshot()
        derived = (self.grid_path.with_name(name)
                   for name in ('timeline.csv', 'quality.json', 'manifest.json'))
        return {
            'revision': snapshot['alignment_revision'],
            'capture': snapshot['capture_sha256'],
            'grid': self.files.sha256_file(self.grid_path) if self.grid_path.is_file() else None,
            'derived': {path.name: self.files.sha256_file(path) if path.is_file() else None for path in derived},
            'activation': self.files.read_json(self.adjuster.store.current_path) or {},
            'profile': self.adjuster.config_hash,
        }

    @cached_property
    def alignment_key(self) -> str:
        return sha256_json(self.alignment_inputs)

    @cached_property
    def rows(self) -> list[dict]:
        if self.revision:
            self.adjuster.store.require_usable(self.revision)
            return self.adjuster.store.read_grid(self.revision)
        return self.files.read_grid(self.grid_path)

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

    @property
    def alignment_path(self) -> Path:
        return self.root / 'alignment_review.json'

    def alignment(self) -> dict:
        review = self.files.read_json(self.alignment_path) or {}
        quality = self.files.read_json(self.grid_path.with_name('quality.json')) or {}
        manifest = self.files.read_json(self.grid_path.with_name('manifest.json')) or {}
        ready = bool(self.alignment_inputs['grid'] and all(self.alignment_inputs['derived'].values()))
        gate_ok = (ready and bool(quality.get('ok'))
                   and manifest.get('config_hash') == self.adjuster.config_hash
                   and manifest.get('capture_sha256') == self.alignment_inputs['capture']
                   and manifest.get('grid_sha256', self.alignment_inputs['grid']) == self.alignment_inputs['grid'])
        reviewed = review.get('streams', {}) if review.get('key') == self.alignment_key else {}
        offsets = self.adjuster.current_offsets()
        metrics = quality.get('metrics', {}).get('camera_error_ms', {})
        camera_metrics = quality.get('metrics', {}).get('camera_to_anchor_error_ms', {})
        common_offset = offsets.get(self.adjuster.anchor_stream_id, 0)
        streams = []
        for stream in self.cameras:
            key = camera_key(stream.id)
            covered = sum(flag(row.get(f'{key}.in_range')) and flag(row.get(f'{key}.gap_ok'))
                          for row in self.rows) if ready else 0
            streams.append({'id': stream.id, 'role': stream.role,
                            'stereo_group': stream.stereo_group,
                            'source_group': stream.source_group, 'offset_ns': offsets.get(stream.id, 0),
                            'camera_offset_ns': offsets.get(stream.id, 0) - common_offset,
                            'robot_offset_ns': common_offset,
                            'coverage': covered / len(self.rows) if ready and self.rows else None,
                            'error_ms': metrics.get(stream.id),
                            'camera_error_ms': camera_metrics.get(stream.id),
                            'review': reviewed.get(stream.id)})
        gate_ok = gate_ok and all(s['coverage'] is not None and s['coverage'] >=
                                  quality.get('gate', {}).get('min_coverage', 0.0) for s in streams)
        return {'revision': self.revision, 'key': self.alignment_key, 'ready': ready,
                'gate_ok': gate_ok, 'quality': quality, 'streams': streams, 'fps': self.spec.fps,
                'anchor_stream_id': self.adjuster.anchor_stream_id,
                'stages': {'camera': 'wrist_to_endoscope', 'robot': 'camera_group_to_robot'},
                'reviewed': bool(streams and gate_ok and all(s['review'] for s in streams))}

    def change_point(self, row: int, direction: int) -> int | None:
        thresholds = self.adjuster.profile.data['cleaning']['auto_static_detection']
        if not 0 <= row < len(self.rows) or direction not in (-1, 1):
            return None
        for i in range(row + direction, len(self.rows) if direction > 0 else -1, direction):
            a, b = self.rows[i - direction], self.rows[i]
            if self.motion_changed(a, b, thresholds):
                return i
        return None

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
            history = self.root / 'alignment_history' / f'{key}.json'
            record = {'key': key, 'revision': self.revision, 'streams': entries}
            self.files.write_json(history, record)
            self.files.write_json(self.alignment_path, record)
            return current.alignment()

    @cached_property
    def document(self) -> AnnotationDocument | None:
        return self.files.annotation().read()

    @cached_property
    def cleaning_record(self) -> dict | None:
        return self.files.read_json(self.session / CLEANING_REL)

    def cleaning_status(self) -> dict:
        record = self.cleaning_record
        if record is not None:
            return {'key': sha256_json(record), 'revision': record['revision'],
                    'ready': record['alignment_key'] == self.alignment_key}
        # A saved workbench document from the combined workflow already records its cuts.
        doc = self.document
        ready = bool(doc and doc.vocabulary_lock and doc.alignment_review_key == self.alignment_key)
        return {'key': None, 'revision': 0, 'ready': ready}

    def _cleaning_fields(self, document: AnnotationDocument) -> dict:
        source = self.cleaning_record or document.to_dict()
        return {field: source[field] for field in _CLEANING_FIELDS if field in source}

    def with_cleaning(self, document: AnnotationDocument | None) -> AnnotationDocument:
        doc = document or AnnotationDocument('robot-reference-v1', status='draft')
        return AnnotationDocument.from_dict({**doc.to_dict(), **self._cleaning_fields(doc)})

    def cleaning_editor(self) -> dict:
        blank = AnnotationDocument(self.timeline.reference_timeline_id, status='draft')
        doc = AnnotationDocument.from_dict({
            **blank.to_dict(), **self._cleaning_fields(self.document or blank),
        })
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
                self.files.write_json(self.session / CLEANING_REL, updated)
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
                'suggestions': self.static_suggestions(),
                'legacy_available': self.repo.legacy_path.is_file() and self.document is None}

    def static_suggestions(self) -> list[dict]:
        thresholds = self.adjuster.profile.data['cleaning']['auto_static_detection']
        if not thresholds['enabled']:
            return []
        bounds = (*self.timestamps, self.timeline.time_range().end_ns)
        changes = [i for i, (a, b) in enumerate(zip(self.rows, self.rows[1:]), 1)
                   if self.motion_changed(a, b, thresholds)]
        minimum = thresholds['min_duration_s'] * 1e9
        edges = [0, *changes, len(self.rows)]
        return [{'start_ns': str(bounds[a]), 'end_ns': str(bounds[b]),
                 'reason': '低运动区间，待人工确认'}
                for a, b in zip(edges, edges[1:]) if bounds[b] - bounds[a] >= minimum]

    def save(self, body: dict, base: int, key: str, *, migrate: bool = False,
             annotation_only: bool = False, cleaning_key: str | None = None) -> AnnotationDocument:
        with self.adjuster._revision_lock():
            current = self._refresh(self.vocabulary)
            status = current.alignment()
            if key != status['key'] or not status['reviewed']:
                raise WorkbenchConflict('review the current alignment before saving fragments')
            previous = current.document
            if annotation_only or current.cleaning_record is not None:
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
            validation = current.repo.validate(doc, require_task=True)
            if not validation.ok:
                raise ValueError('; '.join(validation.problems))
            saved = current.repo.save(doc, base_revision=base)
            if migrate and previous is not None:
                self.files.write_json(self.root / 'vocabulary_migrations' / f'{saved.revision}.json', {
                    'from': previous.vocabulary_lock, 'to': saved.vocabulary_lock,
                    'before': {'task': previous.to_dict()['task'], 'segments': previous.to_dict()['segments']},
                    'after': {'task': saved.to_dict()['task'], 'segments': saved.to_dict()['segments']},
                })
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
        # Include all referenced image identities, even if the current trim excludes them.
        files = {}
        for stream in self.cameras:
            root = (self.session / stream.path).resolve()
            column = f'{camera_key(stream.id)}.filename'
            for name in {row.get(column) for row in self.rows} - {None, ''}:
                path = (root / name).resolve()
                try:
                    stat = path.stat() if path.is_relative_to(root) else None
                except OSError:
                    stat = None
                files[f'{stream.id}/{name}'] = (
                    (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) if stat else None)
        return {'quality_schema': 2, 'alignment': self.alignment_key,
                'annotation': self.files.sha256_file(self.repo.path),
                'vocabulary': self.vocabulary.lock(), 'config': self.adjuster.config_hash,
                'code': self.adjuster.code_version, 'images': sha256_json(files)}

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

    def episode_report(self, episode) -> dict:
        checks = []

        def check(code, status, message, start=episode.start_ns, end=episode.end_ns,
                  stream=None, actual=None, threshold=None):
            checks.append({'code': code, 'status': status, 'message': message, 'stream': stream,
                           'start_ns': str(start), 'end_ns': str(end),
                           'actual': actual, 'threshold': threshold})

        validation = validate_episode(episode)
        for problem in validation.problems:
            check('signals', 'fail', problem, stream='robot.state')
        for warning in validation.warnings:
            check('episode', 'warn', warning)
        if validation.ok:
            check('signals', 'pass', 'State/action and sample times validated',
                  actual=validation.metrics)
        try:
            validate_export_shapes(episode)
        except InvalidDataError as exc:
            check('array_shapes', 'fail', str(exc), stream='robot.state')
        else:
            for sample in scan_invalid(episode)[:10]:
                timestamp = episode.samples[sample.index].timeline_timestamp_ns
                check('non_finite', 'fail', 'Invalid state, action or action chunk', timestamp,
                      min(episode.end_ns, timestamp + self.grid_step_ns),
                      'robot.state', sample.fields)
        if not episode.is_complete_task:
            check('partial_task', 'warn', 'Continuous fragment of the parent task')
        dataset = self.adjuster.profile.dataset
        activity = validation.metrics.get('active_ratio')
        if activity is not None and activity < dataset['warn_active_ratio_below']:
            check('low_motion', 'warn', 'Low active motion ratio', stream='robot.state',
                  actual=activity, threshold=dataset['warn_active_ratio_below'])
        if episode.spec.on_invalid == 'keep_with_mask':
            check('invalid_policy', 'fail', 'LeRobot requires reject or quarantine')
        start = bisect_left(self.timestamps, episode.start_ns)
        end = bisect_left(self.timestamps, episode.end_ns)
        rows = self.rows[start:end]
        stereo_limit = self.adjuster.profile.get('alignment', 'manual', 'max_stereo_offset_ms')
        offsets = self.adjuster.current_offsets()
        for group, members in self.adjuster.manifest.stereo_groups().items():
            values = [offsets.get(stream.id, 0) for stream in members]
            relative_ms = (max(values) - min(values)) / 1e6
            if relative_ms > stereo_limit:
                check('stereo', 'fail', 'Stereo group has mismatched offsets',
                      stream=group, actual=relative_ms, threshold=stereo_limit)
        row_times = [int(row['timeline_timestamp_ns']) for row in rows]
        row_positions = {timestamp: pos for pos, timestamp in enumerate(row_times)}
        steps = self.spec.chunk_steps
        grid_ok = all(abs(b - a - 1e9 / self.spec.fps) <= 1
                      for a, b in zip(row_times, row_times[1:]))
        windows_ok = bool(episode.samples) and grid_ok and all(
            len(sample.chunk) == steps
            and row_positions.get(sample.timeline_timestamp_ns, len(rows)) + steps < len(rows)
            for sample in episode.samples)
        check('chunk', 'pass' if windows_ok else 'fail',
              'Action windows match the continuous row interval' if windows_ok
              else 'Action window is incomplete or extends beyond a continuous row interval',
              actual=len(rows), threshold=steps + 1)
        path = [episode.task_id]
        if episode.spec.instruction_level == 'subtask' and episode.metadata.get('segment'):
            path.append(episode.subtask_id)
        language_ok = (episode.vocabulary_lock == self.vocabulary.lock()
                       and self.vocabulary.resolve_instruction(path, episode.instruction_id)
                       == episode.instruction)
        check('language', 'pass' if language_ok else 'fail',
              'Instruction matches the locked vocabulary' if language_ok
              else 'Instruction or vocabulary version differs from the locked vocabulary')
        source_ok = (episode.alignment_revision == self.revision
                     and episode.annotation_revision == self.document.revision
                     and episode.reference_timeline_id == self.document.reference_timeline_id
                     and episode.config_hash == self.source['config'])
        check('source', 'pass' if source_ok else 'fail',
              'Episode provenance matches the current alignment and annotations' if source_ok
              else 'Episode provenance differs from the current alignment, annotations or profile')
        video_hashes = {}
        image_quality = self.adjuster.profile.data['cleaning']['image_quality']
        for stream in self.cameras:
            root = (self.session / stream.path).resolve()
            key = camera_key(stream.id)
            expected = self.image_sizes.get(stream.id)
            limit = self.adjuster.max_match_gap_ns
            seen = {}
            failed = 0
            closest = (0.0, episode.start_ns)
            warnings = {}
            for row in rows:
                timestamp = int(row['timeline_timestamp_ns'])
                name = row.get(f'{key}.filename')
                path = (root / name).resolve() if name else root
                try:
                    if not root.is_relative_to(self.session.resolve()) or not path.is_relative_to(root) or not name:
                        raise ValueError('missing video reference')
                    if not flag(row.get(f'{key}.in_range')) or not flag(row.get(f'{key}.gap_ok')):
                        raise ValueError('frame is outside allowed matching interval')
                    error_ms = float(row.get(f'{key}.match_error_ms') or 0)
                    if limit and error_ms > limit / 1e6:
                        raise ValueError('matching error exceeds the Profile limit')
                    if path not in seen:
                        size, measurements = self.files.inspect_frame(path, metrics=image_quality['enabled'])
                        if measurements is not None:
                            mean, blur = measurements
                            for code, value, threshold, flagged in (
                                ('dark_frame', mean, image_quality['black_mean_max'],
                                 mean < image_quality['black_mean_max']),
                                ('bright_frame', mean, image_quality['overexposed_mean_min'],
                                 mean > image_quality['overexposed_mean_min']),
                                ('blur', blur, image_quality['blur_variance_min'],
                                 blur < image_quality['blur_variance_min']),
                            ):
                                if flagged:
                                    warnings.setdefault(code, (timestamp, value, threshold))
                        expected = expected or size
                        seen[path] = (size, self.files.sha256_file(path))
                    size, digest = seen[path]
                    if size != expected:
                        raise ValueError(f'frame size {size} != {expected}')
                    video_hashes[f'{stream.id}/{name}'] = digest
                    closest = max(closest, (error_ms, timestamp))
                except (OSError, ValueError) as exc:
                    failed += 1
                    if failed <= 10:
                        check('video', 'fail', str(exc) if not isinstance(exc, OSError)
                              else 'video frame missing or could not decode', timestamp,
                              min(episode.end_ns, timestamp + self.grid_step_ns),
                              stream.id, row.get(f'{key}.match_error_ms'),
                              limit / 1e6 if limit is not None else None)
            if not failed:
                check('video', 'pass', 'Frame decode, matching and dimensions validated',
                      stream=stream.id, actual={'frames': len(rows), 'size': expected}, threshold=expected)
            elif failed > 10:
                check('video', 'fail', 'Additional affected frames', stream=stream.id, actual=failed - 10)
            if limit and closest[0] > limit / 1e6 * dataset['warn_match_gap_fraction']:
                value, time_ns = closest
                check('near_match_limit', 'warn', 'Matching error is close to the Profile limit',
                      time_ns, min(episode.end_ns, time_ns + self.grid_step_ns),
                      stream.id, value, limit / 1e6)
            for code, (time_ns, value, threshold) in warnings.items():
                check(code, 'warn', 'Possible image quality issue: ' + code, time_ns,
                      min(episode.end_ns, time_ns + self.grid_step_ns), stream.id, value, threshold)
        covered_ns = sum(int(s['end_ns']) - int(s['start_ns']) for s in episode.metadata['segments'])
        return {'episode_id': episode.episode_id, 'session_id': episode.session_id,
                'start_ns': str(episode.start_ns), 'end_ns': str(episode.end_ns),
                'n_samples': episode.n_samples, 'is_complete_task': episode.is_complete_task,
                'subtask_coverage': covered_ns / episode.duration_ns,
                'checks': checks, 'frame_sha256': sha256_json(video_hashes),
                'source': self.source, 'source_key': self.source_key,
                'alignment_revision': self.revision, 'annotation_revision': self.document.revision,
                'generated_at': now(), 'status': 'unreviewed'}

    @property
    def reports_path(self) -> Path:
        return self.root / 'quality.json'

    def reports(self, *, refresh: bool = False) -> list[dict]:
        current = self.files.read_json(self.reports_path) or {}
        try:
            self.require_fragments()
        except (OSError, ValueError):
            if refresh:
                raise
            return [{**report, 'status': 'stale'} for report in current.get('reports', [])]
        if current.get('key') == self.source_key:
            return current['reports']
        if not refresh:
            return [{**report, 'status': 'stale'} for report in current.get('reports', [])]
        reports = [self.episode_report(episode) for episode in self.built.episodes]
        for i, skipped in enumerate(self.built.skipped):
            interval = skipped['interval']
            reports.append({
                'episode_id': f'skipped-{i}-{interval["start_ns"]}',
                'session_id': self.adjuster.manifest.session_id, 'generated_at': now(),
                'source': self.source, 'source_key': self.source_key, 'status': 'unreviewed',
                'start_ns': str(interval['start_ns']), 'end_ns': str(interval['end_ns']),
                'n_samples': 0, 'is_complete_task': False, 'subtask_coverage': 0,
                'checks': [{'code': 'build', 'status': 'fail', 'message': skipped['reason'],
                            'start_ns': str(interval['start_ns']), 'end_ns': str(interval['end_ns'])}],
            })
        with self.adjuster._revision_lock(), self.files.lock(self.repo.path), self.files.lock(self.reports_path):
            fresh = self._refresh(self.vocabulary)
            if fresh.source_key != self.source_key:
                raise WorkbenchConflict('production inputs changed during quality checks')
            latest = self.files.read_json(self.reports_path) or {}
            if latest.get('key') == self.source_key:
                return latest['reports']
            if latest.get('key'):
                self.files.write_json(self.root / 'quality_history' / f'{latest["key"]}.json', latest)
            with publish_job_output():
                self.files.write_json(self.reports_path, {'key': self.source_key, 'reports': reports})
        return reports

    def decide(self, episode_id: str, key: str, decision: str,
               reviewer: str, reason: str, stage: str, acknowledge: bool) -> dict:
        if not reviewer:
            raise ValueError('reviewer is required')
        with self.adjuster._revision_lock(), self.files.lock(self.repo.path), self.files.lock(self.reports_path):
            current = self._refresh(self.vocabulary)
            current.require_fragments()
            data = self.files.read_json(self.reports_path) or {}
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
            self.files.write_json(self.reports_path, data)
        return report

    def export_plan(self) -> dict:
        reports = [report for report in self.reports() if report['status'] == 'passed']
        return {'episodes': reports, 'source_key': reports[0]['source_key'] if reports else None,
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

    def selected(self, key: str, ids: list[str], *, verify: bool = False):
        self.require_fragments()
        approved = {report['episode_id']: report for report in self.reports()
                    if report['status'] == 'passed'}
        if key != self.source_key or not ids or len(set(ids)) != len(ids) or not set(ids) <= approved.keys():
            raise WorkbenchConflict('select Episodes with a current acceptance decision')
        if not verify:
            return [approved[item] for item in ids]
        available = {episode.episode_id: episode for episode in self.built.episodes}
        for item in ids:
            verified = self.episode_report(available[item])
            if (verified['frame_sha256'] != approved[item]['frame_sha256']
                    or any(check['status'] == 'fail' for check in verified['checks'])):
                raise WorkbenchConflict(f'{item}: video changed or quality checks failed')
        return [replace(available[item], metadata={
            **available[item].metadata, 'episode_acceptance': approved[item],
        }) for item in ids]

    def exporter(self, episodes) -> DatasetExporter:
        sizes = dict(self.image_sizes)
        roots = {stream.id: self.session / stream.path for stream in self.cameras}
        for stream, root in roots.items():
            if stream not in sizes:
                sizes[stream] = self.files.image_size(
                    root / episodes[0].samples[0].frames[stream].filename)
        return self.files.create_exporter(replace(self.export_profile, image_sizes=sizes),
                               frame_roots=roots)
