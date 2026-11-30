"""P0 regression: alignment rebuild must never modify raw data."""
from __future__ import annotations

import unittest
from pathlib import Path

from infrastructure.persistence.session_reader import build_session_manifest
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from domain.timeline import NS_PER_MS
from infrastructure.persistence.atomic_io import hash_manifest, verify_hash_manifest
from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir, workspace_tmp


class RawImmutabilityTests(unittest.TestCase):
    def test_rebuild_does_not_touch_raw_files(self):
        with workspace_tmp() as tmp:
            synth = build_synth_session(Path(tmp), frames=60)
            raw_before = hash_manifest(synth.session)
            manifest = build_session_manifest(synth.session)
            adjuster = create_alignment_adjuster(synth.session, manifest=manifest)
            auto_ts = adjuster.auto_timestamp_for_sample('wrist.arm_1', '000030')
            adjustment = adjuster.make_adjustment(
                scope='stream', anchor_stream_id='wrist.arm_1',
                anchor_sample_id='000030',
                target_robot_timestamp_ns=auto_ts + 40 * NS_PER_MS,
                base_revision=0)
            adjuster.rebuild(adjustment)
            self.assertEqual(adjuster.current_revision(), 1)

            report = verify_hash_manifest(synth.session, raw_before)
            self.assertTrue(report['ok'], report)
            self.assertEqual(report['changed'], [])
            self.assertEqual(report['missing'], [])
            # only derived files may be added
            for added in report['added']:
                self.assertTrue(added.startswith('alignment/'), added)


if __name__ == '__main__':
    unittest.main()
