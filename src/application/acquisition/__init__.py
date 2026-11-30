"""datacollection multi-modal data acquisition framework.

This package provides a unified Session orchestrator and pluggable data
sources for collecting synchronous multi-modal surgical-robot data.

Public attributes are imported lazily (PEP 562): tools that only need the
filesystem layout helpers (``infrastructure.persistence.session_layout``) must not pull in
TwinCAT/ADS (``pyads``) or camera drivers.  This keeps optional dependency
groups installable and lets the cleaning/annotation/export pipeline run on a
machine without the acquisition stack (execution plan P5-02).
"""

from __future__ import annotations

from typing import Any

__all__ = [
    'AcquisitionSession',
    'DataSource',
    'DataSample',
    'TimestampSource',
    'get_timestamp_ns',
]


def __getattr__(name: str) -> Any:
    if name == 'AcquisitionSession':
        from application.acquisition.session import AcquisitionSession
        return AcquisitionSession
    if name in ('DataSource', 'DataSample'):
        from application.acquisition.base_source import DataSource, DataSample
        return {'DataSource': DataSource, 'DataSample': DataSample}[name]
    if name in ('TimestampSource', 'get_timestamp_ns'):
        from domain.acquisition_time import TimestampSource, get_timestamp_ns
        return {'TimestampSource': TimestampSource,
                'get_timestamp_ns': get_timestamp_ns}[name]
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def __dir__() -> list[str]:
    return sorted(__all__)
