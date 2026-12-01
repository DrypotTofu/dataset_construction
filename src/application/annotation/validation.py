"""Annotation validation against a timeline and the controlled vocabulary."""
from __future__ import annotations

from dataclasses import dataclass

from domain.vocabulary import Vocabulary
from domain.annotations import (
    AnnotationDocument,
    SegmentAnnotation,
    segment_gaps,
)
from domain.timeline import Timeline, TimeRange


@dataclass
class ValidationResult:
    problems: list[str]
    warnings: list[str]
    gaps: list[TimeRange]

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict:
        return {'ok': self.ok, 'problems': self.problems,
                'warnings': self.warnings,
                'gaps': [{'start_ns': g.start_ns, 'end_ns': g.end_ns}
                         for g in self.gaps]}


def validate_document(doc: AnnotationDocument, *,
                      timeline: Timeline | None = None,
                      vocabulary: Vocabulary | None = None,
                      require_task: bool = False,
                      strict_instruction_text: bool = False,
                      require_full_coverage: bool = False,
                      minimum_duration_ns: int = 0) -> ValidationResult:
    problems: list[str] = []
    warnings: list[str] = []
    problems.extend(doc.validate(timeline=timeline,
                                 minimum_duration_ns=minimum_duration_ns))
    if require_task and doc.task is None:
        problems.append('session task is required')

    if doc.vocabulary_lock:
        strict_instruction_text = True
        if (vocabulary is None or vocabulary.schema_version != 2
                or vocabulary.lock() != doc.vocabulary_lock):
            problems.append('vocabulary_lock: locked finalized vocabulary version/hash does not match')

    if vocabulary is not None:
        task_id = doc.task.task_id if doc.task else None
        if task_id and vocabulary.task(task_id) is None:
            problems.append(
                f'task_id {task_id!r} is not in the controlled vocabulary '
                f'(known: {vocabulary.task_ids()})')
        elif doc.task:
            expected = vocabulary.resolve_instruction([task_id], doc.task.instruction_id)
            if expected is None:
                problems.append(f'task instruction_id {doc.task.instruction_id!r} does not resolve')
            elif strict_instruction_text and expected != doc.task.instruction:
                problems.append('task instruction snapshot differs from vocabulary template')
        for i, seg in enumerate(doc.segments):
            path = [task_id, seg.subtask_id] if task_id else [seg.subtask_id]
            if not vocabulary.is_valid_path(path):
                problems.append(
                    f'segments[{i}]: path {path!r} is not in the vocabulary')
                continue
            expected = vocabulary.resolve_instruction(path, seg.instruction_id)
            if expected is None:
                problems.append(
                    f'segments[{i}]: instruction_id {seg.instruction_id!r} '
                    f'does not resolve under {path!r}')
            elif strict_instruction_text and expected != seg.instruction:
                problems.append(
                    f'segments[{i}]: instruction snapshot differs from '
                    f'vocabulary template')

    gaps: list[TimeRange] = []
    if require_full_coverage:
        if timeline is None and doc.trim is None:
            problems.append('a timeline or explicit trim is required to verify full coverage')
        else:
            bounds = timeline.time_range() if timeline is not None else doc.trim
            gaps = [gap for part in doc.retained_ranges(bounds)
                    for gap in segment_gaps(doc.segments, part.start_ns, part.end_ns)]
            problems.extend(
                f'gap [{g.start_ns}, {g.end_ns}) is not annotated' for g in gaps)
    elif timeline is not None and doc.segments:
        lo = min(seg.start_ns for seg in doc.segments)
        hi = max(seg.end_ns for seg in doc.segments)
        gaps = segment_gaps(doc.segments, lo, hi)
        if gaps:
            warnings.append(
                f'{len(gaps)} uncovered interval(s) between first and last '
                'segment')
    return ValidationResult(problems=problems, warnings=warnings, gaps=gaps)


def segments_overlap(segments: list[SegmentAnnotation]) -> list[tuple[int, int]]:
    """Index pairs of overlapping segments."""
    out = []
    ordered = sorted(enumerate(segments), key=lambda item: item[1].start_ns)
    active: list[tuple[int, SegmentAnnotation]] = []
    for index, segment in ordered:
        active = [(i, other) for i, other in active if segment.start_ns < other.end_ns]
        out.extend((i, index) for i, _ in active)
        active.append((index, segment))
    return out


def validate_segment_menu(doc: AnnotationDocument,
                          vocabulary: Vocabulary) -> list[str]:
    """Lightweight UI-side validation (paths + instruction resolution)."""
    problems: list[str] = []
    task_id = doc.task.task_id if doc.task else None
    for i, seg in enumerate(doc.segments):
        path = [task_id, seg.subtask_id] if task_id else [seg.subtask_id]
        if not vocabulary.is_valid_path(path):
            problems.append(f'segments[{i}]: unknown path {path!r}')
        elif vocabulary.resolve_instruction(path, seg.instruction_id) is None:
            problems.append(
                f'segments[{i}]: unknown instruction {seg.instruction_id!r}')
    return problems
