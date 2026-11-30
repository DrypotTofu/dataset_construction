"""Command dispatch and argument parser for the data platform."""
from __future__ import annotations

import argparse
import sys
from infrastructure.persistence.alignment_revisions import RevisionConflict, RevisionError
from infrastructure.persistence.annotations import AnnotationConflict
from domain.vocabulary import VocabularyError
from application.export.validation import InvalidDataError
from domain.annotations import AnnotationError
from application.episode.builder import EpisodeBuildError
from infrastructure.version import detect_code_version
from application.jobs.execution import JobCancelled
from infrastructure.persistence.input_snapshot import operation_key
from infrastructure.process.job_execution import run_operation
from application.export.workbench import WorkbenchConflict
from interfaces.cli.alignment import _add_adjust_args, cmd_adjust
from interfaces.cli.annotation import _add_annotate_args, cmd_annotate
from interfaces.cli.episode import _add_episode_args, cmd_episode
from interfaces.cli.export import cmd_export, cmd_generate, cmd_quality
from interfaces.cli.session import _add_profile, _job_params, _profile, _session, cmd_manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='datacollection', description='datacollection data platform CLI')
    sub = parser.add_subparsers(dest='command', required=True)

    manifest = sub.add_parser('manifest', help='print/emit the v2 session manifest')
    _add_profile(manifest)
    manifest.add_argument('--out', default=None)
    manifest.set_defaults(func=cmd_manifest)

    adjust = sub.add_parser('adjust', help='manual time-axis adjustment')
    adjust_sub = adjust.add_subparsers(dest='action', required=True)
    _add_profile(adjust_sub.add_parser('auto'))
    preview = adjust_sub.add_parser('preview')
    _add_adjust_args(preview)
    preview.add_argument('--window-ms', type=float, default=2000.0)
    preview.add_argument('--anchor-target', action='append', default=[],
                         help='sample_id=target_ns (residual-drift check)')
    apply_p = adjust_sub.add_parser('apply')
    _add_adjust_args(apply_p)
    apply_p.add_argument('--no-activate', action='store_true')
    revisions = adjust_sub.add_parser('revisions')
    _add_profile(revisions)
    compare = adjust_sub.add_parser('compare')
    _add_profile(compare)
    compare.add_argument('--from-revision', type=int, required=True)
    compare.add_argument('--to-revision', type=int, required=True)
    for name in ('activate', 'delete-failed'):
        revision = adjust_sub.add_parser(name)
        _add_profile(revision)
        revision.add_argument('--revision', type=int, required=True)
    for name in ('undo', 'redo'):
        p = adjust_sub.add_parser(name)
        _add_profile(p)
    adjust.set_defaults(func=cmd_adjust)

    annotate = sub.add_parser('annotate', help='migrate/validate annotations')
    annotate_sub = annotate.add_subparsers(dest='action', required=True)
    migrate = annotate_sub.add_parser('migrate')
    _add_annotate_args(migrate)
    migrate.add_argument('--write', action='store_true',
                         help='write annotations/annotations.json')
    validate = annotate_sub.add_parser('validate')
    _add_annotate_args(validate)
    annotate.set_defaults(func=cmd_annotate)

    episode = sub.add_parser('episode', help='build internal episode IR')
    episode_sub = episode.add_subparsers(dest='action', required=True)
    build = episode_sub.add_parser('build')
    _add_episode_args(build)
    build.add_argument('--out', default=None)
    build.add_argument('--dry-run', action='store_true')
    build.add_argument('--allow-unapproved', action='store_true',
                       help='allow draft/pending annotations in dry-run only')
    episode.set_defaults(func=cmd_episode)

    export = sub.add_parser('export', help='plan/run a dataset export')
    export_sub = export.add_subparsers(dest='action', required=True)
    for name in ('plan', 'run'):
        p = export_sub.add_parser(name)
        _add_episode_args(p)
        p.add_argument('--format', choices=['lerobot', 'open_h'], default=None)
        p.add_argument('--out', default=None)
        p.add_argument('--dry-run', action='store_true')
    export.set_defaults(func=cmd_export)

    dataset = sub.add_parser('dataset', help='generate a dataset from accepted Episodes')
    dataset_sub = dataset.add_subparsers(dest='action', required=True)
    quality = dataset_sub.add_parser('check')
    _add_profile(quality)
    quality.set_defaults(func=cmd_quality)
    generate = dataset_sub.add_parser('generate')
    _add_profile(generate)
    generate.add_argument('--source-key', required=True)
    generate.add_argument('--episode', action='append', required=True)
    generate.add_argument('--out', default=None)
    generate.set_defaults(func=cmd_generate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        action = (args.command, getattr(args, 'action', None))
        if action in (('adjust', 'apply'), ('adjust', 'auto'), ('episode', 'build'),
                      ('export', 'run'), ('dataset', 'generate'), ('dataset', 'check')) \
                and not getattr(args, 'dry_run', False):
            session = _session(args).resolve()
            profile = _profile(args)
            version = detect_code_version()
            kind = '-'.join(action)
            params = _job_params(args)
            # Artifact output keys provide deduplication and allow rerunning a
            # successful request if its output was moved out of this workspace.
            key = (operation_key(session, kind, params, config_hash=profile.hash,
                                 code_version=version) if action == ('adjust', 'apply') else None)
            return run_operation(session, kind, params, key=key,
                                 config_hash=profile.hash, code_version=version,
                                 operation=lambda: int(args.func(args)))
        return int(args.func(args))
    except (RevisionConflict, AnnotationConflict, WorkbenchConflict) as exc:
        print(f'conflict: {exc}', file=sys.stderr)
        return 4
    except (RevisionError, EpisodeBuildError, InvalidDataError, AnnotationError, VocabularyError,
            FileNotFoundError, FileExistsError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    except JobCancelled as exc:
        print(f'cancelled: {exc}', file=sys.stderr)
        return 5


if __name__ == '__main__':
    raise SystemExit(main())
