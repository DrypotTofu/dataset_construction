"""Run the plain-Python test layers (unit/contract/integration/regression).

Hardware tests under ``tests/hardware`` are excluded by default: they need the
real cameras, capture card or TwinCAT PLC and are run separately on the
acquisition machine (execution plan 12.1).

Usage::

    python tests/run_tests.py
    python tests/run_tests.py --pattern 'test_adjuster*'
"""
from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='datacollection Python test runner')
    parser.add_argument('--pattern', default='test_*.py')
    parser.add_argument('--start', default='tests')
    parser.add_argument('--verbose', '-v', action='store_true')
    args = parser.parse_args(argv)

    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / args.start), pattern=args.pattern,
                            top_level_dir=str(ROOT))
    # hardware directory is opt-in only
    filtered = unittest.TestSuite()

    def keep(test) -> bool:
        text = str(test)
        return '.hardware.' not in text

    def walk(item):
        if isinstance(item, unittest.TestSuite):
            for child in item:
                walk(child)
        elif keep(item):
            filtered.addTest(item)

    walk(suite)
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(filtered)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
