"""Camera-anchored alignment with pose interpolation.

Unlike `unify_alignment.py` (robot-anchored nearest-frame), this tool anchors on
the frames of a chosen camera (default ``camera_arm_2``, 30 fps) so every output
row describes the camera observations and interpolated robot poses at the same
reference timestamp.

Pipeline for each anchor frame with PLC-axis time ``t``:
  1. Map camera PC timestamps to the PLC time axis via a linear drift model
     fitted from the TwinCAT dual timestamps (``timestamp_ns`` vs
     ``timestamp_ns_pc``).
  2. Find the temporally nearest frame from every other camera and record the
     alignment error.
  3. Interpolate every robot arm's pose to ``t``: LERP for positions
     (base ``position_*`` and scope frame ``scope_position_*``) and scalar
     signals, SLERP for orientation quaternions, nearest sample for
     discrete states (instrument type, energy status).

Supports both layouts:
  - multi-arm:  robot_pose/robot_pose_arm<N>/twincat_poses.csv
  - legacy:     robot_pose/twincat_poses.csv (filtered by the ``arm`` column)

Usage:
    python -m infrastructure.persistence.legacy_alignment --session sessions/test_20260803_104724
    python -m infrastructure.persistence.legacy_alignment --session sessions/xxx --anchor camera_arm_2 \
        --cameras camera_arm_1 camera_arm_3 --include-joints
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd


from infrastructure.persistence.session_layout import (
    camera_metadata_path,
    find_per_arm_robot_pose_csvs,
    legacy_robot_pose_path,
    robot_pose_root,
)
from domain.alignment.clock_fit import LinearClockFit, fit_linear_timestamps
from infrastructure.persistence.atomic_io import atomic_binary_writer

POSE_COLS = ['position_x', 'position_y', 'position_z',
             'scope_position_x', 'scope_position_y', 'scope_position_z']
ORIENT_COLS = ['orientation_w', 'orientation_x', 'orientation_y', 'orientation_z']
# Continuous scalar signals interpolated linearly when present.
LERP_COLS = ['gripper_angle', 'gripper_signal']
# Discrete states taken from the nearest sample when present.
NEAREST_COLS = ['instrument_type', 'energy_instrument_status']


def fit_plc_pc_model(robot_df: pd.DataFrame) -> tuple[LinearClockFit, dict]:
    """Fit timestamp_ns (PLC) = k * timestamp_ns_pc (PC) + b."""
    pc = robot_df['timestamp_ns_pc'].values.astype(np.float64)
    plc = robot_df['timestamp_ns'].values.astype(np.float64)
    fit = fit_linear_timestamps(pc, plc)
    diag = {
        'k': fit.slope,
        'b_ns': fit.intercept,
        'samples': fit.samples,
        'duration_s': (pc[-1] - pc[0]) / 1e9,
        'residual_std_ms': fit.residual_std / 1e6,
        'residual_max_abs_ms': fit.residual_max_abs / 1e6,
        'freq_ppm': (fit.slope - 1.0) * 1e6,
    }
    return fit, diag


def load_robot_arms(session_dir: Path) -> dict[int, pd.DataFrame]:
    """Load per-arm robot pose dataframes, keyed by arm id (1..4)."""
    arms: dict[int, pd.DataFrame] = {}

    # Preferred multi-arm layout.
    for arm_id, path in find_per_arm_robot_pose_csvs(session_dir).items():
        df = pd.read_csv(path)
        df = df.sort_values('timestamp_ns').reset_index(drop=True)
        arms[arm_id] = df
        print(f'robot_pose arm{arm_id}: {len(df)} rows from {path}')

    if arms:
        return arms

    # Legacy single CSV, possibly containing an `arm` column.
    legacy = legacy_robot_pose_path(session_dir)
    if legacy is not None:
        df = pd.read_csv(legacy)
        df = df.sort_values('timestamp_ns').reset_index(drop=True)
        if 'arm' in df.columns:
            for arm_id in sorted(df['arm'].unique()):
                arms[int(arm_id)] = df[df['arm'] == arm_id].reset_index(drop=True)
        else:
            arms[1] = df
        print(f'robot_pose (legacy): {len(df)} rows, arms={sorted(arms)}')
        return arms

    raise FileNotFoundError(f'No robot pose CSV found under {robot_pose_root(session_dir)}')


def unwrap_quaternions(quat: np.ndarray) -> np.ndarray:
    """Flip quaternion signs so consecutive quats take the short SLERP arc."""
    out = quat.copy()
    for i in range(1, len(out)):
        if np.dot(out[i], out[i - 1]) < 0.0:
            out[i] = -out[i]
    return out


def prepare_arm_data(arm_df: pd.DataFrame) -> dict:
    """Precompute per-arm interpolation arrays once (not per anchor frame).

    For a full 10-min session this is O(rows) instead of O(rows x anchor
    frames) — the previous per-frame ``unwrap_quaternions``/``np.interp``
    calls made long sessions take tens of minutes.
    """
    ts = arm_df['timestamp_ns'].values.astype(np.float64)
    data: dict = {'ts': ts}
    data['positions'] = {
        col: arm_df[col].values.astype(np.float64)
        for col in POSE_COLS if col in arm_df.columns
    }
    if all(c in arm_df.columns for c in ORIENT_COLS):
        data['quat'] = unwrap_quaternions(
            arm_df[ORIENT_COLS].values.astype(np.float64))
    data['lerp'] = {
        col: arm_df[col].values.astype(np.float64)
        for col in LERP_COLS if col in arm_df.columns
    }
    data['joints'] = {
        col: arm_df[col].values.astype(np.float64)
        for col in arm_df.columns if col.startswith('joint_')
    }
    data['nearest'] = {
        col: arm_df[col].values
        for col in NEAREST_COLS if col in arm_df.columns
    }
    return data


def slerp(q0: np.ndarray, q1: np.ndarray, t: float) -> np.ndarray:
    """Spherical linear interpolation between two unit quaternions."""
    dot = float(np.dot(q0, q1))
    if dot < 0.0:
        q1 = -q1
        dot = -dot
    dot = np.clip(dot, -1.0, 1.0)
    if dot > 0.9995:
        q = q0 + t * (q1 - q0)
        return q / np.linalg.norm(q)
    theta = np.arccos(dot)
    sin_theta = np.sin(theta)
    return (np.sin((1 - t) * theta) * q0 + np.sin(t * theta) * q1) / sin_theta


def nearest_idx(ts: np.ndarray, t: float) -> int:
    """Index of the sample in sorted ts nearest to t."""
    if not len(ts):
        raise ValueError('cannot match against an empty timestamp series')
    if len(ts) == 1:
        return 0
    idx = int(np.searchsorted(ts, t))
    idx = int(np.clip(idx, 1, len(ts) - 1))
    return idx - 1 if abs(t - ts[idx - 1]) <= abs(t - ts[idx]) else idx


def interp_arm_pose(arm_data: dict, t: float) -> dict | None:
    """Interpolate one arm's pose at PLC time t using precomputed arrays.

    None if outside the arm's timestamp range.
    """
    ts = arm_data['ts']
    if t < ts[0] or t > ts[-1]:
        return None

    idx = int(np.searchsorted(ts, t))
    idx = int(np.clip(idx, 1, len(ts) - 1))
    t0, t1 = ts[idx - 1], ts[idx]
    alpha = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)

    out: dict[str, float] = {}

    for col, vals in arm_data['positions'].items():
        out[col] = float(vals[idx - 1] + alpha * (vals[idx] - vals[idx - 1]))

    quat = arm_data.get('quat')
    if quat is not None:
        q = slerp(quat[idx - 1], quat[idx], alpha)
        for c, v in zip(ORIENT_COLS, q):
            out[c] = float(v)

    for col, vals in arm_data['lerp'].items():
        out[col] = float(vals[idx - 1] + alpha * (vals[idx] - vals[idx - 1]))

    for col, vals in arm_data['joints'].items():
        out[col] = float(vals[idx - 1] + alpha * (vals[idx] - vals[idx - 1]))

    near = nearest_idx(ts, t)
    for col, vals in arm_data['nearest'].items():
        out[col] = vals[near]

    return out


def build_camera_anchor_alignment(
    session_dir: Path,
    anchor: str,
    other_cameras: list[str],
    include_joints: bool,
    progress_cb: Callable[[str, int, int], None] | None = None,
    *, require_other_cameras: bool = True,
) -> tuple[pd.DataFrame, dict]:
    """One output row per anchor-camera frame, with interpolated arm poses.

    ``progress_cb(stage, done, total)`` (optional) reports pipeline progress:
    stages 'robot' / 'drift' / 'cameras' / 'prepare' / 'grid'.
    """
    def _report(stage: str, done: int, total: int) -> None:
        if progress_cb is not None:
            progress_cb(stage, int(done), int(total))

    arms = load_robot_arms(session_dir)
    _report('robot', len(arms), 4)

    # Fit the PLC-PC drift model on the arm with the most samples.
    ref_arm = max(arms, key=lambda a: len(arms[a]))
    clock_fit, diag = fit_plc_pc_model(arms[ref_arm])
    _report('drift', 1, 1)
    print(f'PLC-PC drift model fitted on arm{ref_arm}: k={clock_fit.slope:.12f}, b={clock_fit.intercept:.0f} ns, '
          f'residual std={diag["residual_std_ms"]:.3f} ms, max={diag["residual_max_abs_ms"]:.3f} ms')

    # Load camera metadata; timestamps mapped to the PLC axis.
    cameras: dict[str, dict] = {}
    cam_names = [anchor, *other_cameras]
    for i, name in enumerate(cam_names):
        meta_path = camera_metadata_path(session_dir, name)
        try:
            df = pd.read_csv(meta_path)
        except FileNotFoundError as exc:
            if name == anchor or require_other_cameras:
                raise FileNotFoundError(f'{name}: camera metadata not found: {meta_path}') from exc
            print(f'{name}: metadata.csv not found, skipping optional camera')
            continue
        except pd.errors.EmptyDataError:
            df = pd.DataFrame()
        if df.empty:
            if name == anchor or require_other_cameras:
                raise ValueError(f'{name}: camera metadata contains no frames: {meta_path}')
            print(f'{name}: no metadata rows, skipping optional camera')
            continue
        # Multi-writer workers may interleave metadata rows; sort by timestamp.
        df = df.sort_values('timestamp_ns').reset_index(drop=True)
        pc = df['timestamp_ns'].values.astype(np.float64)
        cameras[name] = {
            'df': df,
            'plc': np.asarray([clock_fit.predict(x) for x in pc], dtype=np.float64),
        }
        _report('cameras', i + 1, len(cam_names))

    # Precompute per-arm interpolation arrays once (O(rows)), not per anchor
    # frame — required for 10-min sessions (18k frames x 190k rows otherwise).
    arm_data = {arm_id: prepare_arm_data(arm_df)
                for arm_id, arm_df in arms.items()}
    _report('prepare', 1, 1)

    anchor_cam = cameras[anchor]
    robot_ts_min = max(arm['timestamp_ns'].min() for arm in arms.values())
    robot_ts_max = min(arm['timestamp_ns'].max() for arm in arms.values())
    total_rows = len(anchor_cam['df'])

    rows = []
    for i, frame_row in anchor_cam['df'].iterrows():
        t_plc = float(anchor_cam['plc'][i])
        out_row = {
            'anchor_frame_idx': int(frame_row['index']),
            'anchor_filename': frame_row['filename'],
            'anchor_timestamp_ns_pc': int(frame_row['timestamp_ns']),
            'anchor_timestamp_ns_plc': int(round(t_plc)),
            'pose_valid': robot_ts_min <= t_plc <= robot_ts_max,
        }

        all_cams_valid = True
        for name in other_cameras:
            if name not in cameras:
                continue
            cam = cameras[name]
            cam_plc = cam['plc']
            in_range = cam_plc[0] <= t_plc <= cam_plc[-1]
            j = nearest_idx(cam_plc, t_plc)
            out_row[f'{name}_frame_idx'] = int(cam['df'].iloc[j]['index'])
            out_row[f'{name}_filename'] = cam['df'].iloc[j]['filename']
            out_row[f'{name}_error_ms'] = abs(cam_plc[j] - t_plc) / 1e6
            out_row[f'{name}_in_range'] = in_range
            all_cams_valid = all_cams_valid and in_range
        out_row['all_cameras_valid'] = all_cams_valid

        for arm_id, data in arm_data.items():
            pose = interp_arm_pose(data, t_plc)
            if pose is None:
                continue
            for col, val in pose.items():
                if not include_joints and col.startswith('joint_'):
                    continue
                out_row[f'arm{arm_id}_{col}'] = val

        rows.append(out_row)
        if progress_cb is not None and (i % 50 == 0 or i == total_rows - 1):
            _report('grid', i + 1, total_rows)

    df = pd.DataFrame(rows)
    stats = {
        'drift': diag,
        'anchor_rows': len(df),
        'pose_valid_rows': int(df['pose_valid'].sum()),
    }
    return df, stats


def write_alignment_tables(rows: pd.DataFrame, path: Path, valid_path: Path) -> pd.DataFrame:
    valid = rows[rows['pose_valid'] & rows['all_cameras_valid']]
    # The canonical table is published last: its existence signals readiness.
    with atomic_binary_writer(path) as table:
        rows.to_csv(table, index=False)
        with atomic_binary_writer(valid_path) as subset:
            valid.to_csv(subset, index=False)
    return valid


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Camera-anchored alignment with pose interpolation'
    )
    parser.add_argument('--session', type=Path, required=True, help='Session directory')
    parser.add_argument('--anchor', type=str, default='camera_arm_2',
                        help='Anchor camera directory name (30 fps reference)')
    parser.add_argument('--cameras', type=str, nargs='*',
                        default=None,
                        help='Other cameras to align to the anchor')
    parser.add_argument('--include-joints', action='store_true',
                        help='Also interpolate joint_1..joint_12 columns')
    parser.add_argument('--out-dir', type=Path, default=None, help='Output directory')
    args = parser.parse_args()

    session_dir = args.session
    from infrastructure.persistence.session_reader import load_session_json

    if load_session_json(session_dir).get('capture_streams'):
        from infrastructure.persistence.alignment_workspace import create_alignment_adjuster

        out = create_alignment_adjuster(session_dir).materialize_auto()
        print(f'Alignment written to {out}')
        return 0
    out_dir = args.out_dir or session_dir / 'camera_anchor_alignment'
    out_dir.mkdir(parents=True, exist_ok=True)

    other_cameras = args.cameras if args.cameras is not None else ['camera_arm_1', 'camera_arm_3']
    df, stats = build_camera_anchor_alignment(
        session_dir, args.anchor, other_cameras, args.include_joints,
        require_other_cameras=args.cameras is not None,
    )

    out_path = out_dir / 'camera_anchor_alignment.csv'
    valid_path = out_dir / 'camera_anchor_alignment_valid.csv'
    valid = write_alignment_tables(df, out_path, valid_path)
    print(f'\nCamera-anchor alignment saved: {out_path}')
    print(f'Anchor frames: {stats["anchor_rows"]}, with interpolated pose: '
          f'{stats["pose_valid_rows"]} ({100 * stats["pose_valid_rows"] / max(stats["anchor_rows"], 1):.1f}%)')
    print(f'Rows with pose + all cameras in range: {len(valid)} '
          f'({100 * len(valid) / max(stats["anchor_rows"], 1):.1f}%)')

    print(f'Valid-only CSV saved: {valid_path}')

    for name in other_cameras:
        col = f'{name}_error_ms'
        if col in valid.columns and not valid.empty:
            err = valid[col].values
            print(f'\n=== {name} nearest-frame error to anchor (valid rows) ===')
            print(f'  Mean: {err.mean():.3f} ms, Std: {err.std():.3f} ms, '
                  f'Max: {err.max():.3f} ms, Median: {np.median(err):.3f} ms, '
                  f'P95: {np.percentile(err, 95):.3f} ms')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
