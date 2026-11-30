# -*- coding: utf-8 -*-
"""Compile-check every changed/new module (subagent output verification)."""
import py_compile

FILES = [
    'src/domain/acquisition_time.py',
    'src/infrastructure/persistence/legacy_alignment.py',
    'src/interfaces/cli/verify_alignment.py',
    'src/interfaces/cli/analyze_gripper.py',
    'src/interfaces/cli/analyze_session.py',
    'src/interfaces/cli/task_hierarchy.py',
    'src/interfaces/cli/collect_calibration.py',
    'src/interfaces/cli/preview_connected_cameras.py',
    'src/interfaces/cli/preview_single_camera.py',
    'src/infrastructure/video/images_to_video.py',
    'src/domain/kinematics/__init__.py',
    'src/domain/kinematics/fk.py',
    'src/domain/kinematics/transform.py',
    'src/interfaces/cli/write_session_meta.py',
    'tools/verification/verify_full_sync.py',
    'docs/archive/code/alignment/calibrate_temporal_drift.py',
    'src/interfaces/web/app.py',
    'src/infrastructure/video/frames.py',
    'src/infrastructure/persistence/session_index.py',
    'src/infrastructure/process/auto_alignment.py',
    'src/interfaces/cli/process_session.py',
    'src/application/review/common.py',
    'src/domain/constants.py',
    'src/domain/instruments.py',
    'src/application/acquisition/session.py',
    'src/infrastructure/acquisition/twincat/source.py',
    'src/interfaces/cli/manual_acquisition.py',
    'tools/verification/web_regression.py',
]

bad = []
for f in FILES:
    try:
        py_compile.compile(f, doraise=True)
    except Exception as e:  # noqa: BLE001
        bad.append(f'{f}: {type(e).__name__}: {e}')

if bad:
    print('FAILED:')
    print('\n'.join(bad))
    raise SystemExit(1)
print(f'all {len(FILES)} files compile OK')
