"""Read and audit recorded streams without decoding camera images."""
from __future__ import annotations

import csv
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from domain.acquisition_audit import StreamAuditSeries, audit_middle_window
from infrastructure.persistence.atomic_io import atomic_write_json
from infrastructure.persistence.session_reader import camera_bindings


def _integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError('expected an integer timestamp or offset')
    return int(value)


def _marker(value: Any) -> int | None:
    try:
        return _integer(value)
    except ValueError:
        return None


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _camera_series(directory: Path, binding: dict, source: dict, metadata: dict) -> StreamAuditSeries:
    fps_values = [entry.get(key) for key in ('target_fps', 'trigger_fps', 'fps')
                  for entry in (binding, source)]
    fps_values.extend([(metadata.get('capture_processing') or {}).get('alignment_fps'), 30.0])
    fps = next(float(value) for value in fps_values if _finite(value) and float(value) > 0)
    period = max(1, round(1e9 / fps))
    timestamps, missing = [], []
    invalid = 0
    try:
        handle = (directory / 'metadata.csv').open(encoding='utf-8-sig', newline='')
    except FileNotFoundError:
        return StreamAuditSeries(directory.name, 'camera', (), period)
    with handle, os.scandir(directory) as entries:
        sizes = {}
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    sizes[entry.name] = entry.stat(follow_symlinks=False).st_size
            except FileNotFoundError:
                continue
        for row in csv.DictReader(handle):
            try:
                arrival = row.get('pc_arrival_ns')
                timestamp = (_integer(arrival) + _integer(row.get('clock_offset_ns') or
                                                          metadata.get('clock_offset_ns') or 0)
                             if arrival not in (None, '') else _integer(row.get('timestamp_ns')))
            except ValueError:
                invalid += 1
                continue
            timestamps.append(timestamp)
            filename = row.get('filename') or ''
            if not sizes.get(filename):
                missing.append((timestamp, filename or '（空文件名）'))
    return StreamAuditSeries(directory.name, 'camera', tuple(timestamps), period, invalid, tuple(missing))


_ROBOT_CORE = re.compile(r'(?:pos|position|scope_position)_[xyz]|(?:quat|orientation)_[wxyz]|joint_\d+')


def _robot_series(path: Path) -> StreamAuditSeries:
    timestamps, invalid_values = [], []
    invalid = 0
    with path.open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        columns = [name for name in reader.fieldnames or () if _ROBOT_CORE.fullmatch(name)]
        for row in reader:
            try:
                timestamp = _integer(row.get('timestamp_ns_pc') or row.get('timestamp_ns'))
            except ValueError:
                invalid += 1
                continue
            timestamps.append(timestamp)
            if any(not _finite(row.get(column)) for column in columns):
                invalid_values.append(timestamp)
    return StreamAuditSeries(path.parent.name, 'robot', tuple(timestamps), invalid_timestamp_count=invalid,
                             invalid_value_timestamps_ns=tuple(invalid_values))


def audit_session_capture(session_dir: Path, *, write: bool = True,
                          middle_ratio: float = 0.95) -> dict[str, Any]:
    session_dir = Path(session_dir).resolve(strict=True)
    path = session_dir / 'session.json'
    try:
        metadata = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError(f'Expected a JSON object in {path}')
    sources = [source for source in metadata.get('sources') or ()
               if isinstance(source, dict) and source.get('enabled') is not False]
    by_name = {source[key]: source for source in sources for key in ('name', 'stream_id')
               if isinstance(source.get(key), str) and source[key]}
    cameras = camera_bindings(metadata) or {
        directory.name: {} for directory in sorted(session_dir.iterdir())
        if directory.is_dir() and (directory / 'metadata.csv').is_file()
    }
    streams = [_camera_series(session_dir / name, binding,
                              by_name.get(name) or by_name.get(binding.get('source_group'), {}), metadata)
               for name, binding in cameras.items()]
    robot_dir = session_dir / 'robot_pose'
    robot_paths = sorted(robot_dir.glob('robot_pose_arm*/twincat_poses.csv'))
    if not robot_paths and (robot_dir / 'twincat_poses.csv').is_file():
        robot_paths = [robot_dir / 'twincat_poses.csv']
    streams.extend(_robot_series(csv_path) for csv_path in robot_paths)
    if not robot_paths and any(
        'ams_net_id' in source or any('twincat' in str(source.get(key, '')).lower() or
                                    str(source.get(key, '')).lower().startswith('robot')
                                    for key in ('name', 'type', 'source_type', 'kind', 'stream_id'))
        for source in sources
    ):
        streams.append(StreamAuditSeries('robot.state', 'robot', ()))
    capture_error = metadata.get('capture_error')
    if not capture_error and (failed := metadata.get('worker_exit_codes')):
        failures = [f'{name}={code}' for name, code in failed.items() if code not in (None, 0)]
        if failures:
            capture_error = '数据源退出码：' + '、'.join(failures)
    audit = audit_middle_window(
        streams, _marker(metadata.get('recording_started_at_ns')),
        _marker(metadata.get('recording_stopped_at_ns')), middle_ratio,
        str(capture_error) if capture_error else None,
    )
    audit['checked_at'] = datetime.now(timezone.utc).isoformat()
    if write:
        metadata['capture_audit'] = audit
        atomic_write_json(path, metadata)
    return audit


def format_audit_summary(audit: dict[str, Any]) -> str:
    outcome = '通过' if audit['ok'] else '未通过'
    ratio = audit['window']['middle_ratio']
    lines = [f"中段 {ratio:.0%} 完整度审查{outcome}：{audit['error_count']} 项错误，"
             f"{audit['warning_count']} 项警告。"]
    lines.extend(f"[{issue['error_code']}] {issue['title']} · {issue['detail']}"
                 for issue in audit['issues'])
    return '\n'.join(lines)
