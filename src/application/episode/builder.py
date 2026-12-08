"""Episode builder: alignment rows + annotations -> :class:`EpisodeIR`.

Execution plan section 10.  The builder owns the mapping policy:

* ``episode_granularity=task``    -> one episode over the annotated session;
* ``episode_granularity=subtask`` -> one episode per annotated segment;
* ``instruction_level`` decides whether the episode instruction is the task or
  the subtask instruction.  Exporters never guess this.

Invalid samples are handled by the explicit ``on_invalid`` policy:
``reject`` (default) skips the episode, ``quarantine`` drops invalid rows, and
``keep_with_mask`` keeps them with ``valid=False``.
"""
from __future__ import annotations

from bisect import bisect_right

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from domain.alignment.columns import stream_column_key
from domain.constants import ARMS
from domain.annotations import AnnotationDocument, SegmentAnnotation
from domain.episode import EpisodeSpec
from domain.robot_signals import robot_signal_errors
from domain.timeline import NS_PER_S, TimeRange, parse_ns
from domain.episode_ir import EpisodeIR, FrameRef, SampleIR, SignalSpec
from domain.state_action import (
    ACTION_NAMES,
    STATE_NAMES,
    StateActionError,
    batch_active_masks,
    batch_row_actions,
    batch_row_states,
)


class EpisodeBuildError(ValueError):
    """The rows/annotations cannot produce a valid episode."""


@dataclass
class BuildResult:
    episodes: list[EpisodeIR] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            'episodes': [{'episode_id': e.episode_id,
                          'n_samples': e.n_samples,
                          'start_ns': e.start_ns,
                          'end_ns': e.end_ns,
                          'instruction': e.instruction,
                          'subtask_id': e.subtask_id}
                         for e in self.episodes],
            'skipped': self.skipped,
            'warnings': self.warnings,
        }


def _is_valid(row: dict[str, Any]) -> bool:
    value = row.get('valid')
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('true', '1', 'yes')


def _flags(row: dict[str, Any]) -> tuple[str, ...]:
    raw = row.get('quality_flags') or ''
    if isinstance(raw, (list, tuple)):
        return tuple(str(f) for f in raw)
    return tuple(f for f in str(raw).split(';') if f)


_key = stream_column_key
_ARM_PREFIXES = tuple(f'arm{arm}_' for arm in ARMS)


def _segment_metadata(segment: SegmentAnnotation, interval: TimeRange) -> dict[str, Any]:
    data = {**segment.to_dict(), **interval.to_dict()}
    timestamp = segment.recovery_start_ns
    if timestamp is not None and not interval.start_ns <= timestamp < interval.end_ns:
        data.pop('recovery_start_ns', None)
    if interval.end_ns < segment.end_ns:
        data.pop('outcome', None)
    return data


