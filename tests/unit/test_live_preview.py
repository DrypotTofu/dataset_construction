"""Recording-safe live camera preview tests (no physical devices required)."""
from __future__ import annotations

import queue
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from fastapi.testclient import TestClient

from tests.support import workspace_tmp
from infrastructure.acquisition.hws.hws_camera_worker import FrameCallback
from infrastructure.acquisition.live_preview import (
    PREVIEW_GLOB,
    LivePreview,
    latest_preview_path,
)
from infrastructure.process.acquisition import AcquisitionJob
from interfaces.web.app import create_app
from infrastructure.persistence.session_index import SessionIndex


class LivePreviewTests(unittest.TestCase):
    def test_sidecar_is_a_complete_downscaled_jpeg_without_recording_metadata(self):
        with workspace_tmp('live_preview_') as root:
            preview = LivePreview(root)
            try:
                for value in range(10):
                    preview._next_at = 0.0  # exercise latest-frame replacement, not throttling
                    preview.submit(np.full((720, 1280, 3), value * 20, dtype=np.uint8))
            finally:
                preview.close()

            paths = list(root.glob(PREVIEW_GLOB))
            self.assertGreaterEqual(len(paths), 1)
            self.assertLessEqual(len(paths), 3)
            self.assertEqual(len(list(root.iterdir())), len(paths))
            data = latest_preview_path(root).read_bytes()
            self.assertTrue(data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'))
            image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(image.shape[:2], (360, 640))
            self.assertFalse((root / 'metadata.csv').exists())
            self.assertFalse(list(root.glob('*.png')))
            self.assertFalse(list(root.glob('*.tmp')))

    def test_slow_encoder_never_blocks_or_backlogs_the_capture_callback(self):
        with workspace_tmp('live_preview_nonblocking_') as root:
            started = threading.Event()
            release = threading.Event()
            encode = cv2.imencode

            def slow_encode(*args, **kwargs):
                started.set()
                if not release.wait(2):
                    raise RuntimeError('test encoder was not released')
                return encode(*args, **kwargs)

            preview = LivePreview(root, fps=100000, max_width=640)
            try:
                with patch('infrastructure.acquisition.live_preview.cv2.imencode',
                           side_effect=slow_encode):
                    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
                    preview.submit(frame)
                    self.assertTrue(started.wait(1))
                    before = time.monotonic()
                    for _ in range(200):
                        preview._next_at = 0.0
                        preview.submit(frame)
                    elapsed = time.monotonic() - before
                    self.assertLess(elapsed, 0.2)
                    self.assertLessEqual(preview._queue.qsize(), 1)
                    release.set()
            finally:
                release.set()
                preview.close()

    def test_30fps_grid_accepts_slightly_early_camera_callbacks(self):
        preview = LivePreview.__new__(LivePreview)
        preview._stop = threading.Event()
        preview._next_at = 0.0
        preview._interval = 1 / 30
        preview._queue = Mock()
        frame = np.zeros((2, 2, 3), dtype=np.uint8)
        # A fixed 30 Hz producer can run 0.5 ms ahead of the preview grid.
        times = [100 + index / 30 - 0.0005 for index in range(60)]
        with patch('infrastructure.acquisition.live_preview.time.monotonic',
                   side_effect=times):
            for _ in times:
                preview.submit(frame)
        self.assertEqual(preview._queue.put_nowait.call_count, 60)

    def test_hws_preview_does_not_change_the_recording_queue_or_timestamps(self):
        frames = queue.Queue()
        stop = threading.Event()
        preview = Mock()
        image = np.zeros((4, 6, 3), dtype=np.uint8)
        with patch('infrastructure.acquisition.hws.hws_camera_worker.'
                   '_set_capture_thread_priority'):
            callback = FrameCallback(frames, stop, warmup_s=0, target_fps=None,
                                     clock_offset_ns=17, preview=preview)
            callback(image, timestamp100ns=10_000_000, sdk_frame_index=8,
                     pc_arrival_ns=2_000_000_000)
        preview.submit.assert_called_once_with(image)
        record = frames.get_nowait()
        self.assertEqual(record[:3], (0, 2_000_000_017, 2_000_000_000))
        self.assertIs(record[3], image)
        self.assertEqual(record[4:], (10_000_000, 8, 'hws_capture_frame', 17))

    def test_hws_integer_decimation_uses_shared_device_time_phase(self):
        queues = []
        image = np.zeros((2, 3, 3), dtype=np.uint8)
        with patch('infrastructure.acquisition.hws.hws_camera_worker.'
                   '_set_capture_thread_priority'):
            for offset in (0, 166_660):
                frames = queue.Queue(maxsize=32)
                callback = FrameCallback(
                    frames, threading.Event(), warmup_s=0, target_fps=30,
                    clock_offset_ns=0, source_fps=60)
                for position, index in enumerate(range(10, 22)):
                    timestamp = 10_000_000 + offset + position * 166_670
                    callback(image, timestamp100ns=timestamp, sdk_frame_index=index,
                             pc_arrival_ns=2_000_000_000 + timestamp * 100)
                queues.append(frames)
        left = [queues[0].get_nowait() for _ in range(queues[0].qsize())]
        right = [queues[1].get_nowait() for _ in range(queues[1].qsize())]
        self.assertGreaterEqual(len(left), 5)
        self.assertGreaterEqual(len(right), 5)
        right_timestamps = [row[4] for row in right]
        # Ignore the first left frame: the right stream has not started yet.
        for left_row in left[1:]:
            nearest_error = min(abs(left_row[4] - timestamp)
                                for timestamp in right_timestamps)
            self.assertLessEqual(nearest_error, 20)

    def test_hws_non_integer_ratio_retains_independent_time_grid(self):
        callback = FrameCallback(
            queue.Queue(), threading.Event(), warmup_s=0, target_fps=40,
            clock_offset_ns=0, source_fps=60)
        self.assertFalse(callback.shared_time_grid)
        self.assertEqual(callback.grid_interval_ns, 25_000_000)

    def test_web_route_only_reads_whitelisted_atomic_sidecars(self):
        with workspace_tmp('live_preview_route_') as root:
            stream = 'endoscope.left'
            client = TestClient(create_app(index=SessionIndex(root)))
            proc = Mock()
            proc.poll.return_value = None
            with patch('infrastructure.process.acquisition.threading.Thread.start'):
                job = AcquisitionJob('test', Path('acquisition/default.yaml'), 'session',
                                     root / 'session.log', root / 'stop', proc, True,
                                     str(root), (stream, 'wrist.arm_1'))
            job.session_dir = root / 'session'
            job.state = 'recording'
            url = '/api/acquisition/live-preview'
            with (patch('infrastructure.acquisition.preflight.sdk_frame') as sdk_frame,
                  patch('interfaces.web.app._acquisition.hardware_access') as hardware):
                with patch('interfaces.web.app._acquisition.current', return_value=None):
                    self.assertEqual(client.get(url, params={'stream': stream}).status_code, 409)
                with patch('interfaces.web.app._acquisition.current', return_value=job):
                    self.assertEqual(client.get(url, params={'stream': '../session'}).status_code, 404)
                    self.assertEqual(client.get(url, params={'stream': stream}).status_code, 204)
                    folder = job.session_dir / stream
                    folder.mkdir(parents=True)
                    ok, encoded = cv2.imencode(
                        '.jpg', np.full((12, 16, 3), 80, dtype=np.uint8))
                    self.assertTrue(ok)
                    (folder / '_live_preview_000000000001.jpeg').write_bytes(encoded.tobytes())
                    response = client.get(url, params={'stream': stream})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.headers['content-type'], 'image/jpeg')
                    self.assertEqual(response.headers['cache-control'], 'no-store')
                    self.assertEqual(response.content, encoded.tobytes())
                sdk_frame.assert_not_called()
                hardware.assert_not_called()


if __name__ == '__main__':
    unittest.main()
