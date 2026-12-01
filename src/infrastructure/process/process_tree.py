"""Process-group creation and bounded process-tree termination."""
from __future__ import annotations

import os
import signal
import subprocess
import sys

KILL_WAIT_S = 20.0


def process_group_kwargs() -> dict:
    """Put a service-owned subprocess and its descendants in their own group."""
    if sys.platform == 'win32':
        return {'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
                'start_new_session': False}
    return {'creationflags': 0, 'start_new_session': True}


def kill_process_tree(proc: subprocess.Popen, *, timeout_s: float = KILL_WAIT_S) -> None:
    """Synchronously kill a process and its descendants on the active OS.

    A non-zero platform result is surfaced to the caller; silently killing only
    the direct parent would leave camera/encoder workers holding files/devices.
    """
    if sys.platform == 'win32':
        import ctypes

        if proc.poll() is not None:
            return
        encoding = f'cp{ctypes.windll.kernel32.GetOEMCP()}'
        result = subprocess.run(
            ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding=encoding,
            errors='replace', timeout=timeout_s, check=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode != 0 and proc.poll() is None:
            detail = (result.stdout or '').strip()
            raise RuntimeError(
                f'taskkill 退出码 {result.returncode}' + (f'：{detail}' if detail else ''))
        return
    try:
        if proc.poll() is not None:
            return
        if os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        return
    proc.wait(timeout=timeout_s)


class WindowsProcessTree:
    """Keep ownership of a recorder's workers even after its PID exits."""

    def __init__(self, proc: subprocess.Popen):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # Popen holds a Windows process handle with assignment rights.
        if not kernel.AssignProcessToJobObject(self._handle, int(proc._handle)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def terminate(self) -> None:
        import ctypes

        if self._handle and not self._kernel.TerminateJobObject(self._handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


__all__ = ['KILL_WAIT_S', 'kill_process_tree', 'process_group_kwargs']
