"""P1 contract tests: streams, manifest, timeline, adjustments, annotations."""
from __future__ import annotations

import unittest

from domain.adjustments import (
    AdjustmentScope,
    ManualAdjustment,
    StereoLockedError,
    resolve_scope,
)
from domain.annotations import (
    AnnotationDocument,
    AnnotationError,
    SegmentAnnotation,
    TaskRef,
    migrate_legacy_annotation,
)
from domain.session import ManifestError, SessionManifest
from domain.streams import StreamSpec, StreamSpecError
from domain.timeline import (
    TimeRange,
    Timeline,
    TimelineSample,
)


def _manifest(stereo: bool = True) -> SessionManifest:
    streams = [
        StreamSpec('robot.state', 'robot_state', 'robot_state',
                   clock_domain='plc', path='robot_pose'),
        StreamSpec('endoscope.left', 'image', 'endoscope', path='cam_left',
                   stereo_group='endoscope', side='left'),
        StreamSpec('endoscope.right', 'image', 'endoscope', path='cam_right',
                   stereo_group='endoscope', side='right'),
        StreamSpec('wrist.arm_1', 'image', 'wrist', path='cam_wrist',
                   arm_id=1),
    ]
    if not stereo:
        streams[1] = StreamSpec('endoscope.main', 'image', 'endoscope',
                                path='cam_main')
        streams.pop(2)
    return SessionManifest('s1', tuple(streams))


class StreamSpecTests(unittest.TestCase):
    def test_rejects_bad_side(self):
        with self.assertRaises(StreamSpecError):
            StreamSpec('x', 'image', 'endoscope', side='middle',
                       stereo_group='g')

    def test_side_requires_group(self):
        with self.assertRaises(StreamSpecError):
            StreamSpec('x', 'image', 'endoscope', side='left')

    def test_round_trip(self):
        spec = StreamSpec('endoscope.left', 'image', 'endoscope',
                          path='cam', stereo_group='endoscope', side='left',
                          fps=30.0, frame_count=10)
        again = StreamSpec.from_dict(spec.to_dict())
        self.assertEqual(again, spec)

    def test_unknown_field_rejected_strict(self):
        with self.assertRaises(StreamSpecError):
            StreamSpec.from_dict({'stream_id': 'a', 'modality': 'image',
                                  'role': 'wrist', 'bogus': 1})


class ManifestTests(unittest.TestCase):
    def test_duplicate_stream_ids(self):
        spec = StreamSpec('a', 'image', 'wrist')
        with self.assertRaises(ManifestError):
            SessionManifest('s', (spec, spec))

    def test_stereo_groups(self):
        manifest = _manifest()
        groups = manifest.stereo_groups()
        self.assertEqual([s.side for s in groups['endoscope']],
                         ['left', 'right'])
        self.assertEqual(manifest.reference_stream_id, 'robot.state')

    def test_reference_must_exist(self):
        spec = StreamSpec('a', 'image', 'wrist')
        with self.assertRaises(ManifestError):
            SessionManifest('s', (spec,), reference_stream_id='missing')


class TimelineTests(unittest.TestCase):
    def test_time_range_half_open(self):
        r = TimeRange(10, 20)
        self.assertTrue(r.contains(10))
        self.assertFalse(r.contains(20))
        self.assertEqual(r.intersection(TimeRange(15, 30)),
                         TimeRange(15, 20))

    def test_aligned_timestamp_derived(self):
        s = TimelineSample(100, 'a', '1', 90, 95, manual_offset_ns=5)
        self.assertEqual(s.aligned_timestamp_ns, 100)

    def test_inconsistent_aligned_rejected(self):
        with self.assertRaises(Exception):
            TimelineSample(100, 'a', '1', 90, 95, manual_offset_ns=5,
                           aligned_timestamp_ns=99)

    def test_timeline_grid_and_validation(self):
        samples = tuple(
            TimelineSample(100 + i * 10, stream, str(i), 90 + i * 10,
                           100 + i * 10)
            for i in range(3) for stream in ('a', 'b'))
        tl = Timeline('ref', 0, samples, grid_size=3)
        self.assertEqual(tl.grid_timestamps_ns, (100, 110, 120))
        self.assertEqual(tl.validate(), [])

    def test_timeline_rejects_disorder(self):
        with self.assertRaises(Exception):
            Timeline('ref', 0, (TimelineSample(200, 'a', '1', 1, 1),
                                TimelineSample(100, 'a', '2', 1, 1)))


