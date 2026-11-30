"""Exercise Web root switching with disposable settings, configs and recordings.

Usage: python tools/probes/probe_web_root_switch.py
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / 'src'), str(REPO)]

from infrastructure.config.acquisition import read_base_dir
from interfaces.web import app as web
from infrastructure.video.frames import PreloadRegistry
from infrastructure.persistence.session_index import SessionIndex
from infrastructure.config.web_settings import WebSettings
from tests.fixtures import build_synth_session
from tests.support import workspace_tmp


def main() -> int:
    with workspace_tmp('root-switch-') as workspace:
        source = workspace / 'source'
        target = workspace / 'target'
        original = build_synth_session(source, frames=12, name='original')
        other = build_synth_session(target, frames=12, name='other')
        settings_path = workspace / 'web_settings.json'
        settings = WebSettings(sessions_root=str(source), path=settings_path)
        configs = workspace / 'acquisition'
        shutil.copytree(REPO / 'config' / 'acquisition', configs)
        index = SessionIndex(source, settings)
        preload = PreloadRegistry()

        with (patch.object(web, 'ACQ_CONFIG_DIR', configs),
              patch.object(web, '_PRELOAD_REGISTRY', preload),
              TestClient(web.create_app(index, settings)) as client):
            settings_data = client.get('/api/settings').raise_for_status().json()
            assert Path(settings_data['root']) == source
            assert settings_data['n_sessions'] == 1
            assert Path(settings_data['cache_dir']).parent == source
            listing = client.get('/api/fs/list', params={'path': str(source)})
            assert listing.raise_for_status().json()['n_sessions'] == 1
            assert client.get('/api/fs/drives').is_success

            with patch.object(web._pipeline, 'running_jobs',
                              return_value=[{'id': 'probe', 'label': 'Probe job'}]):
                busy = client.put('/api/settings/root', json={'path': str(target)})
                assert busy.status_code == 409, busy.text
                assert index.root == source

            with (patch.object(preload, 'running', return_value=[original.name]),
                  patch.object(preload, 'reset', wraps=preload.reset) as reset):
                switched = client.put('/api/settings/root', json={'path': str(target)})
                assert Path(switched.raise_for_status().json()['root']) == target
                reset.assert_called_once()
            assert WebSettings.load(settings_path).sessions_root == str(target)
            assert [item['name'] for item in client.get('/api/sessions').json()['sessions']] == [
                other.name]
            camera = 'camera_arm_2'
            frame = client.get(f'/api/sessions/{other.name}/frames/{camera}/0')
            assert frame.raise_for_status().content.startswith(b'\xff\xd8')
            current = client.get('/api/settings').raise_for_status().json()
            assert Path(current['log_dir']).parent == target
            assert Path(current['cache_dir']).parent == target

            applied = client.put('/api/settings/acquisition',
                                 json={'base_dir': str(target), 'sync_configs': True})
            report = applied.raise_for_status().json()
            written = [Path(path) for path in report['written']]
            assert written and not report['failed'], report
            assert all(path.is_relative_to(configs) and read_base_dir(path) == str(target)
                       for path in written)
            assert client.put('/api/settings/acquisition',
                              json={'base_dir': ' '}).status_code == 422
            assert client.get('/api/settings/cache').is_success
            assert client.post('/api/settings/cache/clean', json={'confirm': False}).status_code == 422

            restored = client.put('/api/settings/root', json={'path': str(source)})
            assert Path(restored.raise_for_status().json()['root']) == source
            assert WebSettings.load(settings_path).sessions_root == str(source)
    print('RESULT: PASS')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
