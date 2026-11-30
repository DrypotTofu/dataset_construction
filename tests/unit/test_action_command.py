"""Unit tests for unified GigE Action Command acquisition and phase arithmetic."""
from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

from infrastructure.config.acquisition import (
    iter_camera_sources,
    load_config,
    validate_session_config,
)
from infrastructure.acquisition.mvs.action_scheduler import PeriodicActionSchedule
from infrastructure.acquisition.mvs.mvs_capture import ActionCommandTrigger, MVSCapture
from infrastructure.acquisition.registry import build_source_from_config
from application.acquisition.session import SessionConfig
from infrastructure.acquisition.registry import create_session
from infrastructure.acquisition.mvs.action_source import MVSActionCameraProcessSource
from domain.alignment.action_phase import (
    associate_exposures_to_schedule,
    recommend_action_phase,
)


class ActionScheduleTests(unittest.TestCase):
    def test_late_start_preserves_origin_period_and_phase(self):
        schedule = PeriodicActionSchedule(1_000_000_000, fps=10, phase_ns=20_000_000)
        cycle, timestamp = schedule.first_after(1_375_000_000)
        self.assertEqual(cycle, 4)
        self.assertEqual(timestamp, 1_420_000_000)
        self.assertEqual(schedule.tick(cycle + 1), 1_520_000_000)
        self.assertEqual(schedule.first_after(900_000_000), (0, 1_020_000_000))

    def test_exposure_association_and_wrapped_phase_recommendation(self):
        scheduled = np.asarray([1_000, 1_100, 1_200], dtype=np.int64)
        cycles = np.asarray([4, 5, 6], dtype=np.int64)
        delays, selected = associate_exposures_to_schedule(
            np.asarray([1_040, 1_145, 1_249], dtype=np.int64), scheduled, cycles)
        np.testing.assert_array_equal(delays, [40, 45, 49])
        np.testing.assert_array_equal(selected, cycles)
        result = recommend_action_phase(
            anchor_first_ns=5_000_000_000, trigger_origin_ns=4_900_000_000,
            configured_phase_ns=5_000_000, optimal_anchor_phase_ns=25_000_000,
            trigger_fps=10)
        self.assertEqual(result.current_grid_phase_ns, 5_000_000)
        self.assertEqual(result.delta_ns, 20_000_000)
        self.assertEqual(result.recommended_phase_ns, 25_000_000)


