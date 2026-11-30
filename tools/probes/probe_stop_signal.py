# -*- coding: utf-8 -*-
"""Test the acquisition stop channels (hardware-free, reserved_arm config).

Covers both triggers of `infrastructure.process.stop_signal.StopSignal` as wired into
`manual_acquisition --stop-file`:

  1. stop file created   -> graceful stop, reason mentions the file
  2. stdin closed        -> graceful stop (fail-safe when the controller dies):
     the watcher itself is exercised in-process with a fake stdin, because the
     DSH sandbox forbids this probe from creating a stdin pipe for a child.

Both run outcomes must end with `session.json` on disk and the parseable markers
the web UI reads (`=== ACQ RECORDING STARTED` / `STOPPED` / `DONE`).

Usage:  python tools/probes/probe_stop_signal.py
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / 'src')]
from tests.support import workspace_tmp

OK = True


def check(label: str, cond: bool, extra: str = '') -> None:
    global OK
    OK = OK and bool(cond)
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}{(' — ' + extra) if extra else ''}",
          flush=True)


def run(workspace: Path, name: str, *, stop_file: Path, hold_s: float = 4.0) -> tuple[int, str, Path]:
    """Start one recording, stop it via the stop file, return (code, log, dir)."""
    log = workspace / f'{name}.log'
    out = workspace / 'recordings'
    sess_dir = out / name
    config = workspace / 'reserved.yaml'
    config.write_text(json.dumps({
        'base_dir': str(out),
        'sources': [{'type': 'reserved_arm', 'arm_id': 4}],
    }), encoding='utf-8')
    argv = [sys.executable, '-u', '-m', 'interfaces.cli.manual_acquisition',
            '--config', str(config), '--name', name, '--status-interval', '1.0',
            '--stop-file', str(stop_file)]
    with open(log, 'w', encoding='utf-8') as lf:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=lf,
                                stderr=subprocess.STDOUT, text=True,
                                encoding='utf-8', errors='replace', cwd=REPO,
                                env=dict(os.environ, PYTHONPATH=str(REPO / 'src')))
        time.sleep(hold_s)                       # let it record a few seconds
        stop_file.write_text('stop\n', encoding='utf-8')
        code = proc.wait(timeout=90)
    return code, log.read_text(encoding='utf-8', errors='replace'), sess_dir


def test_stdin_eof_watcher() -> None:
    """StopSignal must fire when stdin reaches EOF (controller gone)."""
    from infrastructure.process.stop_signal import StopSignal
    real_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO('')          # immediate EOF
        ev = threading.Event()
        sig = StopSignal(watch_stdin=True, event=ev).arm()
        fired = sig.wait(5.0)
        check('stdin EOF triggers stop', fired and ev.is_set(), str(sig.reason))
        check('reason mentions stdin', 'stdin closed' in (sig.reason or ''),
              str(sig.reason))
        sig.join(timeout_s=1.0)
    finally:
        sys.stdin = real_stdin


def main() -> int:
    print('=== 1. stop via stop file (no stdin watch) ===')
    with workspace_tmp('stop-probe-') as temp:
        code, log, sess = run(temp, 'acq_stopfile', stop_file=temp / 'stop.flag')
        return report(code, log, sess)


def report(code: int, log: str, sess: Path) -> int:
    print(f'  exit={code}')
    for line in log.splitlines():
        if line.startswith('=== ACQ'):
            print('   ', line)
    check('exit code 0', code == 0, str(code))
    check('session.json written', (sess / 'session.json').is_file())
    check('RECORDING STARTED marker', '=== ACQ RECORDING STARTED' in log)
    check('RECORDING STOPPED marker', '=== ACQ RECORDING STOPPED' in log)
    check('DONE marker with dir', f'=== ACQ DONE dir={sess}' in log)
    check('reason = stop file', 'reason=stop file created' in log,
          next((ln for ln in log.splitlines() if 'STOPPED' in ln), ''))
    elapsed = float(log.split('elapsed=')[1].split('s')[0]) if 'elapsed=' in log else 0
    check('recorded > 2 s (did not stop instantly)', elapsed > 2.0, f'{elapsed}s')

    print('=== 2. stdin EOF fail-safe (watcher unit check) ===')
    test_stdin_eof_watcher()

    sess_json = json.loads((sess / 'session.json').read_text(encoding='utf-8'))
    print(f"  session.json keys: {sorted(sess_json)[:8]}")
    check('session.json carries sources',
          'sources' in sess_json or 'source_summaries' in sess_json,
          str(sorted(sess_json)[:6]))

    print('RESULT:', 'PASS' if OK else 'FAIL')
    return 0 if OK else 1


if __name__ == '__main__':
    raise SystemExit(main())

