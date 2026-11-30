"""Regressions for interrupted publication, job recovery and validation."""
from __future__ import annotations

import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from infrastructure.persistence import session_layout as sl
from infrastructure.persistence.alignment_revisions import RevisionError, RevisionStore
from application.annotation.validation import validate_document
from domain.annotations import AnnotationDocument, SegmentAnnotation, TaskRef
from domain.timeline import TimeRange, Timeline, TimelineSample
from infrastructure.persistence.atomic_io import LockTimeout
from domain.kinematics.transform import kabsch
from application.jobs.job import Job
from infrastructure.persistence.jobs import LOG_TAIL_BYTES, JobStore
from infrastructure.persistence.session_metadata import merge_into_session_json
from infrastructure.process import auto_alignment as align_service
from infrastructure.process.auto_alignment import alignment_jobs_for
from tests.support import cleanup, new_tmp_dir


class ReviewFollowupTests(unittest.TestCase):
    def setUp(self):
        self.root = new_tmp_dir()
        self.addCleanup(cleanup, self.root)
        self.session = self.root / 'session'
        self.session.mkdir()

    def test_legacy_alignment_failure_leaves_no_ready_table_and_can_retry(self):
        jobs = alignment_jobs_for(self.session)
        first, _ = jobs.start(versioned=False)
        table = sl.alignment_path(self.session)
        data = pd.DataFrame({'pose_valid': [True], 'all_cameras_valid': [True]})
        stats = {'pose_valid_rows': 1, 'drift': {}}

        def fail_on_valid_subset(df, handle, **kwargs):
            original_csv(df, handle, **kwargs)
            if df is not data:
                raise OSError('injected write failure')

        original_csv = pd.DataFrame.to_csv
        with (patch.object(align_service, 'build_camera_anchor_alignment',
                           return_value=(data, stats)),
              patch.object(pd.DataFrame, 'to_csv', new=fail_on_valid_subset)):
            align_service._run_job(self, self.session, first.id)
        self.assertEqual(jobs.status()['status'], 'error')
        self.assertFalse(table.exists())
        self.assertFalse((self.session / sl.ALIGNMENT_VALID_REL).exists())

        retry, created = jobs.start(versioned=False)
        self.assertTrue(created)
        with patch.object(align_service, 'build_camera_anchor_alignment',
                          return_value=(data, stats)):
            align_service._run_job(self, self.session, retry.id)
        self.assertEqual(jobs.status()['status'], 'done')
        self.assertEqual(len(pd.read_csv(table)), 1)

    def invalidate_path(self, session: Path) -> None:
        self.assertEqual(session, self.session)

    def test_session_merge_preserves_manifest_on_replace_failure(self):
        manifest = self.session / 'session.json'
        manifest.write_bytes(b'{"created_at":"original"}')
        with patch('infrastructure.persistence.atomic_io._replace_with_retry',
                   side_effect=OSError('injected replace failure')):
            with self.assertRaises(OSError):
                merge_into_session_json(self.session, {'notes': 'updated'})
        self.assertEqual(manifest.read_bytes(), b'{"created_at":"original"}')
        self.assertEqual(list(self.session.glob('*.tmp')), [])

    def test_retry_deduplicates_and_recovers_from_heartbeat_failure(self):
        jobs = alignment_jobs_for(self.session)
        first, _ = jobs.start(versioned=False)
        jobs.finish(first.id, {}, first.params['started_epoch'])
        active, created = jobs.start(versioned=False)
        self.assertTrue(created)
        duplicate, created = jobs.start(versioned=False)
        self.assertFalse(created)
        self.assertEqual(duplicate.id, active.id)

        attempts = []
        recovered = threading.Event()
        original = jobs.store.heartbeat

        def pulse(job):
            attempts.append(job.id)
            if len(attempts) == 1:
                raise LockTimeout('injected transient failure')
            original(job)
            recovered.set()

        with (self.assertLogs('infrastructure.persistence.jobs', level='WARNING'),
              patch.object(jobs.store, 'heartbeat', side_effect=pulse),
              jobs.heartbeats(active.id, interval_s=0.01)):
            self.assertTrue(recovered.wait(2))
        self.assertGreaterEqual(len(attempts), 2)

    def test_job_deduplicates_past_the_history_cutoff_and_limits_log_reads(self):
        store = JobStore(self.root / 'jobs')
        first, _ = store.create('export', idempotency_key='existing-job')
        os.utime(store.job_path(first.id), (1, 1))
        for _ in range(500):
            store.save(Job(kind='other'))
        duplicate, created = store.create('export', idempotency_key='existing-job')
        self.assertEqual(duplicate.id, first.id)
        self.assertFalse(created)
        store.log_file(first.id).write_bytes(b'x' * LOG_TAIL_BYTES + b'\nlast\n')
        self.assertEqual(store.read_log(first.id, tail_lines=0), '')
        self.assertEqual(store.read_log(first.id, tail_lines=1), 'last')
        self.assertLessEqual(len(store.read_log(first.id)), LOG_TAIL_BYTES)

    def test_incomplete_revision_is_not_visible_on_disk(self):
        store = RevisionStore(self.session)
        fields = {'grid_rows': [{'grid_row': 0}], 'timeline_rows': [{'stream_id': 'ref'}],
                  'manifest': {}, 'quality': {'ok': True}}
        with patch('infrastructure.persistence.alignment_revisions.atomic_write_json',
                   side_effect=OSError('injected failure')):
            with self.assertRaises(OSError):
                store.write_revision(1, **fields)
        self.assertEqual(list(store.revisions_dir.iterdir()), [])
        with self.assertRaises(RevisionError):
            store.write_revision(1, **{**fields, 'manifest': {'revision': 2}})
        self.assertEqual(store.write_revision(1, **fields).manifest['revision'], 1)

    def test_full_annotation_coverage_uses_retained_ranges(self):
        samples = tuple(TimelineSample(t, 'ref', str(t), t, t) for t in range(100, 160, 10))
        timeline = Timeline('ref', 0, samples)
        task = TaskRef('task.i', 'Complete', 'task')
        doc = AnnotationDocument('ref', task=task, trim=TimeRange(110, 150),
                                 excluded_ranges=(TimeRange(120, 130),))
        full = lambda: validate_document(doc, timeline=timeline, require_full_coverage=True)
        self.assertEqual(full().gaps, [TimeRange(110, 120), TimeRange(130, 150)])
        doc.segments = (SegmentAnnotation(130, 140, 'step', 'step.i', 'Move'),)
        self.assertEqual(full().gaps, [TimeRange(110, 120), TimeRange(140, 150)])

    def test_rigid_fit_rejects_degenerate_cloud_but_accepts_planar_samples(self):
        line = np.array([[0., 0., 0.], [1., 0., 0.], [2., 0., 0.]])
        for points in (line[:1], line, np.zeros_like(line)):
            with self.assertRaises(ValueError):
                kabsch(points, points)
        plane = np.array([[0., 0., 0.], [1., 0., 0.], [0., 1., 0.]])
        shift = np.array([1., 2., 3.])
        rotation, translation, rms = kabsch(plane, plane + shift)
        np.testing.assert_allclose(np.linalg.det(rotation), 1.)
        np.testing.assert_allclose(translation, shift)
        self.assertAlmostEqual(rms, 0.)
