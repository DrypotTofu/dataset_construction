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


def _columns(names):
    return tuple(f'arm{arm}_{name}' for arm in ARMS for name in names)


_POSITION = _columns(['scope_position_' + c for c in 'xyz'])
_QUAT = _columns(['orientation_' + c for c in 'wxyz'])
_JAW = _columns(['gripper_angle'])
_STATE = _columns([*('position_' + c for c in 'xyz'),
                   *('orientation_' + c for c in 'wxyz'), 'gripper_angle'])


def _extract(rows, columns, skip):
    result = np.full((len(rows), len(columns)), np.nan)
    for i, row in enumerate(rows):
        if not skip[i]:
            try:
                result[i] = [_value(row, key) for key in columns]
            except (TypeError, ValueError) as exc:
                raise StateActionError(f'row {i}: {exc}') from exc
    return result


def _bad_rows(rows, bad_robot):
    if bad_robot is None:
        return np.zeros(len(rows), dtype=bool)
    mask = np.asarray(bad_robot, dtype=bool)
    if mask.shape != (len(rows),):
        raise ValueError('expected one bad_robot flag per row')
    return mask


def batch_row_states(rows, bad_robot=None):
    """Return base-frame states, with NaNs for masked rows."""
    return _extract(rows, _STATE, _bad_rows(rows, bad_robot))


def batch_row_actions(rows, bad_robot=None):
    """Return actions for adjacent pairs with two valid robot samples."""
    bad = _bad_rows(rows, bad_robot)
    pairs = ~(bad[1:] | bad[:-1])
    actions = np.full((len(pairs), len(ARMS), ACTION_DIM_PER_ARM), np.nan)
    if pairs.any():
        needed = np.zeros(len(rows), dtype=bool)
        needed[:-1] |= pairs
        needed[1:] |= pairs
        pos = _extract(rows, _POSITION, ~needed).reshape(-1, len(ARMS), 3)
        quat = _extract(rows, _QUAT, ~needed).reshape(-1, len(ARMS), 4)
        norms = np.linalg.norm(quat, axis=-1, keepdims=True)
        if np.any(norms == 0):
            raise StateActionError('zero quaternion')
        w, x, y, z = np.moveaxis(quat / norms, -1, 0)
        matrices = np.stack((
            1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w),
            2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w),
            2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y),
        ), axis=-1).reshape(-1, len(ARMS), 3, 3)
        relative = matrices[:-1].swapaxes(-1, -2) @ matrices[1:]
        actions[..., :3] = np.diff(pos, axis=0)
        actions[..., 3:9] = relative[..., :2].swapaxes(-1, -2).reshape(len(pairs), len(ARMS), 6)
        jaws = _extract(rows[:-1], _JAW, ~pairs)
        actions[..., 9] = np.clip((jaws - JAW_LO) / (JAW_HI - JAW_LO), 0, 1)
        actions[~pairs] = np.nan
    return actions.reshape(len(pairs), ACTION_DIM)


def batch_active_masks(actions, chunk_steps=1):
    """Compute activity for every complete overlapping action window."""
    if chunk_steps < 1:
        raise ValueError('chunk_steps must be positive')
    arms = np.asarray(actions, dtype=np.float64).reshape(-1, len(ARMS), ACTION_DIM_PER_ARM)
    first, second = arms[..., 3:6], arms[..., 6:9]
    n1 = np.linalg.norm(first, axis=-1, keepdims=True)
    b1 = first / np.where(n1 < 1e-9, 1, n1)
    orthogonal = second - (b1 * second).sum(axis=-1, keepdims=True) * b1
    n2 = np.linalg.norm(orthogonal, axis=-1, keepdims=True)
    b2 = orthogonal / np.where(n2 < 1e-9, 1, n2)
    trace = b1[..., 0] + b2[..., 1] + np.cross(b1, b2)[..., 2]
    angles = np.degrees(np.arccos(np.clip((trace - 1) / 2, -1, 1)))
    rotating = (n1[..., 0] >= 1e-9) & (n2[..., 0] >= 1e-9) & (angles > MASK_ROT_DEG)
    distances = np.linalg.norm(arms[..., :3], axis=-1)
    active = (distances > MASK_POS_MM) | rotating
    # Scalar dot products and batched reductions can round differently
    # immediately either side of the strict activity thresholds.
    boundary = (np.isclose(distances, MASK_POS_MM, rtol=1e-14, atol=0)
                | np.isclose(angles, MASK_ROT_DEG, rtol=0, atol=1e-10))
    for step, arm in zip(*np.nonzero(boundary)):
        values = arms[step, arm]
        active[step, arm] = (np.linalg.norm(values[:3]) > MASK_POS_MM
                             or _rot6d_angle_deg(values[3:9]) > MASK_ROT_DEG)
    if chunk_steps == 1:
        return active
    if len(active) < chunk_steps:
        return active[:0]
    return np.lib.stride_tricks.sliding_window_view(active, chunk_steps, axis=0).any(axis=-1)
