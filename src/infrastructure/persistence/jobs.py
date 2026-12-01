"""Disk-backed job records, cancellation markers, and job logs."""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from threading import Event
from typing import Any, Iterator

from application.jobs.job import CANCELLED, FAILED, QUEUED, RUNNING, SUCCEEDED, Job, _epoch, _now
from infrastructure.persistence.atomic_io import atomic_write_json, atomic_write_text, file_lock, read_json
from infrastructure.runtime_paths import job_log_dir, job_state_dir
from domain.paths import path_component


logger = logging.getLogger(__name__)

LOG_TAIL_BYTES = 32768
LOG_TAIL_LINES = 200


def _read_job_json(path: Path) -> dict[str, Any]:
    """Read a job snapshot across Windows' brief atomic-replace denial."""
    for attempt in range(6):
        try:
            return read_json(path)
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError('unreachable')


def read_log_tail(path: Path, *, tail_lines: int = LOG_TAIL_LINES) -> str:
    if tail_lines <= 0:
        return ''
    try:
        with path.open('rb') as fh:
            end = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, end - LOG_TAIL_BYTES))
            data = fh.read(LOG_TAIL_BYTES).decode('utf-8', errors='replace')
    except FileNotFoundError:
        return ''
    return '\n'.join(data.splitlines()[-tail_lines:])