class AdjustmentTests(unittest.TestCase):
    def test_calculate_and_apply_stereo(self):
        manifest = _manifest()
        resolution = resolve_scope(manifest, 'stereo_group',
                                   group_id='endoscope')
        self.assertEqual(resolution.stream_ids,
                         ('endoscope.left', 'endoscope.right'))
        adjustment = ManualAdjustment.create(
            scope='stereo_group', stream_ids=resolution.stream_ids,
            anchor_stream_id='endoscope.left', anchor_sample_id='000123',
            auto_timestamp_ns=10_080_000_000,
            target_robot_timestamp_ns=10_000_000_000,
            base_revision=3, revision=4, group_id='endoscope')
        self.assertEqual(adjustment.delta_ns, -80_000_000)
        self.assertEqual(adjustment.offsets(),
                         {'endoscope.left': -80_000_000,
                          'endoscope.right': -80_000_000})

    def test_single_eye_locked_by_default(self):
        manifest = _manifest()
        with self.assertRaises(StereoLockedError):
            resolve_scope(manifest, 'stream', stream_id='endoscope.left')

    def test_single_eye_unlock_flags_sync_break(self):
        manifest = _manifest()
        resolution = resolve_scope(
            manifest, 'stream', stream_id='endoscope.left',
            allow_individual_stereo_adjustment=True)
        self.assertTrue(resolution.stereo_sync_broken)
        self.assertEqual(resolution.stream_ids, ('endoscope.left',))

    def test_non_stereo_stream_scope(self):
        manifest = _manifest()
        resolution = resolve_scope(manifest, 'stream',
                                   stream_id='wrist.arm_1')
        self.assertEqual(resolution.stream_ids, ('wrist.arm_1',))

    def test_wrist_group_adjusts_both_wrists_with_same_absolute_offset(self):
        manifest = _manifest().with_stream(StreamSpec(
            'wrist.arm_3', 'image', 'wrist', path='cam_wrist_3', arm_id=3))
        resolution = resolve_scope(manifest, AdjustmentScope.WRIST_GROUP)
        self.assertEqual(resolution.stream_ids,
                         ('wrist.arm_1', 'wrist.arm_3'))
        adjustment = ManualAdjustment.create(
            scope=AdjustmentScope.WRIST_GROUP, stream_ids=resolution.stream_ids,
            anchor_stream_id='wrist.arm_1', anchor_sample_id='000030',
            auto_timestamp_ns=1000, target_robot_timestamp_ns=1100,
            stage='camera')
        previous = {'endoscope.left': 20, 'endoscope.right': 20,
                    'wrist.arm_1': -5, 'wrist.arm_3': 35}
        self.assertEqual(adjustment.offsets(previous), {
            'endoscope.left': 20, 'endoscope.right': 20,
            'wrist.arm_1': 100, 'wrist.arm_3': 100,
        })
        self.assertEqual(adjustment.to_dict()['stage'], 'camera')

    def test_wrist_group_requires_two_wrists(self):
        with self.assertRaisesRegex(ValueError, 'at least two wrist'):
            resolve_scope(_manifest(), AdjustmentScope.WRIST_GROUP)

    def test_legacy_single_wrist_camera_revision_remains_readable(self):
        legacy = ManualAdjustment.from_dict({
            'scope': 'stream', 'stream_ids': ['wrist.arm_1'],
            'anchor': {'stream_id': 'wrist.arm_1', 'sample_id': '000030',
                       'auto_timestamp_ns': 1000,
                       'target_robot_timestamp_ns': 1100},
            'delta_ns': 100, 'stage': 'camera', 'base_revision': 0,
            'revision': 1,
        })
        self.assertEqual(legacy.offsets(), {'wrist.arm_1': 100})
        self.assertEqual(legacy.to_dict()['scope'], 'stream')
        with self.assertRaisesRegex(ValueError, 'wrist_group'):
            ManualAdjustment.create(
                scope='stream', stream_ids=('wrist.arm_1',),
                anchor_stream_id='wrist.arm_1', anchor_sample_id='000030',
                auto_timestamp_ns=1000, target_robot_timestamp_ns=1100,
                stage='camera')

    def test_absolute_not_additive(self):
        adjustment = ManualAdjustment.create(
            scope='stream', stream_ids=('wrist.arm_1',),
            anchor_stream_id='wrist.arm_1', anchor_sample_id='1',
            auto_timestamp_ns=1000, target_robot_timestamp_ns=1100)
        self.assertEqual(adjustment.offsets({'wrist.arm_1': 999}),
                         {'wrist.arm_1': 100})

    def test_robot_stage_preserves_camera_relative_offsets(self):
        manifest = _manifest()
        resolution = resolve_scope(manifest, 'camera_group')
        self.assertEqual(resolution.stream_ids,
                         ('endoscope.left', 'endoscope.right', 'wrist.arm_1'))
        adjustment = ManualAdjustment.create(
            scope='camera_group', stream_ids=resolution.stream_ids,
            anchor_stream_id='endoscope.left', anchor_sample_id='000123',
            auto_timestamp_ns=1000, target_robot_timestamp_ns=1100,
            stage='robot')
        previous = {'endoscope.left': 20, 'endoscope.right': 20,
                    'wrist.arm_1': -5}
        self.assertEqual(adjustment.offsets(previous), {
            'endoscope.left': 100, 'endoscope.right': 100, 'wrist.arm_1': 75,
        })
        self.assertEqual(adjustment.to_dict()['stage'], 'robot')

    def test_camera_group_cannot_be_used_for_camera_stage(self):
        with self.assertRaises(Exception):
            ManualAdjustment.create(
                scope='camera_group', stream_ids=('endoscope.left',),
                anchor_stream_id='endoscope.left', anchor_sample_id='1',
                auto_timestamp_ns=1000, target_robot_timestamp_ns=1100,
                stage='camera')

    def test_delta_mismatch_rejected(self):
        with self.assertRaises(Exception):
            ManualAdjustment(
                scope='stream', stream_ids=('wrist.arm_1',),
                anchor_stream_id='wrist.arm_1', anchor_sample_id='1',
                auto_timestamp_ns=1000, target_robot_timestamp_ns=1100,
                delta_ns=50)


