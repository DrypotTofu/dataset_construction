"""Analyze recorded gripper signals across a data root."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from application.analysis.analyze_gripper import aggregate, analyze_session, direction_conclusion
from infrastructure.persistence.analysis_inputs import load_gripper_arms
from infrastructure.runtime_paths import default_sessions_dir


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions-dir', type=Path, default=default_sessions_dir())
    parser.add_argument('--out', type=Path, default=None,
                        help='Write JSON summary to this path')
    args = parser.parse_args()

    sessions: dict[str, dict] = {}
    for sdir in sorted(args.sessions_dir.iterdir()):
        if not sdir.is_dir():
            continue
        try:
            result = analyze_session(load_gripper_arms(sdir))
        except Exception as exc:
            print(f'{sdir.name}: skipped ({exc})')
            continue
        if any(v for v in result.values()):
            sessions[sdir.name] = result

    agg = aggregate(sessions)
    conclusion = direction_conclusion(sessions)

    # Compact per-arm summary across all data.
    print('=== gripper_angle global stats per arm (all sessions) ===')
    for arm_key, info in agg.items():
        if info.get('sessions_with_data', 0) == 0:
            print(f'{arm_key}: no data')
            continue
        print(f"{arm_key}: sessions={info['sessions_with_data']} n={info['n_total']} "
              f"global min={info['global_min']:.3f} max={info['global_max']:.3f}")

    print('\n=== per-session working range (arms with span > 2.0) ===')
    for sname, arms in sessions.items():
        for arm_key, entry in arms.items():
            ga = entry.get('gripper_angle')
            if ga and (ga['max'] - ga['min']) > 2.0:
                print(f"  {sname} {arm_key}: min={ga['min']:.3f} max={ga['max']:.3f} "
                      f"p5={ga['p5']:.3f} p95={ga['p95']:.3f}")

    print('\n=== direction conclusion ===')
    print(json.dumps(conclusion, ensure_ascii=False, indent=2))

    out = {
        'generated_by': 'application.analysis.analyze_gripper (T1)',
        'per_arm_global': agg,
        'direction': conclusion,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'\nJSON summary written to {args.out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
