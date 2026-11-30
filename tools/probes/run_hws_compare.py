"""Run a short HWS-only acquisition at a requested SDK input frame rate."""
from __future__ import annotations

import argparse
import os
from datetime import datetime
from pathlib import Path
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('fps', type=int, choices=(30, 60))
    parser.add_argument('--duration', type=float, default=10.0)
    parser.add_argument('--channels', type=int, choices=(1, 2), default=2)
    parser.add_argument('--target-fps', type=float, default=None)
    parser.add_argument('--writer-threads', type=int, default=None)
    args = parser.parse_args()

    output_dir = ROOT / 'var' / 'hws_compare'
    output_dir.mkdir(parents=True, exist_ok=True)
    source = yaml.safe_load(
        (ROOT / 'config' / 'acquisition/examples/soft_action_30hz.yaml').read_text(encoding='utf-8'))
    source['base_dir'] = str(output_dir)
    source['session_name'] = (
        f'hws_{args.channels}ch_{args.fps}fps_'
        f'target{args.target_fps or "raw"}_{datetime.now():%Y%m%d_%H%M%S}')
    source['sources'] = [
        dict(item, fps=args.fps) for item in source['sources']
        if item.get('type') == 'hws_camera_process'
    ][:args.channels]
    if len(source['sources']) != args.channels:
        raise RuntimeError('Not enough HWS sources for requested channels')
    for item in source['sources']:
        if args.target_fps is not None:
            item['target_fps'] = args.target_fps
        if args.writer_threads is not None:
            item['writer_threads'] = args.writer_threads

    config_path = output_dir / (
        f'config_{args.channels}ch_{args.fps}fps_target{args.target_fps or "raw"}.yaml')
    config_path.write_text(
        yaml.safe_dump(source, sort_keys=False, allow_unicode=True),
        encoding='utf-8')
    env = os.environ.copy()
    env['PYTHONPATH'] = str(ROOT / 'src')
    command = [
        sys.executable, str(ROOT / 'scripts' / 'run_acquisition.py'),
        '--config', str(config_path), '--duration', str(args.duration),
    ]
    print(f'Running HWS-only comparison: {args.fps} FPS, {args.duration} s')
    print(f'Session name: {source["session_name"]}')
    subprocess.run(command, cwd=ROOT, env=env, check=True)


if __name__ == '__main__':
    main()
