"""Run four-camera Action Command comparisons in the workspace."""
from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys

import yaml


parser = argparse.ArgumentParser()
parser.add_argument('--ack-timeout', type=int, default=None)
parser.add_argument('--duration', type=float, default=15.0)
args = parser.parse_args()
ROOT = Path(__file__).resolve().parents[2]
output = ROOT / 'var' / 'four_regression'
output.mkdir(parents=True, exist_ok=True)
config = yaml.safe_load(
    (ROOT / 'config' / 'acquisition/examples/soft_action_30hz.yaml').read_text(encoding='utf-8'))
config['base_dir'] = str(output)
tag = 'default' if args.ack_timeout is None else f'ack{args.ack_timeout}'
config['session_name'] = f'four_{tag}_{datetime.now():%Y%m%d_%H%M%S}'
config['sources'] = [source for source in config['sources']
                     if source.get('type') != 'twincat']
if args.ack_timeout is not None:
    for source in config['sources']:
        if source.get('type') == 'mvs_action_camera_process':
            source['action_ack_timeout_ms'] = args.ack_timeout
path = output / f'config_{tag}.yaml'
path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
                encoding='utf-8')
env = os.environ.copy()
env['PYTHONPATH'] = str(ROOT / 'src')
print(f'Four-camera regression: {config["session_name"]}')
subprocess.run([
    sys.executable, str(ROOT / 'scripts' / 'run_acquisition.py'),
    '--config', str(path), '--duration', str(args.duration),
], cwd=ROOT, env=env, check=True)
