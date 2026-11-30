"""Low-overhead, latest-frame JPEG sidecars for the web acquisition monitor.

The preview is produced by the camera worker that already owns the device. It
never enters the recording metadata, and every frame is published under a new
name so Windows readers cannot block replacement of a previous JPEG. A one-item
queue discards stale frames: monitoring never creates capture backpressure.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from pathlib import Path

import cv2

logger = logging.getLogger(__name__)

PREVIEW_STEM = '_live_preview'
PREVIEW_GLOB = PREVIEW_STEM + '_*.jpeg'
PREVIEW_KEEP = 3


def latest_preview_path(out_dir: Path) -> Path | None:
    """Return the newest complete JPEG; temporary files never match."""
    return max(out_dir.glob(PREVIEW_GLOB), key=lambda path: path.name, default=None)


class LivePreview:
    """Encode at most ``fps`` previews/s on a daemon thread, latest frame wins."""

    def __init__(self, out_dir: Path, *, fps: float = 10.0,
                 max_width: int = 640, quality: int = 75):
        self.out_dir = out_dir
        self.path: Path | None = None
        self._temp = out_dir / (PREVIEW_STEM + '.tmp')
        self._interval = 1.0 / max(0.1, float(fps))
        self._max_width = max(32, int(max_width))
        self._quality = int(quality)
        self._next_at = 0.0
        self._sequence = 0
        self._queue: queue.Queue = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f'live-preview-{out_dir.name}')
        self._thread.start()

    def submit(self, frame) -> None:
        """Return immediately; never block or retain a backlog of camera frames."""
        now = time.monotonic()
        if self._stop.is_set() or now + 0.002 < self._next_at:
            return
        # Advance a fixed grid rather than "now + interval". Equal-rate camera
        # callbacks can arrive a fraction of a millisecond early; without this
        # tolerance, every other 30 fps frame could be rejected accidentally.
        if self._next_at <= 0:
            self._next_at = now
        self._next_at += self._interval
        if self._next_at < now:
            self._next_at = now + self._interval
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(frame)
            except queue.Full:
                pass

    def _discard_old(self) -> None:
        # Keep a short history so a web request can safely finish reading its
        # selected frame while later frames continue to be published.
        paths = sorted(self.out_dir.glob(PREVIEW_GLOB), key=lambda path: path.name)
        for path in paths[:-PREVIEW_KEEP]:
            try:
                path.unlink()
            except OSError:
                # A slow Windows reader may still hold this old JPEG. It is
                # bounded temporary monitoring data, never acquisition output.
                pass

    def _run(self) -> None:
        while True:
            try:
                frame = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            try:
                height, width = frame.shape[:2]
                if width > self._max_width:
                    scale = self._max_width / width
                    frame = cv2.resize(frame, (self._max_width, max(1, round(height * scale))),
                                       interpolation=cv2.INTER_AREA)
                ok, encoded = cv2.imencode('.jpg', frame,
                                           [cv2.IMWRITE_JPEG_QUALITY, self._quality])
                if not ok:
                    raise RuntimeError('JPEG encoding failed')
                self._sequence += 1
                target = self.out_dir / f'{PREVIEW_STEM}_{self._sequence:012d}.jpeg'
                self._temp.write_bytes(encoded.tobytes())
                os.replace(self._temp, target)  # target is new, never locked by a reader
                self.path = target
                self._discard_old()
            except (OSError, ValueError, RuntimeError, cv2.error) as exc:
                logger.warning('Live preview encoding failed for %s: %s', self.out_dir, exc)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        try:
            self._temp.unlink(missing_ok=True)
        except OSError:
            pass
