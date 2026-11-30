"""Unified legacy/versioned session detection (frontend review P0 #1)."""
from __future__ import annotations

import shutil
import unittest

from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from domain.timeline import NS_PER_MS
from infrastructure.persistence import fs_browse, session_detect
from infrastructure.persistence.session_admin import session_summary
from infrastructure.persistence.session_index import SessionIndex


class SessionDetectionTests(unittest.TestCase):
    def setUp(self):
        self.root = new_tmp_dir('detect_')
        self.session = build_synth_session(self.root, frames=30).session

    def tearDown(self):
        cleanup(self.root)

    def test_legacy_session_is_recognised_everywhere(self):
        self.assertTrue(session_detect.looks_like_session(self.session))
        listing = fs_browse.list_dir(self.root)
        self.assertEqual(listing['n_sessions'], 1)
        self.assertTrue(listing['entries'][0]['is_session'])
        info = SessionIndex(self.root).session_info(self.session.name)
        self.assertTrue(info['has_alignment'])
        self.assertEqual(info['n_rows'], 30)

    def test_versioned_session_with_only_auto_grid(self):
        # New capture layout: no legacy alignment CSV, only alignment/auto.
        shutil.rmtree(self.session / 'camera_anchor_alignment')
        self.assertFalse((self.session / 'camera_anchor_alignment' /
                          'camera_anchor_alignment.csv').exists())
        create_alignment_adjuster(self.session).materialize_auto()
        self.assertTrue(session_detect.looks_like_session(self.session))
        listing = fs_browse.list_dir(self.root)
        self.assertEqual(listing['n_sessions'], 1)
        index = SessionIndex(self.root)
        info = index.session_info(self.session.name)
        self.assertTrue(info['has_alignment'])
        self.assertEqual(info['n_rows'], 30)
        self.assertEqual(info['alignment_revision'], 0)
        self.assertEqual(index.frame_grid(self.session.name).rows.shape[0], 30)

    def test_versioned_revision_pointer_and_delete_preview(self):
        shutil.rmtree(self.session / 'camera_anchor_alignment')
        adjuster = create_alignment_adjuster(self.session)
        auto = adjuster.auto_timestamp_for_sample('wrist.arm_1', '000010')
        adjustment = adjuster.make_adjustment(
            scope='stream', anchor_stream_id='wrist.arm_1',
            anchor_sample_id='000010',
            target_robot_timestamp_ns=auto + 40 * NS_PER_MS,
            base_revision=0)
        info = adjuster.rebuild(adjustment)
        self.assertEqual(info.revision, 1)

        self.assertTrue(session_detect.looks_like_session(self.session))
        self.assertEqual(session_detect.alignment_revision(self.session), 1)
        listing = fs_browse.list_dir(self.root)
        self.assertEqual(listing['n_sessions'], 1)
        index = SessionIndex(self.root)
        session_info = index.session_info(self.session.name)
        self.assertEqual(session_info['alignment_revision'], 1)
        self.assertTrue(session_info['alignment_quality_ok'])
        summary = session_summary(index, self.session.name)
        self.assertTrue(summary['has_alignment'])
        self.assertEqual(summary['n_rows'], 30)

    def test_directory_count_matches_session_list(self):
        shutil.rmtree(self.session / 'camera_anchor_alignment')
        create_alignment_adjuster(self.session).materialize_auto()
        listing = fs_browse.list_dir(self.root)
        index = SessionIndex(self.root)
        self.assertEqual(listing['n_sessions'], len(index.list_sessions()))

    def test_recorded_unaligned_session_is_counted_once(self):
        unaligned = self.root / 'recorded_not_aligned'
        unaligned.mkdir()
        (unaligned / 'session.json').write_text('{}', encoding='utf-8')
        listing = fs_browse.list_dir(self.root)
        index = SessionIndex(self.root)
        names = {session['name'] for session in index.list_sessions()}
        self.assertIn(unaligned.name, names)
        self.assertEqual(listing['n_sessions'], len(names))
        info = index.session_info(unaligned.name)
        self.assertFalse(info['has_alignment'])
        self.assertEqual(info['n_rows'], 0)


if __name__ == '__main__':
    unittest.main()
