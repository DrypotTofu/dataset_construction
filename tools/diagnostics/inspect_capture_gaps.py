"""Inspect the largest device- and host-timestamp gaps in copied metadata."""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('metadata', type=Path)
parser.add_argument('--count', type=int, default=8)
args = parser.parse_args()
with args.metadata.open(encoding='utf-8-sig', newline='') as handle:
    rows = sorted(csv.DictReader(handle), key=lambda row: int(row['timestamp_ns']))
intervals = []
for previous, current in zip(rows, rows[1:]):
    item = {
        'previous_index': int(previous['index']),
        'current_index': int(current['index']),
        'previous_beijing': previous['timestamp_beijing'],
        'current_beijing': current['timestamp_beijing'],
        'timestamp_gap_ms': (int(current['timestamp_ns']) - int(previous['timestamp_ns'])) / 1e6,
        'arrival_gap_ms': (int(current['pc_arrival_ns']) - int(previous['pc_arrival_ns'])) / 1e6,
        'device_ticks_gap': int(current['device_ticks']) - int(previous['device_ticks']),
        'image_device_ticks_gap': (
            int(current['image_device_ticks']) - int(previous['image_device_ticks'])),
        'event_arrival_gap_ms': (
            int(current['event_arrival_ns']) - int(previous['event_arrival_ns'])) / 1e6,
        'previous_file': previous['filename'],
        'current_file': current['filename'],
    }
    if previous.get('device_frame_index'):
        item['device_frame_index_gap'] = (
            int(current['device_frame_index']) - int(previous['device_frame_index']))
        item['device_timestamp_gap_ms'] = (
            int(current['device_timestamp_ns']) - int(previous['device_timestamp_ns'])) / 1e6
    intervals.append(item)
intervals.sort(key=lambda item: item['timestamp_gap_ms'], reverse=True)
print(json.dumps({
    'metadata': str(args.metadata),
    'rows': len(rows),
    'first_beijing': rows[0]['timestamp_beijing'],
    'last_beijing': rows[-1]['timestamp_beijing'],
    'largest_gaps': intervals[:args.count],
}, ensure_ascii=False, indent=2))
