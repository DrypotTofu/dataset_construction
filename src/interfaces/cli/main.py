"""Command dispatch and argument parser for the data platform."""
from __future__ import annotations

import argparse
import sys
from infrastructure.persistence.alignment_revisions import RevisionConflict, RevisionError
from infrastructure.persistence.annotations import AnnotationConflict
from domain.vocabulary import VocabularyError
from application.export.validation import InvalidDataError
from domain.annotations import AnnotationError
from domain.adjustments import AdjustmentError
from application.episode.builder import EpisodeBuildError
from infrastructure.version import detect_code_version
from application.jobs.execution import JobCancelled
from infrastructure.persistence.input_snapshot import operation_key
from infrastructure.process.job_execution import run_operation
from application.export.workbench import WorkbenchConflict
from interfaces.cli.alignment import _add_adjust_args, _add_force_args, cmd_adjust
from interfaces.cli.annotation import _add_annotate_args, cmd_annotate
from interfaces.cli.export import cmd_batch_export, cmd_generate, cmd_quality
from interfaces.cli.session import _add_profile, _job_params, _profile, _session, add_session_commands, cmd_manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='datacollection', description='datacollection data platform CLI')
    sub = parser.add_subparsers(dest='command', required=True)

    manifest = sub.add_parser('manifest', help='print/emit the v2 session manifest')
    _add_profile(manifest)
    manifest.add_argument('--out', default=None)
    manifest.set_defaults(func=cmd_manifest)
    add_session_commands(sub)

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
    _add_force_args(apply_p)
    apply_p.add_argument('--no-activate', action='store_true')
    apply_p.add_argument('--fail-on-quality', action='store_true',
                         help='return exit code 3 when a completed rebuild fails its quality gate')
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
        if name == 'activate':
            _add_force_args(revision)
            revision.add_argument('--operator', default='')
    for name in ('undo', 'redo'):
        p = adjust_sub.add_parser(name)
        _add_profile(p)
    adjust.set_defaults(func=cmd_adjust)

    annotate = sub.add_parser('annotate', help='validate saved workbench annotations')
    annotate_sub = annotate.add_subparsers(dest='action', required=True)
    validate = annotate_sub.add_parser('validate')
    _add_annotate_args(validate)
    annotate.set_defaults(func=cmd_annotate)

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
    generate.add_argument('--scheme', action='append', default=argparse.SUPPRESS)
    generate.set_defaults(func=cmd_generate)
    batch = dataset_sub.add_parser('batch-export')
    for name in ('root', 'out', 'batch-name'):
        batch.add_argument('--' + name)
    for name in ('session', 'scheme'):
        batch.add_argument('--' + name, action='append')
    batch.set_defaults(func=cmd_batch_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        action = (args.command, getattr(args, 'action', None))
        if action in (('adjust', 'apply'), ('adjust', 'auto'),
                      ('dataset', 'generate'), ('dataset', 'check')):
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
    except (RevisionError, AdjustmentError, EpisodeBuildError, InvalidDataError, AnnotationError, VocabularyError,
            FileNotFoundError, FileExistsError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    except JobCancelled as exc:
        print(f'cancelled: {exc}', file=sys.stderr)
        return 5


if __name__ == '__main__':
    raise SystemExit(main())
