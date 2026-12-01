"""Shared camera-worker process lifecycle."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from application.acquisition.base_source import DataSource, UnifiedTimestamp
from domain.acquisition_naming import source_output_name
from domain.paths import path_component
from infrastructure.runtime_paths import (
    WORKSPACE_ROOT_ENV, data_root_key, default_sessions_dir, log_dir, source_dir,
    workspace_root,
)

logger = logging.getLogger(__name__)


@dataclass
class CameraProcessConfig:
    """Configuration shared by SDK camera workers."""
    stream_id: str | None = None
    topic_name: str = 'camera/image_raw'
    width: int | None = None
    height: int | None = None
    fps: int | None = None
    backend: str = ''
    image_format: str = 'png'
    arm_id: int | None = None  # if set, output name becomes camera_arm_<id>
    # Offset added to the worker's frame arrival time so that timestamps align
    # with the session master clock (e.g. twincat_master). The base source
    # passes this value from the shared UnifiedTimestamp at worker startup.
    clock_offset_ns: int = 0
    duration: float | None = None  # if None, runs until stop signal
    stop_file: str = '.stop'
    ready_file: str = '.ready'
    ready_timeout: float = 10.0
    # Seconds of frames the worker discards right after opening the camera, so
    # auto white balance / exposure converge before recording starts.
    warmup_s: float = 1.5
    # If set, the driver is left in its native (fast) mode and the worker keeps
    # frames on a virtual 1/target_fps grid for an exact output rate.
    target_fps: float | None = None
    # PNG compression level 0-9 (lossless at every level). Production config
    # (T3, 2026-08-17): PNG L1 + writer_threads=6 sustains 720p@30 fps on this
    # machine; level 0 was only needed for the old dual-writer 720p config.
    png_compression: int = 1
    # Parallel image-writer threads per camera. 720p PNG L1 needs 6 threads to
    # hold 30 fps end-to-end on this machine (T3/T12 verified); 480p is fine
    # with 1-2.
    writer_threads: int = 1


class CameraProcessSource(DataSource):
    """Data source that captures a camera in a separate process.

    ``WORKER_MODULE`` and ``_extra_worker_args`` are the small extension surface
    used by SDK-backed cameras; the process lifecycle stays shared.
    """

    starts_after_peers = True
    WORKER_MODULE = ''

    def _extra_worker_args(self) -> list[str]:
        return []

    def _worker_directory(self) -> Path | None:
        return None

    def __init__(self, config: CameraProcessConfig | None = None,
                 clock: UnifiedTimestamp | None = None,
                 output_queue: Any = None):
        # We do not use the base threading machinery; override key pieces.
        super().__init__(clock=clock, output_queue=output_queue)
        self.config = config or CameraProcessConfig()
        self._process: subprocess.Popen | None = None
        self._out_dir: Path | None = None
        self._unready_dir: Path | None = None
        self._frame_count = 0

    @property
    def name(self) -> str:
        return self.config.stream_id or source_output_name(self.config.topic_name, self.config.arm_id)

    @property
    def device_selector(self) -> str:
        return str(getattr(self.config, 'device_name', None)
                   or getattr(self.config, 'ip_address', None)
                   or self.name)

    @property
    def runs_in_main_thread(self) -> bool:
        return False

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _build_out_dir(self, session_dir: Path | None = None) -> Path:
        root = (session_dir if session_dir is not None else default_sessions_dir()).resolve()
        directory = (root / path_component(self.name)).resolve()
        if not directory.is_relative_to(root):
            raise ValueError(f'{self.name}: camera output escapes the session')
        return directory

    def start(self) -> None:
        """Spawn the camera worker subprocess."""
        if self._process is not None and self._process.poll() is None:
            logger.warning('%s already running', self.name)
            return

        self._out_dir = self._build_out_dir(self._session_dir)
        if self._unready_dir == self._out_dir and self._out_dir.is_dir():
            archive_root = self._out_dir.parent / '.failed_camera_starts'
            if not archive_root.resolve().is_relative_to(self._out_dir.parent):
                raise ValueError('failed camera archive escapes the session')
            archive_root.mkdir(exist_ok=True)
            saved = archive_root / f'{self._out_dir.name}-{uuid4().hex}'
            self._out_dir.rename(saved)
            logger.info('Retained unsuccessful startup for %s in %s', self.name, saved)
        self._out_dir.mkdir(parents=True, exist_ok=False)
        self._unready_dir = self._out_dir

        self._started_at_ns = self.clock.now_ns() if self.clock else None
        self._stopped_at_ns = None
        self._frame_count = 0

        cmd = [
            sys.executable,
            # -u: unbuffered, so the worker's diagnostics survive even when the
            # process is terminated mid-handshake (block-buffered stderr used to
            # vanish, leaving only "camera index N not opening" with no reason)
            '-u',
            '-m',
            self.WORKER_MODULE,
            '--topic', self.config.topic_name,
            '--out-dir', str(self._out_dir),
            '--image-format', self.config.image_format,
            '--stop-file', self.config.stop_file,
            '--ready-file', self.config.ready_file,
            '--source-name', self.name,
            '--clock-offset-ns', str(
                self.clock.config.offset_ns if self.clock is not None else self.config.clock_offset_ns
            ),
        ]
        if self.config.width is not None:
            cmd += ['--width', str(self.config.width)]
        if self.config.height is not None:
            cmd += ['--height', str(self.config.height)]
        if self.config.fps is not None:
            cmd += ['--fps', str(self.config.fps)]
        if self.config.target_fps is not None:
            cmd += ['--target-fps', str(self.config.target_fps)]
        cmd += ['--png-compression', str(self.config.png_compression)]
        if self.config.writer_threads != 1:
            cmd += ['--writer-threads', str(self.config.writer_threads)]
        if self.config.duration is not None:
            cmd += ['--duration', str(self.config.duration)]
        if self.config.warmup_s is not None:
            cmd += ['--warmup-s', str(self.config.warmup_s)]
        # Camera open retries must FIT INSIDE the ready timeout, otherwise the
        # parent gives up while the worker is still retrying (a just-released
        # device needs a moment; one failed attempt used to kill the worker and
        # silently lose every frame).
        warmup = float(self.config.warmup_s or 0.0)
        retries = max(1, int(self.config.ready_timeout - warmup - 2.0))
        cmd += ['--open-attempts', str(retries)]
        cmd += self._extra_worker_args()

        logger.info('Starting worker process for %s: %s', self.name, ' '.join(cmd))
        # The worker's output goes to a FILE, never a pipe: a pipe is only read
        # when the session stops, so a worker that hangs during the handshake
        # contributed neither frames nor a single line of diagnostics. The file
        # is also what the error paths below read from.
        # stdin=DEVNULL on purpose — the worker never reads stdin, and inheriting
        # the acquisition's stdin made camera initialisation fail on the rig
        # (reproduced: with an inherited stdin pipe the worker never opened the
        # camera and printed nothing).
        cwd = self._worker_directory()
        env = None
        if cwd is not None:
            cwd.mkdir(parents=True, exist_ok=True)
            source = source_dir()
            inherited = os.environ.get('PYTHONPATH', '')
            paths = [str(Path(entry).resolve()) for entry in inherited.split(os.pathsep) if entry]
            if source is not None:
                paths.insert(0, str(source))
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(dict.fromkeys(paths)))
            env[WORKSPACE_ROOT_ENV] = str(workspace_root())
        self._open_worker_log()
        out_target = self._log_file if self._log_file is not None else subprocess.DEVNULL
        try:
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_target,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=env,
                text=True,
                encoding='utf-8',
            )
        except BaseException:
            self._close_worker_log()
            raise
        self._wait_for_ready()
        self._unready_dir = None
        self._started = True

    def stop(self, timeout: float = 10.0) -> None:
        """Signal the worker process to stop and wait for it."""
        if self._process is None:
            return

        logger.info('Stopping process source %s', self.name)
        if self._out_dir is not None:
            stop_path = self._out_dir / self.config.stop_file
            try:
                stop_path.write_text('')
            except Exception as e:
                logger.warning('Could not write stop file: %s', e)

        try:
            try:
                exit_code = self._process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.warning('Worker %s did not stop in time, terminating', self.name)
                self._process.terminate()
                try:
                    exit_code = self._process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    exit_code = self._process.wait(timeout=2)
            self._relay_worker_log()
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._worker_exit_code = self._process.poll()
            if self._worker_exit_code is None:
                self._worker_exit_code = -1
            raise RuntimeError(f'{self.name}: worker could not be stopped') from exc
        finally:
            self._close_worker_log()

        # T12-P1-1: record a non-zero worker exit so the session.json exposes
        # a mid-session camera death instead of hiding it.
        if exit_code not in (None, 0):
            logger.error('Worker %s exited with code %d (camera may have died '
                         'mid-session)', self.name, exit_code)
        self._worker_exit_code = exit_code
        self._stopped_at_ns = self.clock.now_ns() if self.clock else None
        self._process = None
        self._started = False
        self._frame_count = self._read_frame_count()
        with self._lock:
            self._sample_count = self._frame_count
        logger.info('Stopped process source %s (%d frames)', self.name, self._frame_count)

    @property
    def worker_exit_code(self) -> int | None:
        """Non-zero if the worker died abnormally (T12-P1-1 observability)."""
        return self._process.poll() if self._process is not None else getattr(self, '_worker_exit_code', None)

    def _relay_worker_log(self, tail_lines: int = 40) -> None:
        """Relay the tail of the centrally stored worker log."""
        path = getattr(self, '_worker_log', None)
        if path is None or not Path(path).exists():
            return
        try:
            lines = Path(path).read_text(encoding='utf-8',
                                         errors='replace').splitlines()
        except OSError:
            return
        for line in lines[-tail_lines:]:
            logger.info('[worker %s] %s', self.name, line)

    def _close_worker_log(self) -> None:
        f = getattr(self, '_log_file', None)
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
            self._log_file = None

    def _open_worker_log(self) -> None:
        path = log_dir(
            'acquisition', 'workers', data_root_key(self._out_dir.parent),
            self._out_dir.name, 'worker.log')
        self._worker_log = self._log_file = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = path.open('w', encoding='utf-8')
        except OSError:
            logger.warning('Could not open worker log %s', path, exc_info=True)
        else:
            self._worker_log = path

    def _wait_for_ready(self) -> None:
        """Block until the worker signals it has captured the first frame.

        T12-P1-1: if the worker process exits before signalling ready, raise so
        the session start aborts loudly instead of recording a silent gap.
        """
        if self._out_dir is None:
            return
        ready_path = self._out_dir / self.config.ready_file
        deadline = time.monotonic() + self.config.ready_timeout
        while time.monotonic() < deadline:
            if ready_path.exists() and self._process is not None and self._process.poll() is None:
                logger.info('Worker %s is ready', self.name)
                return
            if self._process is not None and self._process.poll() is not None:
                code = self._process.returncode
                self._close_worker_log()
                raise RuntimeError(
                    f'Worker for {self.name} exited before signalling ready '
                    f'(exit code {code}). Device {self.device_selector} '
                    f'failed to open or died during warm-up.\n'
                    f'{self._worker_log_tail()}')
            time.sleep(0.05)
        # Timeout: report what the worker itself managed to say — without it the
        # operator only sees "not opening", which hides busy-device/permission
        # reasons that the worker already logged.
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self._close_worker_log()
        raise RuntimeError(
            f'Worker {self.name} did not signal ready within '
            f'{self.config.ready_timeout:.1f}s (device '
            f'{self.device_selector} not ready).\n'
            f'{self._worker_log_tail()}')

    def _worker_log_tail(self, max_chars: int = 1200) -> str:
        path = getattr(self, '_worker_log', None)
        if path is None or not Path(path).exists():
            return '(worker produced no output)'
        try:
            text = Path(path).read_text(encoding='utf-8', errors='replace')
        except OSError:
            return '(worker log unreadable)'
        if not text.strip():
            return '(worker produced no output)'
        return text[-max_chars:]

    def _read_frame_count(self) -> int:
        """Read the sidecar counter; metadata.csv is only a legacy fallback."""
        if self._out_dir is None:
            return 0
        from infrastructure.acquisition.capture_status import (
            read_capture_status,
        )
        status = read_capture_status(self._out_dir)
        if status is not None:
            return status['frames']
        meta_path = self._out_dir / 'metadata.csv'
        if not meta_path.exists():
            return 0
        try:
            with open(meta_path, 'r', encoding='utf-8-sig', newline='') as f:
                import csv
                reader = csv.DictReader(f)
                return sum(1 for _ in reader)
        except Exception as e:
            logger.warning('Could not read metadata for %s: %s', self.name, e)
            return 0

    def _acquire_loop(self) -> None:
        """Not used; capture happens in the subprocess."""
        pass

    def get_summary(self) -> dict[str, Any]:
        summary = super().get_summary()
        summary.update({
            'topic_name': self.config.topic_name,
            'arm_id': self.config.arm_id,
            'width': self.config.width,
            'height': self.config.height,
            'fps': self.config.fps,
            'backend': self.config.backend,
            'image_format': self.config.image_format,
            'process_based': True,
        })
        return summary

    def get_writer_keys(self) -> list[str]:
        # Process-based source writes directly to disk; no Session writer needed.
        return []
