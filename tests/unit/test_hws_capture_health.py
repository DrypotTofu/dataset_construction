"""Regression tests for HWS recording health and the default capture profile."""
from __future__ import annotations

import ctypes
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from infrastructure.config.acquisition import load_config
from infrastructure.acquisition.hws.hws_capture import (
    HwsCapture,
    VideoFrame,
)
from infrastructure.acquisition.hws.hws_camera_worker import (
    FrameCallback,
    _callback_watchdog_expired,
)
from tests.support import REPO_ROOT, workspace_tmp


class HwsCaptureHealthTests(unittest.TestCase):
    def test_default_profile_decimates_both_endoscopes_to_30fps(self):
        config = load_config(REPO_ROOT / 'config' / 'acquisition/default.yaml')
        endoscopes = [source for source in config.sources
                      if source.get('type') == 'hws_camera_process']
        self.assertEqual({source['stream_id'] for source in endoscopes},
                         {'endoscope.left', 'endoscope.right'})
        for source in endoscopes:
            with self.subTest(stream=source['stream_id']):
                self.assertEqual(source['fps'], 60)
                self.assertEqual(source['target_fps'], 30)
                self.assertEqual(source['buffer_count'], 16)
                self.assertEqual(source['image_format'], 'jpg')

    def _stale_callback(self) -> FrameCallback:
        callback = FrameCallback(
            __import__('queue').Queue(), threading.Event(), warmup_s=0,
            target_fps=30, clock_offset_ns=0, source_fps=60)
        callback.last_callback_monotonic = 10.0
        return callback

    def test_stop_file_wins_over_watchdog_timeout(self):
        with workspace_tmp('hws_watchdog_') as root:
            stop_path = Path(root) / '.stop'
            stop_path.touch()
            args = SimpleNamespace(watchdog_s=5.0)
            with patch('infrastructure.acquisition.hws.'
                       'hws_camera_worker.time.monotonic', return_value=20.0):
                expired = _callback_watchdog_expired(
                    args, self._stale_callback(), stop_path)
            self.assertFalse(expired)

    def test_real_callback_timeout_still_fails(self):
        stop_path = Mock()
        stop_path.exists.return_value = False
        args = SimpleNamespace(watchdog_s=5.0)
        with patch('infrastructure.acquisition.hws.'
                   'hws_camera_worker.time.monotonic', return_value=20.0):
            expired = _callback_watchdog_expired(
                args, self._stale_callback(), stop_path)
        self.assertTrue(expired)

    def test_rejected_sdk_frame_skips_pixel_copy(self):
        capture = HwsCapture.__new__(HwsCapture)
        capture.dll = Mock()
        capture.dll.HWS_CreateVideoInput.return_value = 1
        capture.dll.HWS_CreateVideoRender.return_value = 2
        for method in ('HWS_SetVideoRenderConfig', 'HWS_SetVideoFrameCallback',
                       'HWS_SetVideoInputConfig', 'HWS_Connect', 'HWS_Start'):
            getattr(capture.dll, method).return_value = 0
        on_frame = Mock()
        frame_filter = Mock(return_value=False)
        capture.start(0, 2, 1, 60, on_frame, include_host_arrival=True,
                      frame_filter=frame_filter)

        pixels = (ctypes.c_ubyte * 8)(*range(8))
        frame = VideoFrame()
        frame.data[0] = ctypes.cast(pixels, ctypes.POINTER(ctypes.c_ubyte))
        frame.stride[0] = 8
        frame.width = 2
        frame.height = 1
        frame.timestamp100ns = 123
        frame.frameIndex = 7
        with patch('infrastructure.acquisition.hws.'
                   'hws_capture.np.ascontiguousarray') as copy:
            capture._callback_ref(ctypes.byref(frame), None)
        copy.assert_not_called()
        on_frame.assert_not_called()
        frame_filter.assert_called_once()
        self.assertEqual(frame_filter.call_args.args[:2], (123, 7))


if __name__ == '__main__':
    unittest.main()
