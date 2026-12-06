"""Required robot signals shared by alignment and Episode construction."""
from __future__ import annotations

import math
from typing import Any, Iterable

from domain.constants import ARMS
from domain.instruments import instrument_label

POSITION_COLUMNS = ('position_x', 'position_y', 'position_z')
SCOPE_POSITION_COLUMNS = ('scope_position_x', 'scope_position_y', 'scope_position_z')
ORIENTATION_COLUMNS = ('orientation_w', 'orientation_x', 'orientation_y',
                       'orientation_z')
REQUIRED_SIGNALS = (*POSITION_COLUMNS, *SCOPE_POSITION_COLUMNS,
                    *ORIENTATION_COLUMNS, 'gripper_angle')


def robot_row_arms(row, previous=None) -> dict[str, dict[str, Any]]:
    """Project grid measurements into a JSON-safe robot state for review."""
    def value(record, key, *, digits=4):
        try:
            number = float(record.get(key))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return number if digits is None else round(number, digits)

    arms = {}
    for arm in ARMS:
        prefix = f'arm{arm}_'
        scope = [value(row, prefix + name) for name in SCOPE_POSITION_COLUMNS]
        instrument = value(row, prefix + 'instrument_type')
        displacement = None
        if previous is not None:
            previous_scope = [value(previous, prefix + name, digits=None) for name in SCOPE_POSITION_COLUMNS]
            if all(component is not None for component in (*scope, *previous_scope)):
                displacement = round(math.dist(scope, previous_scope), 4)
        source_ns = str(row.get(prefix + 'source_timestamp_ns', ''))
        arms[f'arm{arm}'] = {
            'position_mm': [value(row, prefix + name) for name in POSITION_COLUMNS],
            'scope_position_mm': scope,
            'orientation_wxyz': [value(row, prefix + name) for name in ORIENTATION_COLUMNS],
            'gripper_angle': value(row, prefix + 'gripper_angle'),
            'instrument_type': instrument,
            'instrument': instrument_label(instrument) if instrument is not None else None,
            'energy_instrument_status': value(row, prefix + 'energy_instrument_status'),
            'dpos_mm': displacement,
            'source_timestamp_ns': source_ns if source_ns.lstrip('-').isdigit() else None,
            'joint_angles_deg': {key[len(prefix):]: value(row, key)
                                 for key in row.keys()
                                 if key.startswith(prefix + 'joint_') and key[len(prefix) + 6:].isdigit()},
        }
    return arms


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
