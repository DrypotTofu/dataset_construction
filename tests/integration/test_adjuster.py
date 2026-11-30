"""P3 integration: manual offset calculate -> preview -> rebuild -> revert."""
from __future__ import annotations

import unittest
from pathlib import Path

from infrastructure.persistence.session_reader import build_session_manifest
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.alignment_revisions import RevisionConflict, RevisionError, RevisionNotFound
from infrastructure.persistence.annotations import AnnotationRepository
from domain.adjustments import StereoLockedError
from domain.timeline import NS_PER_MS
from infrastructure.persistence.atomic_io import hash_manifest
from infrastructure.persistence.lineage import read_stale
from tests.fixtures import build_synth_session, stereo_bindings
from tests.support import cleanup, new_tmp_dir, workspace_tmp


class AdjusterFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_path = new_tmp_dir()
        cls.synth = build_synth_session(cls.tmp_path, stereo=True, frames=90, wrists=(1, 3))
        cls.manifest = build_session_manifest(cls.synth.session,
                                              bindings=stereo_bindings(wrists=(1, 3)))
        cls.raw_hashes = {
            p.name: hash_manifest(p, patterns=('metadata.csv',))
            for p in cls.synth.session.iterdir()
            if p.is_dir() and (p / 'metadata.csv').is_file()
        }

    @classmethod
    def tearDownClass(cls):
        cleanup(cls.tmp_path)

    def setUp(self):
        # each test starts from a fresh copy of the fixture session state
        self.synth = build_synth_session(self.tmp_path, stereo=True, frames=90, wrists=(1, 3))
        self.manifest = build_session_manifest(self.synth.session,
                                               bindings=stereo_bindings(wrists=(1, 3)))
        self.adjuster = create_alignment_adjuster(self.synth.session,
                                          manifest=self.manifest)

    # -- helpers ----------------------------------------------------------
    def auto_row(self, sample_id: str) -> dict:
        for row in self.adjuster.auto_result().rows:
            if row['anchor_sample_id'] == sample_id:
                return row
        raise AssertionError(f'no auto row for {sample_id}')

    def make(self, sample_id: str, target_ns: int, *,
             scope: str = 'stereo_group', group_id: str = 'endoscope',
             stream: str = 'endoscope.left', base: int | None = None,
             allow: bool = False):
        return self.adjuster.make_adjustment(
            scope=scope, anchor_stream_id=stream,
            anchor_sample_id=sample_id,
            target_robot_timestamp_ns=target_ns,
            base_revision=base, group_id=group_id,
            allow_individual_stereo_adjustment=allow)

    # -- tests ------------------------------------------------------------
    def test_auto_grid(self):
        result = self.adjuster.auto_result()
        self.assertEqual(len(result.rows), 90)
        self.assertGreater(result.stats['coverage'], 0.9)
        self.assertTrue(result.stats['clock_fit']['identity'] is False)
        self.assertAlmostEqual(result.stats['clock_fit']['slope'], 1.0,
                               places=6)

    def test_calculate_offset(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        delta = self.adjuster.calculate_offset('endoscope.left', '000030',
                                               auto - 80 * NS_PER_MS)
        self.assertEqual(delta, -80 * NS_PER_MS)

    def test_preview_does_not_write(self):
        row = self.auto_row('000030')
        adjustment = self.make('000030',
                               int(row['timeline_timestamp_ns']) - 80 * NS_PER_MS)
        preview = self.adjuster.preview(adjustment, window_ns=500 * NS_PER_MS)
        self.assertEqual(preview.delta_ns, -80 * NS_PER_MS)
        self.assertEqual(preview.affected_stream_ids,
                         ('endoscope.left', 'endoscope.right'))
        self.assertGreater(preview.coverage_after, 0.9)
        self.assertFalse((self.synth.session / 'alignment').exists())
        payload = preview.to_dict()
        self.assertIn('frame', payload)
        self.assertGreater(len(payload['window_rows']), 2)
        rows = payload['window_rows']
        self.assertEqual([item['row'] for item in rows],
                         list(range(rows[0]['row'], rows[0]['row'] + len(rows))))
        self.assertTrue(any(item['row'] == 30 for item in rows))
        self.assertTrue(all(item['streams']['endoscope.left']['sample_id']
                            for item in rows))

    def test_rebuild_applies_group_and_not_wrist(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        adjustment = self.make('000030', auto - 80 * NS_PER_MS)
        repo = AnnotationRepository(self.synth.session, timeline=self.adjuster.auto_timeline())
        annotation, _ = repo.read_or_migrate(write=True)
        old_segments = annotation.rows_for(self.adjuster.auto_timeline())
        info = self.adjuster.rebuild(adjustment)
        self.assertEqual(info.revision, 1)
        self.assertTrue(info.quality_ok)
        self.assertEqual(self.adjuster.current_revision(), 1)
        self.assertEqual(info.offsets_ns['endoscope.left'], -80 * NS_PER_MS)
        self.assertEqual(info.offsets_ns['endoscope.right'], -80 * NS_PER_MS)
        self.assertNotIn('wrist.arm_1', info.offsets_ns)

        grid = self.adjuster.store.read_grid(1)
        before = self.adjuster.auto_result().rows
        for i in range(len(grid)):
            self.assertEqual(
                int(grid[i]['timeline_timestamp_ns']),
                int(before[i]['timeline_timestamp_ns']))
            self.assertEqual(grid[i]['pose_valid'], str(before[i]['pose_valid']))
            for key in (k for k in before[i] if k.startswith(('arm1_', 'arm2_', 'arm3_', 'arm4_'))):
                self.assertEqual(grid[i][key], str(before[i][key]))
            for stream in ('endoscope_left', 'endoscope_right'):
                self.assertEqual(int(grid[i][f'{stream}.aligned_timestamp_ns']) -
                                 int(grid[i][f'{stream}.auto_timestamp_ns']), -80 * NS_PER_MS)
        self.assertNotEqual(grid[30]['endoscope_left.source_sample_id'],
                            before[30]['endoscope_left.source_sample_id'])
        self.assertEqual(grid[30]['endoscope_right.source_sample_id'],
                         grid[30]['endoscope_left.source_sample_id'])
        self.assertEqual(grid[30]['wrist_arm_1.source_sample_id'],
                         before[30]['wrist_arm_1.source_sample_id'])

        # raw files untouched
        for name, manifest in self.raw_hashes.items():
            current = hash_manifest(self.synth.session / name,
                                    patterns=('metadata.csv',))
            self.assertEqual(
                {k: v['sha256'] for k, v in current['files'].items()},
                {k: v['sha256'] for k, v in manifest['files'].items()}, name)

        timeline = self.adjuster.timeline_for_revision(1)
        self.assertEqual(timeline.alignment_revision, 1)
        self.assertEqual(timeline.row_count, 90)
        self.assertEqual(timeline.validate(), [])
        self.assertEqual(repo.read().trim, annotation.trim)
        self.assertEqual(repo.read().rows_for(timeline), old_segments)
        self.assertTrue((self.synth.session / 'alignment' /
                         'adjustments.jsonl').is_file())

    def test_two_stage_alignment_preserves_wrist_relative_offset(self):
        row = self.auto_row('000030')
        endoscope_target = int(row['endoscope_left.aligned_timestamp_ns']) + 40 * NS_PER_MS
        wrist_auto = self.adjuster.auto_timestamp_for_sample('wrist.arm_1', '000030')
        first = self.adjuster.make_adjustment(
            scope='wrist_group', stream_id='wrist.arm_1',
            anchor_stream_id='wrist.arm_1', anchor_sample_id='000030',
            target_robot_timestamp_ns=endoscope_target, stage='camera')
        preview = self.adjuster.preview(first, window_ns=500 * NS_PER_MS)
        self.assertEqual(preview.affected_stream_ids,
                         ('wrist.arm_1', 'wrist.arm_3'))
        first_info = self.adjuster.rebuild(first)
        self.assertTrue(first_info.quality_ok, first_info.quality)
        expected_wrist_offset = endoscope_target - wrist_auto
        self.assertEqual(first_info.offsets_ns['wrist.arm_1'],
                         expected_wrist_offset)
        self.assertEqual(first_info.offsets_ns['wrist.arm_3'],
                         expected_wrist_offset)
        self.assertNotIn('endoscope.left', first_info.offsets_ns)
        self.assertNotIn('endoscope.right', first_info.offsets_ns)
        with self.assertRaisesRegex(ValueError, 'wrist_group'):
            self.adjuster.make_adjustment(
                scope='stream', stream_id='wrist.arm_1',
                anchor_stream_id='wrist.arm_1', anchor_sample_id='000030',
                target_robot_timestamp_ns=endoscope_target, stage='camera')

        first_grid = self.adjuster.store.read_grid(first_info.revision)
        first_row = first_grid[30]
        endoscope_sample = first_row['endoscope_left.source_sample_id']
        robot_target = int(first_row['endoscope_left.aligned_timestamp_ns']) - 20 * NS_PER_MS
        second = self.adjuster.make_adjustment(
            scope='camera_group', anchor_stream_id='endoscope.left',
            anchor_sample_id=endoscope_sample,
            target_robot_timestamp_ns=robot_target, stage='robot',
            base_revision=first_info.revision)
        second_info = self.adjuster.rebuild(second)
        self.assertTrue(second_info.quality_ok)
        common = second_info.offsets_ns['endoscope.left']
        self.assertEqual(second_info.offsets_ns['endoscope.right'], common)
        for wrist in ('wrist.arm_1', 'wrist.arm_3'):
            self.assertEqual(second_info.offsets_ns[wrist],
                             common + expected_wrist_offset)
        self.assertEqual(second_info.manifest['adjustment']['stage'], 'robot')

        second_grid = self.adjuster.store.read_grid(second_info.revision)
        self.assertNotEqual(second_grid[30]['endoscope_left.source_sample_id'],
                            first_row['endoscope_left.source_sample_id'])
        for wrist in ('wrist.arm_1', 'wrist.arm_3'):
            self.assertIn(wrist,
                          second_info.manifest['stats']['camera_to_anchor_error_ms'])

    def test_base_revision_conflict(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        first = self.make('000030', auto - 80 * NS_PER_MS)
        self.adjuster.rebuild(first)
        stale = self.make('000030', auto - 100 * NS_PER_MS, base=0)
        with self.assertRaises(RevisionConflict):
            self.adjuster.preview(stale)
        with self.assertRaises(RevisionConflict):
            self.adjuster.rebuild(stale)

    def test_single_eye_locked_then_unlocked(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        with self.assertRaises(StereoLockedError):
            self.make('000030', auto - 20 * NS_PER_MS, scope='stream',
                      stream='endoscope.left')
        unlocked = self.make('000030', auto - 20 * NS_PER_MS, scope='stream',
                             stream='endoscope.left', allow=True)
        self.assertTrue(unlocked.stereo_sync_broken)
        preview = self.adjuster.preview(unlocked, window_ns=300 * NS_PER_MS)
        self.assertTrue(any('双目' in w for w in preview.warnings))

    def test_residual_drift_warning(self):
        row = self.auto_row('000030')
        adjustment = self.make(
            '000030', int(row['timeline_timestamp_ns']) - 80 * NS_PER_MS)
        r10 = self.auto_row('000010')
        r80 = self.auto_row('000080')
        preview = self.adjuster.preview(
            adjustment, window_ns=300 * NS_PER_MS,
            anchor_targets=[
                ('000010', int(r10['timeline_timestamp_ns']) - 80 * NS_PER_MS),
                ('000080', int(r80['timeline_timestamp_ns']) - 230 * NS_PER_MS),
            ])
        self.assertIsNotNone(preview.residual_drift)
        self.assertTrue(preview.residual_drift['suspected'])
        self.assertTrue(any('漂移' in w for w in preview.warnings))

    def test_second_adjustment_absolute_and_compare(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        self.adjuster.rebuild(self.make('000030', auto - 80 * NS_PER_MS))
        wrist_auto = self.adjuster.auto_timestamp_for_sample(
            'wrist.arm_1', '000030')
        second = self.make('000030', wrist_auto + 40 * NS_PER_MS,
                           scope='stream', group_id=None,
                           stream='wrist.arm_1', base=1)
        info = self.adjuster.rebuild(second)
        self.assertEqual(info.revision, 2)
        self.assertEqual(info.offsets_ns['wrist.arm_1'], 40 * NS_PER_MS)
        self.assertEqual(info.offsets_ns['endoscope.left'], -80 * NS_PER_MS)
        diff = self.adjuster.compare(1, 2)
        self.assertIn('wrist.arm_1', diff['offset_changes'])
        self.assertEqual(diff['offset_changes']['wrist.arm_1']['to'],
                         40 * NS_PER_MS)

    def test_undo_redo(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        self.adjuster.rebuild(self.make('000030', auto - 80 * NS_PER_MS))
        self.assertEqual(self.adjuster.current_revision(), 1)
        self.assertIsNone(self.adjuster.undo())
        self.assertEqual(self.adjuster.current_revision(), 0)
        redo = self.adjuster.redo()
        self.assertEqual(redo.revision, 1)
        self.assertEqual(self.adjuster.current_revision(), 1)

    def test_rebuild_is_deterministic(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        first = self.adjuster.rebuild(self.make('000030', auto - 80 * NS_PER_MS))
        grid_first = self.adjuster.store.read_grid(first.revision)
        self.adjuster.revert_to_auto()
        second = self.adjuster.rebuild(self.make('000030',
                                                 auto - 80 * NS_PER_MS))
        grid_second = self.adjuster.store.read_grid(second.revision)
        self.assertEqual(grid_first, grid_second)
        self.assertEqual(first.quality['metrics']['coverage'],
                         second.quality['metrics']['coverage'])

    def test_failed_quality_keeps_old_revision(self):
        row = self.auto_row('000030')
        auto = int(row['timeline_timestamp_ns'])
        self.adjuster.rebuild(self.make('000030', auto - 80 * NS_PER_MS))
        far = self.make('000030', auto - 10_000 * NS_PER_MS, base=1)
        info = self.adjuster.rebuild(far)
        self.assertEqual(info.revision, 2)
        self.assertFalse(info.quality_ok)
        self.assertEqual(self.adjuster.current_revision(), 1)
        self.assertEqual(info.quality['metrics']['coverage'], 0.0)

    def test_branch_history_skips_failed_and_unactivated_revisions(self):
        auto = int(self.auto_row('000030')['timeline_timestamp_ns'])
        (self.synth.session / 'episodes').mkdir()
        first = self.adjuster.rebuild(self.make('000030', auto - 80 * NS_PER_MS))
        first_stale = read_stale(self.synth.session)
        self.assertEqual(first_stale['artifacts'], ['episodes'])
        failed = self.adjuster.rebuild(self.make('000030', auto - 10000 * NS_PER_MS))
        staged = self.adjuster.rebuild(self.make('000030', auto), activate=False)
        self.assertEqual(read_stale(self.synth.session), first_stale)
        with self.assertRaises(RevisionError):
            self.adjuster.activate(failed.revision)
        self.adjuster.delete_failed_revision(failed.revision)
        self.assertNotIn(failed.revision, self.adjuster.store.list_revisions())
        self.assertEqual(read_stale(self.synth.session), first_stale)
        self.adjuster.activate(staged.revision)
        self.assertEqual(self.adjuster.undo().revision, first.revision)
        self.assertEqual(self.adjuster.redo().revision, staged.revision)
        self.adjuster.undo()
        branch = self.adjuster.rebuild(self.make('000030', auto + 30 * NS_PER_MS))
        with self.assertRaises(RevisionNotFound):
            self.adjuster.redo()
        self.assertEqual(self.adjuster.undo().revision, first.revision)
        self.assertEqual(self.adjuster.redo().revision, branch.revision)
        self.adjuster.revert_to_auto()
        self.assertEqual(read_stale(self.synth.session)['alignment_revision'], 0)


if __name__ == '__main__':
    unittest.main()
