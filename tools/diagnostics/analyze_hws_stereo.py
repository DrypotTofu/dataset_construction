"""Check HWS stereo frame-index parity and same-index device timestamp offset."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sys

import numpy as np


def read(path: Path) -> dict[int, tuple[int, int]]:
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return {
            int(row['device_frame_index']): (
                int(row['device_timestamp_100ns']) * 100,
                int(row['pc_arrival_ns']))
            for row in csv.DictReader(handle)
        }


for arg in sys.argv[1:]:
    session = Path(arg)
    left = read(session / 'endoscope.left' / 'metadata.csv')
    right = read(session / 'endoscope.right' / 'metadata.csv')
    common = sorted(left.keys() & right.keys())
    device_delta = np.asarray(
        [(left[index][0] - right[index][0]) / 1e6 for index in common])
    arrival_delta = np.asarray(
        [(left[index][1] - right[index][1]) / 1e6 for index in common])
    left_times = np.asarray(sorted(value[0] for value in left.values()),
                            dtype=np.int64)
    right_times = np.asarray(sorted(value[0] for value in right.values()),
                             dtype=np.int64)
    positions = np.searchsorted(right_times, left_times)
    previous = np.clip(positions - 1, 0, len(right_times) - 1)
    following = np.clip(positions, 0, len(right_times) - 1)
    use_previous = (np.abs(right_times[previous] - left_times)
                    <= np.abs(right_times[following] - left_times))
    nearest = np.where(use_previous, right_times[previous], right_times[following])
    nearest_delta = (nearest - left_times).astype(np.float64) / 1e6
    report = {
        'session': str(session),
        'left_frames': len(left), 'right_frames': len(right),
        'common_device_frame_indices': len(common),
        'left_parity_counts': {
            str(parity): sum(index % 2 == parity for index in left)
            for parity in (0, 1)},
        'right_parity_counts': {
            str(parity): sum(index % 2 == parity for index in right)
            for parity in (0, 1)},
        'same_index_device_delta_ms': {
            'median': float(np.median(device_delta)),
            'mean': float(np.mean(device_delta)),
            'p95_abs': float(np.percentile(np.abs(device_delta), 95)),
            'max_abs': float(np.max(np.abs(device_delta))),
        },
        'same_index_arrival_delta_ms': {
            'median': float(np.median(arrival_delta)),
            'mean': float(np.mean(arrival_delta)),
            'p95_abs': float(np.percentile(np.abs(arrival_delta), 95)),
            'max_abs': float(np.max(np.abs(arrival_delta))),
        },
        'nearest_device_right_minus_left_ms': {
            'median': float(np.median(nearest_delta)),
            'mean': float(np.mean(nearest_delta)),
            'median_abs': float(np.median(np.abs(nearest_delta))),
            'p95_abs': float(np.percentile(np.abs(nearest_delta), 95)),
            'max_abs': float(np.max(np.abs(nearest_delta))),
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
