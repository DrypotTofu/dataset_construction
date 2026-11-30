"""Copy and validate the four no-preview JPEG acquisition runs."""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import re
import shutil
import statistics
from pathlib import Path

import cv2

STREAMS = ('endoscope.left', 'endoscope.right', 'wrist.arm_1', 'wrist.arm_3')
RUN_NAMES = (
    'verify_no_preview_1_20261126',
    'verify_no_preview_2_20261126',
    'verify_no_preview_3_20261126',
    'verify_no_preview_4b_20261126',
)


def percentile95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)]


def nearest_errors(anchor: list[int], target: list[int]) -> dict[str, float | int]:
    errors = []
    for timestamp in target:
        position = bisect.bisect_left(anchor, timestamp)
        candidates = []
        if position < len(anchor):
            candidates.append(abs(anchor[position] - timestamp))
        if position:
            candidates.append(abs(anchor[position - 1] - timestamp))
        errors.append(min(candidates) / 1e6)
    return {
        'samples': len(errors),
        'median_ms': round(statistics.median(errors), 3),
        'p95_ms': round(percentile95(errors), 3),
        'max_ms': round(max(errors), 3),
        'within_18ms_percent': round(100 * sum(value <= 18 for value in errors) / len(errors), 2),
    }


def read_timestamps(path: Path) -> list[int]:
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return sorted(int(row['timestamp_ns']) for row in csv.DictReader(handle))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-root', type=Path, default=Path(r'D:\session'))
    parser.add_argument('--output-root', type=Path, required=True)
    parser.add_argument('--run-names', nargs='+', default=list(RUN_NAMES))
    args = parser.parse_args()
    args.output_root.mkdir(parents=True, exist_ok=True)
    report = {}
    for run_index, run_name in enumerate(args.run_names, 1):
        source = args.source_root / run_name
        destination = args.output_root / f'run_{run_index}'
        destination.mkdir(parents=True, exist_ok=True)
        session = json.loads((source / 'session.json').read_text(encoding='utf-8'))
        shutil.copy2(source / 'session.json', destination / 'session.json')
        run = {
            'session_name': run_name,
            'worker_exit_codes': session.get('worker_exit_codes'),
            'capture_error': session.get('capture_error'),
            'streams': {},
            'nearest_to_endoscope_left': {},
        }
        timestamps_by_stream = {}
        for stream in STREAMS:
            stream_dir = source / stream
            metadata = stream_dir / 'metadata.csv'
            metadata_copy = destination / f'{stream}-metadata.csv'
            shutil.copy2(metadata, metadata_copy)
            timestamps = read_timestamps(metadata_copy)
            timestamps_by_stream[stream] = timestamps
            intervals = [(b - a) / 1e6 for a, b in zip(timestamps, timestamps[1:])]
            duration_s = (timestamps[-1] - timestamps[0]) / 1e9

            log_copy = destination / f'{stream}-worker.log'
            shutil.copy2(stream_dir / 'worker.log', log_copy)
            log = log_copy.read_text(encoding='utf-8', errors='replace')
            final_hws = re.findall(
                r'HWS worker finished: callbacks=(\d+) kept=(\d+) '
                r'queue_dropped=(\d+) sdk_index_gaps=(\d+)', log)
            hws_stats = None
            if final_hws:
                callbacks, kept, queue_dropped, sdk_gaps = final_hws[-1]
                hws_stats = {
                    'callbacks': int(callbacks), 'kept': int(kept),
                    'queue_dropped': int(queue_dropped), 'sdk_index_gaps': int(sdk_gaps),
                }
            queue_full_drops = len(re.findall(r'writer queue full, dropped frame', log))
            preview_sidecars = list(stream_dir.glob('_live_preview_*.jpeg'))

            images = sorted(stream_dir.glob('*.jpg'))
            sample_dir = destination / stream / 'samples'
            sample_dir.mkdir(parents=True, exist_ok=True)
            sample_indices = sorted({0, len(images) // 2, len(images) - 1})
            decoded = []
            for image_index in sample_indices:
                image_copy = sample_dir / images[image_index].name
                shutil.copy2(images[image_index], image_copy)
                image = cv2.imread(str(image_copy))
                decoded.append({
                    'filename': image_copy.name,
                    'readable': image is not None,
                    'shape': list(image.shape) if image is not None else None,
                })
            run['streams'][stream] = {
                'frames': len(timestamps),
                'fps': round((len(timestamps) - 1) / duration_s, 3),
                'median_gap_ms': round(statistics.median(intervals), 3),
                'max_gap_ms': round(max(intervals), 3),
                'queue_full_drops': queue_full_drops,
                'hws': hws_stats,
                'no_callback_errors': log.count('No HWS frame callback'),
                'error_lines': sum(line.startswith('2026-') and '[ERROR]' in line
                                   for line in log.splitlines()),
                'preview_sidecars': len(preview_sidecars),
                'jpeg_samples': decoded,
            }
        anchor = timestamps_by_stream['endoscope.left']
        for stream in STREAMS[1:]:
            run['nearest_to_endoscope_left'][stream] = nearest_errors(
                anchor, timestamps_by_stream[stream])
        run['passed'] = (
            run['worker_exit_codes'] == {} and run['capture_error'] is None
            and all(
                stats['fps'] >= 29.5 and stats['max_gap_ms'] <= 100
                and stats['queue_full_drops'] == 0
                and stats['no_callback_errors'] == 0
                and stats['error_lines'] == 0
                and stats['preview_sidecars'] == 0
                and (stats['hws'] is None or (
                    stats['hws']['queue_dropped'] == 0
                    and stats['hws']['sdk_index_gaps'] == 0))
                and all(sample['readable'] and sample['shape'] == [720, 1280, 3]
                        for sample in stats['jpeg_samples'])
                for stats in run['streams'].values()
            )
        )
        report[f'run_{run_index}'] = run
    report['all_passed'] = all(run['passed'] for run in report.values())
    output = args.output_root / 'verification_summary.json'
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
