"""Manual start/stop acquisition runner.

Unlike run_acquisition.py --duration N, this script waits for you to press
Enter to begin recording, then waits for another Enter (or Ctrl-C) to stop.
Useful when the recording length is not known in advance.

Non-interactive control (web platform / scripts): pass ``--stop-file PATH``.
Recording then starts immediately (no Enter needed) and stops as soon as PATH
exists; add ``--stop-on-stdin-eof`` so a controller that holds an open stdin
pipe also stops the recording when it dies (never enable it when stdin may be
redirected from NUL — that reads as EOF and stops at once). The log gets
parseable markers:

    === ACQ SESSION <name> DIR <dir>
    === ACQ RECORDING STARTED
    === ACQ RECORDING STOPPED reason=<...> elapsed=<s>s
    === ACQ DONE dir=<dir> samples=<name=count ...>

Usage:
    python -m interfaces.cli.manual_acquisition --config config/acquisition/default.yaml
    python -m interfaces.cli.manual_acquisition --config config/acquisition/default.yaml --name my_session
    python -m interfaces.cli.manual_acquisition --config config/acquisition/default.yaml \
        --name my_session --stop-file data/state/acquisition/stop.flag
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path


from application.acquisition import AcquisitionSession
from infrastructure.acquisition.registry import create_session
from infrastructure.acquisition.twincat.ads_compat import ADSUnavailableError
from infrastructure.config.acquisition import load_config
from infrastructure.config.service_logging import ACQUISITION_LOG_REDIRECTED, configure_logging
from infrastructure.runtime_paths import config_path
from infrastructure.process.stop_signal import StopSignal, stdin_is_tty
from interfaces.cli.session import report_capture_audit


logger = logging.getLogger(__name__)


def default_session_name() -> str:
    """Generate a unique session name: test_YYYYMMDD_HHMMSS (local time)."""
    return datetime.now().strftime('test_%Y%m%d_%H%M%S')


def wait_for_enter(prompt: str, stop_event: threading.Event | None = None) -> None:
    """Block until the user presses Enter.

    If stop_event is provided, signal it when Enter is pressed so the main
    recording loop can exit gracefully.
    """
    if stop_event is None:
        # While awaiting START, Ctrl+C/Ctrl+Break should cancel input.
        signals = [signal.SIGINT]
        if sys.platform == 'win32':
            signals.append(signal.SIGBREAK)
        handlers = {signum: signal.getsignal(signum) for signum in signals}
        try:
            for signum in signals:
                signal.signal(signum, signal.default_int_handler)
            input(prompt)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
        return
    try:
        input(prompt)
    except (EOFError, KeyboardInterrupt):
        pass
    stop_event.set()


def print_status(session: AcquisitionSession, stop_event: threading.Event,
                 interval_s: float = 2.0) -> None:
    """Periodically print source frame/sample counts until stop_event is set."""
    while not stop_event.is_set():
        status = session.get_status()
        samples = status.get('samples_written', {})
        parts = [f'{name}={count}' for name, count in sorted(samples.items())]
        print(f'  [recording] {" ".join(parts)}', flush=True)
        stop_event.wait(interval_s)


def main() -> int:
    parser = argparse.ArgumentParser(description='Manual start/stop acquisition')
    parser.add_argument('--config', type=str,
                        default=str(config_path('acquisition/default.yaml')),
                        help='Path to YAML config file')
    parser.add_argument('--name', type=str, default=None,
                        help='Override session name')
    parser.add_argument('--status-interval', type=float, default=2.0,
                        help='Seconds between status updates while recording')
    parser.add_argument('--stop-file', type=str, default=None,
                        help='Non-interactive: start immediately and stop when '
                             'this file exists')
    parser.add_argument('--stop-on-stdin-eof', action='store_true',
                        help='Also stop when stdin closes (fail-safe for a '
                             'controller that holds an open stdin pipe; do NOT '
                             'enable it when stdin may be redirected from NUL)')
    args = parser.parse_args()
    if not math.isfinite(args.status_interval) or args.status_interval <= 0:
        parser.error('--status-interval must be positive and finite')

    if os.environ.get(ACQUISITION_LOG_REDIRECTED):
        logging.basicConfig(level=logging.INFO,
                            format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
    else:
        configure_logging(component='acquisition')
    cfg = load_config(args.config)
    cfg.session_name = args.name if args.name else default_session_name()

    try:
        session = create_session(cfg)
    except (ADSUnavailableError, FileExistsError, ValueError) as exc:
        logger.error('%s', exc)
        return 1

    if not session.sources:
        logger.error('No sources enabled in config.')
        return 1

    print('\n' + '=' * 70)
    print('Manual acquisition mode')
    print(f'Config: {Path(args.config).resolve()}')
    print(f'Session: {session.session_name}')
    print(f'Source dir: {session.session_dir}')
    print(f'Sources: {", ".join(session.sources.keys())}')
    print('=' * 70)
    print(f'=== ACQ SESSION {session.session_name} DIR {session.session_dir}',
          flush=True)

    # Non-interactive mode: --stop-file starts immediately (a piped stdin can
    # never deliver the Enter the interactive flow waits for).
    if args.stop_file:
        print(f'Auto-start (--stop-file {args.stop_file})', flush=True)
        stop_event = threading.Event()
        signal_ = StopSignal(stop_file=args.stop_file,
                             watch_stdin=args.stop_on_stdin_eof,
                             event=stop_event).arm()
        input_thread = None
    else:
        if not stdin_is_tty():
            # Enter can never arrive on a pipe; without --stop-file the session
            # would start and stop again immediately — say so instead of
            # leaving the operator wondering why nothing was recorded.
            logger.warning('stdin is not a terminal: the interactive Enter flow '
                           'cannot work here — pass --stop-file to control the '
                           'recording from a script/UI')
        print('\nPress Enter to START recording...')
        try:
            wait_for_enter('')
        except (EOFError, KeyboardInterrupt):
            logger.info('Recording cancelled before start')
            return 1
        stop_event = threading.Event()
        signal_ = None
        input_thread = threading.Thread(
            target=wait_for_enter,
            args=('Press Enter to STOP recording...\n', stop_event),
            name='stop-listener',
            daemon=True,
        )
        input_thread.start()

    try:
        session.start()
    except (Exception, KeyboardInterrupt) as exc:
        stop_event.set()
        if signal_ is not None:
            signal_.join(timeout_s=1.0)
        logger.error('Acquisition did not start: %s', str(exc) or type(exc).__name__)
        if (session.session_dir / 'session.json').is_file():
            print(f'Session stopped. Data saved to: {session.session_dir}', flush=True)
            return report_capture_audit(session.session_dir) or 1
        return 1
    started_at = time.monotonic()
    status_thread = None
    stop_error = None
    reason = 'user/enter'
    try:
        print(f'=== ACQ RECORDING STARTED name={session.session_name} '
              f"dir={session.session_dir} t={datetime.now().isoformat(timespec='seconds')}",
              flush=True)
        status_thread = threading.Thread(
            target=print_status, args=(session, stop_event, args.status_interval),
            name='status-printer', daemon=True,
        )
        status_thread.start()
        if args.stop_file:
            options = ' or close stdin' if args.stop_on_stdin_eof else ''
            print(f'\nRecording. Stop by creating {args.stop_file}{options} or Ctrl-C.', flush=True)
        else:
            print('\nRecording started. Press Enter to stop.')
        while not stop_event.wait(0.1):
            if session.failed_sources():
                reason = 'source_failure'
                break
        if signal_ and signal_.reason:
            reason = signal_.reason
        elif args.stop_file and reason == 'user/enter':
            reason = 'controller_stop'
    except KeyboardInterrupt:
        reason = 'keyboard_interrupt'
        print('\nInterrupted by user.', flush=True)
    except Exception as exc:
        reason = 'control_failure'
        stop_error = exc
        session.failure = str(exc) or type(exc).__name__
        logger.exception('Recording control failed')
    finally:
        elapsed = time.monotonic() - started_at
        stop_event.set()
        try:
            session.stop(timeout=30.0)
        except KeyboardInterrupt as exc:
            stop_error = stop_error or exc
            logger.warning('Acquisition shutdown interrupted; retrying cleanup')
            try:
                session.stop(timeout=30.0)
            except (Exception, KeyboardInterrupt):
                logger.exception('Acquisition shutdown retry failed')
        except Exception as exc:
            stop_error = stop_error or exc
            logger.exception('Acquisition shutdown failed')
        finally:
            if input_thread is not None:
                input_thread.join(timeout=1.0)
            if status_thread is not None and status_thread.ident is not None:
                status_thread.join(timeout=1.0)
            if signal_ is not None:
                signal_.join(timeout_s=1.0)

    status = session.get_status()
    samples = status.get('samples_written', {})
    outcome = 'error' if stop_error or session.failed_sources() else 'ok'
    print(f'=== ACQ RECORDING STOPPED reason={reason} elapsed={elapsed:.1f}s status={outcome}',
          flush=True)
    print('\n' + '=' * 70)
    print(f'Session stopped. Data saved to: {session.session_dir}')
    print('=' * 70)
    print(f'=== ACQ DONE dir={session.session_dir} '
          f'samples={" ".join(f"{k}={v}" for k, v in sorted(samples.items()))}',
          flush=True)
    audit_code = report_capture_audit(session.session_dir)
    if audit_code:
        return audit_code
    if stop_error is not None:
        return 1
    if failed := session.failed_sources():
        logger.error('Capture failed: %s', ', '.join(failed))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
