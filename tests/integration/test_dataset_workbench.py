"""Dataset workbench acceptance and continuity contracts."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.config.vocabulary import load_formal_vocabulary
from domain.vocabulary import Vocabulary, VocabularyError
from infrastructure.config.profiles import build_effective_profile
from infrastructure.video.images_to_video import aligned_session_videos
from domain.state_action import row_action
from infrastructure.persistence.input_snapshot import input_snapshot
from application.export.workbench import DatasetWorkbench, WorkbenchConflict
from infrastructure.persistence.workbench import create_dataset_workbench
from interfaces.web.app import create_app
from infrastructure.persistence.session_index import SessionIndex
from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir, workspace_tmp


class DatasetWorkbenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = new_tmp_dir('workbench_')
        cls.session = build_synth_session(cls.root, frames=42, stereo=True).session
        cls.profile = build_effective_profile({'dataset': {'chunk_steps': 3}})
        create_alignment_adjuster(cls.session, profile=cls.profile).materialize_auto()

    @classmethod
    def tearDownClass(cls):
        cleanup(cls.root)

    def bench(self):
        return create_dataset_workbench(self.session, self.profile)

    def test_formal_vocabulary_ids_are_explicit(self):
        vocabulary = load_formal_vocabulary()
        self.assertEqual(vocabulary.resolve_instruction(['suturing', 'tie_knot'], 'default'),
                         'Tie a knot to secure the suture.')
        invalid = vocabulary.to_dict()
        instructions = invalid['tasks'][0]['instructions']
        instructions.append(dict(instructions[0]))
        with self.assertRaisesRegex(VocabularyError, r'tasks\[0\].instructions\[1\].id'):
            Vocabulary.from_dict(invalid)
        instructions[1]['id'] = 'other'
        instructions[1]['text'] = ' '
        with self.assertRaisesRegex(VocabularyError, r'tasks\[0\].instructions\[1\].text'):
            Vocabulary.from_dict(invalid)

    def test_fragment_reports_and_export_gate_follow_versions(self):
        bench = self.bench()
        status = bench.alignment()
        key = status['key']
        streams = [stream['id'] for stream in status['streams']]
        self.assertFalse(bench.confirm_alignment(key, {streams[0]}, 'reviewer')['reviewed'])
        self.assertTrue(bench.confirm_alignment(key, set(streams), 'reviewer')['reviewed'])
        editor = bench.editor()
        times = editor['boundaries']

        def interval(start, end):
            return {'start_ns': times[start], 'end_ns': times[end]}

        document = editor['document']
        document.update(task={'task_id': 'suturing', 'instruction_id': 'complete_task',
                              'instruction': 'Perform the suturing task.'}, trim=interval(4, 28))
        wrong = {**document, 'task': {**document['task'], 'instruction': 'unreviewed text'}}
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            bench.save(wrong, 0, key)
        saved = bench.save(document, 0, key)
        self.assertTrue(self.bench().editor()['annotations_ready'])
        complete, = self.bench().built.episodes
        self.assertTrue(complete.is_complete_task)
        self.assertEqual(complete.instruction, document['task']['instruction'])
        self.assertFalse(complete.metadata['segments'])
        document['excluded_ranges'] = [interval(14, 18)]
        document['exclusion_reasons'] = {f'{times[14]}:{times[18]}': 'occlusion'}
        document['segments'] = [{**interval(12, 20), 'subtask_id': 'tie_knot',
                                 'instruction_id': 'default', 'instruction': 'Tie a knot to secure the suture.',
                                 'segment_id': 'one-label'}]
        saved = self.bench().save(document, saved.revision, key)
        bench = self.bench()
        episodes = bench.built.episodes
        self.assertEqual(len(episodes), 2)
        self.assertFalse(any(episode.is_complete_task for episode in episodes))
        self.assertEqual(episodes[0].samples[-1].chunk[-1], row_action(bench.rows[12], bench.rows[13]))
        self.assertEqual([ep.metadata['segments'][0]['segment_id'] for ep in episodes], ['one-label'] * 2)
        reports = bench.reports(refresh=True)
        self.assertEqual(len(reports), 2)
        first, second = reports
        source = first['source_key']
        with self.assertRaises(WorkbenchConflict):
            self.bench().selected(source, [first['episode_id']])
        with self.assertRaisesRegex(ValueError, 'unacknowledged'):
            self.bench().decide(first['episode_id'], source, 'passed', 'reviewer', '', '', False)
        self.bench().decide(first['episode_id'], source, 'passed', 'reviewer', '', '', True)
        self.bench().decide(second['episode_id'], source, 'excluded', 'reviewer', 'sample', '', False)
        self.assertEqual(len(self.bench().selected(source, [first['episode_id']])), 1)
        self.bench().save({**document, 'notes': 'revision changed'}, saved.revision, key)
        self.assertEqual([entry['status'] for entry in self.bench().reports()], ['stale'] * 2)
        with self.assertRaises(WorkbenchConflict):
            self.bench().selected(source, [first['episode_id']])
        bench = self.bench()
        stream = bench.cameras[0]
        filename = bench.built.episodes[0].samples[0].frames[stream.id].filename
        (self.session / stream.path / filename).write_bytes(b'invalid image')
        blocked = self.bench().reports(refresh=True)[0]
        self.assertTrue(any(check['status'] == 'fail' and check['stream'] == stream.id
                            for check in blocked['checks']))
        with self.assertRaisesRegex(ValueError, 'blocking errors'):
            self.bench().decide(blocked['episode_id'], blocked['source_key'], 'passed',
                                'reviewer', '', '', True)

    def test_cleaning_and_annotations_are_separately_saved_and_versioned(self):
        with workspace_tmp() as root, TestClient(create_app(index=SessionIndex(root))) as client:
            session = build_synth_session(root, frames=125, stereo=True).session
            auto = create_alignment_adjuster(session).materialize_auto()
            bench = create_dataset_workbench(session)
            status = bench.alignment()
            key = status['key']
            bench.confirm_alignment(key, {stream['id'] for stream in status['streams']}, 'reviewer')
            base = f'/api/v1/sessions/{session.name}/workbench'
            cleaning_url, annotation_url = base + '/cleaning', base + '/annotations'

            cleaning = client.get(cleaning_url).json()
            times = cleaning['boundaries']
            self.assertFalse(cleaning['cleaning']['ready'])
            annotation = client.get(annotation_url).json()['document']
            annotation.update(
                task={'task_id': 'suturing', 'instruction_id': 'complete_task',
                      'instruction': 'Perform the suturing task.'},
                initial_state='Arm 3 holds the needle.',
                outcome='success', notes='Knot held after release.',
                events=[{'timestamp_ns': times[10], 'label': 'Needle exits'},
                        {'timestamp_ns': times[90], 'label': 'Knot tightened'}],
            )
            request = {'key': key, 'base_revision': 0, 'document': annotation}
            self.assertEqual(client.put(annotation_url, json=request).status_code, 409)
            cut = {'key': key, 'base_revision': 0,
                   'trim': {'start_ns': times[5], 'end_ns': times[100]}}
            snapshot = input_snapshot(session)
            response = client.put(cleaning_url, json=cut)
            self.assertTrue(response.is_success, response.text)
            cleaned = response.json()
            self.assertFalse(bench.repo.path.exists())
            self.assertEqual(snapshot['capture_sha256'], input_snapshot(session)['capture_sha256'])

            preview_rows = []

            def preview_writer(_camera, output, rows, *_args, **_kwargs):
                preview_rows.append(len(rows))
                output.touch()

            with patch('infrastructure.video.images_to_video.write_video_rows',
                       side_effect=preview_writer):
                aligned_session_videos(session, 'mp4v', False)
            self.assertEqual(preview_rows, [95] * len(bench.cameras))
            self.assertEqual(client.post(base + '/quality').status_code, 409)
            self.assertEqual(client.put(cleaning_url, json=cut).status_code, 409)

            request['cleaning_key'] = cleaned['key']
            annotation['trim'] = {'start_ns': times[0], 'end_ns': times[-1]}
            response = client.put(annotation_url, json=request)
            self.assertTrue(response.is_success, response.text)
            saved = response.json()
            doc = saved['document']
            self.assertEqual(doc['trim'], cut['trim'])
            self.assertEqual(doc['events'], annotation['events'])
            self.assertTrue(client.get(annotation_url).json()['annotations_ready'])
            checked = create_dataset_workbench(session)
            episode, = checked.built.episodes
            self.assertEqual((episode.start_ns, episode.end_ns), (int(times[5]), int(times[100])))
            self.assertEqual(episode.metadata['demonstration']['outcome'], 'success')
            self.assertEqual(episode.metadata['demonstration']['events'][-1]['timestamp_ns'],
                             int(times[90]))
            self.assertTrue(checked.reports(refresh=True))

            cut.update(base_revision=cleaned['revision'],
                       trim={'start_ns': times[11], 'end_ns': times[100]})
            changed = client.put(cleaning_url, json=cut)
            self.assertTrue(changed.is_success, changed.text)
            editor = client.get(annotation_url).json()
            self.assertEqual(editor['document']['events'], doc['events'])
            self.assertFalse(editor['annotations_ready'])
            self.assertTrue(all(item['status'] == 'stale' for item in
                                client.get(base + '/quality').json()['episodes']))
            request.update(base_revision=saved['base_revision'])
            self.assertEqual(client.put(annotation_url, json=request).status_code, 409)
            request['cleaning_key'] = changed.json()['key']
            self.assertEqual(client.put(annotation_url, json=request).status_code, 422)
            annotation['events'].pop(0)
            response = client.put(annotation_url, json=request)
            self.assertTrue(response.is_success, response.text)

            quality = auto / 'quality.json'
            quality.write_bytes(quality.read_bytes() + b'\n')
            self.assertFalse(client.get(cleaning_url).json()['cleaning']['ready'])
