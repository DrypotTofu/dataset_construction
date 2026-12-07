"""Background pipeline jobs for the web platform (T15/T17 extension).

Runs alignment, Episode, export and preview commands in subprocesses so the
web UI can trigger the same pipeline
steps the operator would run on the command line, with status + log tail
polled by the frontend.

Worker output goes to each job's persistent log.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

from infrastructure import runtime_paths

from infrastructure.persistence.atomic_io import LockTimeout, file_lock
from infrastructure.process.process_tree import (
    KILL_WAIT_S, kill_process_tree, process_group_kwargs,
)
from infrastructure.version import detect_code_version
from infrastructure.process.job_execution import (
    JOB_ID_ENV, JOB_LOG_DIR_ENV, JOB_PROFILE_ENV, JOB_ROOT_ENV, finish_operation,
)
from application.jobs.job import RUNNING, Job
from infrastructure.persistence.jobs import JobStore

logger = logging.getLogger(__name__)

CANCEL_GRACE_S = 5.0


def _terminate_worker(proc: subprocess.Popen) -> int:
    try:
        kill_process_tree(proc, timeout_s=KILL_WAIT_S)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=KILL_WAIT_S)
        except (OSError, subprocess.SubprocessError):
            logger.warning('Fallback process cleanup failed for %s', proc.pid, exc_info=True)
        raise
    return proc.wait(timeout=KILL_WAIT_S)


def _wait_for_cancellation(proc: subprocess.Popen) -> int:
    """Let the JobStore cancellation flag work, then force down the whole tree."""
    try:
        return proc.wait(timeout=CANCEL_GRACE_S)
    except subprocess.TimeoutExpired:
        return _terminate_worker(proc)


class PipelineJobs:
    """Run CLI modules in worker subprocesses and persist status and logs."""

    def _store(self, log_root: Path | None, data_root: Path | None) -> JobStore:
        version = detect_code_version()
        if log_root is not None:
            return JobStore(log_root, code_version=version)
        return JobStore.for_data_root(data_root, code_version=version)

    def start(self, kind: str, label: str, argv: list[str],
              log_root: Path | None = None, *, session: Path | None = None,
              data_root: Path | None = None,
              idempotency_key: str | None = None, config_hash: str = '',
              reuse_succeeded: bool = True, profile: dict | None = None) -> dict:
        if not argv or not isinstance(argv[0], str) or not argv[0] or argv[0].startswith('-'):
            raise ValueError('pipeline requires a Python module name')
        store = self._store(log_root, data_root)
        store.recover()
        job, created = store.create(
            kind, session=str(session) if session else None,
            params={'label': label, 'argv': argv,
                    **({'profile': profile} if profile is not None else {})},
            idempotency_key=idempotency_key, config_hash=config_hash,
            reuse_succeeded=reuse_succeeded)
        if created:
            threading.Thread(target=self._watch,
                             args=(store, job, argv),
                             daemon=True).start()
        return self._status(job)

    @staticmethod
    def _status(job: Job) -> dict:
        status = {'queued': 'running', 'running': 'running', 'succeeded': 'done',
                  'failed': 'error', 'cancelled': 'error'}[job.status]
        started = datetime.fromisoformat(job.started_at or job.created_at).timestamp()
        elapsed = (datetime.fromisoformat(job.finished_at).timestamp() - started
                   if job.finished_at else None)
        result = job.result or {}
        return {'id': job.id, 'kind': job.kind, 'label': job.params.get('label', job.kind),
                'session': job.session,
                'status': status, 'job_status': job.status, 'started_at': started,
                'elapsed_s': elapsed, 'exit_code': (job.result or {}).get('exit_code'),
                'stage': (job.result or {}).get('stage'),
                'progress': (job.result or {}).get('progress'),
                **{field: result[field] for field in (
                    'revision', 'activated', 'quality_ok', 'forced', 'can_force', 'quality_summary', 'out')
                   if field in result},
                'error': job.error}

    @staticmethod
    def _recover_for_read(store: JobStore) -> None:
        """Never turn a read-only status poll into a blocking lock waiter."""
        try:
            store.recover(lock_timeout_s=0)
        except LockTimeout:
            # A writer is publishing progress. Its last atomic job snapshot is
            # still readable; recovery can be retried by a later poll or start.
            pass

    def status(self, job_id: str, log_root: Path | None = None, *, data_root: Path | None = None) -> dict | None:
        store = self._store(log_root, data_root)
        self._recover_for_read(store)
        job = store.get(job_id)
        return self._status(job) if job else None

    def log_tail(self, job_id: str, log_root: Path | None = None, *, data_root: Path | None = None) -> str | None:
        store = self._store(log_root, data_root)
        if store.get(job_id) is None:
            return None
        return store.read_log(job_id)

    def cancel(self, job_id: str, log_root: Path | None = None, *, data_root: Path | None = None) -> bool:
        return self._store(log_root, data_root).request_cancel(job_id)

    def running_jobs(self, log_root: Path | None = None, *, data_root: Path | None = None) -> list[dict]:
        store = self._store(log_root, data_root)
        self._recover_for_read(store)
        return [self._status(job) for job in store.active()]

    def _watch(self, store: JobStore, job: Job, argv: list[str]) -> None:
        env = dict(os.environ, PYTHONUTF8='1', PYTHONUNBUFFERED='1',
                   PYTHONPATH=os.pathsep.join(filter(None, (
                       str(runtime_paths.source_dir() or ''), os.environ.get('PYTHONPATH')))))
        env[JOB_ROOT_ENV] = str(store.root.resolve())
        env[JOB_ID_ENV] = job.id
        env[JOB_LOG_DIR_ENV] = str(store.logs_dir.resolve())
        env.pop(JOB_PROFILE_ENV, None)
        if 'profile' in job.params:
            env[JOB_PROFILE_ENV] = json.dumps(job.params['profile'], ensure_ascii=True)
        try:
            job = store.start(job)
            if job.status != RUNNING:
                return
            if store.is_cancelled(job.id):
                with file_lock(store.jobs_dir / 'index'):
                    latest = store.get(job.id)
                    if latest is not None and latest.active:
                        store.cancel(latest)
                return
            with store.log_file(job.id).open('a', encoding='utf-8') as log:
                log.write(f'\n=== {argv[0]} {" ".join(argv[1:])} ===\n')
                log.flush()
                proc = subprocess.Popen([sys.executable, '-m', *argv],
                                        stdout=log, stderr=subprocess.STDOUT, env=env,
                                        **process_group_kwargs())
                try:
                    heartbeat_failed = False
                    while True:
                        try:
                            code = proc.wait(timeout=1)
                            break
                        except subprocess.TimeoutExpired:
                            try:
                                with file_lock(store.jobs_dir / 'index', timeout_s=0.5):
                                    latest = store.get(job.id)
                                    cancelled = latest is None or not latest.active or latest.cancel_requested
                                    if not cancelled:
                                        store.heartbeat(latest)
                            except OSError:
                                if not heartbeat_failed:
                                    logger.warning('Pipeline heartbeat failed for %s', job.id, exc_info=True)
                                heartbeat_failed = True
                                continue
                            heartbeat_failed = False
                            if cancelled:
                                code = _wait_for_cancellation(proc)
                                break
                except BaseException:
                    if proc.poll() is None:
                        try:
                            _terminate_worker(proc)
                        except (OSError, subprocess.SubprocessError, RuntimeError):
                            logger.exception('Could not terminate pipeline worker %s', job.id)
                    raise
            with file_lock(store.jobs_dir / 'index'):
                latest = store.get(job.id)
                if latest is None or not latest.active:
                    return
                finish_operation(store, latest, code)
        except Exception as exc:
            logger.exception('Pipeline worker %s failed', job.id)
            try:
                with file_lock(store.jobs_dir / 'index'):
                    latest = store.get(job.id)
                    if latest is not None and latest.active:
                        store.fail(latest, str(exc))
                store.append_log(job.id, f'Failed: {exc}')
            except (OSError, LockTimeout):
                logger.exception('Could not persist error for pipeline worker %s', job.id)


_pipeline = PipelineJobs()
