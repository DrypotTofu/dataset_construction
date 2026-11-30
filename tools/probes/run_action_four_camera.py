"""Run a short four-camera Action Command session without requiring the PLC."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
config = yaml.safe_load((ROOT / 'config/acquisition/examples/soft_action_30hz.yaml').read_text(encoding='utf-8'))
config['base_dir'] = str(ROOT / 'var/action_sessions')
for source in config['sources']:
    if source['type'] == 'twincat':
        source['enabled'] = False
    if source['type'] == 'mvs_action_camera_process' and os.environ.get('ACTION_TRIGGER_PHASE_NS'):
        source['trigger_phase_ns'] = int(os.environ['ACTION_TRIGGER_PHASE_NS'])
path = ROOT / 'var/action_four_camera.yaml'
path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding='utf-8')
name = 'action_four_' + time.strftime('%Y%m%d_%H%M%S')
subprocess.run([sys.executable, str(ROOT / 'run_acquisition.py'),
                '--config', str(path), '--name', name, '--duration', '10'],
               cwd=ROOT, check=True)
print(f'FOUR_CAMERA_SESSION={Path(config["base_dir"]) / name}')
