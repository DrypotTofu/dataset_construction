"""Thin entry point for the unified CLI (keeps ``python -m interfaces.cli.main`` parity)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = Path(__file__).resolve().parent
# Avoid importing this script itself as the top-level ``datacollection`` module.
sys.path[:] = [entry for entry in sys.path if Path(entry or '.').resolve() != SCRIPT_DIR]
sys.path.insert(0, str(ROOT / 'src'))

from interfaces.cli.main import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())
