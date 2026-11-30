"""Acquisition polling must not reread logs or enumerate every recorded frame."""
from __future__ import annotations

import csv
import json
import queue
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from infrastructure.acquisition.capture_status import (
    CaptureStatusTracker, read_capture_status,
)
from infrastructure.acquisition.frame_writer import writer_loop
from infrastructure.process.acquisition import AcquisitionJob
from tests.support import workspace_tmp


class AcquisitionStatusIOTests(unittest.TestCase):
    def make_job(self, root: Path) -> AcquisitionJob:
        proc = Mock()
        proc.poll.return_value = None
        with patch('infrastructure.process.acquisition.threading.Thread.start'):
            return AcquisitionJob('io-test', Path('acquisition/default.yaml'), 'recording',
                                  root / 'recording.log', root / 'recording.stop',
                                  proc, False, str(root), ('camera_arm_1',))

    def test_log_is_incremental_and_keeps_partial_utf8_lines(self):
        with workspace_tmp('acq_log_io_') as root:
            session = root / 'recording'
            log = root / 'recording.log'
            job = self.make_job(root)
            log.write_text(f'=== ACQ SESSION recording DIR {session}\n'
                           '=== ACQ RECORDING STARTED\n  [recording] robot=2\n',
                           encoding='utf-8')
            job.refresh()
            first_offset = job._log_offset
            self.assertGreater(first_offset, 0)
            self.assertEqual(job._samples, {'robot': 2})
            self.assertEqual(job.state, 'recording')

            with log.open('ab') as handle:
                handle.write(b'  [recording] robot=5\nRuntimeError: \xe7')
            job.refresh()
            self.assertGreater(job._log_offset, first_offset)
            self.assertEqual(job._samples['robot'], 5)
            self.assertEqual(job._warnings, [])
            with log.open('ab') as handle:
                handle.write(b'\x9b\xb8' + '机\n=== ACQ RECORDING STOP'.encode('utf-8'))
            job.refresh()
            self.assertEqual(len(job._warnings), 1)
            self.assertIn('相机', job._warnings[0])
            self.assertEqual(job.state, 'recording')
            with log.open('ab') as handle:
                handle.write(b'PED\n')
            job.refresh()
            self.assertEqual(job.state, 'stopping')
            final_offset = job._log_offset
            job.refresh()
            self.assertEqual(job._log_offset, final_offset)
            self.assertEqual(len(job._warnings), 1)

    def test_sidecar_replaces_recursive_camera_frame_scan(self):
        with workspace_tmp('acq_size_io_') as root:
            session = root / 'recording'
            camera = session / 'camera_arm_1'
            camera.mkdir(parents=True)
            (camera / 'frame.jpg').write_bytes(b'1234567890')
            (camera / 'metadata.csv').write_text('meta\n', encoding='utf-8')
            (camera / 'capture_status.json').write_text(json.dumps({
                'version': 1, 'stream_id': 'camera_arm_1',
                'frames': 12345, 'bytes_written': 10,
            }), encoding='utf-8')
            job = self.make_job(root)
            with patch.object(job, '_directory_size', wraps=job._directory_size) as legacy_scan:
                job._sample_size(force=True)
            legacy_scan.assert_not_called()
            self.assertEqual(job._camera_frames, {'camera_arm_1': 12345})
            self.assertGreaterEqual(job._bytes_written, 15)

    def test_writer_publishes_final_aggregate_without_per_frame_fsync(self):
        with workspace_tmp('acq_writer_status_') as root:
            frames = queue.Queue()
            frames.put((0, 1_000_000_000, 1_000_000_001,
                        np.zeros((4, 6, 3), dtype=np.uint8)))
            stop = threading.Event()
            stop.set()
            status = CaptureStatusTracker(root, 'camera_arm_1', interval_s=3600)
            with (root / 'metadata.csv').open('w', encoding='utf-8', newline='') as handle:
                writer_loop(frames, stop, root, 'camera_arm_1', 'png', 6, 4,
                            meta_writer=csv.writer(handle), meta_lock=threading.Lock(),
                            status=status)
            saved = read_capture_status(root)
            self.assertIsNotNone(saved)
            self.assertEqual(saved['frames'], 1)
            self.assertEqual(saved['bytes_written'], (root / 'camera_arm_1_00000000_1000000000.png').stat().st_size)


if __name__ == '__main__':
    unittest.main()
