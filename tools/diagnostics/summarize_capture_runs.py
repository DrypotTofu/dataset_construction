"""Summarize frame rate and worst timestamp gaps for copied capture runs."""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('root', type=Path)
parser.add_argument('--output', type=Path)
args = parser.parse_args()
streams = ('endoscope.left', 'endoscope.right', 'wrist.arm_1', 'wrist.arm_3')
report = {}
for session_json in sorted(args.root.glob('run_*/session.json')):
    run = session_json.parent.name
    session = json.loads(session_json.read_text(encoding='utf-8'))
    report[run] = {
        'worker_exit_codes': session.get('worker_exit_codes'),
        'capture_error': session.get('capture_error'),
        'streams': {},
    }
    for stream in streams:
        path = session_json.parent / f'{stream}-metadata.csv'
        with path.open(encoding='utf-8-sig', newline='') as handle:
            timestamps = sorted(int(row['timestamp_ns']) for row in csv.DictReader(handle))
        intervals = [(b - a) / 1e6 for a, b in zip(timestamps, timestamps[1:])]
        duration_s = (timestamps[-1] - timestamps[0]) / 1e9
        report[run]['streams'][stream] = {
            'frames': len(timestamps),
            'fps': round((len(timestamps) - 1) / duration_s, 3),
            'median_gap_ms': round(statistics.median(intervals), 3),
            'max_gap_ms': round(max(intervals), 3),
        }
text = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
if args.output:
    args.output.write_text(text, encoding='utf-8')
print(text, end='')
