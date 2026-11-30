"""Compare HWS device frame indices and hardware/host timestamp intervals."""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import numpy as np


def stats_ns(values):
    values = np.asarray(values, dtype=np.float64) / 1e6
    if not values.size:
        return None
    return {'mean_ms': float(np.mean(values)), 'median_ms': float(np.median(values)),
            'p95_ms': float(np.percentile(values, 95)),
            'min_ms': float(np.min(values)), 'max_ms': float(np.max(values))}


report = {}
for raw in sys.argv[1:]:
    session = Path(raw)
    for sid in ('endoscope.left', 'endoscope.right'):
        path = session / sid / 'metadata.csv'
        if not path.is_file():
            continue
        with path.open(encoding='utf-8-sig', newline='') as handle:
            rows = list(csv.DictReader(handle))
        device = np.asarray([int(row['device_timestamp_100ns']) * 100 for row in rows], dtype=np.int64)
        arrival = np.asarray([int(row['pc_arrival_ns']) for row in rows], dtype=np.int64)
        indices = np.asarray([int(row['device_frame_index']) for row in rows], dtype=np.int64)
        order = np.argsort(device)
        device, arrival, indices = device[order], arrival[order], indices[order]
        steps = np.diff(indices)
        report[f'{session}/{sid}'] = {
            'rows': len(rows),
            'device_first': int(device[0]), 'device_last': int(device[-1]),
            'device_fps': (len(device) - 1) * 1e9 / int(device[-1] - device[0]),
            'arrival_fps': (len(arrival) - 1) * 1e9 / int(arrival[-1] - arrival[0]),
            'device_interval': stats_ns(np.diff(device)),
            'arrival_interval': stats_ns(np.diff(arrival)),
            'frame_index_first': int(indices[0]), 'frame_index_last': int(indices[-1]),
            'frame_index_step_counts': {str(int(step)): int(np.sum(steps == step))
                                        for step in np.unique(steps)},
            'nonsequential_steps': int(np.sum(steps != 1)),
        }
print(json.dumps(report, ensure_ascii=False, indent=2))
