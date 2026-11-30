"""Annotation document contract (execution plan sections 5.3 and 6.8).

Long-lived annotations are integer-nanosecond intervals on the reference
timeline: ``[start_ns, end_ns)``.  Row numbers are a *derived* rendering under a
particular output grid and are never persisted as the primary key.  Each
segment stores both ``instruction_id`` and a text snapshot so a later vocabulary
change cannot silently alter the meaning of historical data.

v1 annotations (``start_row`` / ``end_row`` only) are migrated explicitly by
:func:`migrate_legacy_annotation`; migration requires the row->time mapping of a
known alignment revision and refuses to guess when it is missing.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from domain.timeline import NS_PER_MS, TimeRange, Timeline, TimelineError


def _annotation_ns(value: Any) -> int:
    if type(value) is not int and not isinstance(value, str):
        raise AnnotationError('annotation bounds must be integer nanoseconds')
    return int(value)


def _annotation_range(data: dict[str, Any]) -> TimeRange:
    return TimeRange(_annotation_ns(data['start_ns']), _annotation_ns(data['end_ns']))


class AnnotationError(ValueError):
    """Invalid annotation document."""


@dataclass(frozen=True)
class InstructionRef:
    """A controlled-vocabulary instruction plus its text snapshot."""

    instruction_id: str
    instruction: str

    def __post_init__(self) -> None:
        if not isinstance(self.instruction_id, str) or not self.instruction_id.strip():
            raise AnnotationError('instruction_id must be non-empty')
        if not isinstance(self.instruction, str) or not self.instruction.strip():
            raise AnnotationError(
                f'{self.instruction_id}: instruction text must be non-empty')

    def to_dict(self) -> dict[str, str]:
        return {'instruction_id': self.instruction_id,
                'instruction': self.instruction}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'InstructionRef':
        return cls(data['instruction_id'], data['instruction'])


@dataclass(frozen=True)
class TaskRef(InstructionRef):
    """Session-level task (task_id + instruction)."""

    task_id: str = ''

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise AnnotationError('task_id must be non-empty')

    def to_dict(self) -> dict[str, str]:
        data = super().to_dict()
        data['task_id'] = self.task_id
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'TaskRef':
        return cls(instruction_id=data['instruction_id'],
                   instruction=data['instruction'],
                   task_id=data['task_id'])


@dataclass(frozen=True)
class SegmentAnnotation:
    """One subtask segment on the reference timeline."""

    start_ns: int
    end_ns: int
    subtask_id: str
    instruction_id: str
    instruction: str
    quality_flags: tuple[str, ...] = ()
    corrective: bool = False
    segment_id: str = ''

    def __post_init__(self) -> None:
        if not isinstance(self.start_ns, int) or not isinstance(self.end_ns, int):
            raise AnnotationError('segment bounds must be integer nanoseconds')
        if self.end_ns <= self.start_ns:
            raise AnnotationError(
                f'empty/inverted segment [{self.start_ns}, {self.end_ns})')
        if not isinstance(self.subtask_id, str) or not self.subtask_id.strip():
            raise AnnotationError('subtask_id must be non-empty')
        if not isinstance(self.instruction_id, str) or not self.instruction_id.strip():
            raise AnnotationError('instruction_id must be non-empty')
        if not isinstance(self.instruction, str) or not self.instruction.strip():
            raise AnnotationError(
                f'{self.subtask_id}: instruction snapshot must be non-empty')
        if not isinstance(self.quality_flags, tuple):
            object.__setattr__(self, 'quality_flags',
                               tuple(str(f) for f in self.quality_flags))

    @property
    def time_range(self) -> TimeRange:
        return TimeRange(self.start_ns, self.end_ns)

    @property
    def duration_ms(self) -> float:
        return (self.end_ns - self.start_ns) / NS_PER_MS

    def to_dict(self) -> dict[str, Any]:
        return {
            'start_ns': self.start_ns,
            'end_ns': self.end_ns,
            'subtask_id': self.subtask_id,
            'instruction_id': self.instruction_id,
            'instruction': self.instruction,
            'corrective': bool(self.corrective),
            'quality_flags': list(self.quality_flags),
            **({'segment_id': self.segment_id} if self.segment_id else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'SegmentAnnotation':
        return cls(
            start_ns=_annotation_ns(data['start_ns']),
            end_ns=_annotation_ns(data['end_ns']),
            subtask_id=data['subtask_id'],
            instruction_id=data['instruction_id'],
            instruction=data['instruction'],
            quality_flags=tuple(data.get('quality_flags') or ()),
            corrective=bool(data.get('corrective', False)),
            segment_id=str(data.get('segment_id', '')),
        )


@dataclass
class AnnotationDocument:
    """Versioned task/subtask annotation document (schema v2)."""

    reference_timeline_id: str
    segments: tuple[SegmentAnnotation, ...] = ()
    task: TaskRef | None = None
    alignment_revision: int | None = None
    schema_version: int = 2
    revision: int = 1
    status: str = 'pending'
    reviewed_by: str = ''
    reviewed_at: str = ''
    reject_reason: str = ''
    flags: tuple[str, ...] = ()
    notes: str = ''
    migrated_from: dict[str, Any] | None = None
    trim: TimeRange | None = None
    kept_ranges: tuple[TimeRange, ...] = ()
    excluded_ranges: tuple[TimeRange, ...] = ()
    exclusion_reasons: dict[str, str] = field(default_factory=dict)
    vocabulary_lock: dict[str, str] = field(default_factory=dict)
    alignment_review_key: str = ''
    cleaning_key: str = ''
    initial_state: str = ''
    outcome: str = 'unknown'
    events: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != 2:
            raise AnnotationError(
                f'unsupported annotation schema_version {self.schema_version!r}')
        if not isinstance(self.reference_timeline_id, str) or not self.reference_timeline_id.strip():
            raise AnnotationError('reference_timeline_id must be non-empty')
        if not isinstance(self.segments, tuple):
            self.segments = tuple(self.segments)
        if self.revision < 1:
            raise AnnotationError('revision must be >= 1')
        if self.status not in ('pending', 'approved', 'rejected', 'draft'):
            raise AnnotationError(f'invalid status {self.status!r}')
        if not isinstance(self.flags, tuple):
            self.flags = tuple(str(f) for f in self.flags)
        if self.outcome not in ('success', 'failure', 'unknown'):
            raise AnnotationError('outcome must be success, failure or unknown')
        if any(not isinstance(event, dict) or not isinstance(event.get('label'), str)
               or not event['label'].strip() for event in self.events):
            raise AnnotationError('event label is required')
        self.events = tuple({
            'timestamp_ns': _annotation_ns(event.get('timestamp_ns')),
            'label': event['label'].strip(),
        } for event in self.events)

    # -- queries ----------------------------------------------------------
    @property
    def is_empty(self) -> bool:
        return not self.segments

    def instruction_for(self, start_ns: int, end_ns: int | None = None
                        ) -> SegmentAnnotation | None:
        for seg in self.segments:
            if seg.start_ns == start_ns and (end_ns is None or seg.end_ns == end_ns):
                return seg
        return None

    def ranges(self) -> list[TimeRange]:
        return [s.time_range for s in self.segments]

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'schema_version': self.schema_version,
            'revision': self.revision,
            'reference_timeline_id': self.reference_timeline_id,
            'alignment_revision': self.alignment_revision,
            'status': self.status,
            'reviewed_by': self.reviewed_by,
            'reviewed_at': self.reviewed_at,
            'reject_reason': self.reject_reason,
            'task': self.task.to_dict() if self.task else None,
            'segments': [s.to_dict() for s in self.segments],
            'flags': list(self.flags),
            'notes': self.notes,
        }
        if self.migrated_from is not None:
            data['migrated_from'] = self.migrated_from
        data['trim'] = self.trim.to_dict() if self.trim else None
        data['kept_ranges'] = [interval.to_dict() for interval in self.kept_ranges]
        data['excluded_ranges'] = [interval.to_dict() for interval in self.excluded_ranges]
        if self.exclusion_reasons:
            data['exclusion_reasons'] = dict(self.exclusion_reasons)
        if self.vocabulary_lock:
            data['vocabulary_lock'] = dict(self.vocabulary_lock)
            data['alignment_review_key'] = self.alignment_review_key
        if self.cleaning_key:
            data['cleaning_key'] = self.cleaning_key
        if self.initial_state or self.events or self.outcome != 'unknown':
            data.update(initial_state=self.initial_state, outcome=self.outcome,
                        events=[dict(event) for event in self.events])
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'AnnotationDocument':
        if not isinstance(data, dict):
            raise AnnotationError('annotation document expects an object')
        schema = int(data.get('schema_version', 1))
        if schema != 2:
            raise AnnotationError(
                f'annotations schema_version {schema!r} is not v2; run the '
                'explicit v1 migration instead of loading it as v2')
        task = data.get('task')
        return cls(
            reference_timeline_id=data['reference_timeline_id'],
            segments=tuple(SegmentAnnotation.from_dict(s)
                           for s in data.get('segments', ())),
            task=TaskRef.from_dict(task) if task else None,
            alignment_revision=(None if data.get('alignment_revision') is None
                                else int(data['alignment_revision'])),
            revision=int(data.get('revision', 1)),
            status=str(data.get('status', 'pending')),
            reviewed_by=str(data.get('reviewed_by', '')),
            reviewed_at=str(data.get('reviewed_at', '')),
            reject_reason=str(data.get('reject_reason', '')),
            flags=tuple(data.get('flags') or ()),
            notes=str(data.get('notes', '')),
            migrated_from=data.get('migrated_from'),
            trim=_annotation_range(data['trim']) if data.get('trim') is not None else None,
            kept_ranges=tuple(_annotation_range(value) for value in data.get('kept_ranges', ())),
            excluded_ranges=tuple(_annotation_range(value)
                                  for value in data.get('excluded_ranges', ())),
            exclusion_reasons=dict(data.get('exclusion_reasons') or {}),
            vocabulary_lock=dict(data.get('vocabulary_lock') or {}),
            alignment_review_key=str(data.get('alignment_review_key', '')),
            cleaning_key=str(data.get('cleaning_key') or ''),
            initial_state=str(data.get('initial_state') or ''),
            outcome=str(data.get('outcome', 'unknown')),
            events=tuple(data.get('events') or ()),
        )

    def retained_ranges(self, interval: TimeRange) -> list[TimeRange]:
        if self.trim is not None:
            interval = interval.intersection(self.trim)
            if interval is None:
                return []
        retained = [interval]
        if self.kept_ranges:
            retained = [part for keep in sorted(self.kept_ranges)
                        if (part := interval.intersection(keep)) is not None]
        for exclude in sorted(self.excluded_ranges):
            parts = []
            for keep in retained:
                overlap = keep.intersection(exclude)
                if overlap is None:
                    parts.append(keep)
                    continue
                if keep.start_ns < overlap.start_ns:
                    parts.append(TimeRange(keep.start_ns, overlap.start_ns))
                if overlap.end_ns < keep.end_ns:
                    parts.append(TimeRange(overlap.end_ns, keep.end_ns))
            retained = parts
        return retained

    # -- validation -------------------------------------------------------
    def validate(self, *, timeline: Timeline | None = None,
                 minimum_duration_ns: int = 0) -> list[str]:
        """Return contract violations (empty = valid)."""
        problems: list[str] = []
        prev_end: int | None = None
        for i, seg in sorted(enumerate(self.segments), key=lambda item: item[1].start_ns):
            tag = f'segments[{i}]'
            if prev_end is not None and seg.start_ns < prev_end:
                problems.append(
                    f'{tag}: overlaps previous segment (start {seg.start_ns} < '
                    f'{prev_end})')
            if minimum_duration_ns and seg.end_ns - seg.start_ns < minimum_duration_ns:
                problems.append(
                    f'{tag}: duration {seg.end_ns - seg.start_ns} ns < '
                    f'{minimum_duration_ns} ns')
            prev_end = seg.end_ns if prev_end is None else max(prev_end, seg.end_ns)
        bounds = timeline.time_range() if timeline is not None else None
        for label, intervals in (('kept_ranges', self.kept_ranges),
                                 ('excluded_ranges', self.excluded_ranges)):
            ordered = sorted(intervals, key=lambda interval: interval.start_ns)
            if any(a.overlaps(b) for a, b in zip(ordered, ordered[1:])):
                problems.append(f'{label} contain overlapping intervals')
            if bounds and any(interval.intersection(bounds) != interval for interval in intervals):
                problems.append(f'{label} contain intervals outside timeline {bounds.to_dict()}')
        if timeline is not None:
            lo, hi = bounds.start_ns, bounds.end_ns
            if self.trim and (self.trim.start_ns < lo or self.trim.end_ns > hi):
                problems.append(f'trim {self.trim.to_dict()} outside timeline [{lo}, {hi})')
            for i, seg in enumerate(self.segments):
                if seg.start_ns < lo or seg.end_ns > hi:
                    problems.append(
                        f'segments[{i}]: [{seg.start_ns}, {seg.end_ns}) outside '
                        f'timeline [{lo}, {hi})')
            # A manual stream offset changes only the stream->reference mapping,
            # not the reference timeline itself (plan 6.8): old annotations stay
            # valid and are re-mapped to rows on demand.
            if self.reference_timeline_id != timeline.reference_timeline_id:
                problems.append(
                    f'document timeline id {self.reference_timeline_id!r} != '
                    f'timeline {timeline.reference_timeline_id!r}')
        if self.segments and self.task is None:
            problems.append('task is required when segments exist')
        retained = self.trim or bounds
        for i, event in enumerate(self.events):
            ts = event['timestamp_ns']
            if ((retained and not retained.start_ns <= ts < retained.end_ns)
                    or (self.kept_ranges and not any(r.start_ns <= ts < r.end_ns for r in self.kept_ranges))
                    or any(r.start_ns <= ts < r.end_ns for r in self.excluded_ranges)):
                problems.append(f'events[{i}]: outside retained range')
        if self.vocabulary_lock:
            ids = [s.segment_id for s in self.segments]
            if '' in ids or len(ids) != len(set(ids)):
                problems.append('segments require unique, stable segment_id values')
            for i, segment in enumerate(self.segments):
                if retained and segment.time_range.intersection(retained) != segment.time_range:
                    problems.append(f'segments[{i}]: outside task range')
            for i, interval in enumerate(self.excluded_ranges):
                reason = self.exclusion_reasons.get(f'{interval.start_ns}:{interval.end_ns}')
                if not isinstance(reason, str) or not reason.strip():
                    problems.append(f'excluded_ranges[{i}]: reason is required')
        if self.status == 'rejected' and not self.reject_reason:
            problems.append('reject_reason required when status=rejected')
        return problems

    def rows_for(self, timeline: Timeline) -> list[dict[str, Any]]:
        """Map ns segments to nearest rows under ``timeline`` (derived data)."""
        out = []
        for seg in self.segments:
            out.append({
                'start_row': timeline.row_index_at(seg.start_ns),
                'end_row': timeline.row_index_at(seg.end_ns - 1),
                'start_ns': seg.start_ns,
                'end_ns': seg.end_ns,
                'subtask_id': seg.subtask_id,
                'instruction_id': seg.instruction_id,
                'instruction': seg.instruction,
            })
        return out


# ---------------------------------------------------------------------------
# v1 -> v2 migration
# ---------------------------------------------------------------------------

def _legacy_instruction_id(path: Iterable[str] | None, instruction: str,
                           lookup: Callable[[list[str], str], str] | None) -> str:
    parts = [str(p) for p in (path or ()) if str(p).strip()]
    if lookup is not None:
        return lookup(parts, instruction)
    digest = hashlib.sha1(instruction.encode('utf-8')).hexdigest()[:8]
    return '.'.join(parts + [digest]) if parts else f'legacy.{digest}'


def migrate_legacy_annotation(
    legacy: dict[str, Any],
    *,
    row_timestamps_ns: list[int],
    alignment_revision: int,
    reference_timeline_id: str,
    task: TaskRef | None = None,
    instruction_id_for: Callable[[list[str], str], str] | None = None,
) -> tuple[AnnotationDocument, dict[str, Any]]:
    """Convert a row-based v1 annotation to a nanosecond v2 document.

    ``row_timestamps_ns[i]`` is the reference-timeline timestamp of alignment
    row ``i`` (increasing).  Raises :class:`AnnotationError` when no usable
    mapping exists: silent conversion of unknown row semantics is forbidden
    (plan P1-05).
    """
    if not isinstance(legacy, dict):
        raise AnnotationError('legacy annotation must be a dict')
    if len(row_timestamps_ns) < 1:
        raise AnnotationError('cannot migrate: empty row->timestamp mapping')
    if any(b <= a for a, b in zip(row_timestamps_ns, row_timestamps_ns[1:])):
        raise AnnotationError('row timestamps must be strictly increasing')
    n = len(row_timestamps_ns)
    if n > 1:
        step_ns = int(round(
            (row_timestamps_ns[-1] - row_timestamps_ns[0]) / (n - 1)))
    else:
        step_ns = NS_PER_MS * 33
    step_ns = max(step_ns, 1)

    def row_start(row: int) -> int:
        if not 0 <= row < n:
            raise AnnotationError(f'row {row} outside [0, {n})')
        return row_timestamps_ns[row]

    def row_end_exclusive(row: int) -> int:
        if not 0 <= row < n:
            raise AnnotationError(f'row {row} outside [0, {n})')
        return (row_timestamps_ns[row + 1] if row + 1 < n
                else row_timestamps_ns[row] + step_ns)

    report: dict[str, Any] = {
        'source': 'v1 rows',
        'alignment_revision': alignment_revision,
        'rows': n,
        'step_ns': step_ns,
        'migrated_segments': 0,
        'skipped_segments': [],
        'warnings': [],
    }
    segments: list[SegmentAnnotation] = []

    trim = legacy.get('trim')
    trim_range = None
    if trim is not None:
        try:
            if not isinstance(trim, dict):
                raise AnnotationError('trim must be an object')
            start_row = trim['start_row']
            end_row = trim['end_row']
            if type(start_row) is not int or type(end_row) is not int:
                raise AnnotationError('trim rows must be integers')
            trim_range = TimeRange(row_start(start_row), row_end_exclusive(end_row))
            report['trim'] = dict(trim_range.to_dict(), start_row=start_row,
                                  end_row=end_row, alignment_revision=alignment_revision)
        except (KeyError, TypeError, ValueError) as exc:
            report['warnings'].append(f'cannot migrate trim: {exc}')
            report['trim_unmapped'] = True

    for i, seg in enumerate(legacy.get('segments') or ()):
        tag = f'segments[{i}]'
        if not isinstance(seg, dict):
            report['skipped_segments'].append({'index': i, 'reason': 'not an object'})
            continue
        try:
            start = row_start(int(seg['start_row']))
            end = row_end_exclusive(int(seg['end_row']))
        except (KeyError, TypeError, ValueError, AnnotationError) as exc:
            report['skipped_segments'].append(
                {'index': i, 'reason': f'bad row range: {exc}'})
            continue
        instruction = seg.get('instruction')
        if not isinstance(instruction, str) or not instruction.strip():
            report['skipped_segments'].append(
                {'index': i, 'reason': 'empty instruction'})
            continue
        path = seg.get('path')
        parts = [str(p) for p in path] if isinstance(path, (list, tuple)) else []
        subtask_id = parts[-1] if parts else str(seg.get('subtask_id', ''))
        if not subtask_id:
            report['skipped_segments'].append(
                {'index': i, 'reason': 'missing path/subtask_id'})
            continue
        segments.append(SegmentAnnotation(
            start_ns=start,
            end_ns=end,
            subtask_id=subtask_id,
            instruction_id=_legacy_instruction_id(path, instruction,
                                                  instruction_id_for),
            instruction=instruction.strip(),
            corrective=bool(seg.get('corrective', False)),
            quality_flags=('migrated_from_v1',),
        ))
        report['migrated_segments'] += 1

    doc = AnnotationDocument(
        reference_timeline_id=reference_timeline_id,
        segments=tuple(segments),
        task=task,
        alignment_revision=alignment_revision,
        status=str(legacy.get('status', 'pending')),
        reviewed_by=str(legacy.get('reviewed_by', '')),
        reviewed_at=str(legacy.get('reviewed_at', '')),
        reject_reason=str(legacy.get('reject_reason', '')),
        notes=str(legacy.get('notes', '')),
        flags=tuple(legacy.get('flags') or ()),
        trim=trim_range,
        migrated_from={
            'schema_version': int(legacy.get('version', 1)),
            'alignment_revision': alignment_revision,
            'rows': n,
            'migrated_segments': report['migrated_segments'],
            'trim': report.get('trim'),
            'trim_unmapped': report.get('trim_unmapped', False),
            'warnings': report['warnings'],
        },
    )
    if doc.segments and doc.task is None:
        report['warnings'].append(
            'segments migrated but no task supplied; export will reject '
            'until a session task is recorded')
    if doc.segments:
        segproblems = doc.validate()
        if segproblems:
            report['warnings'].extend(segproblems)
    return doc, report


def ensure_monotonic_segments(segments: Iterable[SegmentAnnotation]
                              ) -> tuple[SegmentAnnotation, ...]:
    ordered = tuple(sorted(segments, key=lambda s: (s.start_ns, s.end_ns)))
    return ordered


def segment_gaps(segments: Iterable[SegmentAnnotation],
                 start_ns: int, end_ns: int) -> list[TimeRange]:
    """Uncovered ranges within ``[start_ns, end_ns)`` (diagnostics only)."""
    gaps: list[TimeRange] = []
    cursor = int(start_ns)
    for seg in sorted(segments, key=lambda s: s.start_ns):
        if seg.start_ns > cursor:
            gaps.append(TimeRange(cursor, min(seg.start_ns, end_ns)))
        cursor = max(cursor, seg.end_ns)
        if cursor >= end_ns:
            break
    if cursor < end_ns:
        gaps.append(TimeRange(cursor, end_ns))
    return [g for g in gaps if g.end_ns > g.start_ns]
