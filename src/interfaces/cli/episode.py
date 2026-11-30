"""Episode build command and arguments."""
from __future__ import annotations

import argparse
import json

from application.episode.build import MissingAnnotations, build_episodes
from infrastructure.persistence.episode_artifacts import write_episodes
from infrastructure.persistence.input_snapshot import input_snapshot
from interfaces.cli.annotation import _repo
from interfaces.cli.artifacts import _artifact_output
from interfaces.cli.session import _add_profile, _adjuster, _session


def _build_episodes(args, *, allow_unapproved: bool = False):
    adjuster = _adjuster(args)
    try:
        spec, result, doc, revision = build_episodes(
            adjuster, _repo(args, adjuster),
            alignment_revision=args.alignment_revision, granularity=args.granularity,
            instruction_level=args.instruction_level, fps=args.fps,
            on_invalid=args.on_invalid, chunk_steps=args.chunk_steps,
            allow_unapproved=allow_unapproved)
    except MissingAnnotations as exc:
        raise SystemExit(str(exc)) from None
    return adjuster, spec, result, doc, revision


def cmd_episode(args) -> int:
    snapshot = input_snapshot(_session(args))
    adjuster, spec, result, doc, revision = _build_episodes(
        args, allow_unapproved=args.dry_run and args.allow_unapproved)
    if args.dry_run:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0
    with _artifact_output(args, adjuster, doc, snapshot, 'episodes') as (out, stage):
        if stage is None:
            print(json.dumps({'out': str(out), 'reused': True}))
            return 0
        manifest_entries = write_episodes(stage, adjuster, spec, result, doc, revision)
    print(json.dumps({'out': str(out), 'episodes': manifest_entries,
                      'skipped': result.skipped}, ensure_ascii=False, indent=2))
    return 0


def _add_episode_args(parser: argparse.ArgumentParser) -> None:
    _add_profile(parser)
    parser.add_argument('--vocabulary', default=None)
    parser.add_argument('--annotation-alignment-revision', type=int, default=None)
    parser.add_argument('--alignment-revision', type=int, default=None)
    parser.add_argument('--granularity', choices=['task', 'subtask'])
    parser.add_argument('--instruction-level', choices=['task', 'subtask'])
    parser.add_argument('--fps', type=float)
    parser.add_argument('--chunk-steps', type=int)
    parser.add_argument('--on-invalid', choices=['reject', 'quarantine',
                                                 'keep_with_mask'])
