"""Fields used by the session metadata form."""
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
