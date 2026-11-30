"""Multiple English vocabularies, annotation locks and workbench API flow."""
from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.config.vocabulary_catalog import VocabularyCatalog
from infrastructure.config.vocabulary import load_formal_vocabulary
from domain.vocabulary import Vocabulary, VocabularyError
from application.export.workbench import DatasetWorkbench, WorkbenchConflict
from infrastructure.persistence.workbench import create_dataset_workbench
from interfaces.web.app import create_app
from infrastructure.persistence.session_index import SessionIndex
from tests.fixtures import build_synth_session
from tests.support import REPO_ROOT, cleanup, new_tmp_dir


class VocabularyCatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = new_tmp_dir('vocabulary_catalog_')
        self.addCleanup(cleanup, self.root)

    def test_shipped_vocabularies_are_discoverable_and_english(self):
        entries, rejected = VocabularyCatalog().scan()
        self.assertEqual(rejected, [])
        self.assertEqual({entry.vocabulary.vocabulary_id for entry in entries},
                         {'surgical_basic', 'needle_passing'})
        for entry in entries:
            for task in entry.vocabulary.tasks:
                self.assertTrue(task.label_en)
                self.assertTrue(all(item.isascii() for item in task.instructions))
                for subtask in task.subtasks:
                    self.assertTrue(subtask.label_en)
                    self.assertTrue(all(item.isascii() for item in subtask.instructions))

    def test_bad_files_are_rejected_without_blocking_valid_entries(self):
        catalog_dir = self.root / 'catalog'
        catalog_dir.mkdir()
        source = REPO_ROOT / 'config' / 'vocabularies'
        (catalog_dir / 'valid.yaml').write_bytes((source / 'needle_passing.yaml').read_bytes())
        (catalog_dir / 'broken.yaml').write_text('tasks: [\n', encoding='utf-8')
        catalog = VocabularyCatalog(catalog_dir)
        entries, rejected = catalog.scan()
        self.assertEqual([item.vocabulary.vocabulary_id for item in entries], ['needle_passing'])
        self.assertEqual([item['file'] for item in rejected], ['broken.yaml'])
        with self.assertRaises(VocabularyError):
            catalog.resolve('../needle_passing.yaml')
        with self.assertRaises(VocabularyError):
            catalog.resolve('config/vocabularies/needle_passing.yaml')

    def test_archived_lock_remains_readable_but_is_not_a_new_choice(self):
        archived = load_formal_vocabulary(
            REPO_ROOT / 'config' / 'vocabularies' / 'archive' / 'surgical_basic_1.0.0_zh.yaml')
        restored = VocabularyCatalog().resolve_lock(archived.lock())
        self.assertEqual(restored.lock(), archived.lock())
        entries, _ = VocabularyCatalog().scan()
        self.assertEqual([item.vocabulary.version for item in entries
                          if item.vocabulary.vocabulary_id == 'surgical_basic'], ['1.1.0'])


class VocabularyWorkbenchApiTests(unittest.TestCase):
    def setUp(self):
        self.root = new_tmp_dir('vocabulary_workbench_')
        self.addCleanup(cleanup, self.root)
        self.session = build_synth_session(self.root, frames=24).session
        create_alignment_adjuster(self.session).materialize_auto()
        self.client = TestClient(create_app(index=SessionIndex(self.root)))
        self.base = f'/api/v1/sessions/{self.session.name}/workbench'
        status = self.client.get(self.base + '/alignment').json()
        reviewed = self.client.post(self.base + '/alignment', json={
            'key': status['key'], 'streams': [item['id'] for item in status['streams']],
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.key = reviewed.json()['key']

    def test_select_save_restore_and_migrate_vocabulary(self):
        listing = self.client.get(self.base + '/vocabularies')
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual({item['vocabulary_id'] for item in listing.json()['vocabularies']},
                         {'surgical_basic', 'needle_passing'})
        selected = self.client.get(self.base + '/fragments',
                                   params={'vocabulary': 'needle_passing'})
        self.assertEqual(selected.status_code, 200, selected.text)
        editor = selected.json()
        self.assertEqual(editor['vocabulary']['vocabulary_id'], 'needle_passing')
        document = editor['document']
        document['task'] = {'task_id': 'needle_passing', 'instruction_id': 'complete_task',
                            'instruction': 'Pass the needle between the robot arms.'}
        saved = self.client.put(self.base + '/fragments', json={
            'key': self.key, 'base_revision': 0, 'document': document,
            'vocabulary_id': 'needle_passing',
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        lock = saved.json()['document']['vocabulary_lock']
        self.assertEqual(lock['vocabulary_id'], 'needle_passing')

        restored = self.client.get(self.base + '/fragments')
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()['vocabulary']['sha256'], lock['sha256'])
        workbench = create_dataset_workbench(self.session)
        self.assertEqual(workbench.require_fragments().task.instruction,
                         'Pass the needle between the robot arms.')
        self.assertEqual(workbench.source['vocabulary'], lock)
        forged = self.client.get(self.base + '/fragments',
                                 params={'vocabulary': '../task_vocabulary.yaml'})
        self.assertEqual(forged.status_code, 422)

        migrated = self.client.put(self.base + '/fragments', json={
            'key': self.key, 'base_revision': 1, 'document': document,
            'vocabulary_id': 'surgical_basic', 'migrate_vocabulary': False,
        })
        self.assertEqual(migrated.status_code, 409)
        document['task'] = {'task_id': 'suturing', 'instruction_id': 'complete_task',
                            'instruction': 'Perform the suturing task.'}
        migrated = self.client.put(self.base + '/fragments', json={
            'key': self.key, 'base_revision': 1, 'document': document,
            'vocabulary_id': 'surgical_basic', 'migrate_vocabulary': True,
        })
        self.assertEqual(migrated.status_code, 200, migrated.text)
        changed = load_formal_vocabulary()
        changed.digest = '0' * 64
        with self.assertRaisesRegex(WorkbenchConflict, 'without a version upgrade'):
            create_dataset_workbench(self.session, vocabulary=changed).save(
                migrated.json()['document'], 2, self.key, migrate=True)


if __name__ == '__main__':
    unittest.main()
