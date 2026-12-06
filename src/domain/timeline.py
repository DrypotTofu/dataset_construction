"""Reference timeline and alignment samples (execution plan sections 5.2, 5.3).

Time is represented as **integer nanoseconds** everywhere.  Floats are only
accepted at the API boundary and converted explicitly; comparisons and interval
arithmetic never run on floats.

The timestamp relation is fixed::

    t_auto(s, i)  = a_s * t_device(s, i) + b_s      (automatic clock fit)
    t_final(s, i) = t_auto(s, i) + delta_s         (manual stream/group offset)

``t_device`` is never rewritten.  A ``TimelineSample`` stores all four values so
any revision can be audited later.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Sequence

NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000
NS_PER_US = 1_000
MIN_TIMESTAMP_NS = -(1 << 63)
MAX_TIMESTAMP_NS = (1 << 63) - 1


class TimelineError(ValueError):
    """Invalid timeline / time range."""


def ms_to_ns(value: int | float | str) -> int:
    """Convert milliseconds to integer nanoseconds (half-up rounding)."""
    try:
        nanos = Decimal(str(value)).scaleb(6)
        if not nanos.is_finite():
            raise ValueError('non-finite milliseconds')
        return int(nanos.to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise TimelineError(f'invalid millisecond value: {value!r}') from exc


def ns_to_ms(value: int) -> float:
    """Convert integer nanoseconds to milliseconds (lossy display value)."""
    return int(value) / NS_PER_MS


def s_to_ns(value: float) -> int:
    return int(round(float(value) * NS_PER_S))


def ns_to_s(value: int) -> float:
    return int(value) / NS_PER_S


def coerce_ns(value: float | int, *, unit: str = 'ns') -> int:
    """Coerce a numeric value in ``unit`` (``ns``/``us``/``ms``/``s``) to ns."""
    factors = {'ns': 1, 'us': NS_PER_US, 'ms': NS_PER_MS, 's': NS_PER_S}
    if unit not in factors:
        raise TimelineError(f'unknown time unit {unit!r}')
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TimelineError(f'time value must be numeric, got {type(value)!r}')
    scaled = value * factors[unit]
    if isinstance(scaled, int):
        return scaled
    if not math.isfinite(scaled):
        raise TimelineError(f'time value must be finite, got {value!r}')
    return round(scaled)


def parse_ns(raw: object) -> int:
    """Parse a timestamp without float precision loss.

    CSV fields are strings like ``1700000001004999936``; converting them via
    ``int(float(...))`` rounds to ~256 ns buckets at 2023 epoch magnitudes and
    destroys alignment accuracy.  Integer text is parsed directly.
    """
    if isinstance(raw, bool):
        raise TimelineError('boolean is not a timestamp')
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return coerce_ns(raw)
    text = str(raw).strip()
    try:
        return int(text)
    except ValueError:
        try:
            return coerce_ns(float(text))
        except ValueError as exc:
            raise TimelineError(f'invalid timestamp {raw!r}') from exc


@dataclass(frozen=True, order=True)
class TimeRange:
    """Left-closed, right-open interval ``[start_ns, end_ns)``."""

    start_ns: int
    end_ns: int

    def __post_init__(self) -> None:
        if not isinstance(self.start_ns, int) or not isinstance(self.end_ns, int):
            raise TimelineError('TimeRange bounds must be integer nanoseconds')
        if self.end_ns <= self.start_ns:
            raise TimelineError(
                f'empty/inverted range [{self.start_ns}, {self.end_ns})')

    @property
    def duration_ns(self) -> int:
        return self.end_ns - self.start_ns

    @property
    def duration_s(self) -> float:
        return ns_to_s(self.duration_ns)

    def contains(self, ts_ns: int) -> bool:
        return self.start_ns <= int(ts_ns) < self.end_ns

    def overlaps(self, other: 'TimeRange') -> bool:
        return self.start_ns < other.end_ns and other.start_ns < self.end_ns

    def intersection(self, other: 'TimeRange') -> 'TimeRange | None':
        start = max(self.start_ns, other.start_ns)
        end = min(self.end_ns, other.end_ns)
        return TimeRange(start, end) if start < end else None

    def to_dict(self) -> dict[str, int]:
        return {'start_ns': self.start_ns, 'end_ns': self.end_ns}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'TimeRange':
        return cls(int(data['start_ns']), int(data['end_ns']))


@dataclass(frozen=True)
class TimelineSample:
    """One (grid row, stream) alignment sample."""

    timeline_timestamp_ns: int
    stream_id: str
    source_sample_id: str
    source_timestamp_ns: int
    auto_timestamp_ns: int
    manual_offset_ns: int = 0
    aligned_timestamp_ns: int | None = None
    alignment_error_ms: float = 0.0
    interpolation_method: str = 'nearest'
    valid: bool = True
    quality_flags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ('timeline_timestamp_ns', 'source_timestamp_ns',
                     'auto_timestamp_ns', 'manual_offset_ns'):
            value = getattr(self, name)
            if not isinstance(value, int):
                raise TimelineError(f'{name} must be integer nanoseconds')
        if not self.stream_id:
            raise TimelineError('stream_id must be non-empty')
        expected = self.auto_timestamp_ns + self.manual_offset_ns
        if self.aligned_timestamp_ns is None:
            object.__setattr__(self, 'aligned_timestamp_ns', expected)
        elif self.aligned_timestamp_ns != expected:
            raise TimelineError(
                f'{self.stream_id}: aligned_timestamp_ns '
                f'{self.aligned_timestamp_ns} != auto+manual ({expected})')
        if not 0 <= self.alignment_error_ms < float('inf'):
            raise TimelineError('alignment_error_ms must be finite and >= 0')
        if not isinstance(self.quality_flags, tuple):
            object.__setattr__(self, 'quality_flags',
                               tuple(str(f) for f in self.quality_flags))

    def to_dict(self) -> dict[str, Any]:
        return {
            'timeline_timestamp_ns': self.timeline_timestamp_ns,
            'stream_id': self.stream_id,
            'source_sample_id': self.source_sample_id,
            'source_timestamp_ns': self.source_timestamp_ns,
            'auto_timestamp_ns': self.auto_timestamp_ns,
            'manual_offset_ns': self.manual_offset_ns,
            'aligned_timestamp_ns': self.aligned_timestamp_ns,
            'alignment_error_ms': round(float(self.alignment_error_ms), 6),
            'interpolation_method': self.interpolation_method,
            'valid': bool(self.valid),
            'quality_flags': list(self.quality_flags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'TimelineSample':
        flags = data.get('quality_flags') or ()
        if isinstance(flags, str):
            flags = tuple(part for part in flags.split(';') if part)
        valid = data.get('valid', True)
        if isinstance(valid, str):
            valid = valid.strip().lower() in ('true', '1', 'yes')
        return cls(
            timeline_timestamp_ns=int(data['timeline_timestamp_ns']),
            stream_id=str(data['stream_id']),
            source_sample_id=str(data['source_sample_id']),
            source_timestamp_ns=int(data['source_timestamp_ns']),
            auto_timestamp_ns=int(data['auto_timestamp_ns']),
            manual_offset_ns=int(data.get('manual_offset_ns', 0)),
            aligned_timestamp_ns=(None if data.get('aligned_timestamp_ns') is None
                                  else int(data['aligned_timestamp_ns'])),
            alignment_error_ms=float(data.get('alignment_error_ms', 0.0)),
            interpolation_method=str(data.get('interpolation_method', 'nearest')),
            valid=bool(valid),
            quality_flags=tuple(flags),
        )


@dataclass
class Timeline:
    """A reference timeline revision.

    ``samples`` is the long-format alignment table: one sample per
    (grid row, stream).  Grid rows are the distinct ``timeline_timestamp_ns``
    values; helper methods expose them in order.
    """

    reference_timeline_id: str
    alignment_revision: int
    samples: tuple[TimelineSample, ...]
    grid_size: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.reference_timeline_id:
            raise TimelineError('reference_timeline_id must be non-empty')
        if not isinstance(self.alignment_revision, int) or self.alignment_revision < 0:
            raise TimelineError('alignment_revision must be a non-negative int')
        if not isinstance(self.samples, tuple):
            self.samples = tuple(self.samples)
        if not self.samples:
            raise TimelineError('timeline has no samples')
        # grid timestamps must be non-decreasing
        last = self.samples[0].timeline_timestamp_ns
        for sample in self.samples:
            if sample.timeline_timestamp_ns < last:
                raise TimelineError('timeline samples are not ordered by timestamp')
            last = sample.timeline_timestamp_ns

    @property
    def grid_timestamps_ns(self) -> tuple[int, ...]:
        seen: list[int] = []
        for sample in self.samples:
            if not seen or sample.timeline_timestamp_ns != seen[-1]:
                seen.append(sample.timeline_timestamp_ns)
        return tuple(seen)

    @property
    def row_count(self) -> int:
        return self.grid_size if self.grid_size is not None else len(self.grid_timestamps_ns)

    @property
    def start_ns(self) -> int:
        return self.samples[0].timeline_timestamp_ns

    @property
    def end_ns(self) -> int:
        return self.samples[-1].timeline_timestamp_ns

    def streams(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(s.stream_id for s in self.samples))

    def samples_for(self, stream_id: str) -> tuple[TimelineSample, ...]:
        return tuple(s for s in self.samples if s.stream_id == stream_id)

    def grid(self) -> dict[int, dict[str, TimelineSample]]:
        """Map grid timestamp -> stream id -> sample (diagnostics helper)."""
        out: dict[int, dict[str, TimelineSample]] = {}
        for sample in self.samples:
            out.setdefault(sample.timeline_timestamp_ns, {})[sample.stream_id] = sample
        return out

    def time_range(self) -> TimeRange:
        """Half-open span covering every grid row.

        The last grid timestamp itself is a sample instant, so the range uses
        the median grid step after the last row when available.
        """
        grid = self.grid_timestamps_ns
        return TimeRange(grid[0], grid[-1] + _median_step(grid))

    def row_index_at(self, ts_ns: int) -> int:
        """Nearest grid row index for ``ts_ns`` (bisect, integer only)."""
        import bisect
        grid = self.grid_timestamps_ns
        j = bisect.bisect_left(grid, int(ts_ns))
        if j <= 0:
            return 0
        if j >= len(grid):
            return len(grid) - 1
        return j if abs(grid[j] - ts_ns) < abs(grid[j - 1] - ts_ns) else j - 1

    def to_rows(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.samples]

    @classmethod
    def from_rows(cls, rows: Iterable[dict[str, Any]], *,
                  reference_timeline_id: str, alignment_revision: int,
                  grid_size: int | None = None,
                  metadata: dict[str, Any] | None = None) -> 'Timeline':
        samples = tuple(TimelineSample.from_dict(r) for r in rows)
        return cls(reference_timeline_id=reference_timeline_id,
                   alignment_revision=alignment_revision,
                   samples=samples, grid_size=grid_size,
                   metadata=dict(metadata or {}))

    def to_dict(self) -> dict[str, Any]:
        return {
            'reference_timeline_id': self.reference_timeline_id,
            'alignment_revision': self.alignment_revision,
            'grid_size': self.row_count,
            'metadata': self.metadata,
            'samples': self.to_rows(),
        }

    def validate(self) -> list[str]:
        """Return contract violations (empty list = valid)."""
        problems: list[str] = []
        grid = self.grid_timestamps_ns
        if len(grid) != self.row_count:
            problems.append(
                f'grid_size {self.row_count} != distinct timestamps {len(grid)}')
        seen = set()
        for sample in self.samples:
            key = (sample.timeline_timestamp_ns, sample.stream_id)
            if key in seen:
                problems.append(f'{sample.stream_id}@{sample.timeline_timestamp_ns}: duplicate sample')
            seen.add(key)
            if not sample.valid and not sample.quality_flags:
                problems.append(
                    f'{sample.stream_id}@{sample.timeline_timestamp_ns}: '
                    'invalid sample without a quality flag')
        return problems


def sequence_midpoint(a: int, b: int) -> int:
    """Integer midpoint without float precision loss."""
    return int(a) + (int(b) - int(a)) // 2


def _median_step(grid: Sequence[int]) -> int:
    steps = sorted(b - a for a, b in zip(grid, grid[1:]))
    count = len(steps)
    if not count:
        return 1
    return max(1, (steps[(count - 1) // 2] + steps[count // 2]) // 2)


def ranges_from_flags(samples: Sequence[TimelineSample],
                      flag: str) -> list[TimeRange]:
    """Merge consecutive grid rows carrying ``flag`` into time ranges.

    A timeline contains one sample per (grid row, stream); the flags of a row
    are the union over its streams.  Each returned range ends at the next grid
    timestamp (left-closed / right-open convention); for the final row the
    median grid step is used.
    """
    by_ts: dict[int, bool] = {}
    for sample in samples:
        hit = flag in sample.quality_flags
        by_ts[sample.timeline_timestamp_ns] = by_ts.get(
            sample.timeline_timestamp_ns, False) or hit
    if not by_ts:
        return []
    grid = sorted(by_ts)
    step = _median_step(grid)
    out: list[TimeRange] = []
    start: int | None = None
    for i, ts in enumerate(grid):
        end = grid[i + 1] if i + 1 < len(grid) else ts + step
        if by_ts[ts]:
            if start is None:
                start = ts
            if i + 1 == len(grid) or not by_ts[grid[i + 1]]:
                out.append(TimeRange(start, end))
                start = None
    return out
