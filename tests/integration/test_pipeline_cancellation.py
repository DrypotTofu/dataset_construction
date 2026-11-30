"""Pipeline cancellation is bounded and terminates descendant workers."""
from __future__ import annotations

import os
import sys
import time
import unittest
from unittest.mock import patch

from infrastructure.process.pipeline import PipelineJobs
from tests.integration.test_acquisition_process_tree import _force_pid, _pid_exited
from tests.support import REPO_ROOT, workspace_tmp


class PipelineCancellationTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32', 'uses Windows taskkill process-tree semantics')
    def test_cancel_uncooperative_job_kills_child_and_finishes(self):
        with workspace_tmp('pipeline_cancel_') as root:
            logs = root / '_web_logs'
            child_pid_file = root / 'child.pid'
            jobs = PipelineJobs()
            with (patch.dict(os.environ, {'PYTHONPATH': str(REPO_ROOT)}),
                  patch('infrastructure.process.pipeline.CANCEL_GRACE_S', 0.2)):
                job = jobs.start('cancel-test', 'uncooperative worker', [
                    'tests.fixtures.pipeline_ignore_cancel',
                    '--child-pid-file', str(child_pid_file),
                ], logs)
                deadline = time.monotonic() + 10
                while not child_pid_file.is_file() and time.monotonic() < deadline:
                    current = jobs.status(job['id'], logs)
                    self.assertEqual(current['status'], 'running', jobs.log_tail(job['id'], logs))
                    time.sleep(0.05)
                self.assertTrue(child_pid_file.is_file(), 'fixture child PID was not published')
                child_pid = int(child_pid_file.read_text())
                self.addCleanup(_force_pid, child_pid)

                self.assertTrue(jobs.cancel(job['id'], logs))
                deadline = time.monotonic() + 15
                while job['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.05)
                    job = jobs.status(job['id'], logs)

            self.assertEqual(job['job_status'], 'cancelled', jobs.log_tail(job['id'], logs))
            child_deadline = time.monotonic() + 5
            while not _pid_exited(child_pid) and time.monotonic() < child_deadline:
                time.sleep(0.05)
            self.assertTrue(_pid_exited(child_pid), 'pipeline descendant survived cancellation')


if __name__ == '__main__':
    unittest.main()
