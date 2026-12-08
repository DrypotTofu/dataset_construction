"""HWS capture-card worker with device-side frame timestamps.

The SDK invokes a callback for every frame and supplies ``timestamp100ns`` and
``frameIndex``. A low-latency warm-up sample anchors the relative device time
to the PC clock. Capture timestamps
advance by the device delta::

    timestamp_ns = anchor_pc_ns + (device_ns - anchor_device_ns) + clock_offset_ns

This removes callback/thread scheduling jitter from the recorded timeline while
retaining ``pc_arrival_ns`` and the raw device values for later calibration.
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

from infrastructure.acquisition.hws.hws_capture import HwsCapture, HwsError, resolve_device_index
from infrastructure.acquisition.worker_support import (
    _disable_high_resolution_timer, _enable_high_resolution_timer,
    _set_capture_thread_priority,
)
from infrastructure.acquisition.worker_support import add_camera_worker_arguments
from infrastructure.acquisition.capture_status import CaptureStatusTracker
from infrastructure.acquisition.frame_writer import writer_loop
from infrastructure.acquisition.live_preview import LivePreview

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger(__name__)


class FrameCallback:
    """Decimate SDK frames on the device clock and enqueue them for writers."""

    def __init__(self, frame_queue: queue.Queue, stop_event: threading.Event,
                 warmup_s: float, target_fps: float | None,
                 clock_offset_ns: int, preview: LivePreview | None = None,
                 source_fps: float | None = None):
        self.frame_queue = frame_queue
        self.stop_event = stop_event
        self.preview = preview
        self.warmup_s = max(0.0, warmup_s)
        self.warmup_end: float | None = None
        self.grid_interval_ns = (
            int(round(1e9 / target_fps))
            if target_fps and target_fps > 0 else None
        )
        # Integer-ratio decimation uses one absolute device-time grid. SDK
        # frame-index phases differ between channels, and independently
        # anchored grids can drift to matches half a source period apart.
        self.shared_time_grid = False
        if source_fps and target_fps and target_fps > 0:
            ratio = source_fps / target_fps
            step = round(ratio)
            if step > 1 and abs(ratio - step) < 1e-6:
                self.shared_time_grid = True
        self.last_grid_index: int | None = None
        self.next_keep_ns: int | None = None
        self.clock_offset_ns = clock_offset_ns
        self.anchor_pc_ns: int | None = None
        self.anchor_device_ns: int | None = None
        self._warmup_anchor: tuple[int, int] | None = None
        self.last_callback_monotonic = time.monotonic()
        self.callback_count = 0
        self.kept_count = 0
        self.dropped_count = 0
        self._priority_set = False
        self._last_sdk_index: int | None = None
        self._last_device_ns: int | None = None
        self._shape: tuple[int, int] | None = None
        self.sdk_index_gaps = 0
        self.failed = False

    def select(self, timestamp100ns: int, sdk_frame_index: int,
               pc_arrival_ns: int) -> bool:
        """Select a frame before the SDK wrapper pays for its pixel copy."""
        if not self._priority_set:
            _set_capture_thread_priority()
            self._priority_set = True
        self.last_callback_monotonic = time.monotonic()
        self.callback_count += 1
        if self.stop_event.is_set():
            return False

        device_ns = int(timestamp100ns) * 100
        if self.warmup_end is None:
            self.warmup_end = self.last_callback_monotonic + self.warmup_s
        if self.last_callback_monotonic < self.warmup_end:
            if self._warmup_anchor is None or pc_arrival_ns - device_ns < (
                    self._warmup_anchor[0] - self._warmup_anchor[1]):
                self._warmup_anchor = pc_arrival_ns, device_ns
            return False

        if self._last_device_ns is not None and device_ns <= self._last_device_ns:
            logger.error('Non-monotonic HWS device timestamp: %d after %d',
                           device_ns, self._last_device_ns)
            self.failed = True
            self.stop_event.set()
            return False
        if (self._last_sdk_index is not None
                and sdk_frame_index != self._last_sdk_index + 1):
            previous_gaps = self.sdk_index_gaps
            self.sdk_index_gaps += max(1, sdk_frame_index - self._last_sdk_index - 1)
            # Do not flush a warning from the real-time SDK callback for every
            # dropped source frame; retain the first event and periodic totals.
            if previous_gaps == 0 or previous_gaps // 60 != self.sdk_index_gaps // 60:
                logger.warning('HWS frameIndex discontinuity: %d after %d; '
                               'cumulative SDK index gaps=%d', sdk_frame_index,
                               self._last_sdk_index, self.sdk_index_gaps)
        self._last_device_ns = device_ns
        self._last_sdk_index = sdk_frame_index

        if self.shared_time_grid:
            grid_index = ((device_ns + self.grid_interval_ns // 2)
                          // self.grid_interval_ns)
            if (self.last_grid_index is not None
                    and grid_index <= self.last_grid_index):
                return False
            self.last_grid_index = grid_index
        elif self.grid_interval_ns is not None:
            if self.next_keep_ns is None:
                self.next_keep_ns = device_ns
            if device_ns < self.next_keep_ns:
                return False
            while self.next_keep_ns <= device_ns:
                self.next_keep_ns += self.grid_interval_ns
        return True

    def enqueue(self, frame, timestamp100ns: int, sdk_frame_index: int,
                pc_arrival_ns: int) -> None:
        """Enqueue a frame already accepted by :meth:`select`."""
        device_ns = int(timestamp100ns) * 100
        if self.anchor_pc_ns is None:
            self.anchor_pc_ns, self.anchor_device_ns = self._warmup_anchor or (pc_arrival_ns, device_ns)
            logger.info('HWS clock anchor: pc_ns=%d device_timestamp100ns=%d '
                        'clock_offset_ns=%d', self.anchor_pc_ns, self.anchor_device_ns // 100,
                        self.clock_offset_ns)

        timestamp_ns = (self.anchor_pc_ns + device_ns - self.anchor_device_ns
                        + self.clock_offset_ns)
        frame_idx = self.kept_count
        shape = (frame.shape[1], frame.shape[0])
        if shape != self._shape:
            self._shape = shape
            logger.info('HWS callback frame: %dx%d, SDK frameIndex=%d',
                        shape[0], shape[1], sdk_frame_index)
        if self.preview is not None:
            self.preview.submit(frame)
        try:
            self.frame_queue.put_nowait(
                (frame_idx, timestamp_ns, pc_arrival_ns, frame,
                 int(timestamp100ns), int(sdk_frame_index), 'hws_capture_frame',
                 self.clock_offset_ns),
            )
        except queue.Full:
            self.dropped_count += 1
            if self.dropped_count in (1, 10) or self.dropped_count % 100 == 0:
                logger.warning('Writer queue full, dropping SDK frame %d (%d dropped total)',
                               sdk_frame_index, self.dropped_count)
        else:
            self.kept_count += 1

class CaptureOpeningCancelled(Exception):
    """Capture was stopped before the device opened."""


def _open_with_retry(args) -> HwsCapture:
    last_error: Exception | None = None
    attempts = max(1, int(args.open_attempts))
    for attempt in range(1, attempts + 1):
        if args.stop_event.is_set():
            raise CaptureOpeningCancelled()
        capture = None
        logger.info('Opening HWS device %s (attempt %d/%d)',
                    args.device_name, attempt, attempts)
        try:
            capture = HwsCapture(args.sdk_dll)
            if attempt == 1:
                logger.info('HWS SDK version=%s devices=%s',
                            capture.version(), capture.devices())
            # The callback object is installed by main before this call.
            index = resolve_device_index(capture.devices(), args.device_name)
            capture.start(index, args.width, args.height, args.fps,
                          args.frame_callback, args.buffer_count, include_host_arrival=True,
                          frame_filter=args.frame_filter)
            return capture
        except (HwsError, OSError, AttributeError) as exc:
            last_error = exc
            if capture is not None:
                try:
                    capture.close()
                except (HwsError, OSError, RuntimeError):
                    logger.warning('HWS device cleanup failed after open failure', exc_info=True)
            logger.warning('HWS device %s did not open (attempt %d/%d): %s',
                           args.device_name, attempt, attempts, exc)
            if args.stop_event.is_set() or (
                    attempt < attempts and args.stop_event.wait(args.open_retry_s)):
                raise CaptureOpeningCancelled() from exc
    raise HwsError(f'Cannot open HWS device {args.device_name} after {attempts} '
                   f'attempts: {last_error}') from last_error


def _callback_watchdog_expired(args, callback: FrameCallback,
                               stop_path: Path) -> bool:
    """Do not turn a requested shutdown into a camera failure."""
    silence = time.monotonic() - callback.last_callback_monotonic
    if args.watchdog_s <= 0 or silence <= args.watchdog_s:
        return False
    # The stop file may appear between the main loop's normal stop check and
    # its watchdog check. Give a requested shutdown priority over the timeout.
    if stop_path.exists():
        logger.info('Stop file detected during HWS watchdog check; stopping normally.')
        return False
    return True


def main() -> None:
    _enable_high_resolution_timer()
    parser = argparse.ArgumentParser(
        description='HWS capture-card worker with hardware frame timestamps')
    add_camera_worker_arguments(parser)
    parser.set_defaults(fps=60)
    parser.add_argument('--device-name', required=True)
    parser.add_argument('--sdk-dll', type=str, default=None,
                        help='Path to hwscapture.dll (default: HWS_SDK_DLL or '
                             'the vendor SDK installation)')
    parser.add_argument('--buffer-count', type=int, default=4,
                        help='SDK input buffer count')
    parser.add_argument('--watchdog-s', type=float, default=5.0,
                        help='Fail if no SDK frame callback arrives for this long')
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stop_path = out_dir / args.stop_file
    ready_path = out_dir / args.ready_file
    for path in (stop_path, ready_path):
        if path.exists():
            path.unlink()
    source_name = (args.source_name or args.topic).replace('/', '_')
    stop_event = threading.Event()
    args.stop_event = stop_event

    queue_fps = max(args.fps or 60, int(args.target_fps or 0), 30)
    frame_queue: queue.Queue[Any] = queue.Queue(maxsize=queue_fps * 2)
    writers_done = threading.Event()
    callback = FrameCallback(frame_queue, stop_event, args.warmup_s, args.target_fps,
                             args.clock_offset_ns, source_fps=args.fps)
    # The SDK wrapper calls select() before copying pixels, then enqueue() only
    # for frames on the recording grid.
    args.frame_filter = callback.select
    args.frame_callback = callback.enqueue
    logger.info('HWS worker starting: device=%s %sx%s@%s target_fps=%s out=%s pid=%s',
                args.device_name, args.width, args.height, args.fps, args.target_fps,
                out_dir, os.getpid())

    capture: HwsCapture | None = None
    meta_file = None
    writer_threads: list[threading.Thread] = []
    healthy = True
    try:
        capture = _open_with_retry(args)
        callback.last_callback_monotonic = time.monotonic()
        meta_file = open(out_dir / 'metadata.csv', 'x', newline='',
                         encoding='utf-8-sig')
        meta_writer = csv.writer(meta_file)
        meta_writer.writerow([
            'index', 'timestamp_ns', 'pc_arrival_ns', 'timestamp_beijing',
            'filename', 'width', 'height', 'device_timestamp_100ns',
            'device_frame_index', 'timestamp_kind', 'clock_offset_ns',
        ])
        meta_lock = threading.Lock()

        def committed():
            with meta_lock:
                if not ready_path.exists():
                    meta_file.flush()
                    ready_path.write_text('ready', encoding='utf-8')

        def failed(exc):
            logger.error('HWS image writer failed: %s', exc)
            callback.failed = True
            stop_event.set()

        status = CaptureStatusTracker(out_dir, source_name)
        writer_threads = [
            threading.Thread(
                target=writer_loop,
                args=(frame_queue, writers_done, out_dir, source_name,
                      args.image_format, args.png_compression, meta_writer, meta_lock, committed, failed),
                kwargs={'status': status},
                name=f'hws-writer-{i}', daemon=True,
            )
            for i in range(max(1, args.writer_threads))
        ]
        for thread in writer_threads:
            thread.start()

        end_time = time.monotonic() + args.duration if args.duration is not None else None
        while not stop_event.is_set():
            if end_time is not None and time.monotonic() >= end_time:
                logger.info('Duration reached, stopping HWS worker.')
                break
            if stop_path.exists():
                logger.info('Stop file detected, stopping HWS worker.')
                break
            silence = time.monotonic() - callback.last_callback_monotonic
            if _callback_watchdog_expired(args, callback, stop_path):
                logger.error('No HWS frame callback for %.2f s; failing worker',
                             silence)
                healthy = False
                break
            time.sleep(0.05)
    except CaptureOpeningCancelled:
        logger.info('HWS opening cancelled before recording')
        return
    except Exception as exc:
        logger.error('HWS worker failed: %s', exc, exc_info=True)
        healthy = False
    finally:
        stop_event.set()
        if capture is not None:
            try:
                capture.close()
            except Exception:
                logger.exception('Error while closing HWS capture')
                healthy = False
        # The recorder bounds shutdown of this process. Within the worker,
        # let all writers drain before closing their metadata handle.
        writers_done.set()
        for thread in writer_threads:
            if thread.ident is not None:
                thread.join()
        if meta_file is not None:
            meta_file.close()
        for path in (stop_path, ready_path):
            if path.exists():
                path.unlink()
        logger.info('HWS worker finished: callbacks=%d kept=%d queue_dropped=%d '
                    'sdk_index_gaps=%d', callback.callback_count,
                    callback.kept_count, callback.dropped_count,
                    callback.sdk_index_gaps)
        _disable_high_resolution_timer()

    if not healthy or callback.failed or not any(out_dir.glob(f'*.{args.image_format}')):
        sys.exit(1)


if __name__ == '__main__':
    main()
