"""Required robot signals shared by alignment and Episode construction."""
from __future__ import annotations

import math
from typing import Any, Iterable

POSITION_COLUMNS = ('position_x', 'position_y', 'position_z')
SCOPE_POSITION_COLUMNS = ('scope_position_x', 'scope_position_y', 'scope_position_z')
ORIENTATION_COLUMNS = ('orientation_w', 'orientation_x', 'orientation_y',
                       'orientation_z')
REQUIRED_SIGNALS = (*POSITION_COLUMNS, *SCOPE_POSITION_COLUMNS,
                    *ORIENTATION_COLUMNS, 'gripper_angle')


def valid_quaternion(values: Iterable[float]) -> bool:
    norm = math.hypot(*values)
    return math.isfinite(norm) and norm > 0


def robot_signal_errors(values: dict[str, Any], *, prefix: str = '',
                        additional: Iterable[str] = ()) -> list[str]:
    """Return the exact missing, non-finite or invalid signal names."""
    errors = []
    numbers = {}
    for name in dict.fromkeys((*REQUIRED_SIGNALS, *additional)):
        key = prefix + name
        try:
            value = float(values.get(key))
        except (TypeError, ValueError):
            errors.append(key)
            continue
        if math.isfinite(value):
            numbers[name] = value
        else:
            errors.append(key)
    if all(name in numbers for name in ORIENTATION_COLUMNS) and not valid_quaternion(
            numbers[name] for name in ORIENTATION_COLUMNS):
        errors.extend(prefix + name for name in ORIENTATION_COLUMNS)
    return errors
