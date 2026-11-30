"""P1-02 integration: v1 session -> manifest, stereo binding, row mapping."""
from __future__ import annotations

import unittest
from pathlib import Path

from infrastructure.persistence.session_reader import build_session_manifest
from infrastructure.persistence.alignment_table import session_row_timestamps
from domain.session import SessionManifest
from tests.fixtures import build_synth_session, stereo_bindings
from tests.support import cleanup, new_tmp_dir, workspace_tmp


class ManifestReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp_path = new_tmp_dir()
        self.synth = build_synth_session(self.tmp_path, frames=60)

    def tearDown(self):
        cleanup(self.tmp_path)

    def test_default_rig_mapping(self):
        manifest = build_session_manifest(self.synth.session)
        self.assertEqual(manifest.schema_version, 2)
        self.assertEqual(manifest.session_id, 'synth_3cam')
        self.assertEqual(set(manifest.stream_ids),
                         {'endoscope.main', 'wrist.arm_1', 'wrist.arm_3',
                          'robot.state'})
        self.assertEqual(manifest.reference_stream_id, 'robot.state')
        endo = manifest.require('endoscope.main')
        self.assertEqual(endo.role, 'endoscope')
        self.assertGreaterEqual(endo.frame_count, 60)
        self.assertAlmostEqual(endo.fps, 30.0, places=1)
        self.assertEqual(manifest.require('wrist.arm_1').arm_id, 1)
        robot = manifest.require('robot.state')
        self.assertEqual(robot.metadata['arms'], [1, 2, 3, 4])
        self.assertEqual(manifest.notes['task_type'], 'needle_passing')

    def test_manifest_round_trip(self):
        manifest = build_session_manifest(self.synth.session)
        again = SessionManifest.from_dict(manifest.to_dict())
        self.assertEqual(again.to_dict(), manifest.to_dict())

    def test_stereo_bindings(self):
        stereo = build_synth_session(self.tmp_path, stereo=True,
                                     name='synth_stereo', frames=30)
        manifest = build_session_manifest(stereo.session,
                                          bindings=stereo_bindings())
        groups = manifest.stereo_groups()
        self.assertIn('endoscope', groups)
        self.assertEqual([s.side for s in groups['endoscope']],
                         ['left', 'right'])
        self.assertEqual(manifest.require('endoscope.left').stereo_group,
                         'endoscope')

    def test_row_timestamps_monotonic(self):
        rows = session_row_timestamps(self.synth.session)
        self.assertEqual(len(rows), 60)
        self.assertTrue(all(b > a for a, b in zip(rows, rows[1:])))

    def test_manifest_rejects_missing_session(self):
        with self.assertRaises(Exception):
            build_session_manifest(self.tmp_path / 'nope')


if __name__ == '__main__':
    unittest.main()
