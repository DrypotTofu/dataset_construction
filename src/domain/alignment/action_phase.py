"""Exposure association and phase arithmetic for GigE Action Command capture."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class ActionPhaseAdjustment:
    """A modulo-period phase change, not a guarantee for a future capture."""

    current_grid_phase_ns: int
    optimal_anchor_phase_ns: int
    delta_ns: int
    recommended_phase_ns: int


def associate_exposures_to_schedule(
        exposure_timestamps_ns: np.ndarray,
        scheduled_timestamps_ns: np.ndarray,
        cycle_indices: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return signed scheduled-trigger delays and cycle IDs for measured frames.

    Inputs must use the same host clock.  Nearest-cycle association is suitable
    only when exposure latency is shorter than half a trigger period; callers
    must audit the resulting delay distribution instead of treating it as an
    SDK-provided trigger/exposure linkage.
    """
    exposure = np.asarray(exposure_timestamps_ns, dtype=np.int64)
    scheduled = np.asarray(scheduled_timestamps_ns, dtype=np.int64)
    cycles = np.asarray(cycle_indices, dtype=np.int64)
    if exposure.ndim != 1 or scheduled.ndim != 1 or cycles.ndim != 1:
        raise ValueError('exposure, schedule and cycle arrays must be one-dimensional')
    if scheduled.size == 0 or scheduled.size != cycles.size:
        raise ValueError('scheduled timestamps and cycle indices must be non-empty and aligned')
    if np.any(np.diff(scheduled) <= 0) or np.unique(cycles).size != cycles.size:
        raise ValueError('trigger schedule and cycle indices must be strictly ordered and unique')
    if exposure.size == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    right = np.searchsorted(scheduled, exposure)
    left = np.clip(right - 1, 0, scheduled.size - 1)
    right = np.clip(right, 0, scheduled.size - 1)
    use_left = np.abs(exposure - scheduled[left]) <= np.abs(exposure - scheduled[right])
    selected = np.where(use_left, left, right)
    return exposure - scheduled[selected], cycles[selected]


def recommend_action_phase(*, anchor_first_ns: int, trigger_origin_ns: int,
                           configured_phase_ns: int, optimal_anchor_phase_ns: int,
                           trigger_fps: float) -> ActionPhaseAdjustment:
    """Translate an anchor-referenced optimum into the worker's origin phase.

    The recommendation shifts the current scheduled grid by the shortest signed
    modulo-period delta.  A future capture is comparable only if its origin and
    camera-start relationship remain equivalent; the caller must state this
    limitation and validate with a new recording.
    """
    if not math.isfinite(trigger_fps) or not 0 < trigger_fps <= 1_000_000_000:
        raise ValueError('trigger_fps must be positive')
    period_ns = 1_000_000_000 / trigger_fps
    period_ticks = int(round(period_ns))
    if not 0 <= configured_phase_ns < period_ns:
        raise ValueError('configured phase must be within one trigger period')
    if not 0 <= optimal_anchor_phase_ns < period_ns:
        raise ValueError('optimal phase must be within one trigger period')
    relative = int(trigger_origin_ns) + int(configured_phase_ns) - int(anchor_first_ns)
    current = int(round(relative % period_ns)) % period_ticks
    optimal = int(optimal_anchor_phase_ns) % period_ticks
    delta = int(round((optimal - current + period_ns / 2) % period_ns - period_ns / 2))
    recommended = (int(configured_phase_ns) + delta) % period_ticks
    return ActionPhaseAdjustment(current, optimal, delta, recommended)
