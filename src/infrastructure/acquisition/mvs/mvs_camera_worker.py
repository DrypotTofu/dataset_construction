"""Record GigE images with their matched MVS hardware timestamps."""
from __future__ import annotations

import argparse
import csv
import logging
import queue
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from infrastructure.acquisition.capture_status import CaptureStatusTracker
from infrastructure.acquisition.frame_writer import writer_loop
from infrastructure.acquisition.mvs.mvs_capture import ExposureAssociationError, MVSCapture, MVSError, sdk_context
from infrastructure.acquisition.worker_support import add_camera_worker_arguments

logger = logging.getLogger(__name__)


@contextmanager
def _open_camera(args, stop: Path):
    attempts = max(1, args.open_attempts)
    with ExitStack() as opened:
        for attempt in range(1, attempts + 1):
            try:
                with ExitStack() as trial:
                    sdk = trial.enter_context(sdk_context(args.sdk_path))
                    capture = trial.enter_context(MVSCapture(sdk, args.ip_address))
                    capture.start(timestamp_policy=args.timestamp_policy,
                                  width=args.width, height=args.height, fps=args.fps,
                                  packet_delay_ticks=args.packet_delay_ticks,
                                  trigger_mode=args.trigger_mode,
                                  trigger_source=args.trigger_source,
                                  trigger_activation=args.trigger_activation)
                    opened.enter_context(trial.pop_all())
                break
            except (OSError, MVSError) as exc:
                if attempt == attempts or stop.exists():
                    raise
                logger.warning('MVS %s open attempt %d/%d failed: %s',
                               args.ip_address, attempt, attempts, exc)
                time.sleep(max(0.0, args.open_retry_s))
        yield capture


def record(args) -> None:
    out = Path(args.out_dir)
    ready, stop = out / args.ready_file, out / args.stop_file
    frames = queue.Queue(maxsize=120)
    done = threading.Event()
    errors = []

    def failed(exc):
        errors.append(exc)
        done.set()

    with (out / 'metadata.csv').open('x', encoding='utf-8-sig', newline='') as metadata, \
         (out / 'clock_sync.csv').open('x', encoding='utf-8', newline='') as clocks:
        meta = csv.writer(metadata)
        meta.writerow(['index', 'timestamp_ns', 'pc_arrival_ns', 'timestamp_beijing',
                       'filename', 'width', 'height', 'device_timestamp_ns',
                       'device_frame_index', 'device_ticks', 'image_device_ticks',
                       'event_arrival_ns', 'timestamp_kind', 'timestamp_frequency_hz',
                       'clock_offset_ns', 'timestamp_association', 'exposure_start_ticks',
                       'reported_exposure_us', 'trigger_mode', 'trigger_source',
                       'trigger_activation'])
        clock = csv.writer(clocks)
        clock.writerow(['device_timestamp_ns', 'host_before_ns', 'host_after_ns',
                        'clock_offset_ns'])

        def committed():
            with lock:
                if not ready.exists():
                    metadata.flush()
                    ready.write_text('ready', encoding='utf-8')

        lock = threading.Lock()
        status = CaptureStatusTracker(out, args.source_name)
        writers = [threading.Thread(
            target=writer_loop, args=(frames, done, out, args.source_name,
                                      args.image_format, 0, 0, args.png_compression,
                                      meta, lock, committed, failed),
            kwargs={'status': status}, daemon=True)
            for _ in range(max(1, args.writer_threads))]
        # Live preview is intentionally disabled during recording.
        try:
            with _open_camera(args, stop) as capture:

                def save_latch(sample):
                    ticks, before, after = sample
                    clock.writerow([capture.device_to_ns(ticks), before, after, args.clock_offset_ns])
                    clocks.flush()

                save_latch(capture.clock_sample)
                for writer in writers:
                    writer.start()
                started = time.monotonic()
                last_image = last_latch = started
                last_ticks = next_keep = None
                index = 0
                period = round(1e9 / args.target_fps) if args.target_fps else None
                while not done.is_set() and not stop.exists():
                    now = time.monotonic()
                    if args.duration is not None and now - started >= args.duration:
                        break
                    if now - last_latch >= 2:
                        save_latch(min((capture.latch() for _ in range(3)),
                                       key=lambda sample: sample[2] - sample[1]))
                        last_latch = now
                    try:
                        item = capture.read(args.timestamp_policy)
                    except ExposureAssociationError as exc:
                        logger.warning('%s; dropping unmatched image', exc)
                        if time.monotonic() - last_image >= 5:
                            raise MVSError(f'No uniquely matched ExposureEnd from {args.ip_address} '
                                           f'for 5 seconds: {exc}') from exc
                        continue
                    if item is None:
                        if now - last_image >= 5:
                            raise MVSError(f'No image from {args.ip_address} for 5 seconds')
                        continue
                    last_image = now
                    ticks = item.timestamp_ticks
                    if last_ticks is not None and ticks <= last_ticks:
                        raise MVSError(f'Non-monotonic MVS device timestamp at frame {item.block_id}')
                    last_ticks = ticks
                    if now - started < args.warmup_s:
                        continue
                    device_ns = capture.device_to_ns(ticks)
                    if period:
                        if next_keep is not None and device_ns < next_keep:
                            continue
                        next_keep = (device_ns + period if next_keep is None else
                                     next_keep + ((device_ns - next_keep) // period + 1) * period)
                    try:
                        frames.put_nowait((
                            index, capture.host_ns(ticks) + args.clock_offset_ns,
                            item.arrival_ns, item.image, device_ns, item.block_id, ticks, item.image_ticks,
                            item.event_arrival_ns, f'mvs_{args.timestamp_policy}', capture.frequency,
                            args.clock_offset_ns, item.association, item.exposure_start_ticks,
                            item.exposure_us, args.trigger_mode, args.trigger_source,
                            args.trigger_activation))
                    except queue.Full:
                        logger.warning('MVS writer queue full, dropped frame %s', item.block_id)
                    index += 1
        finally:
            done.set()
            for writer in writers:
                if writer.ident is not None:
                    writer.join()
        if errors:
            raise MVSError(f'Image writer failed: {errors[0]}') from errors[0]
        if not ready.exists():
            raise MVSError(f'No image committed for {args.ip_address}')


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__)
    add_camera_worker_arguments(parser)
    parser.add_argument('--ip-address', required=True)
    parser.add_argument('--sdk-path')
    parser.add_argument('--packet-delay-ticks', type=int)
    parser.add_argument('--timestamp-policy', choices=['exposure_end', 'device_frame'], default='exposure_end')
    parser.add_argument('--trigger-mode', choices=['continuous', 'hardware'], default='continuous')
    parser.add_argument('--trigger-source', choices=['Line0', 'Line1'], default='Line0')
    parser.add_argument('--trigger-activation', choices=['RisingEdge', 'FallingEdge'],
                        default='RisingEdge')
    args = parser.parse_args()
    args.source_name = args.source_name or args.topic.replace('/', '_')
    try:
        record(args)
    except Exception:
        logger.exception('MVS capture failed for %s', args.ip_address)
        return 1
    finally:
        for flag in (args.ready_file, args.stop_file):
            (Path(args.out_dir) / flag).unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
