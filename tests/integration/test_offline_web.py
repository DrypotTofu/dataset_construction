"""Run the offline platform in a fresh process that cannot import pyads."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.support import REPO_ROOT, workspace_tmp


class OfflineWebTests(unittest.TestCase):
    def test_web_episode_and_export_without_ads(self):
        with workspace_tmp('offline-web-') as folder:
            result = subprocess.run(
                [sys.executable, '-m', 'tests.integration.test_offline_web', str(folder)],
                cwd=REPO_ROOT,
                env=dict(os.environ, PYTHONPATH=str(REPO_ROOT / 'src'), PYTHONUTF8='1'),
                capture_output=True, encoding='utf-8', timeout=45,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def verify_without_ads(folder: Path) -> None:
    class BlockADS:
        attempts = 0
        error = AssertionError('Offline operation attempted to load pyads')

        def find_spec(self, fullname, path=None, target=None):
            if fullname == 'pyads' or fullname.startswith('pyads.'):
                self.attempts += 1
                raise self.error
            return None

    assert 'pyads' not in sys.modules
    blocker = BlockADS()
    sys.meta_path.insert(0, blocker)

    from fastapi.testclient import TestClient
    from tests.fixtures import build_synth_session
    from infrastructure.acquisition.twincat import ads_compat
    from infrastructure.acquisition.registry import create_session
    from infrastructure.config.acquisition import load_config
    from application.acquisition.session import SessionConfig
    from interfaces.cli.main import main
    from interfaces.web.app import create_app
    from infrastructure.persistence.session_index import SessionIndex

    capture_config = 'config/acquisition/default.yaml'
    load_config(capture_config)
    synth = build_synth_session(folder, frames=36)
    app = create_app(index=SessionIndex(folder))
    with TestClient(app) as client:
        assert client.get('/openapi.json').is_success
        sessions = client.get('/api/sessions').raise_for_status().json()['sessions']
        assert any(session['name'] == synth.name for session in sessions)
        root = f'/api/v1/sessions/{synth.name}'
        url = root + '/annotations/v2'
        annotations = client.get(url).raise_for_status().json()
        saved = client.put(url, json={'base_revision': annotations['base_revision'],
                                      'document': annotations['document']})
        assert saved.is_success, saved.text
        assert client.get(root + '/alignment/row/10').is_success
        preflight = {'config': capture_config, 'check_cameras': False, 'reserve_minutes': 0}
        assert client.post('/api/acquisition/preflight',
                           json={**preflight, 'check_robot': False}).is_success

        common = ['--session', str(synth.session), '--chunk-steps', '2']
        with redirect_stdout(io.StringIO()):
            assert main(['episode', 'build', *common, '--out', str(folder / '_episodes')]) == 0
            assert main(['export', 'run', *common, '--format', 'open_h',
                         '--out', str(folder / '_export')]) == 0
        assert (folder / '_export' / 'open_h_episodes.jsonl').is_file()
        assert blocker.attempts == 0

        def assert_capture_blocked(expected_error: str) -> None:
            # A failed dependency check must not start a recording process.
            # The start gate now probes cameras as well as ADS. Stub camera I/O
            # so this test exercises only the ADS dependency failure.
            with (patch('infrastructure.process.acquisition.subprocess.Popen') as launch,
                  patch('infrastructure.acquisition.preflight.sdk_frame',
                        return_value=SimpleNamespace(shape=(2, 3, 3)))):
                response = client.post('/api/acquisition/start',
                                       json={'config': capture_config, 'name': 'offline-test'})
                assert response.status_code == 503, response.text
                detail = response.json()['detail']
                assert detail['code'] == 'ads_unavailable' and expected_error in detail['error']
                launch.assert_not_called()

            result = client.post('/api/acquisition/preflight', json=preflight).raise_for_status()
            robot = next(check for check in result.json()['checks'] if check['id'] == 'robot')
            assert robot['status'] == 'fail' and expected_error in robot['detail']

            capture_root = folder / '_recording'
            config = SessionConfig(base_dir=str(capture_root), sources=[{'type': 'twincat'}])
            with unittest.TestCase().assertRaises(ads_compat.ADSUnavailableError) as failure:
                create_session(config)
            assert expected_error in str(failure.exception)
            assert not capture_root.exists()

        for error in (ModuleNotFoundError('No module named pyads', name='pyads'),
                      FileNotFoundError("Could not find module 'TcAdsDll.dll'")):
            blocker.error = error
            assert_capture_blocked(str(error))

        # pyads itself can load while the sibling core DLL still fails.
        fake_ads = SimpleNamespace(pyads_ex=SimpleNamespace(dll_path=str(folder)))
        with (patch.dict(sys.modules, {'pyads': fake_ads}),
              patch.object(ads_compat, 'sys',
                           SimpleNamespace(platform='win32', maxsize=sys.maxsize,
                                           modules=sys.modules)),
              patch.object(ads_compat, '_ads_core_handle', None),
              patch.object(ads_compat.ctypes, 'WinDLL', create=True,
                           side_effect=OSError('simulated native loading error')) as preload):
            assert_capture_blocked('AdsDll.dll')
            preload.assert_not_called()

            core = folder / 'AdsDll.dll'
            core.touch()
            (folder / 'TcAdsDll.dll').touch()
            assert_capture_blocked('AdsDll.dll')
            preload.assert_called_with(str(core))


if __name__ == '__main__':
    verify_without_ads(Path(sys.argv[1]))
