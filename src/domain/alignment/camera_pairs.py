"""Ordered one-to-one pairing of timestamped camera frames."""
from __future__ import annotations

import numpy as np

from domain.constants import CAMERA_MATCH_GAP_NS


def pair_frame_indices(first: np.ndarray, second: np.ndarray,
                       max_gap_ns: int | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Maximize the number of pairs, then minimize total absolute timing error."""
    if max_gap_ns is None:
        periods = []
        for track in (first, second):
            steps = np.diff(track)
            if np.any(steps > 0):
                periods.append(float(np.median(steps[steps > 0])))
        max_gap_ns = min(CAMERA_MATCH_GAP_NS, int(min(periods, default=CAMERA_MATCH_GAP_NS) / 2))

    # Fenwick tree over second-stream indices. Each entry references a path.
    # Delay updates until all candidates for one first-stream frame are scored.
    tree = [0] * (len(second) + 1)
    paths: list[tuple[int, int, int]] = [(-1, -1, 0)]
    scores = [(0, 0)]
    limits = np.iinfo(np.int64)
    bounds = first
    if first.size and (int(first.min()) - max_gap_ns < limits.min or
                       int(first.max()) + max_gap_ns > limits.max):
        bounds = first.astype(object)
    lows = second.searchsorted(bounds - max_gap_ns).tolist()
    highs = second.searchsorted(bounds + max_gap_ns, side='right').tolist()
    times = second.tolist()
    tree_size = len(tree)
    for i, (stamp, lo, hi) in enumerate(zip(first.tolist(), lows, highs)):
        pending = []
        for j in range(lo, hi):
            previous = 0
            pos = j
            while pos:
                item = tree[pos]
                if scores[item] > scores[previous]:
                    previous = item
                pos -= pos & -pos
            count, negative_error = scores[previous]
            scores.append((count + 1, negative_error - abs(stamp - times[j])))
            paths.append((i, j, previous))
            pending.append((j + 1, len(paths) - 1))
        for pos, item in pending:
            while pos < tree_size:
                if scores[item] > scores[tree[pos]]:
                    tree[pos] = item
                pos += pos & -pos

    result = []
    item = max(range(len(scores)), key=scores.__getitem__)
    while item:
        i, j, item = paths[item]
        result.append((i, j))
    if not result:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    return tuple(np.asarray(indices, dtype=np.int64) for indices in zip(*reversed(result)))


def pair_midpoints(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    # Split shared and differing bits so neither the sum nor the difference
    # overflows when the two timestamps span opposite int64 extremes.
    n = min(len(first), len(second))
    first, second = (np.asarray(a[:n], dtype=np.int64) for a in (first, second))
    return (first & second) + ((first ^ second) >> 1)
