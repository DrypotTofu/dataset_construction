"""Shared image writer for acquisition SDK workers."""
from __future__ import annotations

import logging
from csv import Error as CSVError
import queue
import threading
from pathlib import Path
from typing import Any

import cv2

from infrastructure.acquisition.capture_status import CaptureStatusTracker
from domain.acquisition_time import ns_to_beijing_iso8601

logger = logging.getLogger(__name__)


def writer_loop(
    frame_queue: queue.Queue,
    stop_event: threading.Event,
    out_dir: Path,
    source_name: str,
    image_format: str,
    png_compression: int = 1,
    meta_writer: Any = None,
    meta_lock: threading.Lock | None = None,
    on_commit=None,
    on_error=None,
    status: CaptureStatusTracker | None = None,
) -> None:
    """Consume frames from the queue and write them to disk.

    Queue items are ``(frame_idx, timestamp_ns, pc_arrival_ns, frame, *extras)``;
    any extra values are appended to the metadata row (the HWS worker uses this
    for the capture card's device timestamp and frame index).

    Multiple writer threads may share the same queue and metadata writer;
    metadata rows may then be slightly out of frame order (each row carries
    the frame index and timestamp, and downstream tools sort by timestamp).
    """
    if meta_writer is None or meta_lock is None:
        raise ValueError('meta_writer and meta_lock are required')

    written = 0
    fmt = image_format.lower().lstrip('.')
    opts = ([cv2.IMWRITE_PNG_COMPRESSION, png_compression] if fmt == 'png'
            else [cv2.IMWRITE_JPEG_QUALITY, 95] if fmt in ('jpg', 'jpeg') else [])
    try:
        while True:
            try:
                frame_idx, timestamp_ns, pc_arrival_ns, frame, *extras = frame_queue.get(timeout=0.1)
            except queue.Empty:
                if stop_event.is_set() and frame_queue.empty():
                    break
                continue

            filename = f'{source_name}_{frame_idx:08d}_{timestamp_ns}.{fmt}'
            filepath = out_dir / filename
            try:
                if not cv2.imwrite(str(filepath), frame, opts):
                    raise OSError(f'Could not write frame: {filepath}')
                beijing_str = ns_to_beijing_iso8601(timestamp_ns)
                with meta_lock:
                    meta_writer.writerow([
                        frame_idx, timestamp_ns, pc_arrival_ns, beijing_str,
                        filename, frame.shape[1], frame.shape[0], *extras,
                    ])
                if on_commit is not None:
                    on_commit()
            except (OSError, CSVError, cv2.error) as exc:
                if on_error is None:
                    raise
                on_error(exc)
                return
            written += 1
            if status is not None:
                status.record(filepath)

    finally:
        if status is not None:
            status.close()
        logger.info('Writer thread finished (%d frames, %s)', written, out_dir)
