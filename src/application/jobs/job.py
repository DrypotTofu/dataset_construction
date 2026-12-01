"""Model and lifecycle status for a background job."""
from __future__ import annotations

import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


QUEUED = 'queued'
RUNNING = 'running'
SUCCEEDED = 'succeeded'
FAILED = 'failed'
CANCELLED = 'cancelled'
TERMINAL = frozenset({SUCCEEDED, FAILED, CANCELLED})
STATUSES = (QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _epoch() -> float:
    return time.time()


@dataclass
class Job:
    """One unit of background work."""

    kind: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = QUEUED
    session: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None
    config_hash: str = ''
    code_version: str = ''
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    finished_at: str | None = None
    heartbeat_epoch: float = field(default_factory=_epoch)
    pid: int | None = None
    log_path: str = ''
    result: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    cancel_requested: bool = False

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f'invalid job status {self.status!r}')
        if not self.kind:
            raise ValueError('job kind must be non-empty')

    @property
    def active(self) -> bool:
        return self.status in (QUEUED, RUNNING)

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'kind': self.kind,
            'status': self.status,
            'session': self.session,
            'params': deepcopy(self.params),
            'idempotency_key': self.idempotency_key,
            'config_hash': self.config_hash,
            'code_version': self.code_version,
            'created_at': self.created_at,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'heartbeat_epoch': self.heartbeat_epoch,
            'pid': self.pid,
            'log_path': self.log_path,
            'result': deepcopy(self.result),
            'error': self.error,
            'error_code': self.error_code,
            'cancel_requested': self.cancel_requested,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'Job':
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})
