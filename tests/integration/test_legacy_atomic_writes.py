"""Legacy review endpoints must persist metadata through atomic replacement."""
from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient

from infrastructure.persistence.atomic_io import atomic_write_json
from interfaces.web.app import _validate_annotations, create_app
from infrastructure.persistence.session_index import SessionIndex
from tests.fixtures import build_synth_session
from tests.support import cleanup, new_tmp_dir


class LegacyAtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self.folder = new_tmp_dir()
        self.addCleanup(cleanup, self.folder)
        self.session = build_synth_session(self.folder, frames=4)
        self.index = SessionIndex(self.folder)
        self.client = TestClient(create_app(index=self.index))
        self.addCleanup(self.client.close)

    def test_metadata_annotations_and_manifest_use_atomic_writes(self):
        calls = []

        def record(path, value, **kwargs):
            calls.append(path)
            return atomic_write_json(path, value, **kwargs)

        with patch('interfaces.web.app.atomic_write_json', wraps=record), patch(
                'infrastructure.persistence.session_index.atomic_write_json', wraps=record):
            response = self.client.put(
                f'/api/sessions/{self.session.name}/meta',
                json={'task_type': 'other', 'operator': 'atomic-test'},
            )
            self.assertTrue(response.is_success, response.text)
            response = self.client.put(
                f'/api/sessions/{self.session.name}/annotations',
                json={'status': 'approved', 'reviewed_by': 'atomic-test',
                      'reviewed_at': '2026-11-26T18:00:00+08:00'},
            )
            self.assertTrue(response.is_success, response.text)

        self.assertEqual(calls, [self.session.session / 'session_meta.json',
                                 self.session.session / 'annotations.json',
                                 self.folder / 'review_manifest.json'])
        metadata = json.loads(calls[0].read_text(encoding='utf-8'))
        annotations = json.loads(calls[1].read_text(encoding='utf-8'))
        manifest = json.loads(calls[2].read_text(encoding='utf-8'))
        self.assertEqual(metadata['operator'], 'atomic-test')
        self.assertEqual(annotations['status'], 'approved')
        self.assertEqual(manifest[self.session.name]['status'], 'approved')

    def test_root_switch_waits_for_annotation_validation_and_save(self):
        other = build_synth_session(self.folder / 'other_root', frames=4,
                                    name=self.session.name)
        other_annotations = other.session / 'annotations.json'
        original = other_annotations.read_bytes()
        validated = Event()
        continue_save = Event()
        switch_started = Event()
        switched = Event()

        def wait_after_validation(*args):
            result = _validate_annotations(*args)
            validated.set()
            self.assertTrue(continue_save.wait(5))
            return result

        def switch_root():
            switch_started.set()
            with self.index.mutation_lock:
                self.index.set_root(other.root)
                switched.set()

        with (ThreadPoolExecutor(max_workers=2) as pool,
              patch('interfaces.web.app._validate_annotations',
                    side_effect=wait_after_validation)):
            save = pool.submit(self.client.put,
                               f'/api/sessions/{self.session.name}/annotations',
                               json={'notes': 'edit original session'})
            try:
                self.assertTrue(validated.wait(5))
                switch = pool.submit(switch_root)
                self.assertTrue(switch_started.wait(5))
                self.assertFalse(switched.wait(0.2))
            finally:
                continue_save.set()
            response = save.result(timeout=5)
            switch.result(timeout=5)

        self.assertTrue(response.is_success, response.text)
        saved = json.loads((self.session.session / 'annotations.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['notes'], 'edit original session')
        self.assertEqual(other_annotations.read_bytes(), original)
        self.assertTrue((self.folder / 'review_manifest.json').is_file())
        self.assertFalse((other.root / 'review_manifest.json').exists())


if __name__ == '__main__':
    unittest.main()
