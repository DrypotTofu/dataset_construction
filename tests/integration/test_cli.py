"""CLI integration: manifest -> annotate migrate -> episode build."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir, workspace_tmp
from interfaces.cli.main import main
from infrastructure.persistence.lineage import read_lineage, write_lineage


class CliFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_path = new_tmp_dir()
        cls.synth = build_synth_session(cls.tmp_path, frames=120)
        cls.session = str(cls.synth.session)

    @classmethod
    def tearDownClass(cls):
        cleanup(cls.tmp_path)

    def _run(self, *args: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(list(args))
        return code, buffer.getvalue()

    def test_manifest(self):
        code, out = self._run('manifest', '--session', self.session)
        self.assertEqual(code, 0)
        manifest = json.loads(out)
        self.assertEqual(manifest['schema_version'], 2)

    def test_migrate_and_build(self):
        code, out = self._run('annotate', 'migrate', '--session', self.session,
                              '--write')
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['written'])
        out_dir = self.tmp_path / 'episodes'
        code, out = self._run('episode', 'build', '--session', self.session,
                              '--granularity', 'subtask',
                              '--instruction-level', 'subtask',
                              '--chunk-steps', '5', '--out', str(out_dir))
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(len(payload['episodes']), 2)
        for entry in payload['episodes']:
            self.assertTrue(entry['validation_ok'], entry)
            self.assertTrue((out_dir / entry['episode_id'] / 'ir.json').is_file())
            self.assertTrue((out_dir / entry['episode_id'] /
                             'action_chunks.npy').is_file())

    def test_adjust_preview_cli(self):
        code, out = self._run('manifest', '--session', self.session)
        manifest = json.loads(out)
        anchor = next(s['stream_id'] for s in manifest['streams']
                      if s['role'] == 'endoscope')
        # target is far enough to be obviously invalid but preview must not write
        code, out = self._run(
            'adjust', 'preview', '--session', self.session,
            '--scope', 'stream', '--stream', anchor, '--sample', '000010',
            '--target-ms', '1700000001000', '--window-ms', '100')
        self.assertEqual(code, 0, out)
        preview = json.loads(out)
        self.assertIn('delta_ms', preview)
        self.assertFalse((self.synth.session / 'alignment').exists())

    def test_export_retry_repairs_latest_index_without_replacing_newer_version(self):
        with workspace_tmp() as root:
            session = build_synth_session(root, frames=120).session
            index_path = session / 'dataset_export' / 'lineage.json'
            code, out = self._run('annotate', 'migrate', '--session', str(session), '--write')
            self.assertEqual(code, 0, out)
            command = ('export', 'run', '--session', str(session), '--format', 'open_h')

            def fail_index_write(path, record, parents):
                if path == index_path:
                    raise OSError('simulated index write failure')
                return write_lineage(path, record, parents)

            with patch('interfaces.cli.artifacts.write_lineage', side_effect=fail_index_write):
                with self.assertRaisesRegex(OSError, 'simulated index write failure'):
                    self._run(*command, '--chunk-steps', '5')
            self.assertFalse(index_path.exists())

            code, out = self._run(*command, '--chunk-steps', '5')
            self.assertEqual(code, 0, out)
            older = json.loads(out)
            self.assertTrue(older['reused'])
            self.assertEqual(read_lineage(index_path).artifact.path, older['out'])
            self.assertTrue((Path(older['out']) / 'open_h_episodes.jsonl').is_file())

            with patch('interfaces.cli.artifacts.write_lineage', side_effect=fail_index_write):
                with self.assertRaisesRegex(OSError, 'simulated index write failure'):
                    self._run(*command, '--chunk-steps', '6')
            self.assertEqual(read_lineage(index_path).artifact.path, older['out'])

            code, out = self._run(*command, '--chunk-steps', '6')
            self.assertEqual(code, 0, out)
            newer = json.loads(out)
            self.assertTrue(newer['reused'])
            self.assertNotEqual(newer['out'], older['out'])
            self.assertEqual(read_lineage(index_path).artifact.path, newer['out'])

            code, out = self._run(*command, '--chunk-steps', '5')
            self.assertEqual(code, 0, out)
            self.assertTrue(json.loads(out)['reused'])
            self.assertEqual(read_lineage(index_path).artifact.path, newer['out'])


if __name__ == '__main__':
    unittest.main()
