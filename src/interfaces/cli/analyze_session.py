"""Analyze session timing, alignment and robot trajectories."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from application.analysis.analyze_session import (
    analyze_cameras, analyze_cross_modal, analyze_trajectory, analyze_twincat,
)
from domain.alignment.camera_anchor import AlignmentError
from infrastructure.persistence.atomic_io import atomic_write_text
from infrastructure.persistence.analysis_inputs import load_session_data
from infrastructure.persistence.session_reader import SessionReadError


def main() -> int:
    parser = argparse.ArgumentParser(description='Comprehensive session analysis')
    parser.add_argument('--session', type=Path, required=True, help='Session directory')
    parser.add_argument('--out-dir', type=Path, default=None, help='Output directory')
    parser.add_argument('--skip-plots', action='store_true',
                        help='Compute metrics without generating matplotlib figures')
    args = parser.parse_args()

    session_dir = args.session
    out_dir = args.out_dir or session_dir / 'alignment_analysis'

    try:
        _, robot_df, cameras = load_session_data(session_dir)
    except (SessionReadError, AlignmentError, OSError) as exc:
        print(f'无法分析会话: {exc}')
        return 1

    if robot_df is None or robot_df.empty:
        print('No robot pose data found.')
        return 1

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f'无法创建分析输出目录 {out_dir}: {exc}', file=sys.stderr)
        return 1

    results = {}
    make_plots = not args.skip_plots
    results['twincat'] = analyze_twincat(robot_df, out_dir, make_plots=make_plots)
    results['cameras'] = analyze_cameras(cameras, out_dir, make_plots=make_plots)
    results['cross_modal'] = analyze_cross_modal(
        robot_df, cameras, out_dir, make_plots=make_plots,
    )
    results['trajectory'] = analyze_trajectory(robot_df, out_dir, make_plots=make_plots)

    # Save summary JSON
    summary_path = out_dir / 'analysis_summary.json'
    try:
        atomic_write_text(summary_path, json.dumps(results, indent=2, ensure_ascii=False, default=str))
    except OSError as exc:
        print(f'无法写入分析摘要 {summary_path}: {exc}', file=sys.stderr)
        return 1
    print(f'\n分析摘要已保存: {summary_path}')

    if make_plots:
        print(f'\n所有图表已保存到: {out_dir}')
        for p in sorted(out_dir.glob('*.png')):
            print(f'  {p.name}')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
