"""Web-controlled acquisition jobs (T15 extension).

Runs ``interfaces.cli.manual_acquisition`` as a background subprocess and
controls it through the module's non-interactive channel:

    --stop-file <flag>          stop when the flag file exists (graceful)
    --stop-on-stdin-eof         also stop if our stdin pipe closes (fail-safe:
                                a killed web server must not leave the rig
                                recording forever)

A recording must never be killed blindly: the session has to flush its writers
and write ``session.json``. So ``stop()`` creates the flag and waits; ``kill()``
exists only as a documented emergency last resort.

Live status comes from the tool's log markers plus the session folder size, which
gives the operator GB written, MB/s and a running average — the numbers that
decide whether a recording can run to completion.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from infrastructure.config.acquisition import iter_camera_sources, load_config
from infrastructure.config.service_logging import ACQUISITION_LOG_REDIRECTED
from infrastructure.acquisition.capture_status import read_capture_status
from infrastructure.persistence.session_reader import load_session_json
from infrastructure.process.process_tree import (
    KILL_WAIT_S, WindowsProcessTree, kill_process_tree, process_group_kwargs,
)
from application.acquisition.control import AcquisitionRegistry
from infrastructure.acquisition.preflight import preflight, session_dir_for

logger = logging.getLogger(__name__)

STOP_WAIT_S = 90.0            # manual_acquisition: session.stop(timeout=30) + joins
START_MARKER_WAIT_S = 40.0    # wait for "RECORDING STARTED" before writing the flag
KILL_GRACE_S = 2.0            # let workers see the stop file before forcing the tree down
SIZE_SAMPLE_S = 3.0           # how often the session folder is measured
MARK_SESSION = '=== ACQ SESSION '
MARK_STARTED = '=== ACQ RECORDING STARTED'
MARK_STOPPED = '=== ACQ RECORDING STOPPED'
MARK_AUDIT = '=== ACQ AUDIT '
# Failure signatures inside the acquisition log: the session keeps running on
# the remaining sources, so without surfacing these the operator sees
# "recording" while a camera silently contributed zero frames.
FAIL_PATTERNS = (
    ('did not signal ready', '未就绪（相机打不开）'),
    ('Cannot open camera', '打不开相机'),
    ('exited with code', '进程异常退出'),
    ('exited before signalling ready', '未就绪即退出'),
    ('RuntimeError:', '运行错误'),
)


class AcquisitionJob:
    """One recording: process + stop flag + parsed progress."""

    def __init__(self, job_id: str, config: Path, name: str, log_path: Path,
                 stop_file: Path, proc: subprocess.Popen, stdin_failsafe: bool,
                 base_dir: str | None, stream_ids: tuple[str, ...] = (),
                 process_tree: WindowsProcessTree | None = None):
        self.id = job_id
        self.config = config
        self.name = name
        self.log_path = log_path
        self.stop_file = stop_file
        self.proc = proc
        self.stdin_failsafe = stdin_failsafe
        self.base_dir = base_dir
        self.stream_ids = stream_ids
        self.session_dir: Path | None = session_dir_for(base_dir, name)
        self.started_at = time.time()
        self.recording_at: float | None = None
        self.stopped_at: float | None = None
        self.exit_code: int | None = None
        self.state = 'starting'
        self.error: str | None = None
        self._audit: dict | None = None
        self._audit_marker: dict[str, str] = {}
        self._last_size = 0
        self._last_size_at: float | None = None
        self._size_scan_completed = -float('inf')
        self._size_lock = threading.Lock()
        self._bytes_written = 0
        self._mb_per_s: float | None = None
        self._samples: dict[str, int] = {}
        self._camera_frames: dict[str, int] = {}
        self._warnings: list[str] = []
        self._log_offset = 0
        self._log_remainder = b''
        self._log_stops = 0
        self._no_sources = False
        self._lock = threading.Lock()
        self._process_tree = process_tree
        threading.Thread(target=self._watch, daemon=True,
                         name=f'acq-watch-{job_id}').start()

    # ------------------------------------------------------------------ impl
    @property
    def is_running(self) -> bool:
        return self.proc.poll() is None

    def _watch(self) -> None:
        code = None
        try:
            try:
                code = self.proc.wait()
                self.refresh()
            finally:
                self._close_process_tree()

            metadata = load_session_json(self.session_dir) if self.session_dir is not None else {}
            audit = metadata.get('capture_audit')
            with self._lock:
                if isinstance(audit, dict):
                    self._audit = audit
                self.exit_code = code
                self.stopped_at = self.stopped_at or time.time()
                if code == 2 and self._audit and self._audit.get('ok') is False:
                    self.state = 'error'
                    count = self._audit.get('error_count', 0)
                    self.error = f'采后审查未通过（发现 {count} 项错误，数据已保留）'
                elif code == 2 and self._audit_marker.get('status') == 'fail':
                    self.state = 'error'
                    self.error = '采后审查未通过（结构化结果不可读，请查看日志；数据已保留）'
                elif self.state != 'error':
                    self.state = 'done' if code == 0 else 'error'
                    if code != 0 and not self.error:
                        self.error = f'采集进程退出码 {code}（详见日志）'
            self._sample_size(force=True)
        except Exception as exc:
            with self._lock:
                self.exit_code = code
                self.stopped_at = self.stopped_at or time.time()
                self.state = 'error'
                self.error = f'采集进程监护失败：{exc or type(exc).__name__}'
            logger.exception('Acquisition watcher failed for %s', self.id)
        finally:
            try:
                self.stop_file.unlink(missing_ok=True)
            except OSError:
                logger.warning('Could not remove acquisition stop file %s', self.stop_file,
                               exc_info=True)

    def _close_process_tree(self) -> None:
        with self._lock:
            tree = self._process_tree
            if tree is None:
                return
            self._process_tree = None
            try:
                tree.terminate()
            finally:
                tree.close()

    @staticmethod
    def _directory_size(root: Path) -> int:
        """Legacy fallback for non-camera data and sessions without sidecars."""
        total = 0
        stack = [root]
        while stack:
            try:
                with os.scandir(stack.pop()) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            else:
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def _sample_size(self, force: bool = False) -> None:
        """Read camera sidecars instead of recursively enumerating every frame."""
        if not self._size_lock.acquire(blocking=force):
            return
        try:
            if force or time.monotonic() - self._size_scan_completed >= SIZE_SAMPLE_S:
                try:
                    self._measure_size()
                finally:
                    self._size_scan_completed = time.monotonic()
        finally:
            self._size_lock.release()

    def _measure_size(self) -> None:
        now = time.monotonic()
        d = self.session_dir
        if d is None or not d.is_dir():
            return
        total = 0
        cameras: dict[str, int] = {}
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
                    continue
                camera_dir = Path(entry.path)
                is_camera = entry.name in self.stream_ids \
                    or entry.name.startswith('camera_arm_') \
                    or (camera_dir / 'capture_status.json').is_file()
                if not is_camera:
                    total += self._directory_size(camera_dir)
                    continue
                status = read_capture_status(camera_dir)
                if status is None:
                    # Backward compatibility for old recordings/direct writers.
                    total += self._directory_size(camera_dir)
                    with os.scandir(camera_dir) as files:
                        cameras[entry.name] = sum(
                            file.name.endswith(('.png', '.jpg', '.jpeg')) for file in files)
                    continue
                cameras[entry.name] = status['frames']
                total += status['bytes_written']
                for name in ('metadata.csv', 'clock_sync.csv', 'capture_status.json', 'worker.log'):
                    try:
                        total += (camera_dir / name).stat().st_size
                    except OSError:
                        continue
            except OSError:
                continue
        with self._lock:
            self._bytes_written = total
            self._camera_frames = cameras
            if self._last_size_at is not None and now > self._last_size_at:
                dt = now - self._last_size_at
                inst = (total - self._last_size) / dt / 1048576
                self._mb_per_s = (inst if self._mb_per_s is None
                                  else 0.6 * self._mb_per_s + 0.4 * inst)
            self._last_size = total
            self._last_size_at = now

    def _new_log_lines(self) -> list[str]:
        """Read only newly appended bytes, retaining an unterminated UTF-8 line."""
        try:
            with self.log_path.open('rb') as handle:
                size = handle.seek(0, os.SEEK_END)
                if size < self._log_offset:
                    self._log_offset = 0
                    self._log_remainder = b''
                handle.seek(self._log_offset)
                data = self._log_remainder + handle.read()
                self._log_offset = handle.tell()
        except OSError:
            return []
        lines = data.split(b'\n')
        self._log_remainder = lines.pop()
        return [line.rstrip(b'\r').decode('utf-8', errors='replace') for line in lines]

    def refresh(self) -> None:
        """Incrementally parse log markers and throttle lightweight size samples."""
        with self._lock:
            for line in self._new_log_lines():
                if line.startswith(MARK_SESSION):
                    rest = line[len(MARK_SESSION):]
                    if ' DIR ' in rest:
                        self.session_dir = Path(rest.rsplit(' DIR ', 1)[1].strip())
                elif line.startswith(MARK_STARTED):
                    if self.recording_at is None:
                        self.recording_at = time.time()
                        if self.state == 'starting':
                            self.state = 'recording'
                elif line.startswith(MARK_STOPPED):
                    self._log_stops += 1
                elif line.startswith(MARK_AUDIT):
                    self._audit_marker = dict(token.split('=', 1) for token in line[len(MARK_AUDIT):].split()
                                              if '=' in token)
                elif line.strip().startswith('[recording]'):
                    for tok in line.split()[1:]:
                        if '=' in tok:
                            key, _, value = tok.partition('=')
                            try:
                                self._samples[key] = int(value)
                            except ValueError:
                                continue
                else:
                    for needle, label in FAIL_PATTERNS:
                        if needle in line:
                            msg = f'{label}: {line.strip()[:160]}'
                            if msg not in self._warnings:
                                self._warnings.append(msg)
                    if 'No sources enabled' in line:
                        self._no_sources = True
            if self._log_stops and self.state == 'recording':
                self.state = 'stopping'
            if self.state == 'starting' and self.exit_code is None \
                    and self.recording_at is None and self._no_sources:
                self.state = 'error'
                self.error = '配置里没有启用的数据源'
            self._warnings = self._warnings[-4:]
        self._sample_size()

    # ------------------------------------------------------------------- api
    def status(self) -> dict:
        self.refresh()
        with self._lock:
            base = self.recording_at or self.started_at
            end = self.stopped_at if self.stopped_at is not None else time.time()
            elapsed = max(0.0, end - base)
            return {
                'id': self.id, 'state': self.state, 'error': self.error,
                'config': str(self.config), 'session': self.name,
                'session_dir': str(self.session_dir) if self.session_dir else None,
                'pid': self.proc.pid, 'exit_code': self.exit_code,
                'elapsed_s': round(elapsed, 1),
                'recording': self.state == 'recording',
                'bytes_written': self._bytes_written,
                'gb_written': round(self._bytes_written / 1073741824, 3),
                'mb_written': round(self._bytes_written / 1048576, 1),
                'camera_frames': dict(self._camera_frames),
                'mb_per_s': (round(self._mb_per_s, 2)
                             if self._mb_per_s is not None else None),
                'gb_per_min': (round(self._mb_per_s * 60 / 1024, 2)
                               if self._mb_per_s is not None else None),
                'samples': dict(self._samples),
                'warnings': list(self._warnings),
                'audit': self._audit,
                'stdin_failsafe': self.stdin_failsafe,
                'stop_file': str(self.stop_file),
                'log': str(self.log_path),
            }

    def request_stop(self) -> dict:
        """Create the stop flag, then wait for the process to stop.

        The flag is only created once the acquisition has printed its STARTED
        marker: watching starts before that line, so this guarantees the request
        cannot be mistaken for a stale leftover (and an early stop — clicked
        during camera warm-up — still ends the recording as soon as it starts).
        """
        with self._lock:
            if self.state in ('done', 'error'):
                return {'state': self.state, 'waited_s': 0.0,
                        'still_running': False}
            if self.state == 'stopping':
                return {'state': self.state, 'waited_s': 0.0,
                        'still_running': self.proc.poll() is None}
            self.state = 'stopping'
        marked = self._wait_for_start_marker(START_MARKER_WAIT_S)
        try:
            self.stop_file.parent.mkdir(parents=True, exist_ok=True)
            self.stop_file.write_text(f'stop {time.time()}\n', encoding='utf-8')
        except OSError as e:
            with self._lock:
                if self.state == 'stopping' and self.proc.poll() is None:
                    self.state = 'recording' if self.recording_at is not None else 'starting'
                return {'state': self.state, 'error': f'无法写入停止标志 {self.stop_file}: {e}'}
        t0 = time.time()
        while time.time() - t0 < STOP_WAIT_S and self.proc.poll() is None:
            time.sleep(0.3)
        waited = time.time() - t0
        self.refresh()
        if not marked:
            self.refresh()
        return {'state': self.state, 'waited_s': round(waited, 1),
                'still_running': self.proc.poll() is None,
                'started_marker_seen': marked}

    def _wait_for_start_marker(self, timeout_s: float) -> bool:
        """Wait until incrementally parsed log state shows recording started."""
        deadline = time.monotonic() + timeout_s
        while True:
            self.refresh()
            with self._lock:
                if self.recording_at is not None:
                    return True
            if self.proc.poll() is not None or time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    def kill(self) -> dict:
        """Emergency stop of the recorder *and* every camera worker it spawned.

        Give the shared stop file a short chance to flush normally, then force
        down the whole process tree.  Killing only ``self.proc`` strands the
        independent camera workers, which can keep both files and devices open.
        """
        if self.proc.poll() is None:
            with self._lock:
                note = '已紧急停止采集进程树（数据尾部可能不完整）'
                self.error = f'{self.error}；{note}' if self.error else note
                self.state = 'error'
            try:
                self.stop_file.parent.mkdir(parents=True, exist_ok=True)
                self.stop_file.write_text(f'emergency stop {time.time()}\n', encoding='utf-8')
            except OSError:
                # The process-tree fallback below is still required; an
                # unwritable stop file must not turn into an orphaned recorder.
                pass
            deadline = time.monotonic() + KILL_GRACE_S
            while self.proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if self._process_tree is not None or self.proc.poll() is None or sys.platform != 'win32':
                tree_error = None
                try:
                    with self._lock:
                        tree = self._process_tree
                        if tree is not None:
                            tree.terminate()
                    if tree is None and (self.proc.poll() is None or sys.platform != 'win32'):
                        kill_process_tree(self.proc, timeout_s=KILL_WAIT_S)
                except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                    tree_error = str(exc)
                    # Best-effort fallback: never leave the direct recorder
                    # alive merely because the platform tree-kill failed.
                    if self.proc.poll() is None:
                        self.proc.kill()
                try:
                    self.proc.wait(timeout=KILL_WAIT_S)
                except subprocess.TimeoutExpired:
                    tree_error = tree_error or '采集主进程在强制结束后仍未退出'
                if tree_error:
                    with self._lock:
                        self.error += f'；进程树清理异常：{tree_error}'
        self.refresh()
        return self.status()


def start_recording(cfg: Path, session_name: str, log_dir: Path,
                    stop_dir: Path, expected_mtime: int) -> AcquisitionJob:
    """Launch the recording process with a file stop flag and optional stdin fail-safe."""
    config = load_config(cfg)
    if cfg.stat().st_mtime_ns != expected_mtime:
        raise ValueError('启动期间采集配置已变化，请重试')

    log_dir.mkdir(parents=True, exist_ok=True)
    stop_dir.mkdir(parents=True, exist_ok=True)
    job_id = f'acq-{time.strftime("%Y%m%d-%H%M%S")}-{time.time_ns() % 1_000_000_000:09d}'
    log_path = log_dir / f'{job_id}.log'
    stop_file = stop_dir / f'{job_id}.stop'
    stop_file.unlink(missing_ok=True)

    base_argv = [sys.executable, '-u', '-m', 'interfaces.cli.manual_acquisition',
                 '--config', str(cfg), '--name', session_name,
                 '--stop-file', str(stop_file)]
    env = dict(os.environ, PYTHONIOENCODING='utf-8', **{ACQUISITION_LOG_REDIRECTED: '1'})
    with log_path.open('w', encoding='utf-8') as logf:
        # stdin pipe = fail-safe stop channel; some environments (service
        # accounts, sandboxes) cannot create pipes — fall back to no stdin
        # rather than failing the recording, and report which mode is active.
        try:
            proc = subprocess.Popen(base_argv + ['--stop-on-stdin-eof'],
                                    stdin=subprocess.PIPE, stdout=logf,
                                    stderr=subprocess.STDOUT, text=True,
                                    encoding='utf-8', errors='replace', env=env,
                                    **process_group_kwargs())
            stdin_failsafe = True
        except OSError:
            proc = subprocess.Popen(base_argv, stdin=subprocess.DEVNULL,
                                    stdout=logf, stderr=subprocess.STDOUT,
                                    text=True, encoding='utf-8',
                                    errors='replace',
                                    **process_group_kwargs())
            stdin_failsafe = False
    process_tree = None
    if sys.platform == 'win32' and proc.poll() is None:
        try:
            process_tree = WindowsProcessTree(proc)
        except OSError as exc:
            logger.warning('Could not attach recorder %s to a Windows job: %s', proc.pid, exc)
    return AcquisitionJob(job_id, cfg, session_name, log_path, stop_file,
                         proc, stdin_failsafe, config.base_dir,
                         tuple(s['stream_id'] for s in iter_camera_sources(config.sources)
                               if s.get('stream_id') and s.get('enabled') is not False),
                         process_tree=process_tree)


_acquisition = AcquisitionRegistry(preflight, start_recording)
