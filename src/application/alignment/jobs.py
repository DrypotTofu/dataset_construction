"""Durable state for Web-triggered automatic-alignment jobs.

The alignment algorithm stays in :mod:`align_service`; this module owns only
job lifecycle, progress serialization, heartbeats and restart recovery.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ContextManager, Iterator, Protocol

from application.jobs.job import CANCELLED, FAILED, QUEUED, RUNNING, SUCCEEDED, Job

JOB_KIND = 'web-auto-alignment'
STAGE_LABELS = {
    'robot': '加载机器人数据',
    'drift': '拟合漂移模型',
    'cameras': '加载相机元数据',
    'prepare': '预计算插值数据',
    'grid': '生成锚点网格',
    'done': '对齐完成',
}


def idle_status() -> dict[str, Any]:
    return {'status': 'idle', 'stage': '', 'current': 0, 'total': 0, 'message': ''}


class AlignmentJobStore(Protocol):
    heartbeat_stale_s: float

    def lock(self, name: str) -> ContextManager: ...
    def list_jobs(self, *, limit: int, session: str) -> list[Job]: ...
    def active(self, *, session: str) -> list[Job]: ...
    def recover(self, *, session: str, lock_timeout_s: float = 10.0) -> list[Job]: ...
    def find_by_key(self, key: str) -> Job | None: ...
    def create(self, kind: str, *, session: str, params: dict,
               idempotency_key: str) -> tuple[Job, bool]: ...
    def get(self, job_id: str) -> Job | None: ...
    def start(self, job: Job) -> Job: ...
    def save(self, job: Job) -> Job: ...
    def append_log(self, job_id: str, message: str) -> None: ...
    def maintain_heartbeat(self, job_id: str, stop: threading.Event, interval_s: float) -> None: ...
    def finish(self, job: Job, *, result: dict) -> Job: ...
    def fail(self, job: Job, error: str) -> Job: ...


class AlignmentJobs:
    """Background alignment tasks associated with a data root."""

    def __init__(self, session: Path, store: AlignmentJobStore):
        self.session = session
        self.store = store

    def _latest(self) -> Job | None:
        return next(iter(self.store.list_jobs(limit=1, session=str(self.session))), None)

    def start(self, versioned: bool) -> tuple[Job, bool]:
        """Create and start a job, deduplicating clicks for this session."""
        key = str(self.session)
        # The separate retry lock covers both inspecting an old successful key
        # and create()'s own idempotency lock, without nesting the latter.
        with self.store.lock('retry'):
            self.store.recover(session=key)
            active = next(iter(self.store.active(session=key)), None)
            if active is not None:
                return active, False
            previous = self.store.find_by_key(key)
            if previous is not None and previous.status == SUCCEEDED:
                key = f'{key}:{time.time_ns()}'
            job, created = self.store.create(
                JOB_KIND,
                session=str(self.session),
                params={
                    'versioned': bool(versioned),
                    'started_epoch': time.time(),
                    'stage': 'robot',
                    'current': 0,
                    'total': 0,
                    'message': STAGE_LABELS['robot'],
                    'elapsed_s': None,
                },
                idempotency_key=key,
            )
            if created:
                job = self.store.start(job)
                created = job.status == RUNNING
                if created:
                    self.store.append_log(job.id, '开始自动对齐')
        return job, created

    def status(self) -> dict[str, Any]:
        job = self._latest()
        if (job is not None and job.active
                and time.time() - float(job.heartbeat_epoch or 0) > self.store.heartbeat_stale_s):
            try:
                self.store.recover(lock_timeout_s=0, session=str(self.session))
            except TimeoutError:
                pass
            else:
                job = self.store.get(job.id)
        if job is None:
            return idle_status()
        params = job.params
        status = {
            QUEUED: 'running',
            RUNNING: 'running',
            SUCCEEDED: 'done',
            FAILED: 'error',
            CANCELLED: 'error',
        }[job.status]
        return {
            'status': status,
            'stage': params.get('stage', 'error' if status == 'error' else ''),
            'current': int(params.get('current', 0)),
            'total': int(params.get('total', 0)),
            'message': params.get('message') or job.error or '',
            'elapsed_s': params.get('elapsed_s'),
            'result': job.result,
            'error': job.error,
            'job_id': job.id,
            'log': job.log_path,
        }

    def progress(self, job_id: str, stage: str, current: int, total: int) -> None:
        with self.store.lock('index'):
            job = self.store.get(job_id)
            if job is None or job.terminal:
                return
            job.params.update(stage=stage, current=int(current), total=int(total),
                              message=STAGE_LABELS.get(stage, stage))
            job.heartbeat_epoch = time.time()
            self.store.save(job)

    @contextmanager
    def heartbeats(self, job_id: str, interval_s: float = 10.0) -> Iterator[None]:
        """Keep a running job fresh while the alignment worker is busy."""
        stop = threading.Event()

        worker = threading.Thread(target=self.store.maintain_heartbeat,
                                  args=(job_id, stop, interval_s),
                                  name=f'alignment-heartbeat-{job_id}', daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()

    def finish(self, job_id: str, result: dict[str, Any], started_epoch: float) -> None:
        with self.store.lock('index'):
            job = self.store.get(job_id)
            if job is None or job.terminal:
                return
            job.params.update(stage='done', current=1, total=1,
                              message=STAGE_LABELS['done'],
                              elapsed_s=round(max(0.0, time.time() - started_epoch), 2))
            self.store.finish(job, result=result)
        self.store.append_log(job_id, '自动对齐完成')

    def fail(self, job_id: str, error: str) -> None:
        with self.store.lock('index'):
            job = self.store.get(job_id)
            if job is None or job.terminal:
                return
            job.params.update(stage='error', message=str(error))
            self.store.fail(job, str(error))
        self.store.append_log(job_id, f'自动对齐失败：{error}')
