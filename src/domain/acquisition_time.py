"""Unified timestamp utilities for the acquisition framework.

The framework uses nanosecond-resolution timestamps. The default source is
the host wall clock, using precise FILETIME on Windows. When a TwinCAT ADS connection is
available, the Session can be configured to use TwinCAT as the master clock
and convert host timestamps to the TwinCAT time base.
"""
from __future__ import annotations

import datetime
import sys
import time
from dataclasses import dataclass
from enum import Enum, auto

if sys.platform == 'win32':
    from ctypes import POINTER, byref, c_uint64, windll

    _precise_wall_clock = windll.kernel32.GetSystemTimePreciseAsFileTime
    _precise_wall_clock.argtypes = [POINTER(c_uint64)]
    _precise_wall_clock.restype = None

    def host_realtime_ns() -> int:
        value = c_uint64()
        _precise_wall_clock(byref(value))
        return filetime_to_ns(value.value)
else:
    host_realtime_ns = time.time_ns


class TimestampSource(Enum):
    """Supported timestamp sources."""
    HOST_REALTIME = auto()
    TWINCAT_MASTER = auto()     # TwinCAT clock as master; host ns converted via offset
    MANUAL_OFFSET = auto()      # user-provided fixed offset


@dataclass
class ClockConfig:
    """Configuration for the unified timestamp provider."""
    source: TimestampSource = TimestampSource.HOST_REALTIME
    # Offset to add to host time_ns to align with master clock ( TwinCAT ).
    offset_ns: int = 0


class UnifiedTimestamp:
    """Thread-safe-ish unified timestamp provider.

    This object is intentionally simple and does not hold locks; it is assumed
    that clock configuration is set once at session start and then read-only.
    """

    def __init__(self, config: ClockConfig | None = None):
        self.config = config or ClockConfig()

    def now_ns(self) -> int:
        """Return current timestamp in nanoseconds."""
        return get_timestamp_ns(self.config)


def get_timestamp_ns(config: ClockConfig | None = None) -> int:
    """Return a unified timestamp in nanoseconds.

    Currently defaults to host CLOCK_REALTIME. When TwinCAT is integrated,
    the same call site can return a TwinCAT-aligned timestamp.
    """
    cfg = config or ClockConfig()
    # Both modes convert the host clock using a caller-supplied offset.
    if cfg.source in (TimestampSource.TWINCAT_MASTER, TimestampSource.MANUAL_OFFSET):
        return host_realtime_ns() + cfg.offset_ns
    return host_realtime_ns()


def filetime_to_ns(ft: int) -> int:
    """Convert Windows FILETIME (100-ns ticks) to Unix-epoch nanoseconds."""
    return (ft - 116444736000000000) * 100


def ns_to_datetime(ns: int, tz: datetime.timezone | None = None) -> datetime.datetime:
    """Convert Unix-epoch nanoseconds to a timezone-aware datetime."""
    seconds, nanos = divmod(int(ns), 1_000_000_000)
    return datetime.datetime.fromtimestamp(seconds, tz=tz or datetime.timezone.utc).replace(
        microsecond=nanos // 1_000)


def ns_to_iso8601(ns: int, tz: datetime.timezone | None = None) -> str:
    """Convert Unix-epoch nanoseconds to an ISO-8601 string."""
    return ns_to_datetime(ns, tz).isoformat(timespec='milliseconds')


BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8), name='Asia/Shanghai')


def ns_to_beijing_iso8601(ns: int) -> str:
    """Convert Unix-epoch nanoseconds to Beijing (UTC+8) ISO-8601 string."""
    return ns_to_iso8601(ns, tz=BEIJING_TZ)
