"""Fields used by the session metadata form."""
from copy import deepcopy
TASK_TYPES = [
    'needle_touching', 'needle_grasping', 'autonomous_suturing',
    'endoscope_adjust', 'calibration', 'other',
]

DEFAULT_TEMPLATE = {
    'session_name': '',
    'task_instruction': '',        # English task instruction
    'task_type': 'other',
    'subtask_sequence': [],        # optional list of subtasks
    'operator': '',
    'organ_model': '',             # organ/model batch id
    'instruments': {},             # e.g. {"arm_1": "grasper", "arm_3": "needle_driver"}
    'notes': '',
    'camera_calibration': '',      # T7: calibration id, e.g. calib_20260817_203000
}


def new_session_metadata() -> dict:
    return deepcopy(DEFAULT_TEMPLATE)


def metadata_problems(meta: dict) -> list[str]:
    problems = []
    if meta.get('task_type') not in TASK_TYPES:
        problems.append(f'task_type must be one of {TASK_TYPES}')
    for key in ('session_name', 'task_instruction', 'operator', 'organ_model',
                'camera_calibration', 'notes'):
        if not isinstance(meta.get(key), str):
            problems.append(f'{key} must be a string')
    if not isinstance(meta.get('subtask_sequence'), list):
        problems.append('subtask_sequence must be a list')
    if not isinstance(meta.get('instruments'), dict):
        problems.append('instruments must be a dict')
    return problems
