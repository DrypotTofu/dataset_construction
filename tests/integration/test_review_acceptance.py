"""Regression tests for review, annotation concurrency and export safety."""
from __future__ import annotations

import csv
import json
import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from fastapi import HTTPException

from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.annotations import AnnotationRepository
from infrastructure.config.vocabulary import load_vocabulary
from domain.vocabulary import Vocabulary
from application.export.profiles import ExportProfile
from infrastructure.exporters import LeRobotV3Exporter, OpenHExporter
from application.export.validation import InvalidDataError
from domain.episode import EpisodeSpec
from domain.timeline import TimeRange
from application.episode.builder import EpisodeBuildError, EpisodeBuilder
from interfaces.web.app import create_app
from interfaces.web.routers.annotations_v1 import AnnotationSaveIn
from infrastructure.persistence.session_index import SessionIndex


class ReviewAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.folder = new_tmp_dir()
        self.addCleanup(cleanup, self.folder)
        self.session = build_synth_session(self.folder, frames=36).session
        self.adjuster = create_alignment_adjuster(self.session)
        self.result = self.adjuster.auto_result()
        self.timeline = self.adjuster.auto_timeline()
        self.repo = AnnotationRepository(self.session, timeline=self.timeline,
                                         vocabulary=load_vocabulary())
        self.doc, self.migration = self.repo.migrate()

    def test_trim_and_review_gate(self):
        timestamps = self.timeline.grid_timestamps_ns
        trim = TimeRange(timestamps[19], timestamps[27])
        doc = replace(self.doc, trim=trim)
        self.assertEqual(self.doc.trim, TimeRange.from_dict(self.migration['trim']))
        self.assertEqual(self.migration['trim']['start_row'], 5)
        for granularity in ('task', 'subtask'):
            builder = EpisodeBuilder(EpisodeSpec(episode_granularity=granularity, chunk_steps=2))
            out = builder.build(self.result.rows, session_id='fixture', document=doc)
            self.assertEqual(len(out.episodes), 1)
            self.assertEqual(out.episodes[0].n_samples, 6)
            self.assertEqual(out.episodes[0].samples[-1].timeline_timestamp_ns, timestamps[24])
            with self.assertRaisesRegex(EpisodeBuildError, 'rejected'):
                builder.build(self.result.rows, session_id='fixture', allow_unapproved=True,
                              document=replace(doc, status='rejected', reject_reason='bad'))
            with self.assertRaisesRegex(EpisodeBuildError, 'pending'):
                builder.build(self.result.rows, session_id='fixture',
                              document=replace(doc, status='pending'))

    def test_bad_trim_is_reported_and_blocks_build(self):
        source = self.repo.read_legacy()
        source['trim']['end_row'] = 10000
        self.repo.legacy_path.write_text(json.dumps(source), encoding='utf-8')
        doc, report = self.repo.migrate()
        self.assertTrue(report['trim_unmapped'])
        with self.assertRaisesRegex(EpisodeBuildError, 'trim'):
            EpisodeBuilder(EpisodeSpec()).build(self.result.rows, session_id='fixture',
                                                document=doc)

    def test_excluded_interval_prevents_actions_crossing_gap(self):
        axis = self.timeline.grid_timestamps_ns
        doc = replace(self.doc, trim=TimeRange(axis[6], axis[29]),
                      kept_ranges=(TimeRange(axis[8], axis[28]),),
                      excluded_ranges=(TimeRange(axis[14], axis[22]),))
        result = EpisodeBuilder(EpisodeSpec(chunk_steps=2)).build(
            self.result.rows, session_id='fixture', document=doc)
        self.assertEqual([(episode.start_ns, episode.end_ns, episode.n_samples)
                          for episode in result.episodes],
                         [(axis[8], axis[14], 4), (axis[22], axis[28], 4)])

    def test_v1_api_rejects_invalid_and_allows_one_concurrent_save(self):
        doc = self.doc.to_dict()
        doc['segments'][-1]['end_ns'] = self.timeline.time_range().end_ns
        app = create_app(index=SessionIndex(self.folder))
        routes = [route for router in app.routes
                  for route in getattr(getattr(router, 'original_router', None), 'routes', [router])]
        put = next(route.endpoint for route in routes
                   if getattr(route, 'path', '') == '/api/v1/sessions/{name}/annotations/v2'
                   and 'PUT' in route.methods)
        cases = (
            {'segments': [dict(doc['segments'][0], instruction_id='foreign.0')]},
            {'segments': [dict(doc['segments'][0], end_ns=doc['segments'][-1]['end_ns'] + 1)]},
            {'task': dict(doc['task'], task_id='unknown')},
            {'task': dict(doc['task'], instruction_id='invalid')},
            {'task': dict(doc['task'], instruction=None)},
        )
        for change in cases:
            with self.assertRaises(HTTPException) as raised:
                put(self.session.name, AnnotationSaveIn(
                    base_revision=0, document={**doc, **change}))
            self.assertEqual(raised.exception.status_code, 422)
            self.assertFalse(self.repo.path.exists())
            self.assertFalse(self.repo.history_dir.exists())
        save = AnnotationSaveIn(base_revision=0, document=doc)

        def attempt(_):
            try:
                put(self.session.name, save)
                return 200
            except HTTPException as exc:
                return exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(attempt, range(2)))
        self.assertEqual(sorted(responses), [200, 409])
        self.assertEqual(self.repo.read().segments[-1].end_ns, self.timeline.time_range().end_ns)
        with self.assertRaises(ValueError):
            SessionIndex(self.folder).session_dir('..\\other')

    def test_robot_fields_reduce_coverage_and_report_names(self):
        path = self.session / 'robot_pose' / 'robot_pose_arm1' / 'twincat_poses.csv'
        with path.open(newline='', encoding='utf-8') as fh:
            original = list(csv.DictReader(fh))
        for updates in (
            {'scope_position_x': None}, {'position_x': 'nan'},
            {'gripper_angle': 'inf'}, {'orientation_w': '0', 'orientation_z': '0'},
        ):
            with self.subTest(updates=updates):
                fields = [key for key in original[0] if updates.get(key, '') is not None]
                with path.open('w', newline='', encoding='utf-8') as fh:
                    writer = csv.DictWriter(fh, fieldnames=fields, extrasaction='ignore')
                    writer.writeheader()
                    for row in original:
                        writer.writerow({**row, **updates})
                adjuster = create_alignment_adjuster(self.session)
                result = adjuster.auto_result()
                self.assertEqual(result.stats['coverage'], 0)
                self.assertEqual(result.stats['pose_valid_rows'], 0)
                self.assertEqual(result.stats['invalid_robot_fields']['arm1_' + next(iter(updates))], 36)
                self.assertFalse(result.rows[10]['pose_valid'])
                with self.assertRaisesRegex(EpisodeBuildError, 'arm1_'):
                    EpisodeBuilder(EpisodeSpec(chunk_steps=2)).build(
                        result.rows, session_id='fixture', document=self.doc)

    def test_export_policies_and_official_loader(self):
        roots = {s.id: self.session / s.path for s in self.adjuster.manifest.image_streams}
        ep = EpisodeBuilder(EpisodeSpec(chunk_steps=2, camera_streams=tuple(roots))).build(
            self.result.rows, session_id='fixture', document=self.doc).episodes[0]
        first = ep.samples[0]
        bad = replace(first, state=(math.inf, *first.state[1:]))
        dirty = replace(ep, samples=[bad, *ep.samples[1:]])
        sizes = {sid: (12, 16) for sid in roots}
        from infrastructure.exporters.lerobot_v3 import verify_roundtrip
        with self.assertRaisesRegex(InvalidDataError, 'arm1_pos_x'):
            LeRobotV3Exporter(ExportProfile()).export([dirty], self.folder / 'reject')
        with self.assertRaisesRegex(InvalidDataError, 'active_mask'):
            LeRobotV3Exporter(ExportProfile()).plan([
                replace(ep, samples=[replace(first, active_mask=(1, 0, 0, 0))])])
        mask = ExportProfile(on_invalid='keep_with_mask')
        with self.assertRaises(InvalidDataError):
            LeRobotV3Exporter(mask).export([dirty], self.folder / 'masked-lerobot')
        opened = OpenHExporter(mask).export([dirty], self.folder / 'masked-openh')
        from pathlib import Path
        output = json.loads(Path(opened['file']).read_text(encoding='utf-8'))
        self.assertIsNone(output['observations'][0]['state'][0])
        self.assertFalse(output['observations'][0]['valid'])
        exporter = LeRobotV3Exporter(ExportProfile(on_invalid='quarantine', image_sizes=sizes),
                                     frame_roots=roots)
        target = self.folder / 'quarantine'
        report = exporter.export([dirty], target)
        self.assertEqual(report['policy_reports'][0]['dropped_samples'], 1)
        self.assertEqual(report['frames'], ep.n_samples - 1)
        check = verify_roundtrip(target, expected_frames=ep.n_samples - 1,
                                 expected_tasks=[ep.instruction])
        self.assertTrue(check['ok'], check)
        from lerobot.datasets.lerobot_dataset import LeRobotDataset
        import numpy as np
        dataset = LeRobotDataset(repo_id='local', root=target, video_backend='pyav')
        row = dataset[0]
        self.assertEqual(row['task'], ep.instruction)
        for key, values in (('observation.state', ep.samples[1].state),
                            ('action', ep.samples[1].action),
                            ('observation.active_mask', ep.samples[1].active_mask)):
            np.testing.assert_allclose(row[key].numpy(), values)
        image = row[exporter.feature_key(next(iter(roots)))].numpy()
        self.assertEqual(image.shape, (3, 12, 16))
        np.testing.assert_allclose(image.mean(axis=(1, 2)) * 255, [30, 60, 90], atol=8)