class AnnotationTests(unittest.TestCase):
    def _doc(self) -> AnnotationDocument:
        task = TaskRef(task_id='needle_passing',
                       instruction_id='needle_passing.task',
                       instruction='Perform needle passing.')
        seg = SegmentAnnotation(1_000, 2_000, 'approach',
                                'needle_passing.approach.0', '靠近持针位置')
        return AnnotationDocument('ref', (seg,), task=task)

    def test_validation_ok(self):
        self.assertEqual(self._doc().validate(), [])

    def test_overlap_detected(self):
        doc = self._doc()
        seg2 = SegmentAnnotation(1_500, 2_500, 'grasp_needle',
                                 'needle_passing.grasp_needle.0', '夹持缝针')
        bad = AnnotationDocument('ref', (doc.segments[0], seg2), task=doc.task)
        self.assertTrue(any('overlaps' in p for p in bad.validate()))

    def test_out_of_timeline(self):
        samples = (TimelineSample(1_000, 'a', '1', 1, 1),)
        timeline = Timeline('ref', 0, samples, grid_size=1)
        problems = self._doc().validate(timeline=timeline)
        self.assertTrue(any('outside timeline' in p for p in problems))

    def test_migrate_legacy_rows(self):
        legacy = {
            'version': 1, 'status': 'approved', 'trim': {'start_row': 0,
                                                          'end_row': 9},
            'segments': [{'start_row': 0, 'end_row': 4,
                          'path': ['needle_passing', 'approach'],
                          'instruction': '靠近持针位置'}],
        }
        rows = [1_000_000_000 + i * 33_000_000 for i in range(10)]
        doc, report = migrate_legacy_annotation(
            legacy, row_timestamps_ns=rows, alignment_revision=2,
            reference_timeline_id='ref')
        self.assertEqual(doc.alignment_revision, 2)
        self.assertEqual(doc.segments[0].instruction, '靠近持针位置')
        self.assertEqual(doc.segments[0].quality_flags, ('migrated_from_v1',))
        self.assertEqual(report['migrated_segments'], 1)

    def test_migration_requires_mapping(self):
        with self.assertRaises(AnnotationError):
            migrate_legacy_annotation({'segments': []},
                                      row_timestamps_ns=[],
                                      alignment_revision=0,
                                      reference_timeline_id='ref')


if __name__ == '__main__':
    unittest.main()
