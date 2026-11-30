"""Workbench must preserve export format and subtask policy end to end."""
from __future__ import annotations

import json
import unittest

from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from interfaces.cli.main import main
from infrastructure.config.profiles import build_effective_profile
from infrastructure.exporters.open_h import OpenHExporter
from infrastructure.persistence.workbench import create_dataset_workbench
from tests.fixtures import build_synth_session
from tests.support import workspace_tmp


class WorkbenchExportProfileTests(unittest.TestCase):
    def test_locked_subtasks_generate_open_h_dataset(self):
        with workspace_tmp('workbench_export_profile_') as root:
            session = build_synth_session(root, frames=42, stereo=True).session
            overrides = {'dataset': {
                'format': 'open_h', 'episode_granularity': 'subtask',
                'instruction_level': 'subtask', 'chunk_steps': 3,
            }}
            profile = build_effective_profile(overrides)
            create_alignment_adjuster(session, profile=profile).materialize_auto()
            bench = create_dataset_workbench(session, profile)
            self.assertEqual(bench.spec.episode_granularity, 'subtask')
            self.assertEqual(bench.spec.instruction_level, 'subtask')
            self.assertEqual(bench.export_profile.format, 'open_h')
            self.assertEqual(bench.export_profile.episode_granularity, 'subtask')
            self.assertEqual(bench.export_profile.instruction_level, 'subtask')

            alignment = bench.alignment()
            key = alignment['key']
            bench.confirm_alignment(
                key, {stream['id'] for stream in alignment['streams']}, 'reviewer')
            editor = bench.editor()
            times = editor['boundaries']

            def interval(start, end):
                return {'start_ns': times[start], 'end_ns': times[end]}

            document = editor['document']
            document.update(
                task={'task_id': 'suturing', 'instruction_id': 'complete_task',
                      'instruction': 'Perform the suturing task.'},
                trim=interval(2, 36),
                segments=[
                    {**interval(4, 16), 'segment_id': 'position',
                     'subtask_id': 'position_needle', 'instruction_id': 'default',
                     'instruction': 'Position the needle for suturing.'},
                    {**interval(20, 32), 'segment_id': 'tie',
                     'subtask_id': 'tie_knot', 'instruction_id': 'default',
                     'instruction': 'Tie a knot to secure the suture.'},
                ])
            bench.save(document, 0, key)
            bench = create_dataset_workbench(session, profile)

            built = bench.built.episodes
            self.assertEqual(len(built), 2)
            self.assertEqual([episode.subtask_id for episode in built],
                             ['position_needle', 'tie_knot'])
            self.assertEqual([episode.instruction for episode in built],
                             ['Position the needle for suturing.',
                              'Tie a knot to secure the suture.'])
            self.assertIsInstance(bench.exporter(built), OpenHExporter)

            reports = bench.reports(refresh=True)
            self.assertEqual(len(reports), 2)
            for report in reports:
                bench.decide(report['episode_id'], report['source_key'], 'passed',
                             'reviewer', '', '', True)

            profile_path = root / 'open_h_profile.json'
            profile_path.write_text(json.dumps(overrides), encoding='utf-8')
            out = root / 'accepted_dataset'
            result = main([
                'dataset', 'generate', '--session', str(session),
                '--profile', str(profile_path), '--source-key', reports[0]['source_key'],
                *[arg for report in reports for arg in ('--episode', report['episode_id'])],
                '--out', str(out),
            ])
            self.assertEqual(result, 0)
            target = out / 'open_h' / 'open_h_episodes.jsonl'
            self.assertTrue(target.is_file())
            exported = [json.loads(line) for line in
                        target.read_text(encoding='utf-8').splitlines()]
            self.assertEqual([item['language']['subtask'] for item in exported],
                             ['position_needle', 'tie_knot'])
            report = json.loads((out / 'export_report.json').read_text(encoding='utf-8'))
            self.assertEqual(report['format'], 'open_h')
            self.assertEqual(report['status'], 'written')
            self.assertEqual(report['profile']['episode_granularity'], 'subtask')
            self.assertEqual(report['profile']['instruction_level'], 'subtask')


if __name__ == '__main__':
    unittest.main()
