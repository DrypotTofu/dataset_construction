import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.fixtures.synth_session import build_synth_session, stereo_bindings
from infrastructure.config.acquisition import load_config
from infrastructure.acquisition.hws.hws_capture import HwsError, resolve_device_index
from infrastructure.acquisition.mvs import mvs_capture
from infrastructure.acquisition.mvs.mvs_capture import ExposureEvents, MVSCapture, MVSError
from application.acquisition.session import SessionConfig
from infrastructure.acquisition.registry import create_session
from infrastructure.persistence.session_reader import SessionReadError, build_session_manifest
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.input_snapshot import input_snapshot
from infrastructure.video.frames import FrameService
from infrastructure.persistence.session_index import SessionIndex


class SDKCaptureTests(unittest.TestCase):
    def test_default_config_and_selectors(self):
        config_dir = Path(__file__).resolve().parents[2] / 'config'
        for filename, endoscope_size in (
                ('acquisition/default.yaml', (1280, 720)),
                ('acquisition/examples/endoscope_1080p30.yaml', (1920, 1080))):
            with self.subTest(config=filename):
                config = load_config(config_dir / filename)
                sources = config.sources
                self.assertEqual(config.processing, {'alignment_fps': 30,
                                                     'max_match_gap_ms': 18, 'chunk_steps': 60})
                self.assertEqual({s['stream_id']: s.get('device_name') or s.get('ip_address')
                                  for s in sources if s.get('stream_id')},
                                 {'endoscope.left': 'HDPro1', 'endoscope.right': 'HDPro2',
                                  'wrist.arm_1': '169.254.94.1', 'wrist.arm_3': '169.254.25.1'})
                endoscopes = [s for s in sources if s['type'] == 'hws_camera_process']
                source_fps = 60 if filename == 'acquisition/default.yaml' else 30
                self.assertEqual([(s['width'], s['height'], s['fps']) for s in endoscopes],
                                 [(*endoscope_size, source_fps), (*endoscope_size, source_fps)])
                if filename == 'acquisition/default.yaml':
                    self.assertEqual([s['target_fps'] for s in endoscopes], [30, 30])
                wrists = [s for s in sources if s['type'] == 'mvs_camera_process']
                self.assertEqual([s['timestamp_policy'] for s in wrists],
                                 ['exposure_end', 'exposure_end'])
                self.assertEqual([(s['width'], s['height'], s['fps']) for s in wrists],
                                 [(1280, 720, 30), (1280, 720, 30)])
        devices = [{'index': 1, 'name': 'HDPro 2', 'id': 'right'},
                   {'index': 9, 'name': 'HDPro 1', 'id': 'left'}]
        self.assertEqual(resolve_device_index(devices, 'HDPro1'), 9)
        with self.assertRaises(HwsError):
            resolve_device_index(devices, 'HDPro')

    def test_hardware_sync_config_uses_shared_line0_without_changing_default(self):
        config_dir = Path(__file__).resolve().parents[2] / 'config'
        sources = load_config(config_dir / 'acquisition/examples/hardware_sync_30hz.yaml').sources
        wrists = [s for s in sources if s['type'] == 'mvs_camera_process']
        self.assertEqual([(s['trigger_mode'], s['trigger_source'],
                           s['trigger_activation']) for s in wrists],
                         [('hardware', 'Line0', 'RisingEdge')] * 2)
        default_sources = load_config(config_dir / 'acquisition/default.yaml').sources
        self.assertTrue(all('trigger_mode' not in s for s in default_sources
                            if s['type'] == 'mvs_camera_process'))

    def test_endoscope_only_config_includes_robot_ads(self):
        path = Path(__file__).resolve().parents[2] / 'config' / 'acquisition/examples/endoscope_only_1080p30.yaml'
        sources = load_config(path).sources
        self.assertEqual(len([s for s in sources if s['type'] == 'hws_camera_process']), 2)
        self.assertFalse([s for s in sources if s['type'] == 'mvs_camera_process'])
        robot = [s for s in sources if s['type'] == 'twincat']
        self.assertEqual(len(robot), 1)
        self.assertEqual(robot[0]['ams_net_id'], '169.254.226.99.1.1')
        self.assertEqual(robot[0]['ams_port'], 851)

    def test_mvs_loader_preloads_configured_runtime_by_full_path(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'MvImport'
            folder.mkdir()
            (folder / 'MvCameraControl_class.py').touch()
            runtime = Path(root) / 'Runtime' / 'Win64_x64'
            runtime.mkdir(parents=True)
            dll = runtime / 'MvCameraControl.dll'
            dll.touch()
            sdk = object()
            with (patch.dict('os.environ', {'DATACOLLECTION_MVS_RUNTIME': str(runtime)}),
                  patch.object(mvs_capture, '_mvs_dll_handle', None),
                  patch.object(mvs_capture.ct, 'WinDLL', return_value=object()) as preload,
                  patch.object(mvs_capture.importlib, 'import_module', return_value=sdk)):
                self.assertIs(mvs_capture.load_sdk(str(folder)), sdk)
                preload.assert_called_once_with(str(dll))

    def test_mvs_start_applies_resolution_and_fps(self):
        capture = MVSCapture.__new__(MVSCapture)
        capture.sdk = SimpleNamespace(
            MV_TRIGGER_MODE_OFF=0, MV_GrabStrategy_OneByOne=1,
            MVCC_FLOATVALUE=lambda: SimpleNamespace(fCurValue=60.0))
        capture.cam = MagicMock()
        capture.cam.MV_CC_GetOptimalPacketSize.return_value = 0
        for name in ('MV_CC_SetEnumValue', 'MV_CC_SetIntValue',
                     'MV_CC_SetBoolValue', 'MV_CC_SetFloatValue',
                     'MV_CC_GetFloatValue', 'MV_CC_SetImageNodeNum',
                     'MV_CC_SetGrabStrategy', 'MV_CC_StartGrabbing'):
            getattr(capture.cam, name).return_value = 0
        capture._integer = MagicMock(return_value=100_000_000)
        capture.latch = MagicMock(return_value=(1, 10, 10))
        capture.grabbing = False

        capture.start(timestamp_policy='device_frame',
                      width=1080, height=720, fps=60)

        capture.cam.MV_CC_SetIntValue.assert_any_call('Width', 1080)
        capture.cam.MV_CC_SetIntValue.assert_any_call('Height', 720)
        capture.cam.MV_CC_SetBoolValue.assert_called_once_with(
            'AcquisitionFrameRateEnable', True)
        capture.cam.MV_CC_SetFloatValue.assert_called_once_with(
            'AcquisitionFrameRate', 60)
        self.assertEqual(capture.frame_period_ticks, round(100_000_000 / 60))

    def test_mvs_hardware_trigger_uses_line0_and_restores_safe_mode(self):
        capture = MVSCapture.__new__(MVSCapture)
        capture.sdk = SimpleNamespace(
            MV_TRIGGER_MODE_OFF=0, MV_TRIGGER_MODE_ON=1,
            MV_GrabStrategy_OneByOne=1,
            MVCC_FLOATVALUE=lambda: SimpleNamespace(fCurValue=30.0))
        capture.cam = MagicMock()
        capture.cam.MV_CC_GetOptimalPacketSize.return_value = 0
        for name in ('MV_CC_SetEnumValue', 'MV_CC_SetEnumValueByString',
                     'MV_CC_SetIntValue', 'MV_CC_SetBoolValue',
                     'MV_CC_SetFloatValue', 'MV_CC_GetFloatValue',
                     'MV_CC_SetImageNodeNum', 'MV_CC_SetGrabStrategy',
                     'MV_CC_StartGrabbing', 'MV_CC_StopGrabbing',
                     'MV_CC_CloseDevice', 'MV_CC_DestroyHandle'):
            getattr(capture.cam, name).return_value = 0
        capture._integer = MagicMock(return_value=100_000_000)
        capture.latch = MagicMock(return_value=(1, 10, 10))
        capture.grabbing = False
        capture.previous_packet_delay = None
        capture.trigger_restore_required = False

        capture.start(timestamp_policy='device_frame', fps=30,
                      trigger_mode='hardware', trigger_source='Line0',
                      trigger_activation='RisingEdge')

        capture.cam.MV_CC_SetEnumValueByString.assert_any_call('TriggerSource', 'Line0')
        capture.cam.MV_CC_SetEnumValueByString.assert_any_call(
            'TriggerActivation', 'RisingEdge')
        capture.cam.MV_CC_SetEnumValue.assert_any_call('TriggerMode', 1)
        self.assertTrue(capture.trigger_restore_required)
        capture.__exit__(None, None, None)
        capture.cam.MV_CC_SetEnumValue.assert_called_with('TriggerMode', 0)
        self.assertFalse(capture.trigger_restore_required)

    def test_exposure_end_requires_exact_block_id(self):
        events = ExposureEvents()
        events.add(22, 1008, 4000)
        events.add(21, 1000, 5000)
        self.assertEqual(events.take(21, 800, 100_000_000, None, timeout=0),
                         (1000, 5000, 'block_id', None))
        with self.assertRaises(MVSError):
            events.take(20, 800, 100_000_000, None, timeout=0)
        self.assertEqual(events.take(22, 800, 100_000_000, None, timeout=0),
                         (1008, 4000, 'block_id', None))

    def test_zero_block_id_uses_verified_exposure_window(self):
        events = ExposureEvents()
        start = 650_000_000_000
        second = start + 3_380_000
        events.add(0, second, 1, start=True)
        events.add(0, second + 579_800, 2)
        events.add(0, start + 579_800, 3)
        events.add(0, start, 4, start=True)
        self.assertEqual(events.take(1, start - 83, 100_000_000, 5000, timeout=0),
                         (start + 579_800, 3, 'exposure_window', start))
        with self.assertRaises(MVSError):
            events.take(1, start - 83, 100_000_000, 5000, timeout=0)
        events.add(0, second + 3_380_000, 5, start=True)
        events.add(0, second + 580_000, 6)
        with self.assertRaisesRegex(MVSError, 'Ambiguous ExposureEnd'):
            events.take(2, second - 83, 100_000_000, 5000, timeout=0)
        third = start + 2 * 3_380_000
        events.add(0, third + 579_800, 7)
        self.assertEqual(events.take(3, third - 83, 100_000_000, 5000, timeout=0,
                                    frame_period_ticks=3_380_000),
                         (third + 579_800, 7, 'exposure_window', third))

    def test_worker_start_failure_is_persisted_and_duplicate_name_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            cfg = SessionConfig(session_name='session', base_dir=root, sources=[{
                'type': 'hws_camera_process', 'name': 'endoscope.left',
                'stream_id': 'endoscope.left', 'device_name': 'HDPro1'}])
            with patch('application.acquisition.session.signal.signal'):
                session = create_session(cfg)
                with self.assertRaises(FileExistsError):
                    create_session(cfg)
            source = session.sources['endoscope.left']
            with patch.object(source, 'start', side_effect=RuntimeError('no HWS input')):
                with self.assertRaisesRegex(RuntimeError, 'no HWS input'):
                    session.start()
            with self.assertRaisesRegex(SessionReadError, 'no HWS input'):
                build_session_manifest(session.session_dir)

    def test_sdk_grid_preserves_clocks_and_uses_actual_anchor_frames(self):
        with tempfile.TemporaryDirectory() as root:
            fixture = build_synth_session(Path(root), stereo=True, frames=18)
            session = fixture.session
            captures = []
            for folder, binding in stereo_bindings().items():
                sid = binding['stream_id']
                mvs = sid.startswith('wrist')
                kind = 'mvs_exposure_end' if mvs else 'hws_capture_frame'
                capture = dict(binding, timestamp_kind=kind, source_type=(
                    'mvs_camera_process' if mvs else 'hws_camera_process'))
                captures.append(capture)
                stream = session / sid
                (session / folder).rename(stream)
                metadata = stream / 'metadata.csv'
                with metadata.open(encoding='utf-8') as fh:
                    rows = list(csv.DictReader(fh))
                host_origin = int(rows[0]['timestamp_ns'])
                if mvs:
                    (stream / 'clock_sync.csv').write_text(
                        'device_timestamp_ns,host_before_ns,host_after_ns\n'
                        f'1000000,{host_origin - 100},{host_origin + 100}\n', encoding='utf-8')
                for row in rows:
                    ns = int(row['timestamp_ns']) - host_origin + 1_000_000
                    row.update(timestamp_kind=kind, device_timestamp_ns=ns,
                               device_timestamp_100ns=ns // 100)
                if sid == 'endoscope.left':
                    del rows[6:8]
                with metadata.open('w', encoding='utf-8', newline='') as fh:
                    writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
                    writer.writeheader()
                    writer.writerows(rows)
            path = session / 'session.json'
            data = json.loads(path.read_text(encoding='utf-8'))
            processing = {'alignment_fps': 25, 'max_match_gap_ms': 18, 'chunk_steps': 50}
            path.write_text(json.dumps(dict(data, capture_streams=captures,
                                            capture_processing=processing)), encoding='utf-8')
            before = input_snapshot(session)
            adjuster = create_alignment_adjuster(session)
            self.assertEqual(adjuster.anchor_stream_id, 'endoscope.left')
            self.assertEqual(len(adjuster.manifest.stereo_groups()['endoscope']), 2)
            self.assertEqual(adjuster.manifest.require('wrist.arm_1').clock_domain, 'device')
            auto = adjuster.auto_result()
            self.assertEqual(auto.grid_timestamps_ns, [
                int(row['endoscope_left.auto_timestamp_ns']) for row in auto.rows])
            self.assertTrue(all(row['endoscope_left.interpolation'] == 'anchor'
                                for row in auto.rows))
            self.assertEqual(len({row['endoscope_left.source_sample_id']
                                  for row in auto.rows}), len(auto.rows))
            self.assertTrue(any(b - a != 40_000_000 for a, b in zip(
                auto.grid_timestamps_ns, auto.grid_timestamps_ns[1:])))
            self.assertEqual(auto.stats['matching_strategy'], 'joint_min_spread')
            self.assertEqual(auto.stats['anchor_sampling'], 'actual_frames')
            self.assertEqual(adjuster.profile.dataset['chunk_steps'], 50)
            self.assertLess(auto.rows[0]['endoscope_left.source_timestamp_ns'], 1_000_000_000)
            self.assertEqual(auto.rows[0]['wrist_arm_1.timestamp_kind'], 'mvs_exposure_end')
            self.assertFalse({'000006', '000007'} & {
                row['endoscope_left.source_sample_id'] for row in auto.rows})
            self.assertEqual(auto.stats['gap_rows'], 0)
            adjuster.materialize_auto()
            index = SessionIndex(Path(root))
            info = index.session_info(session.name)
            self.assertIn('endoscope.right', info['cameras'])
            self.assertEqual(info['fps'], 25)
            self.assertTrue(FrameService(index).jpeg(session.name, 'endoscope.right', 0).startswith(b'\xff\xd8'))
            from application.analysis.analyze_session import analyze_cameras
            from infrastructure.persistence.analysis_inputs import load_session_data

            _, robot, cameras = load_session_data(session)
            self.assertFalse(robot.empty)
            self.assertEqual(set(cameras), {'endoscope.left', 'endoscope.right', 'wrist.arm_1'})
            for camera in cameras.values():
                self.assertIn('device_timestamp_ns', camera.columns)
            self.assertEqual(analyze_cameras({}, session, make_plots=True), {})
            self.assertAlmostEqual(analyze_cameras(cameras, session, make_plots=False)
                                   ['endoscope.right']['fps'], 30, places=2)
            self.assertEqual(before, input_snapshot(session))
            with (session / 'wrist.arm_1/clock_sync.csv').open('a', encoding='utf-8') as fh:
                fh.write('\n')
            self.assertNotEqual(before, input_snapshot(session))
