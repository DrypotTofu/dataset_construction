"""Sweep a shared HWS device-time decimation grid against raw 60 Hz timestamps."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[2]
INTERVAL = 33_333_333
raw = np.load(ROOT / 'var' / 'hws_compare' / 'raw_dual_60fps.npz')
left = raw['device_0']
right = raw['device_1']
left = left[left >= left[0] + 1_000_000_000]
right = right[right >= right[0] + 1_000_000_000]


def decimate(times: np.ndarray, phase: int) -> np.ndarray:
    grid = np.floor_divide(times - phase + INTERVAL // 2, INTERVAL)
    return times[np.r_[True, np.diff(grid) > 0]]


def nearest_errors(source: np.ndarray, target: np.ndarray) -> np.ndarray:
    positions = np.searchsorted(target, source)
    previous = np.clip(positions - 1, 0, len(target) - 1)
    following = np.clip(positions, 0, len(target) - 1)
    return np.minimum(np.abs(target[previous] - source),
                      np.abs(target[following] - source)) / 1e6


results = []
for phase in range(0, INTERVAL, 100_000):
    selected_left = decimate(left, phase)
    selected_right = decimate(right, phase)
    errors = np.r_[nearest_errors(selected_left, selected_right),
                   nearest_errors(selected_right, selected_left)]
    results.append({
        'phase_ns': phase,
        'left_frames': len(selected_left),
        'right_frames': len(selected_right),
        'median_abs_ms': float(np.median(errors)),
        'p95_abs_ms': float(np.percentile(errors, 95)),
        'p99_abs_ms': float(np.percentile(errors, 99)),
        'max_abs_ms': float(np.max(errors)),
    })
results.sort(key=lambda row: (row['p95_abs_ms'], row['median_abs_ms']))
report = {'raw_left_frames': len(left), 'raw_right_frames': len(right),
          'best': results[:10]}
print(json.dumps(report, indent=2))
(ROOT / 'var' / 'hws_compare' / 'phase_sweep.json').write_text(
    json.dumps(report, indent=2), encoding='utf-8')