class ActionSDKTests(unittest.TestCase):
    def test_action_command_fields_broadcast_and_acknowledgements(self):
        infos = []
        result_list = SimpleNamespace(nNumResults=2, pResults=[
            SimpleNamespace(strDeviceAddress=b'169.254.94.1\0', nStatus=0),
            SimpleNamespace(strDeviceAddress=b'169.254.25.1\0', nStatus=0),
        ])
        sdk = SimpleNamespace(
            MV_ACTION_CMD_INFO=lambda: SimpleNamespace(),
            MV_ACTION_CMD_RESULT_LIST=lambda: result_list,
            MvCamera=SimpleNamespace(MV_GIGE_IssueActionCommand=MagicMock(return_value=0)),
        )
        trigger = ActionCommandTrigger(
            sdk, device_key=11, group_key=22, group_mask=33,
            broadcast_address='255.255.255.255', ack_timeout_ms=10)
        result = trigger.issue()
        self.assertEqual(result['sdk_code'], 0)
        self.assertEqual([ack['ip_address'] for ack in result['acknowledgements']],
                         ['169.254.94.1', '169.254.25.1'])
        info = sdk.MvCamera.MV_GIGE_IssueActionCommand.call_args.args[0]
        infos.append(info)
        self.assertEqual((info.nDeviceKey, info.nGroupKey, info.nGroupMask), (11, 22, 33))
        self.assertEqual(info.pBroadcastAddress, b'255.255.255.255')
        self.assertEqual(info.nTimeOut, 10)
        self.assertEqual(info.bActionTimeEnable, 0)

    def test_action_capture_configures_keys_and_restores_safe_mode(self):
        capture = MVSCapture.__new__(MVSCapture)
        capture.sdk = SimpleNamespace(
            MV_TRIGGER_MODE_OFF=0, MV_TRIGGER_MODE_ON=1, MV_GrabStrategy_OneByOne=1,
            MVCC_FLOATVALUE=lambda: SimpleNamespace(fCurValue=30.0))
        capture.cam = MagicMock()
        capture.cam.MV_CC_GetOptimalPacketSize.return_value = 0
        for name in ('MV_CC_SetEnumValue', 'MV_CC_SetEnumValueByString',
                     'MV_CC_SetIntValue', 'MV_CC_SetIntValueEx', 'MV_CC_SetBoolValue',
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

        capture.start(timestamp_policy='device_frame', fps=30, trigger_mode='action',
                      action_device_key=11, action_group_key=22, action_group_mask=33)

        capture.cam.MV_CC_SetEnumValueByString.assert_called_once_with('TriggerSource', 'Action1')
        for node, value in (('ActionDeviceKey', 11), ('ActionGroupKey', 22),
                            ('ActionGroupMask', 33)):
            capture.cam.MV_CC_SetIntValueEx.assert_any_call(node, value)
        self.assertTrue(capture.trigger_restore_required)
        capture.__exit__(None, None, None)
        capture.cam.MV_CC_SetEnumValue.assert_called_with('TriggerMode', 0)
        self.assertFalse(capture.trigger_restore_required)


class ActionConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config_path = Path(__file__).resolve().parents[2] / 'config/acquisition/examples/soft_action_30hz.yaml'
        cls.config = load_config(cls.config_path)

    def test_builder_and_single_camera_views(self):
        source_cfg = next(s for s in self.config.sources
                          if s['type'] == 'mvs_action_camera_process')
        source = build_source_from_config(source_cfg)
        self.assertIsInstance(source, MVSActionCameraProcessSource)
        cameras = [s for s in iter_camera_sources(self.config.sources)
                   if s['type'] in ('hws_camera_process', 'mvs_camera_process')]
        self.assertEqual([s['stream_id'] for s in cameras], [
            'endoscope.left', 'endoscope.right', 'wrist.arm_1', 'wrist.arm_3'])
        self.assertEqual([s['ip_address'] for s in cameras[-2:]],
                         ['169.254.94.1', '169.254.25.1'])
        self.assertTrue(all(s['trigger_mode'] == 'continuous' for s in cameras[-2:]))

    def test_action_source_rejects_free_running_decimation(self):
        config = deepcopy(self.config)
        source = next(s for s in config.sources if s['type'] == 'mvs_action_camera_process')
        source['target_fps'] = 15
        with self.assertRaisesRegex(ValueError, 'target_fps is unsupported'):
            validate_session_config(config)

    def test_session_json_expands_two_physical_capture_streams(self):
        source = next(deepcopy(s) for s in self.config.sources
                      if s['type'] == 'mvs_action_camera_process')
        with tempfile.TemporaryDirectory() as root, patch(
                'application.acquisition.session.signal.signal'):
            session = create_session(SessionConfig(
                session_name='action', base_dir=root, sources=[source]))
            data = json.loads((session.session_dir / 'session.json').read_text(encoding='utf-8'))
            streams = data['capture_streams']
            self.assertEqual([s['stream_id'] for s in streams],
                             ['wrist.arm_1', 'wrist.arm_3'])
            self.assertEqual([s['arm_id'] for s in streams], [1, 3])
            self.assertTrue(all(s['source_type'] == 'mvs_action_camera_process' for s in streams))
            self.assertTrue(all(s['timestamp_kind'] == 'mvs_exposure_end' for s in streams))
            self.assertNotIn('wrist.action', {s['stream_id'] for s in streams})


if __name__ == '__main__':
    unittest.main()
