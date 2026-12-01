"""Deterministic period/phase calculations for Action Command scheduling."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class PeriodicActionSchedule:
    """A phase-locked periodic grid on the host realtime clock.

    ``cycle_index`` is relative to ``origin_ns + phase_ns``; it is not reset
    when camera initialization finishes late.  This keeps the requested phase
    stable across startup delays and makes scheduling errors auditable.
    """

    origin_ns: int
    fps: float = 30.0
    phase_ns: int = 0

    def __post_init__(self) -> None:
        if not math.isfinite(self.fps) or not 0 < self.fps <= 1_000_000_000:
            raise ValueError('trigger fps must produce distinct nanosecond ticks')
        if self.phase_ns < 0 or self.phase_ns >= self.period_ns:
            raise ValueError('trigger phase must be within one trigger period')

    @property
    def period_ns(self) -> float:
        return 1_000_000_000 / self.fps

    def tick(self, cycle_index: int) -> int:
        return int(self.origin_ns) + int(self.phase_ns) + round(cycle_index * self.period_ns)

    def first_after(self, now_ns: int) -> tuple[int, int]:
        cycle = max(0, math.ceil((int(now_ns) - self.origin_ns - self.phase_ns)
                                 / self.period_ns))
        while cycle > 0 and self.tick(cycle - 1) >= now_ns:
            cycle -= 1
        while self.tick(cycle) < now_ns:
            cycle += 1
        return cycle, self.tick(cycle)
