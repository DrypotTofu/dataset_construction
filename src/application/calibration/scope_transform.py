"""Base->scope rigid transform via Kabsch/Umeyama registration (T16).

The PLC publishes the end-effector position of every arm in two frames:
    position_*       (arm/base frame)
    scope_position_* (scope frame, endoscope fixed)
With the endoscope fixed, the two point sets differ by a constant rigid
transform (R_bs, t_bs). This module solves it from paired samples by
least-squares (Kabsch) and reports the residual RMS.

Requires session data where arms moved. Use `cross_validate` with at least
two sessions to compare consistency (rot < 1 deg, trans < 5 mm, per T16).
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from domain.kinematics.transform import kabsch



def paired_points_from_session(session_dir: Path) -> tuple[np.ndarray, np.ndarray] | None:
    """Collect (base_pos, scope_pos) pairs from a session's arm CSVs.

    Returns (A, B) arrays of shape (N, 3) for all arms with both columns, or
    None if no usable pairs.
    """
    pairs_a: list[np.ndarray] = []
    pairs_b: list[np.ndarray] = []
    rp = Path(session_dir) / 'robot_pose'
    csvs = sorted(rp.glob('robot_pose_arm*/twincat_poses.csv')) if rp.exists() else []
    for csv in csvs:
        try:
            df = pd.read_csv(csv)
        except (OSError, UnicodeError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
            raise ValueError(f'cannot read paired positions from {csv}: {exc}') from exc
        if not {'position_x', 'position_y', 'position_z', 'scope_position_x',
                'scope_position_y', 'scope_position_z'}.issubset(df.columns):
            continue
        # Subsample to avoid redundancy (every 30th row ~ 1 Hz at 30 Hz rec).
        sub = df.iloc[::30]
        a = sub[['position_x', 'position_y', 'position_z']].values.astype(np.float64)
        b = sub[['scope_position_x', 'scope_position_y', 'scope_position_z']].values.astype(np.float64)
        mask = np.all(np.isfinite(a), axis=1) & np.all(np.isfinite(b), axis=1)
        if mask.sum() > 0:
            pairs_a.append(a[mask])
            pairs_b.append(b[mask])
    if not pairs_a:
        return None
    return np.vstack(pairs_a), np.vstack(pairs_b)


def solve_from_session(session_dir: Path) -> dict:
    """Solve R_bs/t_bs from one session and report residuals."""
    try:
        pts = paired_points_from_session(session_dir)
        if pts is None:
            return {'error': 'no usable paired positions in session'}
        A, B = pts
        R, t, rms = kabsch(A, B)
    except (ValueError, np.linalg.LinAlgError) as exc:
        return {'error': str(exc)}
    rot_deg = float(np.degrees(np.arccos(np.clip((np.trace(R) - 1) / 2, -1, 1))))
    return {
        'n_pairs': int(len(A)),
        'R_bs': R.tolist(),
        't_bs_mm': t.tolist(),
        'rms_mm': float(rms),
        'rot_deg': rot_deg,
    }


def cross_validate(sessions: list[Path]) -> dict:
    """Solve per session and compare consistency (T16 acceptance)."""
    sols = []
    errors = []
    thresholds = {'rot_diff_deg': 1.0, 'trans_diff_mm': 5.0}
    for s in sessions:
        sol = solve_from_session(s)
        if 'error' in sol:
            errors.append({'session': str(s), 'error': sol['error']})
            continue
        sol['session'] = str(s)
        sols.append(sol)
    if len(sols) < 2:
        return {'error': f'need >=2 usable sessions, got {len(sols)}', 'solutions': sols,
                'pairwise': [], 'session_errors': errors, 'thresholds': thresholds, 'passed': False}
    # Pairwise differences of R (axis-angle) and t.
    diffs = []
    for i in range(len(sols)):
        for j in range(i + 1, len(sols)):
            Ri = np.array(sols[i]['R_bs'])
            Rj = np.array(sols[j]['R_bs'])
            rel = Rj @ Ri.T
            rot_deg = float(np.degrees(np.arccos(np.clip((np.trace(rel) - 1) / 2, -1, 1))))
            ti = np.array(sols[i]['t_bs_mm'])
            tj = np.array(sols[j]['t_bs_mm'])
            trans_mm = float(np.linalg.norm(tj - ti))
            diffs.append({'pair': (i, j), 'rot_diff_deg': rot_deg, 'trans_diff_mm': trans_mm,
                          'passed': rot_deg < thresholds['rot_diff_deg']
                          and trans_mm < thresholds['trans_diff_mm']})
    return {'solutions': sols, 'pairwise': diffs, 'session_errors': errors,
            'thresholds': thresholds, 'passed': not errors and all(diff['passed'] for diff in diffs)}


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='T16 Kabsch base->scope transform')
    parser.add_argument('--session', nargs='+', type=Path, required=True,
                        help='One or more session dirs for cross-validation')
    args = parser.parse_args()
    if len(args.session) == 1:
        print(json.dumps(solve_from_session(args.session[0]), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(cross_validate(args.session), ensure_ascii=False, indent=2))
