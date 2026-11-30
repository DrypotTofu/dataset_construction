"""Post-acquisition driver for the versioned Episode and preview pipeline."""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from infrastructure import runtime_paths

REPO_ROOT = runtime_paths.workspace_root()

def resolve_session(path: Path) -> Path:
    """Resolve a session dir from any working directory (same rules as review_session)."""
    candidates = [Path(path)]
    if not path.is_absolute():
        candidates.append(REPO_ROOT / path)
        candidates.append(Path.cwd() / path)
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()
    raise SystemExit(f'[ABORT] session directory not found: {path}')


def run_step(title: str, module: str, script_args: list[str]) -> None:
    """Run one datacollection tool module as a subprocess; abort the pipeline on failure."""
    cmd = [sys.executable, '-m', module, *script_args]
    print(f'\n===== {title} =====')
    print(' '.join(cmd))
    result = subprocess.run(cmd, cwd=REPO_ROOT)
    if result.returncode != 0:
        raise SystemExit(f'[ABORT] step failed with exit code {result.returncode}: {title}')


def process_session(session: Path, args) -> int:
    from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
    from infrastructure.persistence.annotations import AnnotationRepository

    if args.meta:
        run_step('session metadata', 'interfaces.cli.write_session_meta', ['--session', str(session)])
    create_alignment_adjuster(session).materialize_auto()
    if not args.skip_review:
        print('请在 Web 的「校正与标注」中保存并审核此会话。')
        input('审核完成后按 Enter 继续。')
    document, _ = AnnotationRepository(session).read_or_migrate(write=False)
    if document and document.status == 'rejected':
        return 0
    if not document or document.status != 'approved':
        print('构建 Episode 需要已审核通过的纳秒标注。')
        return 2
    run_step('build Episode', 'interfaces.cli', ['episode', 'build', '--session', str(session)])
    if not args.skip_video:
        run_step('preview video', 'infrastructure.video.images_to_video',
                 ['--session', str(session), '--timestamp-overlay'])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='Post-acquisition session pipeline')
    parser.add_argument('--session', type=Path, required=True,
                        help='Session directory (e.g. sessions/20260818_215014)')
    parser.add_argument('--meta', action='store_true',
                        help='Run write_session_meta.py first (interactive; do this '
                             'right after capture, task info cannot be recovered later)')
    parser.add_argument('--skip-review', action='store_true',
                        help='Skip the interactive web review step (annotations.json must already exist)')
    parser.add_argument('--skip-video', action='store_true',
                        help='Skip preview video generation')
    args = parser.parse_args()

    session_dir = resolve_session(args.session)
    print(f'Session: {session_dir}')
    return process_session(session_dir, args)


if __name__ == '__main__':
    raise SystemExit(main())
