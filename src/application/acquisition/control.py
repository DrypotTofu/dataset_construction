"""Coordinate recording and hardware access on a single rig."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Protocol

from application.acquisition.preflight import suggest_session_name, valid_session_name


class Recording(Protocol):
    stream_ids: tuple[str, ...]
    session_dir: Path | None
    log_path: Path

    @property
    def is_running(self) -> bool: ...
    def status(self) -> dict: ...
    def request_stop(self) -> dict: ...
    def kill(self) -> dict: ...


class AcquisitionNotReady(ValueError):
    def __init__(self, report: dict):
        super().__init__('录制条件未满足，请查看检查结果')
        self.report = report


class AcquisitionRegistry:
    """Single-recording-at-a-time registry (the rig has one set of cameras)."""

    def __init__(self, preflight: Callable[..., dict],
                 start_recording: Callable[[Path, str, Path, Path, int], Recording]):
        self._preflight = preflight
        self._start_recording = start_recording
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._job: Recording | None = None
        self._verified_hardware: tuple[tuple[Path, int], float, list[dict]] | None = None

    @contextmanager
    def hardware_access(self):
        """Keep scans, frame probes and recording startup mutually exclusive."""
        with self._start_lock:
            yield not self.running()

    def check_hardware(self, path: Path, minutes: float, name: str | None) -> dict:
        """Run a fresh device check while the caller holds hardware access."""
        before = (path.resolve(), path.stat().st_mtime_ns)
        self._verified_hardware = None
        report = self._preflight(path, minutes, name)
        hardware = [c for c in report['checks'] if c['id'] in ('cameras', 'robot')]
        if path.stat().st_mtime_ns != before[1]:
            raise ValueError('检查期间采集配置已变化，请重新检查')
        if hardware and all(c['status'] != 'fail' for c in hardware):
            self._verified_hardware = (before, time.monotonic(), hardware)
        return report

    def current(self) -> Recording | None:
        with self._lock:
            return self._job

    def running(self) -> bool:
        j = self.current()
        return bool(j and j.is_running)

    def status(self) -> dict:
        """Current recording state, or idle when nothing is recording.

        A finished job is NOT reported as the current state: the panel used to
        open with "已结束" (the previous run) even though nothing had started in
        this session. Its summary is still available as ``last_run`` so the UI can
        show "上次录制: …" separately.
        """
        j = self.current()
        if j is None:
            return {'state': 'idle', 'recording': False, 'last_run': None}
        st = j.status()
        if not j.is_running:
            return {'state': 'idle', 'recording': False, 'last_run': st}
        return {**st, 'last_run': None}

    def start(self, config_path: str | Path, name: str | None,
              log_dir: Path, stop_dir: Path, reserve_minutes: float = 2) -> dict:
        with self._start_lock:
            return self._start(config_path, name, log_dir, stop_dir, reserve_minutes)

    def _start(self, config_path: str | Path, name: str | None,
               log_dir: Path, stop_dir: Path, reserve_minutes: float) -> dict:
        if self.running():
            return {'busy': True, 'status': self.status()}
        cfg = Path(config_path)
        if not cfg.is_file():
            raise ValueError(f'配置文件不存在: {cfg}')
        session_name = (name or suggest_session_name()).strip()
        if not valid_session_name(session_name):
            raise ValueError(f'非法会话名: {session_name!r}')

        key = (cfg.resolve(), cfg.stat().st_mtime_ns)
        cached = self._verified_hardware
        if cached and cached[0] == key and time.monotonic() - cached[1] < 20:
            report = self._preflight(cfg, reserve_minutes, session_name, hardware=cached[2])
        else:
            report = self.check_hardware(cfg, reserve_minutes, session_name)
        if not report['ok']:
            raise AcquisitionNotReady(report)
        self._verified_hardware = None
        job = self._start_recording(cfg, session_name, log_dir, stop_dir, key[1])
        with self._lock:
            self._job = job
        return {**job.status(), 'preflight': report}
