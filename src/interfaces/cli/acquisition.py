"""CLI entry point for the datacollection acquisition framework.

Usage:
    python run_acquisition.py --config config/acquisition/default.yaml
    python run_acquisition.py --duration 10

The config file defines which sources to enable and their parameters.
"""
from __future__ import annotations

import argparse
import logging
import threading
import math
import signal
from contextlib import contextmanager
from infrastructure.runtime_paths import config_path

from infrastructure.acquisition.registry import create_session
from infrastructure.acquisition.twincat.ads_compat import ADSUnavailableError
from infrastructure.config.acquisition import load_config
from infrastructure.config.service_logging import configure_logging
from interfaces.cli.session import report_capture_audit

logger = logging.getLogger(__name__)


@contextmanager
def interrupt_recording(session):
    signals = (signal.SIGINT, signal.SIGBREAK) if hasattr(signal, 'SIGBREAK') else (signal.SIGINT,)
    previous = {signum: signal.getsignal(signum) for signum in signals}

    def request_stop(signum, frame):
        session.request_stop()

    try:
        for signum in signals:
            signal.signal(signum, request_stop)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main() -> int:
    parser = argparse.ArgumentParser(description='datacollection multi-modal acquisition framework')
    parser.add_argument('--config', type=str,
                        default=str(config_path('acquisition/default.yaml')),
                        help='Path to YAML config file')
    parser.add_argument('--duration', type=float, default=None,
                        help='If set, stop recording after N seconds')
    parser.add_argument('--name', type=str, default=None,
                        help='Override session name')
    args = parser.parse_args()
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
        parser.error('--duration must be positive')

    configure_logging(component='acquisition')
    cfg = load_config(args.config)
    if args.name:
        cfg.session_name = args.name

    session = None
    try:
        session = create_session(cfg)
        with interrupt_recording(session):
            session.start()
            if args.duration is not None:
                logger.info('Recording for %.1f seconds...', args.duration)
            else:
                logger.info('Recording indefinitely. Press Ctrl-C to stop.')
            if session.main_thread_sources:
                timer = None
                if args.duration is not None:
                    timer = threading.Timer(args.duration, session.request_stop)
                    timer.daemon = True
                    timer.start()
                try:
                    session.run_main_thread_sources()
                finally:
                    if timer is not None:
                        timer.cancel()
                    session.stop(timeout=30)
            else:
                session.wait_until_stopped(args.duration)
    except (ADSUnavailableError, RuntimeError, OSError, ValueError) as exc:
        logger.error('%s', exc)
        if session is not None and (session.session_dir / 'session.json').is_file():
            print(f'Session stopped. Data saved to: {session.session_dir}', flush=True)
            return report_capture_audit(session.session_dir) or 1
        return 1
    print(f'Session stopped. Data saved to: {session.session_dir}', flush=True)
    return report_capture_audit(session.session_dir)

if __name__ == '__main__':
    raise SystemExit(main())
