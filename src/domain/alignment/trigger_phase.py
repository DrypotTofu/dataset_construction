"""Camera-only joint matching and shared hardware-trigger phase search.

All inputs must already be mapped onto one host/reference clock.  The phase
search predicts ExposureEnd timestamps from a common periodic exposure-start
trigger; it does not generate triggers or claim that physical synchronization
has been measured.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

import numpy as np

from domain.alignment.matching import joint_nearest_indices, nearest_index

NS_PER_MS = 1_000_000


@dataclass
class CameraMatch:
    spread_ns: np.ndarray
    errors_ns: dict[str, np.ndarray]
    indices: dict[str, np.ndarray]
    camera_valid: np.ndarray


@dataclass
class TriggerPhaseResult:
    phase_ns: int
    objective_mean_ns: float
    objective_p95_ns: float
    errors_ns: dict[str, np.ndarray]
    predicted_timestamps_ns: dict[str, np.ndarray]


def actual_anchor_grid(anchor_timestamps_ns: np.ndarray,
                       other_tracks: Iterable[np.ndarray],
                       target_fps: float) -> np.ndarray:
    """Select unique, measured anchor frames nearest to a target-rate grid."""
    anchor = np.asarray(anchor_timestamps_ns, dtype=np.int64)
    if anchor.size == 0 or not math.isfinite(target_fps) or target_fps <= 0:
        raise ValueError('anchor timestamps and a positive target_fps are required')
    others = [np.asarray(track, dtype=np.int64) for track in other_tracks]
    coverage = [anchor, *others]
    if any(track.ndim != 1 or not track.size for track in coverage):
        raise ValueError('camera tracks must be non-empty timestamp vectors')
    if any(np.any(track[1:] < track[:-1]) for track in coverage):
        raise ValueError('camera tracks must be sorted by timestamp')
    period = 1_000_000_000 / target_fps
    origin = int(anchor[0])
    first = max(int(track[0]) for track in coverage)
    last = min(int(track[-1]) for track in coverage)
    start = math.ceil((first - origin) / period)
    end = math.floor((last - origin) / period)
    if start > end:
        raise ValueError('camera tracks have no shared target-rate grid')
    selected: dict[int, None] = {}
    for k in range(start, end + 1):
        ideal = origin + round(k * period)
        index, _ = nearest_index(anchor, ideal)
        selected.setdefault(index, None)
    return anchor[np.asarray(list(selected), dtype=np.int64)]


def match_camera_group(anchor_timestamps_ns: np.ndarray,
                       other_tracks: dict[str, np.ndarray], *, joint: bool,
                       max_error_ns: int = 18_000_000) -> CameraMatch:
    """Match every fixed anchor frame and audit spread, errors and reuse."""
    anchor = np.asarray(anchor_timestamps_ns, dtype=np.int64)
    other_ids = list(other_tracks)
    anchor_id = '__fixed_anchor__'
    while anchor_id in other_tracks:
        anchor_id += '_'
    arrays = {anchor_id: anchor, **{
        sid: np.asarray(track, dtype=np.int64) for sid, track in other_tracks.items()}}
    spreads = np.empty(anchor.size, dtype=np.int64)
    errors = {sid: np.empty(anchor.size, dtype=np.int64) for sid in other_ids}
    indices = {sid: np.empty(anchor.size, dtype=np.int64) for sid in other_ids}
    valid = np.ones(anchor.size, dtype=bool)
    previous: dict[str, int] = {}
    for i, timestamp in enumerate(anchor):
        if joint:
            selected, spread = joint_nearest_indices(
                arrays, anchor_id, i, other_ids)
        else:
            selected = {sid: nearest_index(arrays[sid], int(timestamp))[0]
                        for sid in other_ids}
            times = [int(timestamp), *(int(arrays[sid][j])
                                      for sid, j in selected.items())]
            spread = max(times) - min(times)
        spreads[i] = spread
        for sid, j in selected.items():
            if sid == anchor_id:
                continue
            indices[sid][i] = j
            errors[sid][i] = abs(int(arrays[sid][j]) - int(timestamp))
            if errors[sid][i] > max_error_ns or previous.get(sid) == j:
                valid[i] = False
        previous = selected
    return CameraMatch(spreads, errors, indices, valid)


def distribution_ms(values_ns: np.ndarray) -> dict[str, float | int]:
    values = np.asarray(values_ns, dtype=np.float64) / NS_PER_MS
    if values.size == 0:
        return {'mean': 0.0, 'median': 0.0, 'p95': 0.0, 'max': 0.0, 'count': 0}
    return {
        'mean': float(np.mean(values)),
        'median': float(np.median(values)),
        'p95': float(np.percentile(values, 95)),
        'max': float(np.max(values)),
        'count': int(values.size),
    }


def match_report(match: CameraMatch) -> dict:
    return {
        'camera_spread_ms': distribution_ms(match.spread_ns),
        'camera_error_ms': {sid: distribution_ms(values)
                            for sid, values in match.errors_ns.items()},
        'camera_valid_fraction': float(np.mean(match.camera_valid))
            if match.camera_valid.size else 0.0,
        'rows': int(match.spread_ns.size),
    }


def _trigger_grid(relative_anchor: np.ndarray, period_ns: float,
                  phase_ns: float) -> np.ndarray:
    first = int(relative_anchor[0])
    last = int(relative_anchor[-1])
    k0 = math.floor((first - phase_ns) / period_ns) - 1
    k1 = math.ceil((last - phase_ns) / period_ns) + 1
    k = np.arange(k0, k1 + 1, dtype=np.float64)
    return np.rint(phase_ns + k * period_ns).astype(np.int64)


def search_shared_trigger_phase(
        anchor_timestamps_ns: np.ndarray,
        exposure_delays_ns: dict[str, int], *, trigger_fps: float = 30.0,
        coarse_step_ns: int = 50_000, fine_step_ns: int = 1_000,
) -> TriggerPhaseResult:
    """Search one common trigger phase against fixed measured anchor frames.

    ``exposure_delays_ns`` maps each wrist stream to its estimated delay from
    exposure-start trigger to the recorded ExposureEnd timestamp.  The primary
    objective is mean absolute wrist-to-anchor error across both cameras; P95
    and phase provide deterministic tie breaking.
    """
    anchor_absolute = np.asarray(anchor_timestamps_ns, dtype=np.int64)
    if anchor_absolute.size < 2 or not exposure_delays_ns:
        raise ValueError('at least two anchor frames and one wrist are required')
    if not all(math.isfinite(value) and value > 0
               for value in (trigger_fps, coarse_step_ns, fine_step_ns)):
        raise ValueError('trigger rate and search steps must be positive and finite')
    if min(exposure_delays_ns.values()) < 0:
        raise ValueError('exposure delays must be non-negative')
    origin = int(anchor_absolute[0])
    anchor = anchor_absolute - origin
    period = 1_000_000_000 / trigger_fps

    def evaluate(phase: float, *, details: bool = False):
        trigger = _trigger_grid(anchor, period, phase)
        predicted = {sid: trigger + int(delay)
                     for sid, delay in exposure_delays_ns.items()}
        errors = {}
        for sid, timestamps in predicted.items():
            nearest = np.searchsorted(timestamps, anchor)
            left = np.clip(nearest - 1, 0, timestamps.size - 1)
            right = np.clip(nearest, 0, timestamps.size - 1)
            use_left = np.abs(timestamps[left] - anchor) <= np.abs(timestamps[right] - anchor)
            chosen = np.where(use_left, left, right)
            errors[sid] = np.abs(timestamps[chosen] - anchor)
        combined = np.concatenate(list(errors.values()))
        mean = float(np.mean(combined))
        p95 = float(np.percentile(combined, 95))
        if details:
            return mean, p95, errors, predicted
        return mean, p95

    best: tuple[float, float, float] | None = None
    for phase in np.arange(0.0, period, coarse_step_ns):
        mean, p95 = evaluate(float(phase))
        key = (mean, p95, float(phase))
        if best is None or key < best:
            best = key
    assert best is not None
    coarse_phase = best[2]
    fine_best = best
    for raw_phase in np.arange(coarse_phase - coarse_step_ns,
                               coarse_phase + coarse_step_ns + fine_step_ns,
                               fine_step_ns):
        phase = float(raw_phase % period)
        mean, p95 = evaluate(phase)
        key = (mean, p95, phase)
        if key < fine_best:
            fine_best = key
    phase = int(round(fine_best[2]))
    mean, p95, errors, predicted = evaluate(phase, details=True)
    return TriggerPhaseResult(
        phase_ns=phase,
        objective_mean_ns=mean,
        objective_p95_ns=p95,
        errors_ns=errors,
        predicted_timestamps_ns={sid: values + origin
                                 for sid, values in predicted.items()},
    )
