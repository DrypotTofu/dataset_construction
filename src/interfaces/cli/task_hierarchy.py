"""Validate a task hierarchy and check legacy annotation fragments."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from domain.task_hierarchy import self_check
from infrastructure.config.task_hierarchy import load_task_hierarchy


def main() -> None:
    parser = argparse.ArgumentParser(description='T15 task hierarchy loader/validator')
    parser.add_argument('--file', type=Path, default=None,
                        help='Vocabulary YAML (default: repo config/vocabularies/archive/task_hierarchy.yaml)')
    parser.add_argument('--segments', type=Path, default=None,
                        help='Optional annotations.json path to validate segments against')
    args = parser.parse_args()

    hier = load_task_hierarchy(args.file)
    print(f'=== T15 task hierarchy: {args.file or DEFAULT_HIERARCHY_REL} ===')
    print(f'  version={hier.version} status={hier.status} '
          f'placeholder={hier.is_placeholder()}')
    print(f'  tasks={hier.task_ids()}')
    for p in hier.all_paths():
        print(f'    {p}  <- {hier.label_for_path(p)}')
        insts = hier.instructions_for(p)
        if insts:
            print(f'        instructions: {list(insts)}')

    if args.segments:
        ann = json.loads(args.segments.read_text(encoding='utf-8'))
        segs = ann.get('segments', [])
        problems = hier.validate_segments(segs)
        print(f'  segments validation: {len(segs)} segment(s), '
              f'{len(problems)} problem(s)')
        for p in problems:
            print(f'    - {p}')

    print()
    for k, v in self_check(hier).items():
        print(f'  {k}: {v}')


if __name__ == '__main__':
    main()
