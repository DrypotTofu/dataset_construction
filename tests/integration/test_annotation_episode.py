"""P4 integration: legacy annotation migration -> episode IR -> export plan."""
from __future__ import annotations

import math
import unittest
from dataclasses import replace
from pathlib import Path

from infrastructure.persistence.session_reader import build_session_manifest
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.annotations import AnnotationConflict, AnnotationRepository
from infrastructure.config.vocabulary import load_vocabulary
from domain.vocabulary import Vocabulary
from application.export.profiles import ExportProfile
from infrastructure.exporters import LeRobotV3Exporter, OpenHExporter
from application.export.validation import InvalidDataError, apply_invalid_policy
from domain.episode import EpisodeSpec, EpisodeSpecError
from application.episode.builder import EpisodeBuildError, EpisodeBuilder
from application.episode.validator import validate_episode
from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir, workspace_tmp


class AnnotationEpisodeFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_path = new_tmp_dir()
        cls.synth = build_synth_session(cls.tmp_path, frames=150)
        cls.manifest = build_session_manifest(cls.synth.session)
        cls.adjuster = create_alignment_adjuster(cls.synth.session,
                                         manifest=cls.manifest)
        cls.timeline = cls.adjuster.auto_timeline()
        cls.vocabulary = load_vocabulary()
        cls.repo = AnnotationRepository(cls.synth.session,
                                        timeline=cls.timeline,
                                        vocabulary=cls.vocabulary)
        cls.doc, cls.report = cls.repo.read_or_migrate(write=True)
        cls.rows = cls.adjuster.auto_result().rows

    @classmethod
    def tearDownClass(cls):
        cleanup(cls.tmp_path)

    def test_migration_written_and_valid(self):
        self.assertIsNotNone(self.doc)
        self.assertEqual(self.doc.revision, 1)
        self.assertTrue(self.repo.exists())
        self.assertEqual(self.doc.task.task_id, 'needle_passing')
        self.assertEqual(len(self.doc.segments), 2)
        self.assertEqual(self.doc.segments[0].instruction, '靠近持针位置')
        self.assertGreater(self.doc.segments[1].start_ns,
                           self.doc.segments[0].start_ns)
        result = self.repo.validate(self.doc)
        self.assertTrue(result.ok, result.problems)

    def test_optimistic_concurrency(self):
        with self.assertRaises(AnnotationConflict):
            self.repo.save(self.doc, base_revision=0)

    def test_task_granularity(self):
        spec = EpisodeSpec(episode_granularity='task', instruction_level='task',
                           chunk_steps=60, min_duration_ns=0,
                           camera_streams=tuple(s.id for s in
                                                self.manifest.image_streams))
        builder = EpisodeBuilder(spec)
        result = builder.build(self.rows, session_id=self.synth.name,
                               document=self.doc,
                               alignment_revision=0)
        self.assertEqual(len(result.episodes), 1)
        episode = result.episodes[0]
        self.assertEqual(episode.instruction, 'Perform needle passing.')
        self.assertEqual(episode.task_id, 'needle_passing')
        self.assertEqual(episode.n_samples, 140 - 60)
        self.assertEqual(len(episode.samples[0].state), 32)
        self.assertEqual(len(episode.samples[0].action), 40)
        self.assertEqual(len(episode.samples[0].chunk), 60)
        self.assertTrue(all(s.frames for s in episode.samples))
        report = validate_episode(episode)
        self.assertTrue(report.ok, report.problems)

    def test_subtask_granularity(self):
        spec = EpisodeSpec(episode_granularity='subtask',
                           instruction_level='subtask', chunk_steps=10,
                           camera_streams=tuple(s.id for s in
                                                self.manifest.image_streams))
        builder = EpisodeBuilder(spec)
        result = builder.build(self.rows, session_id=self.synth.name,
                               document=self.doc,
                               alignment_revision=0)
        self.assertEqual(len(result.episodes), 2)
        self.assertEqual(result.episodes[0].instruction, '靠近持针位置')
        self.assertEqual(result.episodes[0].instruction_id,
                         'needle_passing.approach.0')
        self.assertEqual(result.episodes[0].subtask_id, 'approach')
        self.assertEqual(result.episodes[1].subtask_id, 'grasp_needle')
        for episode in result.episodes:
            self.assertTrue(validate_episode(episode).ok)

    def test_invalid_policy_rejects(self):
        rows = [dict(r) for r in self.rows]
        rows[10] = dict(rows[10])
        rows[10]['valid'] = False
        spec = EpisodeSpec(episode_granularity='task', chunk_steps=5,
                           on_invalid='reject',
                           camera_streams=tuple(s.id for s in
                                                self.manifest.image_streams))
        with self.assertRaises(EpisodeBuildError):
            EpisodeBuilder(spec).build(rows, session_id=self.synth.name,
                                       document=self.doc,
                                       alignment_revision=0)

    def test_locked_vocabulary_cannot_replace_missing_subtask_segments(self):
        document = replace(self.doc, segments=(), vocabulary_lock=self.vocabulary.lock())
        builder = EpisodeBuilder(EpisodeSpec(episode_granularity='subtask', chunk_steps=2))
        with self.assertRaisesRegex(EpisodeBuildError, 'requires annotated segments'):
            builder.build(self.rows, session_id=self.synth.name, document=document)

    def test_legacy_quarantine_splits_the_episode_and_its_action_windows(self):
        rows = [dict(row) for row in self.rows]
        for index in (30, 31):
            rows[index]['valid'] = False
        builder = EpisodeBuilder(EpisodeSpec(on_invalid='quarantine', chunk_steps=2))
        result = builder.build(rows, session_id=self.synth.name, document=self.doc)
        before, after = result.episodes
        self.assertEqual(before.end_ns, int(rows[30]['timeline_timestamp_ns']))
        self.assertEqual(after.start_ns, int(rows[32]['timeline_timestamp_ns']))
        self.assertEqual(before.samples[-1].timeline_timestamp_ns,
                         int(rows[27]['timeline_timestamp_ns']))
        self.assertFalse(before.is_complete_task)
        self.assertFalse(after.is_complete_task)

    def test_episode_spec_keeps_boolean_false_and_rejects_text(self):
        for field in ('include_subtask_metadata', 'preserve_source_timestamps'):
            with self.subTest(field=field):
                self.assertIs(getattr(EpisodeSpec.from_dict({field: False}), field), False)
                with self.assertRaisesRegex(EpisodeSpecError, field):
                    EpisodeSpec.from_dict({field: 'false'})

    def test_open_h_rejects_empty_export_before_creating_output(self):
        with workspace_tmp() as temp:
            out = temp / 'open_h'
            with self.assertRaisesRegex(ValueError, 'no episodes to export'):
                OpenHExporter(ExportProfile(format='open_h')).export([], out)
            self.assertFalse(out.exists())

    def test_export_plan_and_invalid_policy(self):
        spec = EpisodeSpec(episode_granularity='task', chunk_steps=5,
                           camera_streams=tuple(s.id for s in
                                                self.manifest.image_streams))
        episode = EpisodeBuilder(spec).build(
            self.rows, session_id=self.synth.name, document=self.doc,
            alignment_revision=0).episodes[0]
        profile = ExportProfile(
            episode_granularity='task', instruction_level='task',
            image_sizes={s.id: (12, 16)
                         for s in self.manifest.image_streams})
        plan = LeRobotV3Exporter(profile).plan([episode])
        self.assertEqual(plan.features['observation.state']['shape'], (32,))
        self.assertEqual(plan.features['action']['shape'], (40,))
        self.assertEqual(plan.tasks, ['Perform needle passing.'])
        self.assertEqual(plan.episodes[0]['n_samples'], episode.n_samples)

        import copy
        bad = copy.deepcopy(episode)
        state = list(bad.samples[0].state)
        state[0] = math.nan
        bad.samples[0].state = tuple(state)
        with self.assertRaises(InvalidDataError):
            apply_invalid_policy(bad, 'reject')
        quarantined, report = apply_invalid_policy(bad, 'quarantine')
        self.assertEqual(report['dropped_samples'], 1)
        self.assertEqual(quarantined.n_samples, bad.n_samples - 1)

        open_h = OpenHExporter(profile).plan([episode])
        self.assertEqual(open_h.format, 'open_h')
        mapped = OpenHExporter(profile).to_episode(episode)
        self.assertEqual(mapped['language']['task'], 'needle_passing')
        self.assertEqual(len(mapped['observations']), episode.n_samples)


if __name__ == '__main__':
    unittest.main()
