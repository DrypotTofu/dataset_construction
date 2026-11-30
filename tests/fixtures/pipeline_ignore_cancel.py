"""Fixture worker that ignores cooperative cancellation and owns one child."""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--child-pid-file', type=Path, required=True)
    args = parser.parse_args()
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    args.child_pid_file.write_text(str(child.pid), encoding='ascii')
    print('fixture worker and child are running', flush=True)
    time.sleep(120)


if __name__ == '__main__':
    main()
