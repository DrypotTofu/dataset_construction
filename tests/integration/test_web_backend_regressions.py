import base64
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from tests.fixtures import build_synth_session
from tests.support import workspace_tmp
from infrastructure.video import images_to_video
from infrastructure.persistence.lineage import read_lineage
from infrastructure.process import auto_alignment as align_service
from interfaces.web.app import _busy_reason
from infrastructure.video.frames import PREVIEW_MAX_W, FrameService, PreloadRegistry
from infrastructure.process.pipeline import PipelineJobs
from infrastructure.runtime_paths import job_state_dir
from infrastructure.persistence.session_admin import delete_session, restore_from_trash
from infrastructure.persistence.session_index import SessionIndex


class WebBackendRegressionTests(unittest.TestCase):
    def test_preload_caches_the_entire_grid_and_reports_missing_frames(self):
        with workspace_tmp() as root:
            session = root / 'preload'
            camera = 'endoscope.left'
            (session / camera).mkdir(parents=True)
            (session / 'session.json').write_text(
                json.dumps({'capture_streams': [{'stream_id': camera}]}), encoding='utf-8')
            grid = session / 'alignment' / 'auto' / 'grid.csv'
            grid.parent.mkdir(parents=True)
            grid.write_text('endoscope_left.filename\n' + 'frame.png\n' * 81 + 'missing.png\n',
                            encoding='utf-8')
            self.assertTrue(cv2.imwrite(str(session / camera / 'frame.png'),
                                       np.zeros((12, 16, 3), dtype=np.uint8)))
            frames = FrameService(SessionIndex(root))
            registry = PreloadRegistry()

            def preload():
                status = registry.start(frames, session.name)
                deadline = time.monotonic() + 10
                while status['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
                    status = registry.status(session.name)
                return status

            status = preload()
            self.assertEqual((status['status'], status['current'], status['total']),
                             ('error', 81, 82))
            _, cache = frames.snapshot(session.name)
            self.assertEqual(status['log'], str(cache / 'preload.log'))
            log = cache / 'preload.log'
            self.assertTrue(log.is_file())
            self.assertIn('结束：81/82 帧', log.read_text(encoding='utf-8'))
            self.assertTrue((cache / camera / f'w{PREVIEW_MAX_W}' / '80.jpg').is_file())
            self.assertTrue(cv2.imwrite(str(session / camera / 'missing.png'),
                                       np.zeros((12, 16, 3), dtype=np.uint8)))
            status = preload()
            self.assertEqual((status['status'], status['current'], status['total']),
                             ('done', 82, 82))
            self.assertIn('结束：82/82 帧', log.read_text(encoding='utf-8'))

            cached_frame = cache / camera / f'w{PREVIEW_MAX_W}' / '80.jpg'
            cached_frame.write_bytes(b'\xff\xd8truncated')
            status = preload()
            self.assertEqual((status['status'], status['current'], status['total']),
                             ('done', 82, 82))
            repaired = cv2.imdecode(np.frombuffer(cached_frame.read_bytes(), dtype=np.uint8), 1)
            self.assertIsNotNone(repaired)

    def test_same_second_trash_entries_restore_the_original_name(self):
        with workspace_tmp() as root:
            index = SessionIndex(root)
            name = 'capture_20261125_182930'
            results = []
            with patch('infrastructure.persistence.session_admin.time.strftime',
                       return_value='20261126_123456'):
                for sequence in range(3):
                    session = build_synth_session(root, frames=4, name=name).session
                    (session / 'sequence').write_text(str(sequence), encoding='utf-8')
                    results.append(delete_session(index, name, confirm=True))
            self.assertEqual(len({result['trash_entry'] for result in results}), 3)
            for sequence, result in enumerate(results):
                self.assertEqual((Path(result['trashed_to']) / 'sequence').read_text(
                    encoding='utf-8'), str(sequence))

            restored = restore_from_trash(index, results[2]['trash_entry'])
            self.assertEqual(restored['name'], name)
            self.assertEqual((Path(restored['restored']) / 'sequence').read_text(
                encoding='utf-8'), '2')
            with self.assertRaises(ValueError):
                restore_from_trash(index, results[1]['trash_entry'])

            for entry in ('old_capture_20261126_123456', 'other_capture_20261126_123456_123'):
                (root / '_trash' / entry).mkdir()
            self.assertEqual(restore_from_trash(index, 'old_capture_20261126_123456')['name'],
                             'old_capture')
            self.assertEqual(restore_from_trash(index, 'other_capture_20261126_123456_123')['name'],
                             'other_capture')

    def test_batch_and_cache_use_the_same_grid_during_a_revision_switch(self):
        with workspace_tmp() as temp:
            root = Path(temp)
            session = root / 'capture'
            stream = 'endoscope.left'
            (session / stream).mkdir(parents=True)
            (session / 'session.json').write_text(
                json.dumps({'capture_streams': [{'stream_id': stream}]}), encoding='utf-8')
            alignment = session / 'alignment'
            pointer = alignment / 'current.json'
            for folder, name, pixel in [('auto', 'old.png', 10),
                                        ('revisions/v0001', 'new.png', 230)]:
                grid = alignment / folder / 'grid.csv'
                grid.parent.mkdir(parents=True)
                grid.write_text(f'endoscope_left.filename\n{name}\n{name}\n', encoding='utf-8')
                self.assertTrue(cv2.imwrite(str(session / stream / name),
                                           np.full((32, 64, 3), pixel, dtype=np.uint8)))
            index = SessionIndex(root)
            frames = FrameService(index)
            read_grid = index.frame_grid

            def activate_after_read(*args, **kwargs):
                snapshot = read_grid(*args, **kwargs)
                pointer.write_text('{"revision": 1}', encoding='utf-8')
                return snapshot

            def pixel(payload):
                return int(cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), 1).mean())

            with patch.object(index, 'frame_grid', side_effect=activate_after_read) as lookup:
                batch = frames.batch(session.name, stream, [0, 1])
                self.assertEqual(lookup.call_count, 1)
                self.assertEqual([pixel(base64.b64decode(data.split(',', 1)[1]))
                                  for data in batch.values()], [10, 10])
            self.assertEqual(pixel(frames.jpeg(session.name, stream, 0)), 230)
            pointer.unlink()
            self.assertEqual(pixel(frames.jpeg(session.name, stream, 0)), 10)

    def test_auto_alignment_is_pinned_to_its_root_and_blocks_mutations(self):
        with workspace_tmp() as temp:
            root = Path(temp)
            first, second = root / 'one', root / 'two'
            session = first / 'same'
            (session / 'camera_arm_2').mkdir(parents=True)
            (session / 'camera_arm_2/metadata.csv').touch()
            (second / session.name).mkdir(parents=True)
            index = SessionIndex(first)
            with (patch.object(align_service, '_robot_arms_available', return_value=True),
                  patch.object(align_service.threading, 'Thread') as worker,
                  patch('interfaces.web.app._pipeline.running_jobs', return_value=[]),
                  patch('interfaces.web.app._acquisition.running', return_value=False)):
                self.assertEqual(align_service.start_alignment(index, session.name)['status'], 'started')
                align_service.start_alignment(index, session.name)
                self.assertEqual(worker.call_count, 1)
                self.assertFalse(hasattr(align_service, '_jobs'))
                self.assertIn('自动对齐: same', _busy_reason(index.root))
                with self.assertRaisesRegex(ValueError, '正在生成对齐表'):
                    delete_session(index, session.name, confirm=True)
                index.set_root(second)
                self.assertEqual(align_service.alignment_status(second / session.name)['status'], 'idle')
                running = align_service.alignment_status(session)
                job_path = job_state_dir(first, 'alignment') / 'jobs' / f"{running['job_id']}.json"
                self.assertTrue(job_path.is_file())
                self.assertTrue(Path(running['log']).is_file())
                job = worker.call_args.kwargs
                with patch.object(align_service, 'build_camera_anchor_alignment',
                                  side_effect=ValueError('test only')) as align:
                    job['target'](*job['args'])
                self.assertEqual(align.call_args.args[0], session.resolve())
                status = align_service.alignment_status(session)
                self.assertEqual(status['status'], 'error')
                self.assertEqual(status['error'], 'test only')
                self.assertIn('test only', Path(status['log']).read_text(encoding='utf-8'))

    def test_preview_job_publishes_its_video_lineage(self):
        with workspace_tmp() as temp:
            root = Path(temp)
            session = build_synth_session(root, frames=24).session
            logs = root / '_web_logs'
            jobs = PipelineJobs()
            job = jobs.start('video', 'preview', ['infrastructure.video.images_to_video', '--session',
                                                 str(session)], logs, session=session)
            deadline = time.monotonic() + 20
            while job['status'] == 'running' and time.monotonic() < deadline:
                time.sleep(0.05)
                job = jobs.status(job['id'], logs)
            self.assertEqual(job['status'], 'done', jobs.log_tail(job['id'], logs))
            preview = session / 'previews'
            record = read_lineage(preview / 'lineage.json').artifact
            self.assertEqual(record.job_id, job['id'])
            files = record.extra['files']
            self.assertEqual(len(files), 3)
            self.assertTrue(all((preview / file).is_file() for file in files))

    def test_failed_preview_publication_keeps_the_previous_complete_set(self):
        with workspace_tmp() as root:
            session = build_synth_session(root, frames=24).session
            preview = session / 'previews'
            lineage_path = preview / 'lineage.json'

            def write_preview(_source, output, *_args, **_kwargs):
                output.write_bytes(b'old')

            with patch.object(images_to_video, 'write_video_rows', side_effect=write_preview):
                images_to_video.aligned_session_videos(session, 'mp4v', False)
                original_lineage = lineage_path.read_bytes()
                original_files = read_lineage(lineage_path).artifact.extra['files']
                original_generations = set((preview / 'generations').iterdir())
                with patch('infrastructure.persistence.lineage.write_lineage',
                           side_effect=OSError('simulated publication failure')):
                    with self.assertRaisesRegex(OSError, 'publication failure'):
                        images_to_video.aligned_session_videos(session, 'mp4v', False)
                self.assertEqual(lineage_path.read_bytes(), original_lineage)
                self.assertEqual(set((preview / 'generations').iterdir()), original_generations)
                self.assertTrue(all((preview / file).read_bytes() == b'old'
                                    for file in original_files))
