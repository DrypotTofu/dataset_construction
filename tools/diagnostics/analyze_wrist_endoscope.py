"""Measure host-timestamp offsets from each wrist to the main endoscope."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sys

import numpy as np


def timestamps(path: Path) -> np.ndarray:
    with path.open(encoding='utf-8-sig', newline='') as handle:
        values = [int(row['timestamp_ns']) for row in csv.DictReader(handle)]
    return np.asarray(sorted(values), dtype=np.int64)


def nearest_deltas(anchor: np.ndarray, target: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    positions = np.searchsorted(target, anchor)
    previous = np.clip(positions - 1, 0, len(target) - 1)
    following = np.clip(positions, 0, len(target) - 1)
    use_previous = (np.abs(target[previous] - anchor)
                    <= np.abs(target[following] - anchor))
    indices = np.where(use_previous, previous, following)
    return (target[indices] - anchor).astype(np.float64) / 1e6, indices


def stats(values: np.ndarray) -> dict[str, float]:
    return {
        'mean_ms': float(np.mean(values)),
        'median_ms': float(np.median(values)),
        'std_ms': float(np.std(values)),
        'median_abs_ms': float(np.median(np.abs(values))),
        'p95_abs_ms': float(np.percentile(np.abs(values), 95)),
        'max_abs_ms': float(np.max(np.abs(values))),
    }


session = Path(sys.argv[1])
anchor = timestamps(session / 'endoscope.left' / 'metadata.csv')
report = {
    'session': str(session),
    'anchor': 'endoscope.left',
    'timestamp_semantics': {
        'endoscope': 'hws_capture_frame anchored to host clock',
        'wrist': 'mvs_exposure_end mapped to host clock',
    },
    'anchor_frames': len(anchor),
    'comparisons': {},
}
for stream in ('wrist.arm_1', 'wrist.arm_3'):
    target = timestamps(session / stream / 'metadata.csv')
    deltas, indices = nearest_deltas(anchor, target)
    valid = (anchor >= target[0]) & (anchor <= target[-1])
    deltas = deltas[valid]
    indices = indices[valid]
    centered = deltas - np.median(deltas)
    report['comparisons'][stream] = {
        'target_frames': len(target),
        'anchor_frames_in_target_range': len(deltas),
        'unique_target_frames': len(np.unique(indices)),
        'signed_target_minus_anchor': stats(deltas),
        'after_removing_median_offset': stats(centered),
        'within_5ms_fraction': float(np.mean(np.abs(deltas) <= 5)),
        'within_10ms_fraction': float(np.mean(np.abs(deltas) <= 10)),
        'within_18ms_fraction': float(np.mean(np.abs(deltas) <= 18)),
    }
print(json.dumps(report, ensure_ascii=False, indent=2))
