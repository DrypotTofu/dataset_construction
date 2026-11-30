"""Emergency acquisition shutdown must not orphan camera-like child workers."""
from __future__ import annotations

import ctypes
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from infrastructure.process.process_tree import WindowsProcessTree
from infrastructure.process.acquisition import AcquisitionJob
from tests.support import workspace_tmp


def _force_pid(pid: int) -> None:
    if sys.platform == 'win32':
        subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False)


def _pid_exited(pid: int) -> bool:
    if sys.platform != 'win32':
        try:
            import os
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return True
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value != 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class AcquisitionProcessTreeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32', 'uses Windows job objects')
    def test_emergency_kill_terminates_parent_and_child_worker(self):
        self.check_emergency_kill(False)

    @unittest.skipUnless(sys.platform == 'win32', 'uses Windows job objects')
    def test_recorder_can_exit_before_its_worker_during_emergency_kill(self):
        self.check_emergency_kill(True)

    def check_emergency_kill(self, parent_exits_during_grace: bool):
        with workspace_tmp('acq_process_tree_') as root:
            child_pid_file = root / 'child.pid'
            launch_flag = root / 'spawn.ready'
            stop_flag = root / 'recording.stop'
            parent_code = (
                'import pathlib, subprocess, sys, time\n'
                f'while not pathlib.Path({str(launch_flag)!r}).exists(): time.sleep(0.01)\n'
                'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])\n'
                f'pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid))\n'
            )
            if parent_exits_during_grace:
                parent_code += f'while not pathlib.Path({str(stop_flag)!r}).exists(): time.sleep(0.01)\n'
            else:
                parent_code += 'time.sleep(120)\n'
            proc = subprocess.Popen([sys.executable, '-u', '-c', parent_code],
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            self.addCleanup(_force_pid, proc.pid)
            tree = WindowsProcessTree(proc)
            launch_flag.touch()
            deadline = time.monotonic() + 10
            while not child_pid_file.is_file() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    self.fail('fixture parent exited before creating its child')
                time.sleep(0.05)
            self.assertTrue(child_pid_file.is_file(), 'fixture child PID was not published')
            child_pid = int(child_pid_file.read_text())
            self.addCleanup(_force_pid, child_pid)

            job = AcquisitionJob('tree-test', Path('acquisition/default.yaml'), 'recording',
                                 root / 'recording.log', stop_flag,
                                 proc, False, str(root), process_tree=tree)
            self.addCleanup(tree.close)
            with patch('infrastructure.process.acquisition.KILL_GRACE_S',
                       2 if parent_exits_during_grace else 0):
                result = job.kill()

            self.assertIsNotNone(proc.poll(), 'recorder parent is still running')
            if parent_exits_during_grace:
                self.assertEqual(proc.returncode, 0)
            child_deadline = time.monotonic() + 5
            while not _pid_exited(child_pid) and time.monotonic() < child_deadline:
                time.sleep(0.05)
            self.assertTrue(_pid_exited(child_pid), 'descendant worker survived the emergency kill')
            self.assertNotIn('进程树清理异常', result.get('error') or '')


if __name__ == '__main__':
    unittest.main()
