# -*- coding: utf-8 -*-
"""Inspect HWS/MVS devices and run the Web recording preflight."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'src'))

from infrastructure.acquisition.camera_sdk import scan_cameras  # noqa: E402
from application.acquisition.preflight import estimate_rate, suggest_session_name  # noqa: E402
from infrastructure.acquisition.preflight import (  # noqa: E402
    _robot_check,
    config_cameras,
    preflight,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--config', default=str(REPO / 'config' / 'acquisition/default.yaml'))
    ap.add_argument('--no-cameras', action='store_true')
    ap.add_argument('--no-robot', action='store_true')
    ap.add_argument('--full', action='store_true',
                    help='also run the exact preflight() the Web「自检」button uses')
    ap.add_argument('--reserve-minutes', type=float, default=20.0)
    args = ap.parse_args()

    if not args.no_cameras:
        print('=== SDK 设备 ===')
        scan = scan_cameras()
        for device in scan['entries']:
            print(f"  {device['backend']} {device['selector']}")
        for sdk, error in scan['errors'].items():
            print(f'  {sdk}: {error}')

    info = config_cameras(args.config)
    for cam in info['cameras']:
        selector = cam.get('device_name') or cam.get('ip_address')
        print(f"  {cam['stream_id']}: {selector} {cam['width']}x{cam['height']}")

    print('=== PLC / ADS 链路 ===')
    if args.no_robot:
        print('  skipped')
    else:
        import yaml
        cfg = yaml.safe_load(Path(args.config).read_text(encoding='utf-8'))
        twincats = [s for s in cfg.get('sources', [])
                    if s.get('type') == 'twincat' and s.get('enabled') is not False]
        if not twincats:
            print('  配置里没有启用的 twincat 源')
        for src in twincats:
            t0 = time.perf_counter()
            res = _robot_check(src)
            print(f"  {'PASS' if res['ok'] else 'FAIL'} {res['detail']}"
                  f"（{time.perf_counter() - t0:.1f}s）")

    print('=== 磁盘 ===')
    import shutil
    base = info.get('base_dir') or './sessions'
    p = Path(base)
    if not p.is_absolute():
        p = (REPO / p).resolve()
    probe = p
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        u = shutil.disk_usage(str(probe))
        print(f'  {probe} 剩余 {u.free / 2**30:.1f} GB / {u.total / 2**30:.1f} GB')
    except OSError as e:
        print('  无法读取:', e)

    if args.full:
        print('=== 完整预检（与 Web「自检」完全一致）===')
        name = suggest_session_name()
        pf = preflight(args.config, args.reserve_minutes, name,
                       not args.no_cameras, not args.no_robot)
        print(f'  会话名: {name}')
        print(f"  结论: ok={pf['ok']} failed={pf['failed']}")
        for c in pf['checks']:
            print(f"    {c['status']:<4} {c['label']}: {c['detail']}")
        print(f"  预估: {pf['estimate']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
