"""P1/P2 config and infrastructure tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from infrastructure.config.profiles import (
    ConfigError,
    build_effective_profile,
    deep_merge,
    profile_hash,
    validate_profile,
)
from infrastructure.persistence.atomic_io import (
    append_jsonl,
    atomic_write_json,
    file_lock,
    hash_manifest,
    read_jsonl,
    verify_hash_manifest,
)
from application.jobs.job import CANCELLED, FAILED, RUNNING, SUCCEEDED
from infrastructure.persistence.jobs import JobStore
from infrastructure.persistence.lineage import ArtifactRecord, is_stale, mark_stale, read_stale
from tests.support import REPO_ROOT, workspace_tmp


class ConfigTests(unittest.TestCase):
    def test_defaults_valid(self):
        profile = build_effective_profile()
        self.assertTrue(profile.ok)
        self.assertEqual(profile.get('alignment', 'target_fps'), 30.0)
        self.assertEqual(len(profile.hash), 64)

    def test_merge_override(self):
        profile = build_effective_profile(
            {'alignment': {'max_match_gap_ms': 20.0}},
            overrides={'dataset': {'on_invalid': 'quarantine'}})
        self.assertEqual(profile.get('alignment', 'max_match_gap_ms'), 20.0)
        self.assertEqual(profile.get('dataset', 'on_invalid'), 'quarantine')
        # untouched nested defaults survive
        self.assertEqual(profile.get('alignment', 'manual', 'preview_window_s'),
                         2.0)

    def test_unknown_field(self):
        problems = validate_profile(deep_merge(
            {'alignment': {'bogus': 1}}, {}))
        self.assertTrue(any('unknown config field' in p for p in problems))

    def test_invalid_range(self):
        with self.assertRaises(ConfigError):
            build_effective_profile({'alignment': {'max_match_gap_ms': 0.0}})

    def test_joint_match_must_be_boolean(self):
        with self.assertRaisesRegex(ConfigError, 'joint_match must be a boolean'):
            build_effective_profile({'alignment': {'joint_match': 'yes'}})

    def test_invalid_enum(self):
        problems = validate_profile({
            'schema_version': 2,
            'alignment': {'clock_fit': 'magic'},
            'cleaning': {}, 'dataset': {},
        }, strict=False)
        self.assertTrue(any('clock_fit' in p for p in problems))

    def test_hash_is_stable_and_order_independent(self):
        a = {'b': 2, 'a': 1}
        b = {'a': 1, 'b': 2}
        self.assertEqual(profile_hash(a), profile_hash(b))
        self.assertNotEqual(profile_hash(a), profile_hash({'a': 2, 'b': 2}))

    def test_json_profile_file(self):
        with workspace_tmp() as tmp:
            path = Path(tmp) / 'profile.json'
            path.write_text(json.dumps({'alignment': {'target_fps': 60.0}}),
                            encoding='utf-8')
            profile = build_effective_profile(path)
            self.assertEqual(profile.get('alignment', 'target_fps'), 60.0)
            self.assertIn(str(path), profile.sources)

    def test_shipped_example_profiles(self):
        for rel in ('config/processing/alignment_default.json',
                    'config/exporters/lerobot_task.json',
                    'config/exporters/lerobot_subtask.json'):
            profile = build_effective_profile(REPO_ROOT / rel)
            self.assertTrue(profile.ok, rel)
            self.assertEqual(len(profile.hash), 64)


class AtomicIoTests(unittest.TestCase):
    def test_atomic_write_and_jsonl(self):
        with workspace_tmp() as tmp:
            path = Path(tmp) / 'a' / 'b.json'
            atomic_write_json(path, {'x': 1})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')),
                             {'x': 1})
            log = Path(tmp) / 'log.jsonl'
            append_jsonl(log, {'n': 1})
            append_jsonl(log, {'n': 2})
            self.assertEqual([r['n'] for r in read_jsonl(log)], [1, 2])

    def test_lock_excludes_second_holder(self):
        with workspace_tmp() as tmp:
            target = Path(tmp) / 'resource'
            with file_lock(target, timeout_s=2.0):
                # Use another process so a broken lock implementation cannot hang the runner.
                script = f"""
import sys
sys.path.insert(0, {str(REPO_ROOT / 'src')!r})
from infrastructure.persistence.atomic_io import LockTimeout, file_lock
try:
    with file_lock(sys.argv[1], timeout_s=0.1, stale_after_s=0):
        sys.exit(2)
except LockTimeout:
    sys.exit(0)
"""
                subprocess.run([sys.executable, '-c', script, str(target)],
                               check=True, timeout=5)

    def test_lock_releases_when_owner_exits_without_cleanup(self):
        with workspace_tmp() as tmp:
            target = Path(tmp) / 'resource'
            script = f"""
import os, sys
sys.path.insert(0, {str(REPO_ROOT / 'src')!r})
from infrastructure.persistence.atomic_io import file_lock
with file_lock(sys.argv[1]):
    os._exit(0)
