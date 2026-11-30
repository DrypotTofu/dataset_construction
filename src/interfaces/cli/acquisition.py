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
import time
from infrastructure.runtime_paths import config_path

from infrastructure.acquisition.registry import create_session
from infrastructure.acquisition.twincat.ads_compat import ADSUnavailableError
from infrastructure.config.acquisition import load_config
from infrastructure.config.service_logging import configure_logging

logger = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser(description='datacollection multi-modal acquisition framework')
    parser.add_argument('--config', type=str,
                        default=str(config_path('acquisition/default.yaml')),
                        help='Path to YAML config file')
    parser.add_argument('--duration', type=float, default=None,
                        help='If set, stop recording after N seconds')
    parser.add_argument('--name', type=str, default=None,
                        help='Override session name')
    args = parser.parse_args()
    if args.duration is not None and args.duration <= 0:
        parser.error('--duration must be positive')

    configure_logging(component='acquisition')
    cfg = load_config(args.config)
    if args.name:
        cfg.session_name = args.name

    try:
        session = create_session(cfg)
        session.start()
    except (ADSUnavailableError, RuntimeError, OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None

    # Check whether any source must run in the main thread.
    main_thread_sources = session.main_thread_sources

    if main_thread_sources:
        # For timed recordings with main-thread sources, start a background
        # timer that calls stop() after the requested duration. The timer must
        # be started AFTER the cameras have been prepared in the main thread.
        if args.duration:
            def _stop_after(seconds: float) -> None:
                time.sleep(seconds)
                session.stop()

            timer = threading.Thread(
                target=_stop_after,
                args=(args.duration,),
                name='session-duration-timer',
                daemon=True
            )
            timer.start()
            logger.info('Recording for %.1f seconds...', args.duration)
        else:
            logger.info('Recording indefinitely. Press Ctrl-C to stop.')

        # Run main-thread sources in the main thread. This blocks.
        try:
            session.run_main_thread_sources()
        except KeyboardInterrupt:
            session.stop()

        if args.duration:
            timer.join(timeout=1.0)
    else:
        if args.duration is not None:
            logger.info('Recording for %.1f seconds...', args.duration)
        else:
            logger.info('Recording indefinitely. Press Ctrl-C to stop.')
        try:
            session.wait_until_stopped(args.duration)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from None


if __name__ == '__main__':
    main()
