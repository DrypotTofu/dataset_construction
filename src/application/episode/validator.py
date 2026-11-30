"""Episode IR validation (execution plan P4-07 / section 12.3)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from domain.constants import ACTION_DIM, ARMS
from domain.episode_ir import EpisodeIR


@dataclass
class EpisodeValidation:
    ok: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, float | int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {'ok': self.ok, 'problems': self.problems,
                'warnings': self.warnings, 'metrics': self.metrics}


def validate_episode(ir: EpisodeIR, *,
                     require_frames: bool = True) -> EpisodeValidation:
    problems: list[str] = []
    warnings: list[str] = []
    if ir.n_samples <= 0:
        return EpisodeValidation(False, ['episode has no samples'])
    if not ir.instruction.strip():
        problems.append('empty instruction')
    if not ir.task_id:
        problems.append('missing task_id')
    if not ir.reference_timeline_id:
        problems.append('missing reference_timeline_id')

    state_dim = len(ir.state_spec.names) if ir.state_spec else 0
    action_dim = len(ir.action_spec.names) if ir.action_spec else 0
    if state_dim != 8 * len(ARMS):
        problems.append(f'state dimension {state_dim} != {8 * len(ARMS)}')
    if action_dim != ACTION_DIM:
        problems.append(f'action dimension {action_dim} != {ACTION_DIM}')
    if state_dim != 8 * len(ARMS) or action_dim != ACTION_DIM:
        return EpisodeValidation(False, problems)

    timestamps = [s.timeline_timestamp_ns for s in ir.samples]
    if any(b <= a for a, b in zip(timestamps, timestamps[1:])):
        problems.append('sample timestamps are not strictly increasing')

    finite_issues: list[str] = []
    invalid = 0
    bad_quat = 0
    bad_jaw = 0
    for sample in ir.samples:
        state = np.asarray(sample.state, dtype=np.float64)
        action = np.asarray(sample.action, dtype=np.float64)
        if state.size != state_dim:
            problems.append(f'sample {sample.index}: state size {state.size}')
            break
        if action.size != action_dim:
            problems.append(f'sample {sample.index}: action size {action.size}')
            break
        if not np.all(np.isfinite(state)) or not np.all(np.isfinite(action)):
            finite_issues.append(str(sample.index))
        if not sample.valid:
            invalid += 1
        for a in range(len(ARMS)):
            offset = a * 8
            quat = state[offset + 3:offset + 7]
            norm = float(np.linalg.norm(quat))
            if abs(norm - 1.0) > 1e-3:
                bad_quat += 1
            jaw = action[a * 10 + 9]
            if not -1e-6 <= jaw <= 1.0 + 1e-6:
                bad_jaw += 1
    if finite_issues:
        problems.append(
            f'NaN/Inf in {len(finite_issues)} sample(s): '
            f'{finite_issues[:5]}')
    if bad_quat:
        problems.append(f'{bad_quat} non-unit quaternion(s) in state')
    if bad_jaw:
        problems.append(f'{bad_jaw} jaw value(s) outside [0, 1]')

    if ir.spec.on_invalid == 'reject' and invalid:
        problems.append(
            f'{invalid} invalid sample(s) despite on_invalid=reject')

    camera_streams = list(ir.spec.camera_streams)
    if require_frames and camera_streams:
        missing = 0
        for sample in ir.samples:
            missing += sum(1 for sid in camera_streams
                           if sid not in sample.frames)
        if missing:
            warnings.append(
                f'{missing} missing camera frame reference(s) across '
                f'{len(camera_streams)} stream(s)')

    durations = (timestamps[-1] - timestamps[0]) if len(timestamps) > 1 else 0
    metrics = {
        'n_samples': ir.n_samples,
        'invalid_samples': invalid,
        'duration_ns': durations,
        'active_ratio': sum(any(s.active_mask) for s in ir.samples) / ir.n_samples,
        'state_dim': state_dim,
        'action_dim': action_dim,
    }
    if durations:
        fps = (ir.n_samples - 1) / (durations / 1e9)
        metrics['fps'] = fps
        if abs(fps - ir.spec.fps) > 1.0:
            warnings.append(
                f'effective fps {fps:.2f} differs from spec {ir.spec.fps}')
    if math.isclose(ir.spec.fps, 0.0):  # pragma: no cover - validated in spec
        problems.append('fps is zero')
    return EpisodeValidation(ok=not problems, problems=problems,
                             warnings=warnings, metrics=metrics)
