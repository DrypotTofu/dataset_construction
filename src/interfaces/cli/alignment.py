"""Command-line arguments and output for alignment operations."""
from __future__ import annotations

import argparse
import json
from application.alignment.adjuster import AlignmentAdjuster
from domain.adjustments import DEFAULT_ADJUSTMENT_REASON
from infrastructure.persistence.alignment_revisions import RevisionConflict
from domain.timeline import NS_PER_MS, ms_to_ns
from application.jobs.execution import publish_job_output, report_job_result
from infrastructure.process.job_execution import QUALITY_GATE_EXIT_CODE
from interfaces.cli.session import _add_profile, _adjuster


def _target_ns(args) -> int:
    if args.target_ns is not None:
        return int(args.target_ns)
    if args.target_ms is not None:
        return ms_to_ns(args.target_ms)
    auto = args.auto_timestamp_ns
    if auto is not None and args.delta_ms is not None:
        return int(auto) + ms_to_ns(args.delta_ms)
    raise SystemExit('provide --target-ns, --target-ms, or '
                     '--auto-timestamp-ns with --delta-ms')


def _make_adjustment(adjuster: AlignmentAdjuster, args):
    target = _target_ns(args)
    return adjuster.make_adjustment(
        scope=args.scope,
        stage=args.stage,
        anchor_stream_id=args.stream,
        anchor_sample_id=args.sample,
        target_robot_timestamp_ns=target,
        base_revision=args.base_revision,
        group_id=args.group,
        allow_individual_stereo_adjustment=args.allow_individual_stereo,
        reason=args.reason,
        created_by=args.operator)


def cmd_adjust(args) -> int:
    adjuster = _adjuster(args)
    if args.action == 'auto':
        with adjuster._revision_lock():
            if adjuster.current_revision():
                raise RevisionConflict('activate the automatic revision before rebuilding it')
            print('Matching all configured streams to the reference clock')
            result = adjuster.auto_result()
            with publish_job_output():
                adjuster.materialize_auto()
            print(json.dumps({'rows': len(result.rows), 'stats': result.stats}))
        return 0
    if args.action == 'revisions':
        print(json.dumps({'current': adjuster.current_revision(),
                          'revisions': adjuster.revisions_payload()},
                         ensure_ascii=False, indent=2))
        return 0
    if args.action == 'compare':
        print(json.dumps(adjuster.compare(args.from_revision,
                                          args.to_revision),
                         ensure_ascii=False, indent=2))
        return 0
    if args.action == 'activate':
        info = adjuster.activate(args.revision, force=args.force, force_reason=args.force_reason,
                                 operator=args.operator)
        print(f'activated revision {info.revision if info else 0}')
        return 0
    if args.action == 'delete-failed':
        adjuster.delete_failed_revision(args.revision)
        print(f'deleted failed revision {args.revision}')
        return 0
    if args.action == 'undo':
        info = adjuster.undo()
        print(f'current revision: {adjuster.current_revision()}'
              + (f' ({info.path})' if info else ' (automatic baseline)'))
        return 0
    if args.action == 'redo':
        info = adjuster.redo()
        print(f'activated revision {info.revision}')
        return 0

    adjustment = _make_adjustment(adjuster, args)
    if args.action == 'preview':
        targets = []
        for item in args.anchor_target or ():
            sample, sep, target = item.partition('=')
            if not sep or not sample.strip() or not target.strip():
                raise ValueError(f'invalid --anchor-target {item!r}; expected SAMPLE=TIMESTAMP_NS')
            try:
                targets.append((sample.strip(), int(target)))
            except ValueError as exc:
                raise ValueError(f'invalid --anchor-target timestamp in {item!r}') from exc
        preview = adjuster.preview(adjustment, window_ns=args.window_ms * NS_PER_MS,
                                   anchor_targets=targets or None)
        print(json.dumps(preview.to_dict(), ensure_ascii=False, indent=2))
        return 0

    info = adjuster.rebuild(adjustment, activate=not args.no_activate,
                            force=args.force, force_reason=args.force_reason)
    payload = info.rebuild_result()
    report_job_result(payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return QUALITY_GATE_EXIT_CODE if args.fail_on_quality and not info.quality_ok else 0


def _add_adjust_args(parser: argparse.ArgumentParser) -> None:
    _add_profile(parser)
    parser.add_argument('--scope', choices=['stream', 'stereo_group', 'source_group',
                                            'wrist_group', 'camera_group'], required=True)
    parser.add_argument('--stage', choices=['camera', 'robot'], default='robot',
                        help='camera: wrist to endoscope; robot: all cameras to robot')
    parser.add_argument('--stream', required=True,
                        help='anchor stream id, e.g. endoscope.left')
    parser.add_argument('--group', default=None,
                        help='group id for stereo_group/source_group scope')
    parser.add_argument('--sample', required=True, help='anchor sample id')
    parser.add_argument('--target-ns', type=int, default=None)
    parser.add_argument('--target-ms', default=None,
                        help='same as target-ns, in ms (absolute reference time)')
    parser.add_argument('--auto-timestamp-ns', type=int, default=None,
                        help='with --delta-ms: compute target = auto + delta')
    parser.add_argument('--delta-ms', default=None)
    parser.add_argument('--base-revision', type=int, default=None)
    parser.add_argument('--allow-individual-stereo', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--reason', default=DEFAULT_ADJUSTMENT_REASON)
    parser.add_argument('--operator', default='')


def _add_force_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--force', action='store_true', help='override a coverage-drop gate')
    parser.add_argument('--force-reason', default='', help='record why the override is needed')
