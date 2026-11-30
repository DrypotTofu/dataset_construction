"""Rigid coordinate transforms for kinematic point sets."""
from __future__ import annotations

import numpy as np


def kabsch(A: np.ndarray, B: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """Least-squares rigid transform mapping A -> B:  B ~= R @ A + t.

    A, B: (N, 3) paired point sets. Returns (R, t, rms_mm).
    """
    A = np.asarray(A, dtype=np.float64)
    B = np.asarray(B, dtype=np.float64)
    if not (A.shape == B.shape and A.ndim == 2 and A.shape[1] == 3):
        raise ValueError(
            f'A and B must be (N, 3) point sets with matching shapes, '
            f'got A.shape={A.shape}, B.shape={B.shape}'
        )
    if len(A) < 3:
        raise ValueError('at least three paired positions are required')
    if not np.isfinite(A).all() or not np.isfinite(B).all():
        raise ValueError('paired positions must be finite')
    cA = A.mean(axis=0)
    cB = B.mean(axis=0)
    H = (A - cA).T @ (B - cB)
    U, singular_values, Vt = np.linalg.svd(H)
    # Planar data constrains a rotation as long as two directions are independent.
    if singular_values[1] <= singular_values[0] * np.finfo(H.dtype).eps * len(A):
        raise ValueError('paired positions do not constrain the rotation')
    d = -1.0 if np.linalg.det(Vt.T @ U.T) < 0 else 1.0
    D = np.diag([1.0, 1.0, d])
    R = Vt.T @ D @ U.T
    t = cB - R @ cA
    resid = B - (A @ R.T + t)
    rms = float(np.sqrt((resid ** 2).sum(axis=1).mean()))
    return R, t, rms
