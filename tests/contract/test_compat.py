"""Compatibility contracts for versioned data and the new module layout."""
from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path

from infrastructure.persistence.session_reader import build_session_manifest
from domain.constants import CAMERA_ORDER, TARGET_FPS
from domain.session import SessionManifest
from domain.streams import StreamSpec
from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir, workspace_tmp


class SchemaContractTests(unittest.TestCase):
    def test_plan_manifest_example_parses(self):
        payload = {
            'schema_version': 2,
            'session_id': 'test_20261120_120000',
            'streams': [
                {'id': 'endoscope.left', 'modality': 'image',
                 'role': 'endoscope', 'stereo_group': 'endoscope',
                 'side': 'left', 'source_type': 'hws_camera_process'},
                {'id': 'endoscope.right', 'modality': 'image',
                 'role': 'endoscope', 'stereo_group': 'endoscope',
                 'side': 'right', 'source_type': 'hws_camera_process'},
                {'id': 'wrist.arm_1', 'modality': 'image', 'role': 'wrist',
                 'arm_id': 1},
                {'id': 'robot.state', 'modality': 'robot_state',
                 'role': 'robot_state', 'robot_profile': 'datacollection_4arm'},
            ],
        }
        manifest = SessionManifest.from_dict(payload)
        self.assertEqual(len(manifest.streams), 4)
        self.assertEqual([s.side for s in manifest.stereo_groups()['endoscope']],
                         ['left', 'right'])
        self.assertEqual(manifest.reference_stream_id, 'robot.state')

    def test_stream_spec_plan_example(self):
        spec = StreamSpec.from_dict({
            'id': 'wrist.arm_1', 'modality': 'image', 'role': 'wrist',
            'arm_id': 1, 'source_type': 'hws_camera_process'})
        self.assertEqual(spec.stream_id, 'wrist.arm_1')


class LegacyCompatibilityTests(unittest.TestCase):
    def test_v1_manifest_and_annotation_still_readable(self):
        with workspace_tmp() as tmp:
            synth = build_synth_session(Path(tmp), frames=40)
            manifest = build_session_manifest(synth.session)
            self.assertEqual(manifest.source_schema, 'v1')
            legacy = json.loads((synth.session / 'annotations.json').read_text(
                encoding='utf-8'))
            self.assertEqual(legacy['version'], 1)
            self.assertIn('trim', legacy)
            self.assertTrue((synth.session / 'camera_anchor_alignment' /
                             'camera_anchor_alignment.csv').is_file())

    def test_shared_constants_unchanged(self):
        self.assertEqual(TARGET_FPS, 30.0)
        self.assertEqual(CAMERA_ORDER,
                         ('camera_arm_2', 'camera_arm_1', 'camera_arm_3'))

    def test_migrated_alignment_entry_point(self):
        import infrastructure.persistence.legacy_alignment as legacy
        self.assertIsNone(importlib.util.find_spec('datacollection'))
        self.assertTrue(callable(legacy.build_camera_anchor_alignment))
        self.assertTrue(callable(legacy.interp_arm_pose))

    def test_export_api_uses_per_arm_features(self):
        from infrastructure.exporters.lerobot_v3 import LeRobotV3Exporter
        from application.export.profiles import ExportProfile

        exporter = LeRobotV3Exporter(ExportProfile())
        self.assertEqual(exporter.feature_key('endoscope.right'), 'observation.images.endoscope_right')


if __name__ == '__main__':
    unittest.main()