class EpisodeBuilder:
    """Turn one alignment revision + annotation document into episodes."""

    def __init__(self, spec: EpisodeSpec, *, config_hash: str = '',
                 code_version: str = '',
                 camera_streams: Iterable[str] | None = None,
                 required_robot_signals: Iterable[str] = (),
                 robot_stream_id: str = 'robot.state'):
        self.spec = spec
        self.config_hash = config_hash
        self.code_version = code_version
        self.camera_streams = list(spec.camera_streams if camera_streams is None else camera_streams)
        self.frame_columns = {
            stream: tuple(f'{_key(stream)}.{field}' for field in (
                'filename', 'source_sample_id', 'source_timestamp_ns', 'aligned_timestamp_ns', 'timestamp_kind'))
            for stream in self.camera_streams}
        self.required_robot_signals = tuple(required_robot_signals)
        self.robot_timestamp_column = f'{_key(robot_stream_id)}.source_timestamp_ns'

    # -- public API -------------------------------------------------------
    def build(self, rows: list[dict[str, Any]], *,
              session_id: str,
              document: AnnotationDocument,
              alignment_revision: int = 0,
              reference_timeline_id: str = 'robot-reference-v1',
              grid_step_ns: int | None = None,
              allow_unapproved: bool = False,
              allow_empty: bool = False) -> BuildResult:
        result = BuildResult()
        require_buildable_review(document, allow_unapproved=allow_unapproved)
        if document.reference_timeline_id != reference_timeline_id:
            raise EpisodeBuildError('annotation and alignment reference timelines differ')
        problems = document.validate()
        if problems:
            raise EpisodeBuildError('; '.join(problems))
        if not rows:
            raise EpisodeBuildError('no alignment rows')
        if document.task is None:
            raise EpisodeBuildError(
                'annotation document has no session task; export requires it')
        rows = sorted(rows, key=lambda r: int(r['timeline_timestamp_ns']))
        timestamps = [int(row['timeline_timestamp_ns']) for row in rows]
        if any(b <= a for a, b in zip(timestamps, timestamps[1:])):
            raise EpisodeBuildError('alignment timestamps are not strictly increasing')
        step = grid_step_ns or _median_step(rows)
        if self.spec.episode_granularity == 'subtask' and not document.segments:
            raise EpisodeBuildError('subtask granularity requires annotated segments')
        if document.segments:
            intervals = self._intervals(document)
        else:
            intervals = [(TimeRange(
                int(rows[0]['timeline_timestamp_ns']),
                int(rows[-1]['timeline_timestamp_ns']) + step), None)]
        if not intervals:
            raise EpisodeBuildError('no annotated interval to build')

        retained = []
        for interval, segment in intervals:
            parts = self.retained_ranges(interval, document)
            if not parts:
                result.skipped.append({'interval': interval.to_dict(),
                                       'subtask_id': segment.subtask_id if segment else None,
                                       'reason': 'outside retained session ranges'})
            retained.extend((part, segment) for part in parts)

        task_range = document.trim or intervals[0][0]
        has_middle_cut = any(task_range.start_ns < cut.start_ns and cut.end_ns < task_range.end_ns
                             for cut in document.excluded_ranges)
        for interval, segment in retained:
            selected = [r for r in rows
                        if interval.start_ns <= int(r['timeline_timestamp_ns'])
                        < interval.end_ns]
            if not selected:
                result.skipped.append({
                    'interval': interval.to_dict(),
                    'subtask_id': segment.subtask_id if segment else None,
                    'reason': 'no alignment rows in interval'})
                continue
            blocks = (self._valid_blocks(selected, step)
                      if self.spec.on_invalid == 'quarantine' else [selected])
            for block in blocks:
                last = int(block[-1]['timeline_timestamp_ns'])
                after = bisect_right(timestamps, last)
                end_ns = min(interval.end_ns, timestamps[after] if after < len(timestamps) else last + step)
                try:
                    episode = self._build_one(
                        block, session_id=session_id, document=document,
                        segment=segment,
                        alignment_revision=alignment_revision,
                        reference_timeline_id=reference_timeline_id,
                        end_ns=end_ns,
                        is_complete_task=(segment is None and len(retained) == 1
                                          and len(block) == len(selected)
                                          and not has_middle_cut))
                except EpisodeBuildError as exc:
                    result.skipped.append({
                        'interval': {'start_ns': int(block[0]['timeline_timestamp_ns']),
                                     'end_ns': end_ns},
                        'subtask_id': segment.subtask_id if segment else None,
                        'reason': str(exc)})
                    continue
                result.episodes.append(episode)
            if not blocks:
                result.skipped.append({'interval': interval.to_dict(),
                                       'subtask_id': segment.subtask_id if segment else None,
                                       'reason': 'no valid rows in interval'})

        if not result.episodes and not allow_empty:
            raise EpisodeBuildError(
                'no episode could be built; skipped: ' + str(result.skipped))
        if not result.episodes:
            result.warnings.append('no episodes')
        return result

    def _valid_blocks(self, rows: list[dict[str, Any]], step: int) -> list[list[dict[str, Any]]]:
        blocks = []
        block = []
        for row in rows:
            if not _is_valid(row) or any(robot_signal_errors(
                    row, prefix=prefix, additional=self.required_robot_signals) for prefix in _ARM_PREFIXES):
                if block:
                    blocks.append(block)
                    block = []
                continue
            if (self.spec.chunk_steps > 1 and block
                    and int(row['timeline_timestamp_ns']) - int(block[-1]['timeline_timestamp_ns']) > step * 1.5):
                blocks.append(block)
                block = []
            block.append(row)
        if block:
            blocks.append(block)
        return blocks

    # -- interval policy --------------------------------------------------
    @staticmethod
    def retained_ranges(interval: TimeRange, document: AnnotationDocument) -> list[TimeRange]:
        return document.retained_ranges(interval)

    def _intervals(self, document: AnnotationDocument
                   ) -> list[tuple[TimeRange, SegmentAnnotation | None]]:
        if self.spec.episode_granularity == 'subtask':
            return [(seg.time_range, seg) for seg in document.segments]
        if document.trim is not None:
            return [(document.trim, None)]
        start = min(seg.start_ns for seg in document.segments)
        end = max(seg.end_ns for seg in document.segments)
        return [(TimeRange(start, end), None)]

    # -- one episode ------------------------------------------------------
    def _build_one(self, rows: list[dict[str, Any]], *,
                   session_id: str, document: AnnotationDocument,
                   segment: SegmentAnnotation | None,
                   alignment_revision: int,
                   reference_timeline_id: str,
                   end_ns: int, is_complete_task: bool) -> EpisodeIR:
        policy = self.spec.on_invalid
        chunk_steps = self.spec.chunk_steps
        per_frame = chunk_steps == 1
        row_issues = []
        robot_issues = []
        for row in rows:
            fields = [field for prefix in _ARM_PREFIXES for field in robot_signal_errors(
                row, prefix=prefix, additional=self.required_robot_signals)]
            robot_issues.append(fields)
            issues = list(_flags(row))
            if not _is_valid(row) and not issues:
                issues.append('invalid_alignment_row')
            row_issues.append((*issues, *fields) if fields or not _is_valid(row) else ())
        if per_frame:
            # The terminal row supplies a robot state for the last action.
            row_issues[-1] = robot_issues[-1]
        invalid_rows = [{'timestamp_ns': int(row['timeline_timestamp_ns']),
                         'fields': list(issues)}
                        for row, issues in zip(rows, row_issues) if issues]
        if invalid_rows and policy == 'reject':
            raise EpisodeBuildError(
                f'{len(invalid_rows)} invalid row(s) in interval '
                f'(on_invalid=reject): {invalid_rows[:10]}')

        if len(rows) < chunk_steps + 1:
            raise EpisodeBuildError(
                f'only {len(rows)} rows; need {chunk_steps + 1} for '
                f'{chunk_steps}-step actions')
        if not per_frame and document.vocabulary_lock and any(
                abs(int(b['timeline_timestamp_ns']) - int(a['timeline_timestamp_ns'])
                    - NS_PER_S / self.spec.fps) > 1
                for a, b in zip(rows, rows[1:])):
            raise EpisodeBuildError('alignment rows are not a contiguous output grid')

        bad_robot = list(map(bool, robot_issues))
        try:
            states = batch_row_states(rows[:-chunk_steps], bad_robot[:-chunk_steps])
            actions = batch_row_actions(rows, bad_robot)
        except StateActionError as exc:
            raise EpisodeBuildError(str(exc)) from exc
        masks = batch_active_masks(actions, chunk_steps).tolist()
        action_rows = list(map(tuple, actions.tolist()))
        samples: list[SampleIR] = []
        dropped_windows = 0
        last_sample_row_idx = 0
        for i in range(len(rows) - chunk_steps):
            row = rows[i]
            issues = tuple(dict.fromkeys(
                issue for row in row_issues[i:i + chunk_steps + 1] for issue in row))
            if issues and policy == 'quarantine':
                dropped_windows += 1
                continue
            chunk = tuple(action_rows[i:i + chunk_steps])
            state = tuple(states[i].tolist())
            mask = tuple(masks[i])
            last_sample_row_idx = i
            samples.append(SampleIR(
                index=len(samples),
                timeline_timestamp_ns=int(row['timeline_timestamp_ns']),
                state=state,
                action=chunk[0],
                chunk=chunk,
                active_mask=mask,
                valid=not issues,
                quality_flags=issues or _flags(row),
                frames=self._frames(row),
                instrument_type=_instrument_type(row),
                robot_source_timestamp_ns=_optional_int(row.get(self.robot_timestamp_column)),
            ))

        if not samples:
            raise EpisodeBuildError('no sample survived chunk construction')
        start_ns = int(rows[0]['timeline_timestamp_ns'])
        last_covered_row = rows[-1] if per_frame else rows[last_sample_row_idx + chunk_steps]
        duration = int(last_covered_row['timeline_timestamp_ns']) - samples[0].timeline_timestamp_ns
        if duration < self.spec.min_duration_ns:
            raise EpisodeBuildError(
                f'duration {duration} ns < min_duration_ns '
                f'{self.spec.min_duration_ns}')
        if self.spec.max_duration_ns is not None \
                and duration > self.spec.max_duration_ns:
            raise EpisodeBuildError(
                f'duration {duration} ns > max_duration_ns '
                f'{self.spec.max_duration_ns}')

        subtask_id = segment.subtask_id if segment else document.task.task_id
        if self.spec.instruction_level == 'subtask' and segment is not None:
            instruction = segment.instruction
            instruction_id = segment.instruction_id
        else:
            instruction = document.task.instruction
            instruction_id = document.task.instruction_id
        task_id = document.task.task_id
        seconds, ns = divmod(start_ns, NS_PER_S)
        episode_id = f'{session_id}__{subtask_id or "task"}__{seconds:06d}s{ns:09d}'

        metadata: dict[str, Any] = {
            'source_session': session_id,
            'policy': self.spec.to_dict(),
            'tail_dropped_rows': chunk_steps,
            'invalid_samples': sum(1 for s in samples if not s.valid),
            'invalid_rows': invalid_rows,
            'quarantined_windows': dropped_windows,
            'review_status': document.status,
            'active_ratio': (sum(any(s.active_mask) for s in samples)
                             / len(samples)),
            'parent_session_id': session_id,
            'parent_task_id': task_id,
            'subtask_id': subtask_id,
            'segments': ([_segment_metadata(s, overlap) for s in document.segments
                          if (overlap := s.time_range.intersection(TimeRange(start_ns, end_ns)))]
                         if self.spec.include_subtask_metadata else []),
            'row_range': [int(row.get('grid_row', row.get('anchor_frame_idx', 0)))
                          for row in (rows[0], rows[-1])],
        }
        if segment is not None:
            metadata['segment'] = segment.to_dict()
        if document.initial_state or document.events or document.outcome != 'unknown' or document.notes:
            metadata['demonstration'] = {
                'initial_state': document.initial_state,
                'outcome': document.outcome,
                'notes': document.notes,
                'events': [dict(event) for event in document.events
                           if start_ns <= event['timestamp_ns'] < end_ns],
            }
        quality = {
            'valid_samples': sum(1 for s in samples if s.valid),
            'invalid_samples': metadata['invalid_samples'],
            'n_samples': len(samples),
        }
        return EpisodeIR(
            episode_id=episode_id,
            session_id=session_id,
            task_id=task_id,
            instruction_id=instruction_id,
            instruction=instruction,
            start_ns=start_ns,
            end_ns=end_ns,
            reference_timeline_id=reference_timeline_id,
            alignment_revision=alignment_revision,
            annotation_revision=document.revision,
            parent_session_id=session_id,
            parent_task_id=task_id,
            subtask_id=subtask_id,
            config_hash=self.config_hash,
            code_version=self.code_version,
            spec=self.spec,
            samples=samples,
            state_spec=SignalSpec(name='observation.state', names=STATE_NAMES,
                                  dtype='float32', units=(('mm',) * 3
                                  + ('quat',) * 4 + ('deg',)) * len(ARMS),
                                  frame='base'),
            action_spec=SignalSpec(name='action', names=ACTION_NAMES,
                                   dtype='float32',
                                   units=(('mm',) * 3 + ('6d',) * 6 + ('norm',)) * len(ARMS),
                                   frame='scope'),
            metadata=metadata,
            quality=quality,
            is_complete_task=is_complete_task and not dropped_windows,
            vocabulary_lock=dict(document.vocabulary_lock),
        )

    def _frames(self, row: dict[str, Any]) -> dict[str, FrameRef]:
        frames: dict[str, FrameRef] = {}
        for stream_id, (name, sample, source, aligned, kind) in self.frame_columns.items():
            filename = row.get(name)
            sample_id = row.get(sample)
            if not filename or sample_id in (None, ''):
                continue
            source_ts = row.get(source)
            frames[stream_id] = FrameRef(
                stream_id=stream_id,
                source_sample_id=str(sample_id),
                filename=str(filename),
                source_timestamp_ns=parse_ns(source_ts or 0),
                reference_timestamp_ns=parse_ns(row.get(aligned)
                                               or row['timeline_timestamp_ns']),
                timestamp_kind=str(row.get(kind) or ''),
            )
        return frames


def _optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _median_step(rows: list[dict[str, Any]]) -> int:
    import statistics
    ts = [int(r['timeline_timestamp_ns']) for r in rows]
    deltas = [b - a for a, b in zip(ts, ts[1:]) if b > a]
    return int(statistics.median(deltas)) if deltas else int(33_333_333)


def _instrument_type(row: dict[str, Any]) -> tuple[int, ...] | None:
    values = []
    for arm in ARMS:
        try:
            value = float(row[f'arm{arm}_instrument_type'])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value) or not value.is_integer() or not -(2**63) <= value < 2**63:
            return None
        values.append(int(value))
    return tuple(values)


def require_buildable_review(document: AnnotationDocument, *,
                             allow_unapproved: bool = False) -> None:
    if document.status == 'rejected' or (
            document.status != 'approved' and not allow_unapproved):
        raise EpisodeBuildError(f'review status {document.status!r} is not eligible')


def load_grid_rows(path: str | Path) -> list[dict[str, Any]]:
    """Read a revision ``grid.csv`` preserving numeric column types."""
    import csv
    from pathlib import Path as _Path

    p = _Path(path)
    with open(p, encoding='utf-8-sig', newline='') as fh:
        return list(csv.DictReader(fh))
