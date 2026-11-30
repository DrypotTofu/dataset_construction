"""Run two no-writer HWS SDK probes concurrently in separate processes."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'var' / 'hws_compare'
OUTPUT.mkdir(parents=True, exist_ok=True)


def main() -> None:
    processes = []
    logs = []
    try:
        for index in (0, 1):
            log_path = OUTPUT / f'raw_process_{index}.log'
            log = log_path.open('w', encoding='utf-8')
            logs.append(log)
            command = [
                sys.executable,
                str(ROOT / 'scripts' / 'test' / 'probes' / 'probe_hws_capture.py'),
                '--index', str(index), '--seconds', '8',
                '--width', '1280', '--height', '720', '--fps', '60',
            ]
            processes.append((index, subprocess.Popen(
                command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)))
        for _, process in processes:
            process.wait(timeout=20)
    finally:
        for _, process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
        for log in logs:
            log.close()
    for index, process in processes:
        print(f'===== device {index}, exit={process.returncode} =====')
        print((OUTPUT / f'raw_process_{index}.log').read_text(encoding='utf-8'))
    if any(process.returncode for _, process in processes):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
