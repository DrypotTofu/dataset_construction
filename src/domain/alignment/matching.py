"""Numerical primitives for alignment (no scipy dependency).

All timestamps are integer nanoseconds, but interpolation works in float64 for
numerical stability and converts back to ns at the boundary.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from typing import Iterable

import numpy as np

from domain.timeline import NS_PER_S


class MatchError(ValueError):
    """Signal cannot be matched according to policy."""


@dataclass
class ClockFit:
    """Affine device-clock -> reference-clock model ``t_ref = a*t_dev + b``.

    The fit is stored origin-relative (``x_origin`` / ``y_origin``) because the
    absolute nanosecond timestamps (~1.7e18) would otherwise lose precision in
    ``a*x + b`` (the original legacy module does the same).
    """

    slope: float
    intercept: float
    samples: int = 0
    residual_std: float = 0.0
    residual_max_abs: float = 0.0
    x_origin: float = 0.0
    y_origin: float = 0.0
    relative_intercept: float = 0.0
    diagnostics: dict[str, float] = field(default_factory=dict)

    def predict(self, t_dev: float | np.ndarray) -> float | np.ndarray:
        x = np.asarray(t_dev)
        if x.dtype.kind in 'iu':
            # subtract the integer origin BEFORE converting to float: a 2023
            # epoch ns value overflows float64's 53-bit mantissa (~256 ns)
            dx = (x - int(self.x_origin)).astype(np.float64)
        else:
            dx = x.astype(np.float64) - float(self.x_origin)
        return self.y_origin + self.relative_intercept + self.slope * dx

    def predict_ns(self, t_dev: int) -> int:
        return int(self.y_origin) + round(
            self.relative_intercept + self.slope * (t_dev - int(self.x_origin)))

    def predict_ns_array(self, t_dev: np.ndarray) -> np.ndarray:
        stamps = np.asarray(t_dev, dtype=np.int64)
        origin = int(self.x_origin)
        delta = stamps - origin
        if np.any((stamps < origin) != (delta < 0)):
            delta = stamps.astype(object) - origin
        rounded = np.rint(self.relative_intercept + self.slope * delta.astype(np.float64))
        origin_y = int(self.y_origin)
        if rounded.size and (not np.isfinite(rounded).all()
                             or np.any(np.abs(rounded) >= 2**63)
                             or int(rounded.min()) + origin_y < -(2**63)
                             or int(rounded.max()) + origin_y >= 2**63):
            return np.asarray([self.predict_ns(int(t)) for t in stamps.flat],
                              dtype=np.int64).reshape(stamps.shape)
        return rounded.astype(np.int64) + origin_y

    def is_identity(self, *, atol: float = 1e-9) -> bool:
        offset = (self.y_origin - self.x_origin) + self.relative_intercept
        return abs(self.slope - 1.0) <= atol and abs(offset) <= 1.0


def identity_fit(samples: int = 0) -> ClockFit:
    return ClockFit(slope=1.0, intercept=0.0, samples=samples)


def fit_linear_clock(device_ns: np.ndarray, reference_ns: np.ndarray) -> ClockFit:
    """Least-squares affine fit with residual diagnostics (stable origin-relative)."""
    x = np.asarray(device_ns)
    y = np.asarray(reference_ns)
    if x.size < 2 or x.size != y.size:
        raise MatchError(f'need >= 2 paired samples, got {x.size}')
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(y))):
        raise MatchError('clock fit inputs contain NaN/Inf')
    x0 = x[0].item()
    y0 = y[0].item()
    dx = (x - x[0]).astype(np.float64)
    dy = (y - y[0]).astype(np.float64)
    denominator = float(np.dot(dx, dx))
    if denominator <= 0.0:
        raise MatchError('clock fit inputs have no time span')
    slope = float(np.dot(dx, dy) / denominator)
    relative_intercept = float(np.mean(dy - slope * dx))
    residual = dy - (relative_intercept + slope * dx)
    predicted_offset = relative_intercept
    return ClockFit(
        slope=slope,
        intercept=y0 + relative_intercept - slope * x0,
        samples=int(x.size),
        residual_std=float(np.std(residual)),
        residual_max_abs=float(np.max(np.abs(residual))),
        x_origin=int(x[0]),
        y_origin=y0,
        relative_intercept=relative_intercept,
        diagnostics={
            'residual_std_ms': float(np.std(residual)) / 1e6,
            'residual_max_abs_ms': float(np.max(np.abs(residual))) / 1e6,
            'freq_ppm': float(slope - 1.0) * 1e6,
            'duration_s': float(x[-1] - x[0]) / NS_PER_S,
            'offset_ms': predicted_offset / 1e6,
        },
    )


def nearest_index(timestamps: np.ndarray, t_ns: int) -> tuple[int, int]:
    """Nearest index in a sorted timestamp array; returns (index, error_ns)."""
    ts = np.asarray(timestamps)
    if ts.size == 0:
        raise MatchError('empty timestamp array')
    j = int(np.searchsorted(ts, t_ns, side='left'))
    if j <= 0:
        return 0, int(abs(ts[0].item() - t_ns))
    if j >= ts.size:
        return int(ts.size - 1), int(abs(ts[-1].item() - t_ns))
    left = j - 1
    right = j
    left_error = abs(ts[left].item() - t_ns)
    right_error = abs(ts[right].item() - t_ns)
    if left_error <= right_error:
        return left, int(left_error)
    return right, int(right_error)


def nearest_indices_batch(timestamps, query_ns, max_gap_ns=None):
    """Return nearest positions and coverage/gap masks for a vector of queries."""
    ts, q = np.asarray(timestamps), np.asarray(query_ns)
    if not ts.size:
        return np.zeros(q.shape, dtype=np.intp), np.ones(q.shape, bool), np.zeros(q.shape, bool)
    right = ts.searchsorted(q).clip(0, len(ts) - 1)
    left = (right - 1).clip(0)
    outside = (q < ts[0]) | (q > ts[-1])
    bounded = q.clip(ts[0], ts[-1])
    dl = bounded.astype(np.uint64) - ts[left].astype(np.uint64)
    dr = ts[right].astype(np.uint64) - bounded.astype(np.uint64)
    indices = np.where(dl <= dr, left, right)
    indices = np.where(q > ts[-1], len(ts) - 1, indices)
    gap = np.zeros(q.shape, bool) if max_gap_ns is None else np.minimum(dl, dr) > max_gap_ns
    return indices, outside, gap & ~outside


def joint_nearest_indices(
        timestamps: dict[str, np.ndarray], anchor_id: str, anchor_index: int,
        other_ids: Iterable[str], *, candidate_radius: int = 1,
) -> tuple[dict[str, int], int]:
    """Choose one frame per stream while minimizing the group's time spread.

    The anchor frame is fixed.  Each other stream contributes the nearest frame
    and its immediate neighbours; the exhaustive search is therefore bounded to
    at most ``(2 * candidate_radius + 1) ** len(other_ids)`` combinations.
    Ties are resolved by total absolute distance to the anchor, then by stream
    order and frame index for deterministic output.
    """
    if candidate_radius < 0:
        raise MatchError('candidate_radius must be non-negative')
    others = list(other_ids)
    anchor_ts = np.asarray(timestamps[anchor_id])
    if not 0 <= anchor_index < anchor_ts.size:
        raise MatchError('anchor index out of range')
    t_ns = int(anchor_ts[anchor_index].item())
    candidates: list[list[int]] = []
    for sid in others:
        ts = np.asarray(timestamps[sid])
        nearest, _ = nearest_index(ts, t_ns)
        lo = max(0, nearest - candidate_radius)
        hi = min(ts.size, nearest + candidate_radius + 1)
        candidates.append(list(range(lo, hi)))

    best_key: tuple[int, int, int, tuple[int, ...]] | None = None
    best_indices: tuple[int, ...] = ()
    for indices in product(*candidates):
        times = [t_ns, *(int(np.asarray(timestamps[sid])[j].item())
                         for sid, j in zip(others, indices))]
        spread = max(times) - min(times)
        total_error = sum(abs(t - t_ns) for t in times[1:])
        key = (spread, total_error, max((abs(t - t_ns) for t in times[1:]), default=0),
               tuple(indices))
        if best_key is None or key < best_key:
            best_key, best_indices = key, indices
    selected = {anchor_id: int(anchor_index), **dict(zip(others, best_indices))}
    return selected, int(best_key[0] if best_key is not None else 0)


def bracket(timestamps: np.ndarray, t_ns: int) -> tuple[int, int, float] | None:
    """Return (i0, i1, alpha) for interpolation, or None outside coverage."""
    ts = np.asarray(timestamps)
    if ts.size == 0:
        return None
    if t_ns < ts[0] or t_ns > ts[-1]:
        return None
    j = int(np.searchsorted(ts, t_ns, side='right'))
    if ts[j - 1] == t_ns:
        return j - 1, j - 1, 0.0
    j = max(1, min(j, ts.size - 1))
    t0 = ts[j - 1].item()
    t1 = ts[j].item()
    alpha = 0.0 if t1 == t0 else (t_ns - t0) / (t1 - t0)
    return j - 1, j, alpha


def interp_linear(timestamps: np.ndarray, values: np.ndarray, t_ns: float, *,
                  index: tuple[int, int, float] | None = None) -> float | None:
    br = index or bracket(timestamps, t_ns)
    if br is None:
        return None
    i0, i1, alpha = br
    v0 = float(values[i0])
    v1 = float(values[i1])
    if not (np.isfinite(v0) and np.isfinite(v1)):
        return None
    return v0 + alpha * (v1 - v0)


def slerp(q0: np.ndarray, q1: np.ndarray, alpha: float) -> np.ndarray:
    """Short-arc SLERP between unit quaternions ``[w, x, y, z]``."""
    q0 = np.asarray(q0, dtype=np.float64)
    q1 = np.asarray(q1, dtype=np.float64)
    dot = float(np.dot(q0, q1))
    if dot < 0.0:
        q1 = -q1
        dot = -dot
    dot = float(np.clip(dot, -1.0, 1.0))
    if dot > 0.9995:
        q = q0 + alpha * (q1 - q0)
        norm = np.linalg.norm(q)
        return q / norm if norm else q0
    theta = float(np.arccos(dot))
    sin_theta = float(np.sin(theta))
    if sin_theta == 0.0:
        return q0
    return (np.sin((1.0 - alpha) * theta) * q0
            + np.sin(alpha * theta) * q1) / sin_theta


def unwrap_quaternions(quat: np.ndarray) -> np.ndarray:
    """Flip signs so consecutive quaternions take the short SLERP arc."""
    out = np.asarray(quat, dtype=np.float64).copy()
    for i in range(1, len(out)):
        if np.dot(out[i], out[i - 1]) < 0.0:
            out[i] = -out[i]
    return out


def normalize_quaternion(q: np.ndarray) -> np.ndarray:
    q = np.asarray(q, dtype=np.float64)
    norm = float(np.linalg.norm(q))
    return q / norm if norm else np.array([1.0, 0.0, 0.0, 0.0])


def quat_wxyz_to_matrix(q: np.ndarray) -> np.ndarray:
    """Quaternion ``[w, x, y, z]`` -> 3x3 rotation matrix (own implementation)."""
    w, x, y, z = normalize_quaternion(q)
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ], dtype=np.float64)


def matrix_to_quat_wxyz(matrix: np.ndarray) -> np.ndarray:
    """3x3 rotation matrix -> quaternion ``[w, x, y, z]`` (Shepperd's method)."""
    m = np.asarray(matrix, dtype=np.float64)
    trace = float(np.trace(m))
    if trace > 0.0:
        s = np.sqrt(trace + 1.0) * 2.0
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = np.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2.0
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = np.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2.0
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = np.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2.0
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    return normalize_quaternion(np.array([w, x, y, z]))
