"""Measure two raw HWS callback streams without metadata or image writing."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import threading
import time

import numpy as np


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from infrastructure.acquisition.hws.hws_capture import HwsCapture


def intervals(values: list[int]) -> dict[str, float]:
    deltas = np.diff(np.asarray(values, dtype=np.int64)).astype(np.float64) / 1e6
    return {
        'mean_ms': float(np.mean(deltas)),
        'median_ms': float(np.median(deltas)),
        'min_ms': float(np.min(deltas)),
        'max_ms': float(np.max(deltas)),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--fps', type=int, default=60)
    parser.add_argument('--seconds', type=float, default=8.0)
    args = parser.parse_args()

    records = {0: [], 1: []}
    locks = {0: threading.Lock(), 1: threading.Lock()}

    def callback(channel: int, frame, timestamp100ns: int,
                 frame_index: int, arrival_ns: int) -> None:
        with locks[channel]:
            records[channel].append((timestamp100ns * 100, frame_index, arrival_ns))

    captures = []
    try:
        for channel in (0, 1):
            capture = HwsCapture()
            capture.start(
                channel, 1280, 720, args.fps,
                lambda frame, ts, index, arrival, channel=channel:
                    callback(channel, frame, ts, index, arrival),
                include_host_arrival=True)
            captures.append(capture)
        time.sleep(args.seconds)
    finally:
        for capture in captures:
            capture.close()

    report = {'fps_requested': args.fps, 'seconds': args.seconds, 'channels': {}}
    for channel, rows in records.items():
        device = [row[0] for row in rows]
        indices = [row[1] for row in rows]
        arrival = [row[2] for row in rows]
        report['channels'][str(channel)] = {
            'frames': len(rows),
            'device_fps': ((len(rows) - 1) * 1e9 / (device[-1] - device[0])
                           if len(rows) > 1 else 0.0),
            'arrival_fps': ((len(rows) - 1) * 1e9 / (arrival[-1] - arrival[0])
                            if len(rows) > 1 else 0.0),
            'device_interval': intervals(device),
            'arrival_interval': intervals(arrival),
            'frame_index_first': indices[0] if indices else None,
            'frame_index_last': indices[-1] if indices else None,
            'nonsequential_steps': sum(b != a + 1 for a, b in zip(indices, indices[1:])),
        }
    output = ROOT / 'var' / 'hws_compare' / f'raw_dual_{args.fps}fps.json'
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    np.savez(
        output.with_suffix('.npz'),
        **{f'{name}_{channel}': np.asarray(
            [row[position] for row in records[channel]], dtype=np.int64)
           for channel in (0, 1)
           for position, name in enumerate(('device', 'index', 'arrival'))})
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
