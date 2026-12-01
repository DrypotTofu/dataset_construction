"""Analyze ``gripper_angle`` range/distribution across recorded sessions.

T1 deliverable (AGENT_HANDOFF.md): offline reverse-engineering of the gripper
angle scale and direction from existing TwinCAT CSVs.

What this tool reports per arm:
  - sample count, min / max / mean / std,
  - percentiles p1/p5/p25/p50/p75/p95/p99 (robust working range),
  - ``gripper_signal`` stats (used to infer open/close direction when it
    carries a live signal; currently the PLC emits a constant value),
  - per-session table so arms that actually moved their gripper stand out.

Direction conclusion is printed separately: with a constant ``gripper_signal``
and no commanded open/close ground truth in any session, the open/close sign
cannot be proven offline; a 1-minute live test (open -> close -> open on one
arm while recording) settles it. The tool therefore reports the empirical
range and a provisional convention (larger angle = more open, dVRK-style)
which is relevant when reviewing the jaw signal convention.

Usage:
    python -m interfaces.cli.analyze_gripper [--sessions-dir sessions]
                                            [--out var/gripper_analysis.json]
"""
from __future__ import annotations


import pandas as pd



ANGLE_COL = 'gripper_angle'
SIGNAL_COL = 'gripper_signal'
PERCENTILES = (1.0, 5.0, 25.0, 50.0, 75.0, 95.0, 99.0)


def _stats(s: pd.Series) -> dict | None:
    s = s.replace([float('inf'), float('-inf')], float('nan')).dropna()
    if len(s) == 0:
        return None
    return {
        'n': int(len(s)),
        'min': float(s.min()),
        'max': float(s.max()),
        'mean': float(s.mean()),
        'std': float(s.std()) if len(s) > 1 else None,
        **{f'p{p:g}': float(s.quantile(p / 100)) for p in PERCENTILES},
    }


def analyze_session(arms: dict[int, pd.DataFrame]) -> dict:
    """Per-arm gripper stats for one session."""
    result: dict[str, dict] = {}
    for arm_id, df in arms.items():
        entry: dict = {}
        if ANGLE_COL in df.columns:
            entry['gripper_angle'] = _stats(df[ANGLE_COL])
        if SIGNAL_COL in df.columns:
            sig = df[SIGNAL_COL].dropna()
            entry['gripper_signal'] = {
                'n': int(len(sig)),
                'min': float(sig.min()) if len(sig) else None,
                'max': float(sig.max()) if len(sig) else None,
                'mean': float(sig.mean()) if len(sig) else None,
                'nonzero_frac': float((sig != 0).mean()) if len(sig) else None,
            }
        result[f'arm{arm_id}'] = entry
    return result


def aggregate(sessions: dict[str, dict]) -> dict:
    """Merge per-arm stats across sessions into one table."""
    merged: dict[str, list] = {f'arm{a}': [] for a in range(1, 5)}
    for sname, arms in sessions.items():
        for arm_key, entry in arms.items():
            ga = entry.get('gripper_angle')
            if ga is not None:
                merged.setdefault(arm_key, []).append({'session': sname, **ga})
    agg: dict[str, dict] = {}
    for arm_key, rows in merged.items():
        if not rows:
            agg[arm_key] = {'sessions_with_data': 0, 'n_total': 0,
                            'global_min': None, 'global_max': None, 'sessions': []}
            continue
        df = pd.DataFrame(rows)
        agg[arm_key] = {
            'sessions_with_data': len(df),
            'n_total': int(df['n'].sum()),
            'global_min': float(df['min'].min()),
            'global_max': float(df['max'].max()),
            'sessions': rows,
        }
    return agg


def direction_conclusion(sessions: dict[str, dict]) -> dict:
    """Best-effort open/close direction inference from the recorded data."""
    signals = []
    moving_ranges = []
    for sname, arms in sessions.items():
        for arm_key, entry in arms.items():
            sig = entry.get('gripper_signal')
            if sig and sig.get('n'):
                signals.append((sname, arm_key, sig))
            ga = entry.get('gripper_angle')
            if ga and (ga['max'] - ga['min']) > 2.0:
                moving_ranges.append((sname, arm_key, ga['min'], ga['max']))
    all_zero = all(s[2]['nonzero_frac'] == 0 for s in signals) if signals else None
    if not signals:
        conclusion = 'no gripper_signal samples were recorded'
    elif all_zero:
        conclusion = 'direction undetermined offline: gripper_signal is zero in every session'
    elif all(s[2]['min'] == s[2]['max'] for s in signals):
        conclusion = 'direction undetermined offline: no within-session gripper_signal variation'
    else:
        conclusion = 'gripper_signal varies; compare with annotated motion for direction'
    return {
        'signal_present': bool(signals),
        'signal_all_zero': all_zero,
        'arms_with_motion': [
            {'session': s, 'arm': a, 'min': lo, 'max': hi}
            for s, a, lo, hi in moving_ranges
        ],
        'conclusion': conclusion,
    }
