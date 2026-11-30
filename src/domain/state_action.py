"""State/action derivation from the robot reference grid.

Action per arm (10 dims)::

    delta_pos    3   scope-frame position delta to the next grid sample
    delta_rot_6d 6   first two columns of R(q_t)^T @ R(q_{t+1}) (local frame,
                     PM decision 2026-08-23)
    jaw          1   gripper_angle normalised to [0, 1]

State per arm (8 dims): base-frame position (3) + orientation quaternion wxyz
(4) + gripper angle (1), 32 dims for four arms.  Everything is pure numpy; no
scipy dependency.
"""
from __future__ import annotations

import math
from typing import Any, Iterable

import numpy as np

from domain.constants import (
    ARMS,
    ACTION_DIM,
    ACTION_DIM_PER_ARM,
    JAW_HI,
    JAW_LO,
    MASK_POS_MM,
    MASK_ROT_DEG,
)

STATE_NAMES: tuple[str, ...] = tuple(
    f'arm{a}_{c}' for a in ARMS
    for c in ('pos_x', 'pos_y', 'pos_z', 'qw', 'qx', 'qy', 'qz', 'gripper'))
ACTION_NAMES: tuple[str, ...] = tuple(
    name for a in ARMS
    for name in ([f'arm{a}_delta_pos_{c}' for c in ('x', 'y', 'z')]
                 + [f'arm{a}_delta_rot_6d_{k}' for k in range(6)]
                 + [f'arm{a}_jaw']))
class StateActionError(ValueError):
    """A row lacks a required signal or carries NaN/Inf."""


def _value(row: dict[str, Any], column: str, *, required: bool = True) -> float:
    raw = row.get(column)
    if raw is None or raw == '':
        if required:
            raise StateActionError(f'missing column {column!r}')
        return 0.0
    value = float(raw)
    if not math.isfinite(value):
        raise StateActionError(f'{column}={value!r} is not finite')
    return value


def quat_wxyz_to_matrix(q: Iterable[float]) -> np.ndarray:
    w, x, y, z = (float(v) for v in q)
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm == 0.0:
        raise StateActionError('zero quaternion')
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ], dtype=np.float64)


def relative_rot_6d(q0_wxyz: Iterable[float],
                    q1_wxyz: Iterable[float]) -> np.ndarray:
    rel = quat_wxyz_to_matrix(q0_wxyz).T @ quat_wxyz_to_matrix(q1_wxyz)
    return np.concatenate([rel[:, 0], rel[:, 1]])


def rotation_angle_deg(q0_wxyz: Iterable[float],
                       q1_wxyz: Iterable[float]) -> float:
    rel = quat_wxyz_to_matrix(q0_wxyz).T @ quat_wxyz_to_matrix(q1_wxyz)
    cos_theta = float(np.clip((np.trace(rel) - 1.0) / 2.0, -1.0, 1.0))
    return float(np.degrees(np.arccos(cos_theta)))


def jaw_normalised(angle: float) -> float:
    value = (float(angle) - JAW_LO) / (JAW_HI - JAW_LO)
    return float(np.clip(value, 0.0, 1.0))


def row_state(row: dict[str, Any]) -> tuple[float, ...]:
    values: list[float] = []
    for arm in ARMS:
        prefix = f'arm{arm}_'
        for axis in ('x', 'y', 'z'):
            values.append(_value(row, prefix + f'position_{axis}'))
        for comp in ('w', 'x', 'y', 'z'):
            values.append(_value(row, prefix + f'orientation_{comp}'))
        values.append(_value(row, prefix + 'gripper_angle'))
    return tuple(values)


def _scope_position(row: dict[str, Any], arm: int) -> tuple[float, float, float]:
    prefix = f'arm{arm}_scope_position_'
    return (_value(row, prefix + 'x'), _value(row, prefix + 'y'),
            _value(row, prefix + 'z'))


def row_action(row: dict[str, Any], next_row: dict[str, Any]) -> tuple[float, ...]:
    values: list[float] = []
    for arm in ARMS:
        prefix = f'arm{arm}_'
        p0 = _scope_position(row, arm)
        p1 = _scope_position(next_row, arm)
        values.extend(p1[i] - p0[i] for i in range(3))
        q0 = [_value(row, prefix + f'orientation_{c}') for c in ('w', 'x', 'y', 'z')]
        q1 = [_value(next_row, prefix + f'orientation_{c}')
              for c in ('w', 'x', 'y', 'z')]
        values.extend(float(v) for v in relative_rot_6d(q0, q1))
        values.append(jaw_normalised(_value(row, prefix + 'gripper_angle')))
    return tuple(values)


def _rot6d_angle_deg(rot6: np.ndarray) -> float:
    """Rotation angle encoded by the first two columns of a rotation matrix."""
    g1 = np.asarray(rot6[:3], dtype=np.float64)
    g2 = np.asarray(rot6[3:], dtype=np.float64)
    n1 = float(np.linalg.norm(g1))
    if n1 < 1e-9:
        return 0.0
    b1 = g1 / n1
    orthogonal = g2 - float(np.dot(b1, g2)) * b1
    n2 = float(np.linalg.norm(orthogonal))
    if n2 < 1e-9:
        return 0.0
    b2 = orthogonal / n2
    b3 = np.cross(b1, b2)
    rotation = np.column_stack([b1, b2, b3])
    cosine = float(np.clip((np.trace(rotation) - 1.0) / 2.0, -1.0, 1.0))
    return float(np.degrees(np.arccos(cosine)))


def active_mask(chunk: Iterable[Iterable[float]]) -> tuple[bool, ...]:
    """Per-arm activity over an action chunk (heuristic, documented)."""
    steps = list(chunk)
    if not steps:
        return tuple(False for _ in ARMS)
    mask: list[bool] = []
    for a, arm in enumerate(ARMS):
        offset = a * ACTION_DIM_PER_ARM
        active = False
        for step in steps:
            dp = float(np.linalg.norm(np.asarray(step[offset:offset + 3],
                                                 dtype=np.float64)))
            if dp > MASK_POS_MM:
                active = True
                break
            rot6 = np.asarray(step[offset + 3:offset + 9], dtype=np.float64)
            if _rot6d_angle_deg(rot6) > MASK_ROT_DEG:
                active = True
                break
        mask.append(active)
    return tuple(mask)
