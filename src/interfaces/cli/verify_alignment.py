"""Verify the active versioned alignment and print its quality report."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from infrastructure.persistence.alignment_workspace import create_alignment_adjuster


def main() -> int:
    parser = argparse.ArgumentParser(description='Verify versioned alignment')
    parser.add_argument('--session', type=Path, required=True, help='Path to session directory')
    session = parser.parse_args().session
    adjuster = create_alignment_adjuster(session)
    revision = adjuster.current_revision()
    if revision:
        quality = adjuster.store.read_quality(revision)
    else:
        path = adjuster.materialize_auto() / 'quality.json'
        quality = json.loads(path.read_text(encoding='utf-8'))
    print(json.dumps(quality, ensure_ascii=False, indent=2))
    return 0 if quality['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
