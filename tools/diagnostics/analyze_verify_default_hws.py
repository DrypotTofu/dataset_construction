"""Summarize captured frame rates from the default-profile hardware check."""
from __future__ import annotations

import csv
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'var' / 'verify_default_hws_20261126_1605'
FILES = {
    'endoscope.left': 'endoscope-left-metadata.csv',
    'endoscope.right': 'endoscope-right-metadata.csv',
    'wrist.arm_1': 'wrist-arm-1-metadata.csv',
    'wrist.arm_3': 'wrist-arm-3-metadata.csv',
}

summary = {}
for stream, filename in FILES.items():
    with (ROOT / filename).open(encoding='utf-8-sig', newline='') as handle:
        timestamps = sorted(int(row['timestamp_ns']) for row in csv.DictReader(handle))
    intervals_ms = [(b - a) / 1e6 for a, b in zip(timestamps, timestamps[1:])]
    duration_s = (timestamps[-1] - timestamps[0]) / 1e9
    summary[stream] = {
        'frames': len(timestamps),
        'duration_s': round(duration_s, 6),
        'fps': round((len(timestamps) - 1) / duration_s, 3),
        'interval_mean_ms': round(statistics.fmean(intervals_ms), 3),
        'interval_median_ms': round(statistics.median(intervals_ms), 3),
        'interval_max_ms': round(max(intervals_ms), 3),
    }

output = ROOT / 'frame_rate_summary.json'
output.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n',
                  encoding='utf-8')
print(json.dumps(summary, indent=2, ensure_ascii=False))
