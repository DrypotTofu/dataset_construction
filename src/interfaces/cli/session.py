"""Session selection, configuration options, and manifest output."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any
from infrastructure.persistence.session_reader import SessionReadError, build_session_manifest
from application.alignment.adjuster import AlignmentAdjuster
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.config.profiles import ConfigError, build_effective_profile, default_processing_profile
from infrastructure.process.job_execution import JOB_ID_ENV, JOB_PROFILE_ENV


def _profile(args) -> Any:
    try:
        pinned = os.environ.get(JOB_PROFILE_ENV) if os.environ.get(JOB_ID_ENV) else None
        default = json.loads(pinned) if pinned else default_processing_profile().data
        return build_effective_profile(default, getattr(args, 'profile', None))
    except ConfigError as exc:
        raise SystemExit(f'config error: {exc}')


def _session(args) -> Path:
    session = Path(args.session)
    if not session.is_dir():
        raise SystemExit(f'session not found: {session}')
    return session


def _manifest(session: Path):
    try:
        return build_session_manifest(session)
    except SessionReadError as exc:
        raise SystemExit(str(exc)) from exc


def _adjuster(args) -> AlignmentAdjuster:
    session = _session(args)
    profile = _profile(args)
    manifest = _manifest(session)
    return create_alignment_adjuster(session, manifest=manifest, profile=profile)


def cmd_manifest(args) -> int:
    session = _session(args)
    manifest = _manifest(session)
    text = manifest.to_json()
    if args.out:
        Path(args.out).write_text(text + '\n', encoding='utf-8')
        print(f'manifest -> {args.out}')
    else:
        print(text)
    return 0


def _job_params(args) -> dict:
    return {name: value for name, value in vars(args).items()
            if name not in ('func', 'session', 'command', 'action')}


def _add_profile(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--profile', default=None,
                        help='YAML/JSON processing profile (optional)')
    parser.add_argument('--session', type=Path, required=True)
