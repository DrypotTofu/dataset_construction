"""Episode IR validation (execution plan P4-07 / section 12.3)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from domain.constants import ACTION_DIM, ARMS
from domain.diagnostics import make_diagnostic
from domain.episode_ir import EpisodeIR


@dataclass
class EpisodeValidation:
    ok: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, float | int] = field(default_factory=dict)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {'ok': self.ok, 'problems': self.problems,
                'warnings': self.warnings, 'metrics': self.metrics,
                'diagnostics': self.diagnostics}


def validate_episode(ir: EpisodeIR, *,
                     require_frames: bool = True) -> EpisodeValidation:
    result = EpisodeValidation(True)

    def emit(code, legacy_message, **fields):
        entry = make_diagnostic(code, **fields)
        result.diagnostics.append(entry)
        if entry['status'] == 'fail':
            result.ok = False
            result.problems.append(legacy_message)
        else:
            result.warnings.append(legacy_message)

    if ir.n_samples <= 0:
        emit('empty_episode', 'episode has no samples')
        return result
    if not ir.instruction.strip():
        emit('language_mismatch', 'empty instruction', message='Episode 缺少指令文本。')
    if not ir.task_id:
        emit('episode_build_failed', 'missing task_id', message='Episode 缺少任务标识。')
    if not ir.reference_timeline_id:
        emit('source_mismatch', 'missing reference_timeline_id', message='Episode 缺少参考时间轴标识。')

    state_dim = len(ir.state_spec.names) if ir.state_spec else 0
    action_dim = len(ir.action_spec.names) if ir.action_spec else 0
    if state_dim != 8 * len(ARMS):
        emit('array_shapes', f'state dimension {state_dim} != {8 * len(ARMS)}',
             stream='robot.state', actual=state_dim, threshold=8 * len(ARMS),
             actual_text=f'{state_dim} 维', threshold_text=f'{8 * len(ARMS)} 维')
    if action_dim != ACTION_DIM:
        emit('array_shapes', f'action dimension {action_dim} != {ACTION_DIM}',
             stream='robot.action', actual=action_dim, threshold=ACTION_DIM,
             actual_text=f'{action_dim} 维', threshold_text=f'{ACTION_DIM} 维')
    if state_dim != 8 * len(ARMS) or action_dim != ACTION_DIM:
        return result

    timestamps = [s.timeline_timestamp_ns for s in ir.samples]
    if any(b <= a for a, b in zip(timestamps, timestamps[1:])):
        emit('non_monotonic', 'sample timestamps are not strictly increasing')

    finite_issues = []
    invalid = 0
    bad_quat = 0
    bad_jaw = 0
    for sample in ir.samples:
        state = np.asarray(sample.state, dtype=np.float64)
        action = np.asarray(sample.action, dtype=np.float64)
        for name, array, dimension in (('state', state, state_dim), ('action', action, action_dim)):
            if array.shape != (dimension,):
                emit('array_shapes', f'sample {sample.index}: {name} size {array.size}',
                     stream=f'robot.{name}', start_ns=sample.timeline_timestamp_ns,
                     actual=list(array.shape), threshold=[dimension],
                     actual_text='×'.join(map(str, array.shape)) or '标量',
                     threshold_text=f'{dimension} 维')
        if state.shape != (state_dim,) or action.shape != (action_dim,):
            break
        if not np.all(np.isfinite(state)) or not np.all(np.isfinite(action)):
            finite_issues.append(sample)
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
        times = [sample.timeline_timestamp_ns for sample in finite_issues]
        emit('non_finite',
            f'NaN/Inf in {len(finite_issues)} sample(s): '
            f'{[str(sample.index) for sample in finite_issues[:5]]}',
            stream='robot.state', count=len(times), start_ns=min(times), end_ns=max(times),
            samples=({'start_ns': timestamp} for timestamp in times),
            actual_text=f'{len(times)} 个样本', threshold_text='0 个样本')
    if bad_quat:
        emit('invalid_quaternion', f'{bad_quat} non-unit quaternion(s) in state',
             stream='robot.state', count=bad_quat, actual_text=f'{bad_quat} 个四元数',
             threshold_text='模长 1 ± 0.001')
    if bad_jaw:
        emit('invalid_jaw', f'{bad_jaw} jaw value(s) outside [0, 1]',
             stream='robot.action', count=bad_jaw, actual_text=f'{bad_jaw} 个越界值',
             threshold_text='0 至 1')

    if ir.spec.on_invalid == 'reject' and invalid:
        emit('invalid_samples_present', f'{invalid} invalid sample(s) despite on_invalid=reject',
             stream='robot.state', count=invalid, actual_text=f'{invalid} 个样本', threshold_text='0 个样本')

    camera_streams = list(ir.spec.camera_streams)
    if require_frames and camera_streams:
        missing = 0
        for sample in ir.samples:
            missing += sum(1 for sid in camera_streams
                           if sid not in sample.frames)
        if missing:
            emit('missing_frame_ref',
                f'{missing} missing camera frame reference(s) across '
                f'{len(camera_streams)} stream(s)', count=missing,
                actual_text=f'{missing} 个缺失引用', threshold_text='0 个缺失引用')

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
            emit('fps_mismatch', f'effective fps {fps:.2f} differs from spec {ir.spec.fps}',
                 actual=fps, threshold=ir.spec.fps, actual_text=f'{fps:.2f} 帧/秒',
                 threshold_text=f'{ir.spec.fps:g} ± 1 帧/秒')
    if math.isclose(ir.spec.fps, 0.0):  # pragma: no cover - validated in spec
        emit('episode_build_failed', 'fps is zero', message='Episode 的目标帧率为零。')
    result.metrics = metrics
    return result
