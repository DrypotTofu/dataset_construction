"""Inspect the acquisition rig and optionally run the Web recording preflight."""
from __future__ import annotations

import argparse
import logging
from pathlib import Path

from application.acquisition.preflight import suggest_session_name
from infrastructure.acquisition.camera_sdk import scan_cameras
from infrastructure.acquisition.preflight import preflight
from infrastructure.config.service_logging import configure_logging
from infrastructure.runtime_paths import config_path

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=config_path('acquisition/default.yaml'))
    parser.add_argument('--no-cameras', action='store_true', help='skip camera checks')
    parser.add_argument('--no-robot', action='store_true', help='skip the read-only ADS check')
    parser.add_argument('--full', action='store_true',
                        help='grab one frame per configured camera, as in Web preflight')
    parser.add_argument('--reserve-minutes', type=float, default=20.0)
    args = parser.parse_args(argv)
    if args.reserve_minutes < 0:
        parser.error('--reserve-minutes must be non-negative')

    configure_logging(component='diagnostics')
    cameras_available = True
    if not args.no_cameras and not args.full:
        scan = scan_cameras()
        cameras_available = bool(scan['entries']) and not scan['errors']
        for device in scan['entries']:
            logger.info('%s %s', device['backend'], device['selector'])
        for sdk, error in scan['errors'].items():
            logger.error('%s: %s', sdk, error)
        if not scan['entries']:
            logger.error('没有发现 SDK 相机')

    report = preflight(args.config, args.reserve_minutes, suggest_session_name(),
                       args.full and not args.no_cameras, not args.no_robot)
    for check in report['checks']:
        logger.log(logging.ERROR if check['status'] == 'fail' else logging.INFO,
                   '%s %s: %s', check['status'], check['label'], check['detail'])
    return 0 if report['ok'] and cameras_available else 1


if __name__ == '__main__':
    raise SystemExit(main())
