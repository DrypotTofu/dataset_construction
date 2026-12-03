"""Run a CLI operation with disk-backed status, cancellation and publication."""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from application.jobs.execution import JobCancelled, job_execution, require_running_job
from application.jobs.job import RUNNING, SUCCEEDED, Job
from infrastructure.persistence.atomic_io import file_lock
from infrastructure.persistence.jobs import JobStore

JOB_ROOT_ENV = 'datacollection_JOB_ROOT'
JOB_LOG_DIR_ENV = 'DATACOLLECTION_JOB_LOG_DIR'
JOB_ID_ENV = 'datacollection_JOB_ID'
JOB_PROFILE_ENV = 'DATACOLLECTION_JOB_PROFILE'
QUALITY_GATE_EXIT_CODE = 3


@dataclass(frozen=True)
class FileJobExecution:
    store: JobStore
    job_id: str

    def _running_job(self) -> Job:
        current = self.store.get(self.job_id)
        if current is None or not current.active or current.cancel_requested:
            raise JobCancelled(f'job {self.job_id} was cancelled or interrupted')
        return current

    def check_running(self) -> None:
        self._running_job()

    def report_progress(self, stage: str, percent: int) -> None:
        self.report_result({'stage': stage, 'progress': percent})

    def report_result(self, fields: dict) -> None:
        with file_lock(self.store.jobs_dir / 'index'):
            latest = self._running_job()
            latest.result = {**(latest.result or {}), **fields}
            self.store.save(latest)

    @contextmanager
    def publish(self):
        with file_lock(self.store.jobs_dir / 'index'):
            self._running_job()
            yield
            latest = self._running_job()
            latest.result = {**(latest.result or {}), 'published': True}
            self.store.save(latest)


def finish_operation(store: JobStore, job: Job, status: int) -> None:
    result = {**(job.result or {}), 'exit_code': status}
    if job.cancel_requested:
        store.cancel(job)
    elif status == 0 or (status == QUALITY_GATE_EXIT_CODE and job.kind == 'adjust-apply'):
        if status == QUALITY_GATE_EXIT_CODE:
            result['quality_ok'] = False
        store.finish(job, result=result)
    else:
        job.result = result
        store.fail(job, f'process returned {status}')


def run_operation(session: Path, kind: str, params: dict, *, key: str | None,
                  config_hash: str, code_version: str,
                  operation: Callable[[], int]) -> int:
    web_id = os.environ.get(JOB_ID_ENV)
    web_root = os.environ.get(JOB_ROOT_ENV)
    if web_id and web_root:
        logs_dir = os.environ.get(JOB_LOG_DIR_ENV)
        store = JobStore(web_root, logs_dir=Path(logs_dir) if logs_dir else None)
        job = store.get(web_id)
        if job is None:
            raise JobCancelled(f'job {web_id} no longer exists')
        with job_execution(FileJobExecution(store, job.id)):
            require_running_job()
            return operation()

    store = JobStore.for_data_root(session.parent, code_version=code_version)
    store.recover()
    job, created = store.create(kind, session=str(session), params=params,
                                idempotency_key=key, config_hash=config_hash)
    if not created:
        if job.status == SUCCEEDED and kind == 'adjust-apply' and 'revision' in (job.result or {}):
            print(json.dumps(job.result, ensure_ascii=False, indent=2))
            return job.result['exit_code']
        print(f'job {job.id}: {job.status}')
        return 0 if job.status == SUCCEEDED else 4
    job = store.start(job)
    if job.status != RUNNING:
        return 4
    store.append_log(job.id, f'Started {kind} for {session.name}')
    stop = threading.Event()

    pulse = threading.Thread(target=store.maintain_heartbeat, args=(job.id, stop, 10),
                             daemon=True)
    pulse.start()
    try:
        with job_execution(FileJobExecution(store, job.id)):
            status = operation()
    except (JobCancelled, KeyboardInterrupt):
        stop.set()
        pulse.join()
        with file_lock(store.jobs_dir / 'index'):
            latest = store.get(job.id)
            if latest is not None and latest.active:
                store.cancel(latest)
        raise
    except BaseException as exc:
        stop.set()
        pulse.join()
        with file_lock(store.jobs_dir / 'index'):
            latest = store.get(job.id)
            if latest is not None and latest.active:
                store.fail(latest, str(exc))
        store.append_log(job.id, f'Failed: {exc}')
        raise
    finally:
        stop.set()
        pulse.join()
    with file_lock(store.jobs_dir / 'index'):
        latest = store.get(job.id)
        if latest is not None and latest.active:
            finish_operation(store, latest, status)
    store.append_log(job.id, f'Exit code {status}')
    return status
