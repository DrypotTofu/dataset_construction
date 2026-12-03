"""Expose the current job lifecycle to use cases without a storage dependency."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import ContextManager, Protocol

CLEANING_REL = Path('annotations') / 'workbench' / 'cleaning.json'


class JobCancelled(RuntimeError):
    """A job was cancelled or ownership was lost before publication."""


class JobExecution(Protocol):
    @property
    def job_id(self) -> str: ...
    def check_running(self) -> None: ...
    def report_progress(self, stage: str, percent: int) -> None: ...
    def report_result(self, fields: dict) -> None: ...
    def publish(self) -> ContextManager: ...


_execution: ContextVar[JobExecution | None] = ContextVar('job_execution', default=None)


@contextmanager
def job_execution(execution: JobExecution):
    token = _execution.set(execution)
    try:
        yield
    finally:
        _execution.reset(token)


def current_job_id() -> str | None:
    run = _execution.get()
    return run.job_id if run else None


def require_running_job() -> None:
    run = _execution.get()
    if run is not None:
        run.check_running()


def report_job_progress(stage: str, percent: int) -> None:
    run = _execution.get()
    if run is not None:
        run.report_progress(stage, percent)


def report_job_result(fields: dict) -> None:
    run = _execution.get()
    if run is not None:
        run.report_result(fields)


@contextmanager
def publish_job_output():
    run = _execution.get()
    if run is None:
        yield
    else:
        with run.publish():
            yield
