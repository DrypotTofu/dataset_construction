"""Stress the production JPEG file-write path without opening any cameras."""
from __future__ import annotations

import argparse
import json
import math
import queue
import shutil
import statistics
import threading
import time
from pathlib import Path

import cv2

STREAMS = {
    'endoscope.left': 6,
    'endoscope.right': 6,
    'wrist.arm_1': 4,
    'wrist.arm_3': 4,
}


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--samples-root', type=Path, required=True)
    parser.add_argument('--output-root', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--duration', type=float, default=60.0)
    parser.add_argument('--preencoded', action='store_true')
    parser.add_argument('--keep', action='store_true')
    args = parser.parse_args()
    args.output_root.mkdir(parents=True, exist_ok=False)
    stop = threading.Event()
    report = {'duration_s': args.duration, 'preencoded': args.preencoded, 'streams': {}}
    try:
        for stream, writer_count in STREAMS.items():
            sample = next((args.samples_root / stream / 'samples').glob('*.jpg'))
            image = cv2.imread(str(sample))
            if image is None or image.shape != (720, 1280, 3):
                raise RuntimeError(f'invalid sample: {sample}')
            encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
            out = args.output_root / stream
            out.mkdir()
            frames = queue.Queue(maxsize=120)
            latencies = []
            errors = []
            dropped = []
            written = []

            def writer(out=out, frames=frames, latencies=latencies, errors=errors,
                       written=written, image=image, encoded=encoded):
                while True:
                    try:
                        index = frames.get(timeout=0.1)
                    except queue.Empty:
                        if stop.is_set():
                            return
                        continue
                    path = out / f'frame_{index:08d}.jpg'
                    started = time.monotonic()
                    try:
                        if args.preencoded:
                            path.write_bytes(encoded)
                        else:
                            ok = cv2.imwrite(str(path), image, [cv2.IMWRITE_JPEG_QUALITY, 95])
                            if not ok:
                                raise OSError(f'imwrite returned false: {path}')
                    except Exception as exc:
                        errors.append(str(exc))
                        stop.set()
                        return
                    finally:
                        frames.task_done()
                    elapsed_ms = (time.monotonic() - started) * 1000
                    latencies.append(elapsed_ms)
                    written.append(index)

            def producer(frames=frames, dropped=dropped):
                index = 0
                next_at = time.monotonic()
                while not stop.is_set():
                    next_at += 1 / 30
                    try:
                        frames.put_nowait(index)
                    except queue.Full:
                        dropped.append(index)
                    index += 1
                    delay = next_at - time.monotonic()
                    if delay > 0:
                        stop.wait(delay)
                    else:
                        next_at = time.monotonic()

            writers = [threading.Thread(target=writer, daemon=True,
                                        name=f'{stream}-writer-{i}')
                       for i in range(writer_count)]
            for thread in writers:
                thread.start()
            producer_thread = threading.Thread(target=producer, daemon=True,
                                               name=f'{stream}-producer')
            producer_thread.start()
            report['streams'][stream] = {
                'writer_count': writer_count,
                'threads': [t.name for t in writers],
                'producer': producer_thread.name,
                'latencies': latencies,
                'errors': errors,
                'dropped': dropped,
                'written': written,
                'frames': frames,
            }
        time.sleep(args.duration)
        stop.set()
        for stream in report['streams'].values():
            stream['frames'].join()
        for stream in report['streams'].values():
            for name in [stream['producer'], *stream['threads']]:
                for thread in threading.enumerate():
                    if thread.name == name:
                        thread.join(timeout=1)
        for name, stream in report['streams'].items():
            latencies = stream.pop('latencies')
            dropped = stream.pop('dropped')
            written = stream.pop('written')
            errors = stream.pop('errors')
            stream.pop('threads')
            stream.pop('producer')
            stream.pop('frames')
            stream.update({
                'frames_written': len(written),
                'queue_dropped': len(dropped),
                'errors': errors,
                'mean_write_ms': round(statistics.mean(latencies), 3),
                'p95_write_ms': round(percentile(latencies, 0.95), 3),
                'p99_write_ms': round(percentile(latencies, 0.99), 3),
                'max_write_ms': round(max(latencies), 3),
                'writes_over_100ms': sum(value > 100 for value in latencies),
                'writes_over_1s': sum(value > 1000 for value in latencies),
            })
    finally:
        stop.set()
        if not args.keep:
            shutil.rmtree(args.output_root, ignore_errors=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                           encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
