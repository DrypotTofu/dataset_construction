"""Summarize Action Command wrist rates and scheduler health for one session."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sys

import numpy as np


def read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def stats(values) -> dict[str, float]:
    values = np.asarray(values, dtype=np.float64)
    return {'median': float(np.median(values)),
            'mean': float(np.mean(values)),
            'p95': float(np.percentile(values, 95)),
            'max': float(np.max(values))}


session = Path(sys.argv[1])
report = {'session': str(session), 'wrist': {}}
wrist_rows = {}
for stream in ('wrist.arm_1', 'wrist.arm_3'):
    rows = read(session / stream / 'metadata.csv')
    wrist_rows[stream] = rows
    timestamps = np.asarray([int(row['timestamp_ns']) for row in rows], dtype=np.int64)
    intervals = np.diff(timestamps) / 1e6
    report['wrist'][stream] = {
        'frames': len(rows),
        'fps': (len(rows) - 1) * 1e9 / int(timestamps[-1] - timestamps[0]),
        'interval_ms': stats(intervals),
    }
left = {int(row['device_frame_index']): int(row['timestamp_ns'])
        for row in wrist_rows['wrist.arm_1']}
right = {int(row['device_frame_index']): int(row['timestamp_ns'])
         for row in wrist_rows['wrist.arm_3']}
common = sorted(left.keys() & right.keys())
report['wrist_same_index_left_minus_right_ms'] = stats(
    [(left[index] - right[index]) / 1e6 for index in common])
report['wrist_common_indices'] = len(common)

trigger_path = session / 'wrist.action' / 'trigger_events.csv'
if trigger_path.is_file():
    rows = read(trigger_path)
    report['trigger'] = {
        'rows': len(rows),
        'sdk_nonzero': sum(int(row['sdk_code']) != 0 for row in rows),
        'ack_count_counts': {str(value): sum(int(row['ack_count']) == value for row in rows)
                             for value in sorted({int(row['ack_count']) for row in rows})},
        'schedule_error_ms': stats([int(row['schedule_error_ns']) / 1e6 for row in rows]),
        'send_duration_ms': stats([int(row['send_duration_ns']) / 1e6 for row in rows]),
    }
    if len(rows) > 20:
        steady = rows[20:]
        report['trigger_steady_after_20'] = {
            'schedule_error_ms': stats([int(row['schedule_error_ns']) / 1e6 for row in steady]),
            'send_duration_ms': stats([int(row['send_duration_ns']) / 1e6 for row in steady]),
        }
print(json.dumps(report, ensure_ascii=False, indent=2))