class JobStore:
    """Persist status, cancellation markers, and output for background jobs."""

    def __init__(self, root: str | Path, *, code_version: str = '',
                 heartbeat_stale_s: float = 120.0, logs_dir: Path | None = None):
        self.root = Path(root)
        self.jobs_dir = self.root / 'jobs'
        self.logs_dir = Path(logs_dir) if logs_dir is not None else self.root / 'logs'
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.code_version = code_version
        self.heartbeat_stale_s = heartbeat_stale_s

    @classmethod
    def for_data_root(cls, data_root: Path | None, namespace: str = 'pipeline',
                      *, code_version: str = '') -> 'JobStore':
        return cls(job_state_dir(data_root, namespace),
                   logs_dir=job_log_dir(data_root, namespace),
                   code_version=code_version)

    # -- paths ------------------------------------------------------------
    def lock(self, name: str):
        return file_lock(self.jobs_dir / path_component(name))

    @staticmethod
    def _valid_job_id(job_id: str) -> bool:
        return isinstance(job_id, str) and re.fullmatch(r'[a-f0-9]{12}', job_id) is not None

    @classmethod
    def _job_filename(cls, job_id: str, suffix: str) -> str:
        if not cls._valid_job_id(job_id):
            raise ValueError(f'invalid job ID: {job_id!r}')
        return f'{job_id}{suffix}'

    def job_path(self, job_id: str) -> Path:
        return self.jobs_dir / self._job_filename(job_id, '.json')

    def cancel_path(self, job_id: str) -> Path:
        return self.jobs_dir / self._job_filename(job_id, '.cancel')

    def log_file(self, job_id: str) -> Path:
        return self.logs_dir / self._job_filename(job_id, '.log')

    # -- lifecycle --------------------------------------------------------
    def create(self, kind: str, *, session: str | None = None,
               params: dict[str, Any] | None = None,
               idempotency_key: str | None = None,
               config_hash: str = '', reuse_succeeded: bool = True) -> tuple[Job, bool]:
        """Create a job, or return the matching live/succeeded one.

        ``idempotency_key`` deduplicates double clicks: a queued/running job or
        a previously succeeded job with the same key is returned as-is.  Failed
        and cancelled jobs do not block a retry.
        """
        with file_lock(self.jobs_dir / 'index'):
            if idempotency_key:
                existing = self.find_by_key(idempotency_key, reuse_succeeded=reuse_succeeded)
                if existing is not None:
                    return existing, False
            job = Job(kind=kind, session=session, params=dict(params or {}),
                      idempotency_key=idempotency_key,
                      config_hash=config_hash, code_version=self.code_version)
            job.log_path = str(self.log_file(job.id))
            self.save(job)
            self.log_file(job.id).touch()
            return job, True

    def save(self, job: Job) -> Job:
        snapshot = job.to_dict()
        snapshot.pop('cancel_requested')
        atomic_write_json(self.job_path(job.id), snapshot)
        return job

    def get(self, job_id: str) -> Job | None:
        if not self._valid_job_id(job_id):
            return None
        data = _read_job_json(self.job_path(job_id))
        if data:
            job = Job.from_dict(data)
            if job.id != job_id:
                return None
            job.cancel_requested = self.is_cancelled(job_id)
            return job
        return None

    def list_jobs(self, *, status: str | None = None,
                  limit: int | None = 200, session: str | None = None) -> list[Job]:
        jobs: list[Job] = []
        if limit is not None and limit <= 0:
            return jobs
        for job in self._iter_jobs():
            if status is not None and job.status != status:
                continue
            if session is not None and job.session != session:
                continue
            jobs.append(job)
            if limit is not None and len(jobs) >= limit:
                break
        return jobs

    def _iter_jobs(self) -> Iterator[Job]:
        dated = []
        for path in self.jobs_dir.glob('*.json'):
            try:
                dated.append((path.stat().st_mtime, path))
            except OSError:
                continue
        for _, path in sorted(dated, reverse=True):
            try:
                data = _read_job_json(path)
                if not data:
                    continue
                job = Job.from_dict(data)
                if job.id != path.stem or not self._valid_job_id(job.id):
                    continue
                job.cancel_requested = self.is_cancelled(job.id)
            except (OSError, TypeError, ValueError):
                # One unreadable/corrupt history entry must not hide all jobs.
                continue
            yield job

    def find_by_key(self, key: str, *, reuse_succeeded: bool = True) -> Job | None:
        for job in self._iter_jobs():
            if job.idempotency_key == key and (job.active or (reuse_succeeded and job.status == SUCCEEDED)):
                return job
        return None

    def start(self, job: Job) -> Job:
        with file_lock(self.jobs_dir / 'index'):
            latest = self.get(job.id)
            if latest is None or latest.status != QUEUED:
                return latest or job
            if latest.cancel_requested:
                return self.cancel(latest)
            latest.status = RUNNING
            latest.started_at = _now()
            latest.heartbeat_epoch = _epoch()
            latest.pid = os.getpid()
            self.save(latest)
        return latest

    def heartbeat(self, job: Job) -> Job:
        job.heartbeat_epoch = _epoch()
        self.save(job)
        return job

    def finish(self, job: Job, *, result: dict[str, Any] | None = None) -> Job:
        job.status = SUCCEEDED
        job.finished_at = _now()
        job.result = result or {}
        job.error = None
        job.error_code = None
        self.save(job)
        return job

    def fail(self, job: Job, error: str, *,
             code: str = 'error') -> Job:
        job.status = FAILED
        job.finished_at = _now()
        job.error = str(error)
        job.error_code = code
        self.save(job)
        return job

    def cancel(self, job: Job) -> Job:
        job.status = CANCELLED
        job.finished_at = _now()
        self.save(job)
        return job

    # -- cancellation -----------------------------------------------------
    def request_cancel(self, job_id: str) -> bool:
        with file_lock(self.jobs_dir / 'index'):
            job = self.get(job_id)
            if job is None or job.terminal or (job.result or {}).get('published'):
                return False
            atomic_write_text(self.cancel_path(job_id), 'cancel\n', encoding='ascii')
            return True

    def is_cancelled(self, job_id: str) -> bool:
        return self.cancel_path(job_id).exists()

    def clear_cancel(self, job_id: str) -> None:
        try:
            self.cancel_path(job_id).unlink()
        except OSError:
            pass

    # -- logging ----------------------------------------------------------
    def append_log(self, job_id: str, message: str) -> None:
        line = f'[{_now()}] {message}\n'
        with open(self.log_file(job_id), 'a', encoding='utf-8') as fh:
            fh.write(line)
            fh.flush()

    def read_log(self, job_id: str, *, tail_lines: int = LOG_TAIL_LINES) -> str:
        return read_log_tail(self.log_file(job_id), tail_lines=tail_lines)

    # -- recovery ---------------------------------------------------------
    def recover(self, *, now: float | None = None, lock_timeout_s: float = 10.0,
                session: str | None = None) -> list[Job]:
        """Fail stale running jobs and queued jobs whose worker never started.

        A job whose heartbeat is older than ``heartbeat_stale_s`` cannot still
        be alive (the worker heartbeats); marking it ``failed`` with
        ``error_code='interrupted'`` prevents it from being shown as successful.
        Read-only polling can use ``lock_timeout_s=0`` and retry recovery later.
        """
        now = _epoch() if now is None else now
        recovered: list[Job] = []
        with file_lock(self.jobs_dir / 'index', timeout_s=lock_timeout_s):
            for candidate in self.active(session=session):
                job = self.get(candidate.id)
                if job is None or not job.active:
                    continue
                if now - float(job.heartbeat_epoch or 0.0) <= self.heartbeat_stale_s:
                    continue
                if job.status == QUEUED:
                    self.fail(job, 'worker did not start before queue timeout', code='queue_timeout')
                else:
                    self.fail(job, 'process interrupted before completion', code='interrupted')
                recovered.append(job)
        return recovered

    def active(self, *, session: str | None = None) -> list[Job]:
        return [job for job in self.list_jobs(limit=None, session=session) if job.active]

    def maintain_heartbeat(self, job_id: str, stop: Event, interval_s: float) -> None:
        missed = False
        while not stop.wait(interval_s):
            try:
                with file_lock(self.jobs_dir / 'index', timeout_s=min(1.0, interval_s)):
                    latest = self.get(job_id)
                    if latest is None or not latest.active:
                        return
                    self.heartbeat(latest)
            except OSError:
                if not missed:
                    logger.warning('Could not update heartbeat for job %s', job_id, exc_info=True)
                missed = True
            else:
                missed = False
