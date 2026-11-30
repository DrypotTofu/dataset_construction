"""Frontend-facing API/static contracts (review fixes, no browser needed)."""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from fastapi.testclient import TestClient

from tests.fixtures import build_synth_session
from tests.support import REPO_ROOT, cleanup, new_tmp_dir
from infrastructure.process.acquisition import AcquisitionJob, start_recording
from application.acquisition.control import AcquisitionRegistry
from infrastructure.acquisition import preflight as camera_service
from interfaces.web.app import create_app
from infrastructure.persistence.session_index import SessionIndex


class FrontendContractTests(unittest.TestCase):
    def setUp(self):
        self.root = new_tmp_dir('frontend_')
        self.session = build_synth_session(self.root, frames=24).session
        self.client = TestClient(create_app(index=SessionIndex(self.root)))

    def tearDown(self):
        cleanup(self.root)

    def test_session_payload_has_health_and_revision_fields(self):
        response = self.client.get('/api/sessions')
        self.assertEqual(response.status_code, 200)
        info = response.json()['sessions'][0]
        for key in ('has_alignment', 'n_rows', 'alignment_revision',
                    'annotation_revision', 'alignment_quality_ok', 'stale'):
            self.assertIn(key, info)
        self.assertTrue(info['has_alignment'])
        self.assertGreater(info['n_rows'], 0)

    def test_picker_count_matches_sidebar_list(self):
        listing = self.client.get('/api/fs/list', params={'path': str(self.root)})
        self.assertEqual(listing.status_code, 200)
        sessions = self.client.get('/api/sessions').json()['sessions']
        self.assertEqual(listing.json()['n_sessions'], len(sessions))
        self.assertTrue(listing.json()['entries'][0]['is_session'])

    def test_core_frontend_assets_are_served_in_order(self):
        index = self.client.get('/').text
        core = index.index('core/events.js')
        app = index.index('app.js')
        review = index.index('workbench/index.js')
        self.assertLess(core, app)
        self.assertLess(app, review)
        for name in ('core/events.js', 'core/request-gate.js',
                     'core/draft-guard.js', 'core/session-store.js',
                     'core/job-store.js', 'workbench/fragments.js', 'workbench/index.js'):
            response = self.client.get('/' + name)
            self.assertEqual(response.status_code, 200, name)
            self.assertGreater(len(response.text), 100, name)

    def test_alignment_row_payload_uses_string_nanoseconds(self):
        name = self.session.name
        response = self.client.get(f'/api/v1/sessions/{name}/alignment/row/0')
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIsInstance(payload['timestamp_ns'], str)
        self.assertIsInstance(payload['grid_step_ns'], str)
        for match in payload['frame']['streams'].values():
            if match.get('auto_timestamp_ns') is not None:
                self.assertIsInstance(match['auto_timestamp_ns'], str)

    def test_adjustment_preview_serves_temporary_frames_without_revision(self):
        import struct

        name = self.session.name
        base = f'/api/v1/sessions/{name}/alignment'
        grid = self.client.get(base + '/row/8').json()
        match = grid['frame']['streams']['endoscope.main']
        target = int(match['aligned_timestamp_ns']) - 20_000_000
        response = self.client.post(base + '/adjustments/preview', json={
            'base_revision': grid['revision'], 'scope': 'stream', 'group_id': None,
            'stream_id': 'endoscope.main', 'anchor_sample_id': match['sample_id'],
            'target_robot_timestamp_ns': target, 'window_ns': 300_000_000,
        })
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        rows = preview['window_rows']
        self.assertEqual([item['row'] for item in rows],
                         list(range(rows[0]['row'], rows[0]['row'] + len(rows))))
        selected = rows[:2]
        batch = self.client.post(base + '/preview/batch-bin', json={
            'stream_id': 'endoscope.main', 'max_width': 320,
            'frames': [{'row': item['row'],
                        'sample_id': item['streams']['endoscope.main']['sample_id']}
                       for item in selected],
        })
        self.assertEqual(batch.status_code, 200, batch.text)
        data = batch.content
        count = struct.unpack_from('<i', data)[0]
        self.assertEqual(count, 2)
        offset = 4
        for expected in selected:
            row, length = struct.unpack_from('<ii', data, offset)
            offset += 8
            jpeg = data[offset:offset + length]
            offset += length
            self.assertEqual(row, expected['row'])
            self.assertTrue(jpeg.startswith(b'\xff\xd8') and jpeg.endswith(b'\xff\xd9'))
        self.assertEqual(offset, len(data))
        self.assertEqual(self.client.get(base + '/revisions').json()['current'], 0)
        self.assertFalse((self.session / 'alignment' / 'current.json').exists())

    def test_camera_stage_preview_links_both_wrists_and_rejects_single_wrist(self):
        base = f'/api/v1/sessions/{self.session.name}/alignment'
        grid = self.client.get(base + '/row/8').json()
        wrist = grid['frame']['streams']['wrist.arm_1']
        reference = grid['frame']['streams']['endoscope.main']
        draft = {
            'base_revision': grid['revision'], 'scope': 'wrist_group',
            'stage': 'camera', 'group_id': None, 'stream_id': 'wrist.arm_1',
            'anchor_sample_id': wrist['sample_id'],
            'target_robot_timestamp_ns': int(reference['aligned_timestamp_ns']) + 20_000_000,
            'window_ns': 300_000_000,
        }
        response = self.client.post(base + '/adjustments/preview', json=draft)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['affected_stream_ids'],
                         ['wrist.arm_1', 'wrist.arm_3'])
        self.assertEqual(self.client.get(base + '/revisions').json()['current'], 0)

        response = self.client.post(base + '/adjustments/preview',
                                    json={**draft, 'scope': 'stream'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('wrist_group', response.text)
        self.assertEqual(self.client.get(base + '/revisions').json()['current'], 0)

    def test_workbench_auto_alignment_starts_pipeline_without_app_reimport(self):
        endpoint = f'/api/v1/sessions/{self.session.name}/workbench/alignment/auto'
        job = {'id': 'alignment-test', 'kind': 'alignment-auto', 'status': 'running'}
        with (patch('interfaces.web.routers.workbench._acquisition.running',
                    return_value=False),
              patch('interfaces.web.routers.workbench._pipeline.start',
                    return_value=job) as start):
            response = self.client.post(endpoint, json={})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json(), job)
        self.assertEqual(start.call_args.args[2],
                         ['interfaces.cli', 'adjust', 'auto',
                          '--session', str(self.session)])

        with (patch('interfaces.web.routers.workbench._acquisition.running',
                    return_value=True),
              patch('interfaces.web.routers.workbench._pipeline.start') as start):
            response = self.client.post(endpoint, json={})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('采集期间', response.json()['detail'])
        start.assert_not_called()

    def test_workbench_review_models_default_to_operator(self):
        from interfaces.web.routers.workbench import AlignmentReview, QualityDecision

        alignment = AlignmentReview(key='key', streams=['endoscope.main'])
        quality = QualityDecision(key='key', episode_id='ep0', decision='passed')
        self.assertEqual(alignment.reviewer, 'operator')
        self.assertEqual(quality.reviewer, 'operator')

    def test_motion_reads_joint_angles_from_raw_robot_for_legacy_alignment(self):
        import csv
        from infrastructure.persistence import session_layout as sl

        # Simulate early sessions: alignment has no joints, while the original
        # TwinCAT CSVs still contain all 12 values for each arm.
        paths = sl.find_per_arm_robot_pose_csvs(self.session)
        self.assertEqual(set(paths), {1, 2, 3, 4})
        raw_row_counts = {}
        for arm, path in paths.items():
            with path.open(encoding='utf-8', newline='') as fh:
                reader = csv.DictReader(fh)
                rows = list(reader)
                fields = list(reader.fieldnames or [])
            raw_row_counts[arm] = len(rows)
            fields.extend(f'joint_{joint}' for joint in range(1, 13))
            for row_index, row in enumerate(rows):
                for joint in range(1, 13):
                    row[f'joint_{joint}'] = str(arm * 100 + joint + row_index * 0.25)
            with path.open('w', encoding='utf-8', newline='') as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)

        response = self.client.get(
            f'/api/sessions/{self.session.name}/alignment?points=50')
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload['joint_units'], 'deg')
        self.assertEqual(set(payload['joints']), {'arm1', 'arm2', 'arm3', 'arm4'})
        self.assertIn('dpos', payload)  # compatibility; no longer drawn by app.js
        for arm in range(1, 5):
            series = payload['joints'][f'arm{arm}']
            self.assertEqual(set(series), {f'joint_{joint}' for joint in range(1, 13)})
            for joint, values in series.items():
                self.assertEqual(len(values), len(payload['rows']))
                finite = [value for value in values if value is not None]
                self.assertTrue(finite, (arm, joint))
                number = int(joint.split('_')[1])
                self.assertGreaterEqual(min(finite), arm * 100 + number)
                self.assertLess(max(finite), arm * 100 + number
                                + raw_row_counts[arm] * 0.25 + 1)

    def test_acquisition_configs_expose_mtime_for_preflight_fingerprint(self):
        response = self.client.get('/api/acquisition/configs')
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['start_checks'])
        self.assertEqual(Path(payload['launcher']), REPO_ROOT / 'start_web_platform.bat')
        configs = payload['configs']
        self.assertTrue(configs)
        self.assertEqual(configs[0]['name'], 'default.yaml')
        self.assertTrue(all('mtime_ns' in item for item in configs))
        names = {item['name'] for item in configs}
        self.assertLessEqual({
            'default.yaml', 'collect_example.yaml', 'endoscope_1080p30.yaml',
            'endoscope_only_1080p30.yaml'}, names)
        self.assertNotIn('task_hierarchy.yaml', names)
        rejected = {item['name'] for item in payload['rejected_configs']}
        self.assertEqual(rejected, set())

    def test_acquisition_configs_rescan_and_reject_invalid_yaml(self):
        config_dir = self.root / 'acq_configs'
        config_dir.mkdir()
        source_dir = REPO_ROOT / 'config' / 'acquisition'
        (config_dir / 'default.yaml').write_bytes(
            (source_dir / 'default.yaml').read_bytes())
        (config_dir / 'task_hierarchy.yaml').write_text(
            'version: 2\ntasks: []\n', encoding='utf-8')
        (config_dir / 'broken.yaml').write_text('sources: [\n', encoding='utf-8')
        with patch('interfaces.web.app.ACQ_CONFIG_DIR', config_dir):
            first = self.client.get('/api/acquisition/configs').json()
            self.assertEqual([c['name'] for c in first['configs']], ['default.yaml'])
            self.assertEqual({c['name'] for c in first['rejected_configs']},
                             {'task_hierarchy.yaml', 'broken.yaml'})

            # A valid config added while the server is running appears on the
            # next panel load; no process restart or source-code edit is needed.
            (config_dir / 'endoscope_only_1080p30.yaml').write_bytes(
                (source_dir / 'examples' / 'endoscope_only_1080p30.yaml').read_bytes())
            second = self.client.get('/api/acquisition/configs').json()
            self.assertEqual({c['name'] for c in second['configs']},
                             {'default.yaml', 'endoscope_only_1080p30.yaml'})

    def test_failed_stop_flag_write_keeps_recording_retryable(self):
        proc = Mock()
        proc.poll.return_value = None
        stop_flag = self.root / 'recording.stop'
        with patch('infrastructure.process.acquisition.threading.Thread.start'):
            job = AcquisitionJob('capture', Path('acquisition/default.yaml'), 'recording',
                                 self.root / 'recording.log', stop_flag, proc, True,
                                 str(self.root))
        job.state = 'recording'
        job.recording_at = job.started_at
        with patch.object(job, '_wait_for_start_marker', return_value=True) as wait:
            with patch.object(Path, 'write_text', side_effect=OSError('disk denied')):
                failure = job.request_stop()
            self.assertEqual(failure['state'], 'recording')
            self.assertIn('disk denied', failure['error'])
            self.assertTrue(job.status()['recording'])
            self.assertIsNone(job.status()['error'])
            self.assertFalse(stop_flag.exists())

            with patch('infrastructure.process.acquisition.STOP_WAIT_S', 0):
                first = job.request_stop()
                duplicate = job.request_stop()
            self.assertTrue(first['still_running'])
            self.assertTrue(duplicate['still_running'])
            self.assertTrue(stop_flag.is_file())
            self.assertEqual(wait.call_count, 2)

    def test_recording_gate_reuses_devices_and_rechecks_disk_and_name(self):
        config = 'config/acquisition/default.yaml'
        registry = AcquisitionRegistry(camera_service.preflight, start_recording)
        disk = {'ok': True, 'detail': 'sufficient space', 'available_minutes': 10}
        sdk_error = RuntimeError('Could not load MVS SDK from sdk: MvCameraControl.dll')

        def grab(source):
            if source['stream_id'] == 'wrist.arm_1':
                raise sdk_error
            return np.zeros((2, 3, 3), dtype=np.uint8)

        start = {'config': config, 'name': 'web-acq-test', 'reserve_minutes': 2}
        target = {'config': config, 'session_name': start['name'], 'reserve_minutes': 2}
        with (patch('interfaces.web.app._acquisition', registry),
              patch.object(camera_service, 'session_dir_for',
                           side_effect=lambda base, name: self.root / name),
              patch.object(camera_service, 'sdk_frame', side_effect=grab) as camera,
              patch.object(camera_service, '_robot_check',
                           return_value={'ok': True, 'detail': 'ADS ready'}) as robot,
              patch.object(camera_service, '_disk_check', return_value=disk) as storage,
              patch('infrastructure.process.acquisition.subprocess.Popen') as launch):
            failed = self.client.post('/api/acquisition/start', json=start)
            self.assertEqual(failed.status_code, 422, failed.text)
            checks = failed.json()['detail']['preflight']['checks']
            cameras = next(c for c in checks if c['id'] == 'cameras')['devices']
            self.assertEqual([c['status'] for c in cameras], ['ok', 'ok', 'fail', 'ok'])
            self.assertEqual(cameras[2]['summary'], 'MVS 运行库加载失败')
            self.assertIn('MvCameraControl.dll', cameras[2]['detail'])
            launch.assert_not_called()
            preview = self.client.get('/api/acquisition/cameras/preview', params={
                'config': config, 'stream': 'wrist.arm_1',
            })
            self.assertEqual(preview.status_code, 422, preview.text)
            self.assertEqual(preview.json()['detail']['summary'], cameras[2]['summary'])

            camera.side_effect = None
            camera.return_value = np.zeros((2, 3, 3), dtype=np.uint8)
            probe = self.client.post('/api/acquisition/preflight', json=target)
            self.assertTrue(probe.json()['ok'], probe.text)
            camera.reset_mock()
            robot.reset_mock()
            storage.reset_mock()

            name_check = self.client.post('/api/acquisition/preflight', json={
                **target, 'target': 'name', 'session_name': self.session.name,
            }).json()
            self.assertEqual(name_check['failed'], ['name'])
            storage.assert_not_called()
            disk_check = self.client.post('/api/acquisition/preflight',
                                          json={**target, 'target': 'disk'}).json()
            self.assertEqual(disk_check['disk']['available_minutes'], 10)
            self.assertNotIn('name', [c['id'] for c in disk_check['checks']])
            camera.assert_not_called()
            robot.assert_not_called()

            storage.return_value = {'ok': False, 'detail': 'insufficient space'}
            blocked = self.client.post('/api/acquisition/start', json=start)
            self.assertEqual(blocked.json()['detail']['preflight']['failed'], ['disk'])
            storage.return_value = disk
            blocked = self.client.post('/api/acquisition/start',
                                       json={**start, 'name': self.session.name})
            self.assertEqual(blocked.json()['detail']['preflight']['failed'], ['name'])
            launch.assert_not_called()
            camera.assert_not_called()
            robot.assert_not_called()

            with (patch('interfaces.web.app.ACQ_STOP_DIR', self.root),
                  patch('infrastructure.process.acquisition.AcquisitionJob') as job):
                job.return_value.status.return_value = {'state': 'starting'}
                launched = self.client.post('/api/acquisition/start', json=start)
            self.assertEqual(launched.status_code, 200, launched.text)
            self.assertTrue(launched.json()['preflight']['ok'])
            launch.assert_called_once()
            camera.assert_not_called()
            robot.assert_not_called()


if __name__ == '__main__':
    unittest.main()
