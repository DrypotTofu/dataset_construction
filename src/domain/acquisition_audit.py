"""Audit acquisition timestamps without accessing devices or storage."""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from operator import index
from statistics import median
from typing import Any

import numpy as np

from .diagnostics import make_diagnostic


@dataclass(frozen=True)
class StreamAuditSeries:
    stream_id: str
    kind: str
    timestamps_ns: tuple[int, ...] | np.ndarray
    expected_period_ns: int | None = None
    invalid_timestamp_count: int = 0
    missing_files: tuple[tuple[int, str], ...] = ()
    invalid_value_timestamps_ns: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, 'timestamps_ns', tuple(self.timestamps_ns))


def _timestamps(stream: StreamAuditSeries) -> tuple[list[int], int, int]:
    timestamps = []
    invalid = stream.invalid_timestamp_count
    reversed_count = 0
    for value in stream.timestamps_ns:
        try:
            timestamp = index(value) if not isinstance(value, (bool, np.bool_)) else -1
        except TypeError:
            timestamp = -1
        if timestamp < 0:
            invalid += 1
            continue
        reversed_count += bool(timestamps and timestamp < timestamps[-1])
        timestamps.append(timestamp)
    return sorted(timestamps), invalid, reversed_count


def _median_timestamp(values: list[int]) -> int:
    values = sorted(values)
    return (values[(len(values) - 1) // 2] + values[len(values) // 2]) // 2


def _gap_issue(code: str, gaps: list[tuple[int, int, str]], stream: str,
               threshold_ns: float, *, drops: int = 0, invalid: int = 0) -> dict[str, Any]:
    longest = max(end - start for start, end, _ in gaps) / 1e6
    total = sum(end - start for start, end, _ in gaps) / 1e6
    detail = f'{stream}：{len(gaps)} 处异常，累计缺口间隔 {total:.3f} ms，最大间隔 {longest:.3f} ms。'
    if drops:
        detail += f'估算丢帧 {drops} 帧。'
    if invalid:
        detail += f'核心数值为空或非有限的样本 {invalid} 个。'
    return make_diagnostic(
        code, stream=stream, detail=detail, count=len(gaps),
        start_ns=min(start for start, _, _ in gaps), end_ns=max(end for _, end, _ in gaps),
        actual_text=f'最大间隔 {longest:.3f} ms', threshold_text=f'{threshold_ns / 1e6:.3f} ms',
        samples=({'start_ns': start, 'end_ns': end, 'label': label}
                 for start, end, label in sorted(gaps, key=lambda gap: gap[1] - gap[0], reverse=True)),
    )


def _invalid_value_runs(timestamps: list[int], invalid: set[int],
                        threshold: float) -> Iterator[tuple[int, int, str]]:
    start = end = None
    unmatched = invalid.copy()
    for timestamp in timestamps:
        if timestamp in invalid:
            unmatched.discard(timestamp)
            if start is None:
                start = timestamp
            elif end is not None and timestamp - end > threshold:
                yield start, end, '连续核心数值为空或非有限'
                start = timestamp
            end = timestamp
        elif start is not None and end is not None:
            yield start, end, '核心数值为空或非有限'
            start = end = None
    if start is not None and end is not None:
        yield start, end, '核心数值为空或非有限'
    for timestamp in sorted(unmatched):
        yield timestamp, timestamp, '核心数值为空或非有限'


def _audit_stream(stream: StreamAuditSeries, timestamps: list[int], core_start: int,
                  core_end: int, robot_min_gap_ns: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    stream_id = stream.stream_id
    issues = []
    intervals = [end - start for start, end in zip(timestamps, timestamps[1:]) if end > start]
    median_dt = median(intervals) if intervals else None
    camera = stream.kind == 'camera'
    period = ((stream.expected_period_ns or median_dt or 33_333_333) if camera else
              (median_dt or stream.expected_period_ns or 1_000_000))
    error_gap = round(2.8 * period) if camera else max(5 * period, robot_min_gap_ns)
    warn_gap = round(1.8 * period)
    gaps, drops, missing = [], [], []
    max_gap = 0
    if not timestamps:
        issues.append(make_diagnostic('acq_stream_empty', stream=stream_id))
    else:
        first, last = timestamps[0], timestamps[-1]
        leading = max(0, min(first, core_end) - core_start)
        trailing = max(0, core_end - max(last, core_start))
        edges = []
        if first > core_end or first > core_start + error_gap:
            edges.append({'start_ns': core_start, 'end_ns': min(first, core_end), 'label': '开始缺失'})
        if last < core_start or last < core_end - error_gap:
            edges.append({'start_ns': max(last, core_start), 'end_ns': core_end, 'label': '结束缺失'})
        if edges:
            issues.append(make_diagnostic(
                'acq_middle_coverage_gap', stream=stream_id, count=len(edges), samples=edges,
                start_ns=edges[0]['start_ns'], end_ns=edges[-1]['end_ns'],
                detail=f'{stream_id}：核心区间开始缺失 {leading / 1e6:.3f} ms，'
                       f'结束缺失 {trailing / 1e6:.3f} ms。'))
        estimated_drops = 0
        for start, end in zip(timestamps, timestamps[1:]):
            if start >= core_end or end <= core_start:
                continue
            clipped_start = max(start, core_start)
            clipped_end = min(end, core_end)
            dt = clipped_end - clipped_start
            max_gap = max(max_gap, dt)
            if camera and dt >= error_gap:
                gaps.append((clipped_start, clipped_end, f'间隔 {dt / 1e6:.3f} ms'))
                estimated_drops += max(2, round(dt / period) - 1)
            elif camera and dt >= warn_gap:
                drops.append((clipped_start, clipped_end, f'间隔 {dt / 1e6:.3f} ms'))
            elif not camera and dt > error_gap:
                gaps.append((clipped_start, clipped_end, f'间隔 {dt / 1e6:.3f} ms'))
        invalid_values = set() if camera else {timestamp for timestamp in stream.invalid_value_timestamps_ns
                                                if core_start <= timestamp <= core_end}
        if invalid_values:
            gaps.extend(_invalid_value_runs(timestamps, invalid_values, error_gap))
        if gaps:
            code = 'acq_middle_gap_camera' if camera else 'acq_middle_gap_robot'
            issues.append(_gap_issue(code, gaps, stream_id, error_gap,
                                     drops=estimated_drops, invalid=len(invalid_values)))
        if drops:
            issues.append(_gap_issue('acq_middle_single_drop', drops, stream_id, warn_gap, drops=len(drops)))
        if camera:
            missing = [(timestamp, filename) for timestamp, filename in stream.missing_files
                       if core_start <= timestamp <= core_end]
            if missing:
                issues.append(make_diagnostic(
                    'acq_middle_missing_files', stream=stream_id, count=len(missing),
                    detail=f'{stream_id}：{len(missing)} 个图像文件缺失或为空，例如 {missing[0][1]}。',
                    samples=({'start_ns': timestamp, 'label': filename} for timestamp, filename in missing)))
    return {
        'kind': stream.kind, 'samples': len(timestamps),
        'core_samples': sum(core_start <= timestamp <= core_end for timestamp in timestamps),
        'expected_fps': 1e9 / stream.expected_period_ns if stream.expected_period_ns else None,
        'observed_fps': 1e9 / median_dt if median_dt else None,
        'max_gap_ms': max_gap / 1e6, 'error_gaps': len(gaps), 'single_drops': len(drops),
        'missing_files': len(missing), 'ok': not any(issue['status'] == 'fail' for issue in issues),
    }, issues


def audit_middle_window(
    streams: Sequence[StreamAuditSeries], recording_start_ns: int | None = None,
    recording_end_ns: int | None = None, middle_ratio: float = 0.95,
    capture_error: str | None = None, short_session_ns: int = 2_000_000_000,
    robot_min_gap_ns: int = 50_000_000,
) -> dict[str, Any]:
    if not 0 < middle_ratio <= 1:
        raise ValueError('middle_ratio must be in (0, 1]')
    prepared = [(stream, *_timestamps(stream)) for stream in streams]
    firsts = [timestamps[0] for _, timestamps, _, _ in prepared if timestamps]
    lasts = [timestamps[-1] for _, timestamps, _, _ in prepared if timestamps]
    issues = []
    total_start = total_end = 0
    if firsts:
        total_start, total_end = _median_timestamp(firsts), _median_timestamp(lasts)
        if (recording_start_ns is not None and recording_end_ns is not None
                and recording_start_ns < recording_end_ns):
            start, end = max(recording_start_ns, min(firsts)), min(recording_end_ns, max(lasts))
            if start < end:
                total_start, total_end = start, end
    elif not streams:
        issues.append(make_diagnostic('acq_stream_empty', detail='未找到任何录制数据流。'))
    duration = max(0, total_end - total_start)
    margin = round(duration * (1 - middle_ratio) / 2)
    core_start, core_end = total_start + margin, total_end - margin
    if firsts and duration < short_session_ns:
        issues.append(make_diagnostic('acq_short_session', detail=f'录制时长 {duration / 1e9:.3f} 秒。'))
    if capture_error:
        issues.append(make_diagnostic('acq_source_failed', detail=capture_error))
    summaries = {}
    for stream, timestamps, invalid, reversed_count in prepared:
        stream_id = stream.stream_id
        if invalid or reversed_count:
            issues.append(make_diagnostic(
                'acq_invalid_timestamps', stream=stream_id, count=invalid + reversed_count,
                detail=f'{stream_id}：无效时间戳 {invalid} 个，相邻逆序 {reversed_count} 次。'))
        summaries[stream_id], stream_issues = _audit_stream(stream, timestamps, core_start, core_end,
                                                            robot_min_gap_ns)
        issues.extend(stream_issues)
    errors = sum(issue['status'] == 'fail' for issue in issues)
    return {
        'schema_version': 1, 'ok': errors == 0, 'error_count': errors,
        'warning_count': sum(issue['status'] == 'warn' for issue in issues),
        'window': {'middle_ratio': middle_ratio, 'total_start_ns': str(total_start),
                   'total_end_ns': str(total_end), 'core_start_ns': str(core_start),
                   'core_end_ns': str(core_end), 'duration_s': duration / 1e9},
        'streams': summaries, 'issues': issues,
    }
