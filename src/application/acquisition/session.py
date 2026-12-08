"""Unified acquisition Session orchestrator.

A Session coordinates multiple DataSource instances, manages a unified
clock, writes samples to disk in a structured directory layout, and provides
start/stop control with graceful shutdown.

Directory layout for a recording with the current SDK sources:

    session_root/
    ├── session.json          # metadata: start time, source summaries, config
    ├── endoscope.left/       # HDPro1 frames + metadata.csv
    ├── endoscope.right/      # HDPro2 frames + metadata.csv
    ├── wrist.arm_1/          # MVS frames, metadata.csv and clock_sync.csv
    ├── wrist.arm_3/          # MVS frames, metadata.csv and clock_sync.csv
    └── robot_pose/
        ├── meta.json             # T12-P1-2: constant connection metadata
        └── robot_pose_arm{1..4}/twincat_poses.csv   # per-arm samples

Adding a new modality:
  1. Subclass `DataSource` in `acquisition/sources/<modality>.py`.
  2. Provide a matching writer class if the source produces data to disk.
  3. Register the source and writer factories in `infrastructure.acquisition.registry`.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Callable

from domain.paths import path_component
from application.acquisition.base_source import DataSample, DataSource
from domain.acquisition_time import ClockConfig, TimestampSource, UnifiedTimestamp, ns_to_beijing_iso8601

logger = logging.getLogger(__name__)


@dataclass
class SessionConfig:
    """Top-level configuration for an acquisition session."""
    session_name: str | None = None
    base_dir: str = './data/sessions'
    clock_source: str = 'host_realtime'  # 'host_realtime' | 'twincat_master' | 'manual_offset'
    clock_offset_ns: int = 0
    sources: list[dict[str, Any]] = field(default_factory=list)
    processing: dict[str, int | float] = field(default_factory=dict)


class AcquisitionSession:
    """Orchestrates multiple data sources and writes samples to disk."""

    def __init__(self, config: SessionConfig, *,
                 writer_factory: Callable[[DataSource, Path], Any],
                 save_metadata: Callable[[Path, dict[str, Any]], Any]):
        self._writer_factory = writer_factory
        self._save_metadata = save_metadata
        self.config = config
        self.session_name = config.session_name or self._default_session_name()
        if not re.fullmatch(r'[\w.-]+', self.session_name) or self.session_name in ('.', '..') or self.session_name.endswith('.'):
            raise ValueError(f'Invalid session name: {self.session_name!r}')
        self.session_dir = Path(config.base_dir).resolve() / path_component(self.session_name)
        self.session_dir.mkdir(parents=True, exist_ok=False)

        clock_cfg = ClockConfig(
            source=self._parse_clock_source(config.clock_source),
            offset_ns=config.clock_offset_ns,
        )
        self.clock = UnifiedTimestamp(clock_cfg)

        self._shared_queue: Queue[DataSample] = Queue()
        self._sources: dict[str, DataSource] = {}
        self._writers: dict[str, Any] = {}
        self._writer_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stop_requested = threading.Event()
        self._main_sources_done = threading.Event()
        self._main_sources_done.set()
        self._main_sources_lock = threading.Lock()
        self._started_at_ns: int | None = None
        self._stopped_at_ns: int | None = None
        self._shutdown_metadata_saved = False
        self._recording_started_at_ns: int | None = None
        self._recording_stopped_at_ns: int | None = None
        self._samples_written: dict[str, int] = {}
        self._lock = threading.Lock()
        self._main_thread_sources: dict[str, DataSource] = {}
        self.failure: str | None = None
        self._writer_failed = False
        self._shutdown_lock = threading.Lock()
        self._stop_failures: set[str] = set()

    @staticmethod
    def _default_session_name() -> str:
        return datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')

    @staticmethod
    def _parse_clock_source(source: str) -> TimestampSource:
        mapping = {
            'host_realtime': TimestampSource.HOST_REALTIME,
            'twincat_master': TimestampSource.TWINCAT_MASTER,
            'manual_offset': TimestampSource.MANUAL_OFFSET,
        }
        if source not in mapping:
            raise ValueError(f'Unknown clock source: {source}')
        return mapping[source]

    def register_source(self, source: DataSource) -> None:
        """Register a data source with the session."""
        name = path_component(source.name)
        if not (self.session_dir / name).resolve().is_relative_to(self.session_dir.resolve()):
            raise ValueError(f'source directory escapes the session: {name}')
        if name in self._sources:
            raise ValueError(f'Duplicate source name: {name}')
        source.clock = self.clock
        source.output_queue = self._shared_queue
        source.attach_session(self.session_dir)
        self._sources[source.name] = source
        self._samples_written[source.name] = 0
        logger.info('Registered source: %s', source.name)

    @property
    def main_thread_sources(self) -> list[DataSource]:
        """Public access to sources that must run in the main thread."""
        return [s for s in self._sources.values() if s.runs_in_main_thread]

    @property
    def sources(self) -> dict[str, DataSource]:
        """Public read-only view of registered sources (name -> source)."""
        return dict(self._sources)

    def request_stop(self) -> None:
        """Signal the main-thread producers; shutdown drains the writer later."""
        self._stop_requested.set()
        for source in self.main_thread_sources:
            source.request_stop()

    def start(self) -> None:
        """Start the configured sources and close the session if startup fails."""
        if self._started_at_ns is not None or self._stopped_at_ns is not None:
            raise RuntimeError('create a new session to start recording again')
        try:
            self._start()
        except BaseException as exc:
            self.failure = str(exc) or type(exc).__name__
            self.stop(timeout=30)
            raise

    def _start(self) -> None:
        """Start all registered sources and the writer thread.

        Sources flagged with `runs_in_main_thread=True` are prepared here but
        their acquisition loop is not started; call `run_main_thread_sources()`
        from the main thread to run them.
        """
        if not self._sources:
            raise RuntimeError('No data sources registered')

        self._started_at_ns = self.clock.now_ns()
        self._stop_event.clear()
        self._main_thread_sources = {}

        # Separate sources that must run in the main thread (e.g. MSMF cameras).
        background_sources = {}
        for name, source in self._sources.items():
            if source.runs_in_main_thread:
                self._main_thread_sources[name] = source
            else:
                background_sources[name] = source

        # Create writers for known built-in sources.
        # A source may produce samples under multiple keys (e.g. multi-camera).
        for source in self._sources.values():
            writer = self._writer_factory(source, self.session_dir / source.name)
            if writer is None:
                if source.get_writer_keys():
                    logger.warning(
                        'No disk writer registered for source type %s',
                        type(source).__name__,
                    )
                continue
            for key in source.get_writer_keys():
                self._writers[key] = writer

        self._writer_thread = threading.Thread(target=self._writer_loop, name='session-writer', daemon=True)
        self._writer_thread.start()

        # Prepare main-thread sources in the main thread BEFORE any background
        # source starts. This is required for backends like MSMF.
        for source in self._main_thread_sources.values():
            source.prepare()

        # Start background sources. Process-based camera workers block in
        # start() until their warm-up (auto white balance convergence) is done
        # and they signal ready. Two rules avoid the long serial start-up seen
        # in manual mode (T12-fix 2026-08-18):
        #   1. Fast sources (TwinCAT etc.) start FIRST so robot data is recorded
        #      for the whole session, not only after every camera warmed up.
        #   2. Camera sources are started in PARALLEL (one thread each) instead
        #      of serially, so N cameras cost max(warmup) instead of N*warmup.
        fast_sources = [source for source in background_sources.values()
                        if not source.starts_after_peers]
        camera_sources = [source for source in background_sources.values()
                          if source.starts_after_peers]

        for source in fast_sources:
            source.start()

        if camera_sources:
            with ThreadPoolExecutor(max_workers=len(camera_sources)) as executor:
                futures = [executor.submit(source.start) for source in camera_sources]
                for future in futures:
                    future.result()
        if any(s.get('stream_id') for s in self.config.sources):
            required_keys = [key for source in fast_sources for key in source.get_writer_keys()]
            deadline = time.monotonic() + 5
            while missing := [key for key in required_keys if not self._samples_written.get(key)]:
                if self._writer_failed or time.monotonic() >= deadline:
                    raise RuntimeError(f"No initial samples written for {', '.join(missing)}")
                time.sleep(0.05)

        self._recording_started_at_ns = self.clock.now_ns()
        main_thread_count = len(self._main_thread_sources)
        background_count = len(background_sources)
        logger.info('Session %s started: %d background source(s), %d main-thread source(s)',
                    self.session_name, background_count, main_thread_count)

    def run_main_thread_sources(self) -> None:
        """Run main-thread sources in the calling thread (intended to be main).

        This method blocks until `stop()` is called (e.g. via Ctrl-C). It is
        required for sources that use Windows Media Foundation or other
        main-thread-sensitive backends.
        """
        if not self._main_thread_sources:
            logger.info('No main-thread sources to run.')
            return

        with self._main_sources_lock:
            if not self._main_sources_done.is_set():
                raise RuntimeError('main-thread sources are already running')
            self._main_sources_done.clear()
        try:
            logger.info('Running %d main-thread source(s)...', len(self._main_thread_sources))
            for source in self._main_thread_sources.values():
                source.run_in_main_thread()
        except BaseException as exc:
            self.failure = str(exc) or type(exc).__name__
            raise
        finally:
            self._main_sources_done.set()
            self.stop(timeout=30)

    def stop(self, timeout: float = 10.0) -> None:
        """Stop all sources and the writer, then flush metadata."""
        self.request_stop()
        if not self._shutdown_lock.acquire(blocking=False):
            return
        try:
            with self._main_sources_lock:
                if not self._main_sources_done.wait(timeout):
                    raise TimeoutError('main-thread sources did not stop; the writer is still active')
            if self._stopped_at_ns is None:
                self._stop_and_flush(timeout)
            if not self._shutdown_metadata_saved:
                self.save_session_metadata()
                self._shutdown_metadata_saved = True
                logger.info('Session %s stopped. Data: %s', self.session_name, self.session_dir)
        finally:
            self._shutdown_lock.release()

    def _stop_and_flush(self, timeout: float) -> None:
        self._recording_stopped_at_ns = self.clock.now_ns()
        logger.info('Stopping session %s...', self.session_name)

        # Stop background sources FIRST so all in-flight samples are enqueued
        # before the writer is told to exit. Setting _stop_event before this
        # let the writer loop exit while the queue was momentarily empty,
        # orphaning late samples (e.g. a TwinCAT source that started late after
        # camera warm-up) — reproduced as zero robot_pose CSV (fix 2026-08-18).
        for source in self._sources.values():
            if source.runs_in_main_thread:
                continue
            try:
                source.stop(timeout=timeout / 2)
                if source.is_running:
                    self._stop_failures.add(source.name)
            except Exception:
                self._stop_failures.add(source.name)
                logger.exception('Could not stop source %s', source.name)

        # Now tell the writer to drain and exit.
        self._stop_event.set()

        # Wait for writer to drain. With high-resolution cameras PNG writing
        # can be slow, so give it most of the timeout budget.
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=timeout * 0.8)
            if self._writer_thread.is_alive():
                logger.warning('Writer thread did not stop in time')
                self._writer_failed = True

        # Writers are closed by the writer thread itself to avoid races.

        self._stopped_at_ns = self.clock.now_ns()

    def _writer_loop(self) -> None:
        """Consume the shared queue and dispatch samples to writers."""
        write_failures: dict[str, int] = {}
        try:
            while not self._stop_event.is_set() or not self._shared_queue.empty():
                try:
                    sample: DataSample = self._shared_queue.get(timeout=0.05)
                except Empty:
                    continue

                writer = self._writers.get(sample.source_name)
                if writer is not None and hasattr(writer, 'write'):
                    try:
                        writer.write(sample)
                    except Exception:
                        self._writer_failed = True
                        failures = write_failures.get(sample.source_name, 0) + 1
                        write_failures[sample.source_name] = failures
                        if failures in (1, 10) or failures % 100 == 0:
                            logger.exception('Could not write sample from %s (%d write failures)',
                                             sample.source_name, failures)
                        continue
                    with self._lock:
                        self._samples_written[sample.source_name] = self._samples_written.get(sample.source_name, 0) + 1
                else:
                    logger.debug('No writer for source %s', sample.source_name)
        except Exception:
            self._writer_failed = True
            logger.exception('Session writer failed')
        finally:
            # Close writers from within the writer thread to avoid races with
            # the main thread calling stop().
            for writer in {id(value): value for value in self._writers.values()}.values():
                if hasattr(writer, 'close'):
                    try:
                        writer.close()
                    except Exception:
                        self._writer_failed = True
                        logger.exception('Could not finish writing session data')

    @staticmethod
    def _enrich_source_summary(src: DataSource) -> dict[str, Any]:
        """Add Beijing-time conversions to a source summary."""
        summary = src.get_summary()
        started_at_ns = summary.get('started_at_ns')
        stopped_at_ns = summary.get('stopped_at_ns')
        summary['started_at_beijing'] = ns_to_beijing_iso8601(started_at_ns) if started_at_ns else None
        summary['stopped_at_beijing'] = ns_to_beijing_iso8601(stopped_at_ns) if stopped_at_ns else None
        return summary

    def save_session_metadata(self) -> None:
        """Persist session metadata and source summaries."""
        started_at_ns = self._started_at_ns
        stopped_at_ns = self._stopped_at_ns
        duration_s = ((stopped_at_ns or started_at_ns or 0) -
                      (started_at_ns or 0)) / 1e9

        # For process-based sources, the writer thread may not have written
        # anything; use the source's own sample_count as fallback.
        samples_written = {}
        for name, src in self._sources.items():
            writer_keys = src.get_writer_keys()
            if writer_keys:
                count = sum(self._samples_written.get(key, 0) for key in writer_keys)
            else:
                count = src.sample_count
            samples_written[name] = count

        summary = {
            'session_name': self.session_name,
            'session_dir': str(self.session_dir),
            'started_at_ns': started_at_ns,
            'stopped_at_ns': stopped_at_ns,
            'recording_started_at_ns': self._recording_started_at_ns,
            'recording_stopped_at_ns': self._recording_stopped_at_ns,
            'started_at_beijing': ns_to_beijing_iso8601(started_at_ns) if started_at_ns else None,
            'stopped_at_beijing': ns_to_beijing_iso8601(stopped_at_ns) if stopped_at_ns else None,
            'duration_s': duration_s,
            'clock_source': self.config.clock_source,
            'clock_offset_ns': self.config.clock_offset_ns,
            'samples_written': samples_written,
            # T12-P1-1: non-zero worker exit codes surface mid-session camera
            # deaths; absent/0 means all workers stopped cleanly.
            'worker_exit_codes': {
                name: src.worker_exit_code
                for name, src in self._sources.items()
                if getattr(src, 'worker_exit_code', None) not in (None, 0)
            },
            'sources': [self._enrich_source_summary(src) for src in self._sources.values()],
        }
        capture_streams = []
        for source in self.config.sources:
            if source.get('enabled') is False:
                continue
            kind = source.get('type')
            if kind == 'mvs_action_camera_process':
                children = source.get('cameras') or []
            elif kind in {'hws_camera_process', 'mvs_camera_process'}:
                children = [source]
            else:
                continue
            for child in children:
                if not child.get('stream_id'):
                    continue
                stream = {key: child[key] for key in ('stream_id', 'role', 'arm_id',
                          'stereo_group', 'side', 'source_group', 'device_name', 'ip_address',
                          'calibration_ref', 'capture_delay_ns') if key in child}
                stream['source_type'] = kind
                for key in ('target_fps', 'trigger_fps', 'fps'):
                    if (fps := child.get(key, source.get(key))) is not None:
                        stream[key] = fps
                stream['timestamp_kind'] = ('hws_capture_frame' if kind == 'hws_camera_process'
                                            else f"mvs_{source.get('timestamp_policy', 'exposure_end')}")
                capture_streams.append(stream)
        if capture_streams:
            summary['capture_streams'] = capture_streams
        if self.config.processing:
            summary['capture_processing'] = self.config.processing
        failed = self.failed_sources()
        summary['capture_error'] = self.failure or (
            f"Failed sources: {', '.join(failed)}" if failed else
            'Capture has not been finalized' if stopped_at_ns is None else None)
        if not summary['capture_error']:
            empty = [src.name for src in self._sources.values()
                     if src.get_writer_keys() and not samples_written.get(src.name)]
            if empty:
                summary['capture_error'] = f"No samples written for {', '.join(empty)}"
        self._save_metadata(self.session_dir / 'session.json', summary)

    def wait_until_stopped(self, duration: float | None = None) -> None:
        """Monitor capture until stopped or the requested duration expires."""
        deadline = time.monotonic() + duration if duration is not None else None
        try:
            while not self._stop_requested.is_set():
                if failed := self.failed_sources():
                    raise RuntimeError(f"Failed sources: {', '.join(failed)}")
                remaining = deadline - time.monotonic() if deadline is not None else 0.1
                if remaining <= 0:
                    break
                self._stop_requested.wait(min(0.1, remaining))
        except KeyboardInterrupt:
            pass
        finally:
            self.stop(timeout=30)
        if failed := self.failed_sources():
            raise RuntimeError(f"Failed sources: {', '.join(failed)}")

    def get_status(self) -> dict[str, Any]:
        return {
            'session_name': self.session_name,
            'running': self._writer_thread is not None and self._writer_thread.is_alive(),
            'samples_written': dict(self._samples_written),
            'sources': {name: src.get_summary() for name, src in self._sources.items()},
        }

    def failed_sources(self) -> list[str]:
        failed = [name for name, source in self._sources.items()
                  if name in self._stop_failures
                  or getattr(source, 'worker_exit_code', None) not in (None, 0)]
        if self._writer_failed:
            failed.append('session_writer')
        return failed
