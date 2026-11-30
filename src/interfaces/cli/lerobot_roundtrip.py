"""Check a current LeRobot dataset with its official loader."""

import argparse
import json
from pathlib import Path

from infrastructure.exporters.lerobot_v3 import verify_roundtrip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--expected-frames', type=int)
    parser.add_argument('--expected-task', action='append')
    args = parser.parse_args()
    report = verify_roundtrip(args.dataset, expected_frames=args.expected_frames,
                              expected_tasks=args.expected_task)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
