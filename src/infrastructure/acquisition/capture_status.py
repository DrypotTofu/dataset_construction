"""Lightweight, best-effort camera writer telemetry for status polling."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)
STATUS_FILENAME = 'capture_status.json'


class CaptureStatusTracker:
    """Aggregate writers and publish at most once per interval, never per frame."""

    def __init__(self, out_dir: Path, stream_id: str, interval_s: float = 1.0):
        self.path = Path(out_dir) / STATUS_FILENAME
        self.stream_id = stream_id
        self.interval_s = interval_s
        self.frames = 0
        self.bytes_written = 0
        self._last_publish = 0.0
        self._lock = threading.Lock()

    def record(self, frame_path: Path) -> None:
        try:
            size = frame_path.stat().st_size
        except OSError:
            size = 0
        with self._lock:
            self.frames += 1
            self.bytes_written += size
            self._publish_locked()

    def close(self) -> None:
        with self._lock:
            self._publish_locked(force=True)

    def _publish_locked(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_publish < self.interval_s:
            return
        payload = {'version': 1, 'stream_id': self.stream_id,
                   'frames': self.frames, 'bytes_written': self.bytes_written,
                   'updated_at_ns': time.time_ns()}
        tmp = self.path.with_suffix('.json.tmp')
        try:
            tmp.write_text(json.dumps(payload, separators=(',', ':')) + '\n',
                           encoding='utf-8')
            os.replace(tmp, self.path)
            self._last_publish = now
        except OSError as exc:
            # Telemetry must never fail a recording; raw frames remain authoritative.
            if self._last_publish == 0.0:
                logger.warning('Could not publish camera status %s: %s', self.path, exc)
            self._last_publish = now


def read_capture_status(camera_dir: Path) -> dict | None:
    """Read one sidecar; malformed/in-flight data simply triggers legacy fallback."""
    try:
        value = json.loads((Path(camera_dir) / STATUS_FILENAME).read_text(encoding='utf-8'))
        frames = value['frames']
        bytes_written = value['bytes_written']
        if type(frames) is not int or type(bytes_written) is not int \
                or frames < 0 or bytes_written < 0:
            return None
        return value
    except (OSError, ValueError, KeyError, TypeError):
        return None