"""
            subprocess.run([sys.executable, '-c', script, str(target)],
                           check=True, timeout=5)
            with file_lock(target, timeout_s=0.1) as lock:
                self.assertTrue(lock.is_file())

    def test_hash_manifest_detects_change(self):
        with workspace_tmp() as tmp:
            root = Path(tmp)
            (root / 'a.txt').write_text('one', encoding='utf-8')
            manifest = hash_manifest(root)
            self.assertTrue(verify_hash_manifest(root, manifest)['ok'])
            (root / 'a.txt').write_text('two', encoding='utf-8')
            report = verify_hash_manifest(root, manifest)
            self.assertFalse(report['ok'])
            self.assertEqual(report['changed'], ['a.txt'])

    def test_hash_manifest_reuses_saved_scan_rules(self):
        with workspace_tmp() as root:
            (root / '_web_preview').mkdir()
            (root / '_web_preview' / 'existing.csv').write_text('included', encoding='utf-8')
            (root / 'alignment').mkdir()
            (root / 'alignment' / 'auto.csv').write_text('excluded', encoding='utf-8')
            (root / 'notes.txt').write_text('excluded by glob', encoding='utf-8')
            manifest = hash_manifest(root, patterns=('*.csv',), exclude_dirs=('alignment',))
            report = verify_hash_manifest(root, json.loads(json.dumps(manifest)))
            self.assertTrue(report['ok'])
            self.assertEqual(report['added'], [])
            self.assertEqual(report['current_files'], 1)
            del manifest['scan']
            self.assertTrue(verify_hash_manifest(root, manifest)['ok'])


class JobStoreTests(unittest.TestCase):
    def test_split_runtime_paths_keep_history_scoped_to_its_data_root(self):
        with workspace_tmp() as tmp, patch.dict(os.environ, {
            'DATACOLLECTION_VAR_DIR': str(tmp / 'runtime'),
        }):
            first = tmp / 'first'
            old = JobStore(first / '_web_logs')
            historical, _ = old.create('export')
            old.start(historical)
            old.finish(historical, result={'frames': 10})
            old.append_log(historical.id, 'legacy output')
            old_snapshot = old.job_path(historical.id).read_bytes()

            current = JobStore.for_data_root(first)
            other = JobStore.for_data_root(tmp / 'second')
            job, _ = current.create('align')
            current.start(job)
            self.assertTrue(current.request_cancel(job.id))
            self.assertTrue(current.cancel_path(job.id).is_relative_to(tmp / 'runtime' / 'state'))
            self.assertTrue(current.log_file(job.id).is_relative_to(tmp / 'runtime' / 'logs'))
            self.assertEqual(current.get(historical.id).status, SUCCEEDED)
            self.assertIn('legacy output', current.read_log(historical.id))
            self.assertIsNone(other.get(job.id))
            self.assertIsNone(other.get(historical.id))
            self.assertEqual(old.job_path(historical.id).read_bytes(), old_snapshot)

    def test_idempotency_and_lifecycle(self):
        with workspace_tmp() as tmp:
            store = JobStore(Path(tmp), code_version='test')
            job, created = store.create('export', session='s1',
                                        idempotency_key='export:s1')
            self.assertTrue(created)
            same, created2 = store.create('export', session='s1',
                                          idempotency_key='export:s1')
            self.assertFalse(created2)
            self.assertEqual(job.id, same.id)
            store.start(job)
            store.finish(job, result={'frames': 10})
            self.assertEqual(store.get(job.id).status, SUCCEEDED)
            # succeeded job still deduplicates
            again, created3 = store.create('export', session='s1',
                                           idempotency_key='export:s1')
            self.assertFalse(created3)
            self.assertEqual(again.status, SUCCEEDED)

    def test_cancel_flag(self):
        with workspace_tmp() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('align', session='s')
            store.start(job)
            self.assertTrue(store.request_cancel(job.id))
            self.assertTrue(store.is_cancelled(job.id))
            store.cancel(job)
            self.assertEqual(store.get(job.id).status, CANCELLED)
            self.assertFalse(store.request_cancel(job.id))

    def test_recover_interrupted(self):
        with workspace_tmp() as tmp:
            store = JobStore(Path(tmp), heartbeat_stale_s=0.0)
            job, _ = store.create('build', session='s')
            store.start(job)
            job.heartbeat_epoch = time.time() - 100
            store.save(job)
            recovered = store.recover()
            self.assertEqual(len(recovered), 1)
            self.assertEqual(store.get(job.id).status, FAILED)
            self.assertEqual(store.get(job.id).error_code, 'interrupted')

    def test_status_polling_does_not_block_on_writer_recovery_lock(self):
        with workspace_tmp() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('alignment-auto', session='s')
            store.start(job)
            script = f"""
import sys
sys.path.insert(0, {str(REPO_ROOT / 'src')!r})
from infrastructure.process.pipeline import PipelineJobs
jobs = PipelineJobs()
status = jobs.status({job.id!r}, {str(Path(tmp))!r})
assert status['status'] == 'running', status
assert len(jobs.running_jobs({str(Path(tmp))!r})) == 1
"""
            with file_lock(store.jobs_dir / 'index', timeout_s=2.0):
                result = subprocess.run(
                    [sys.executable, '-c', script], capture_output=True,
                    text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_get_retries_transient_windows_permission_denial(self):
        with workspace_tmp() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('alignment-auto', session='s')
            with patch('infrastructure.persistence.jobs.read_json',
                       side_effect=[PermissionError('atomic replace'), job.to_dict()]), \
                    patch('infrastructure.persistence.jobs.time.sleep'):
                loaded = store.get(job.id)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.id, job.id)

    def test_log_append(self):
        with workspace_tmp() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('x')
            store.append_log(job.id, 'hello')
            self.assertIn('hello', store.read_log(job.id))


class LineageTests(unittest.TestCase):
    def test_stale_detection(self):
        record = ArtifactRecord('ep', 'episode', 's', alignment_revision=1,
                                annotation_revision=2)
        stale, reasons = is_stale(record, alignment_revision=2,
                                  annotation_revision=2)
        self.assertTrue(stale)
        self.assertTrue(reasons)

    def test_mark_and_read(self):
        with workspace_tmp() as tmp:
            mark_stale(tmp, reason='test', artifacts=['ep'], alignment_revision=3)
            data = read_stale(tmp)
            self.assertEqual(data['reason'], 'test')
            self.assertEqual(data['alignment_revision'], 3)


if __name__ == '__main__':
    unittest.main()
