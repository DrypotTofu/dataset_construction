"""Session selection, configuration options, and manifest output."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any
from infrastructure.persistence.session_reader import SessionReadError, build_session_manifest
from application.alignment.adjuster import AlignmentAdjuster
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.capture_audit import audit_session_capture, format_audit_summary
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


def _print_audit(text: str) -> None:
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        sys.stdout.flush()
        sys.stdout.buffer.write((text + '\n').encode('utf-8'))
        sys.stdout.buffer.flush()


def cmd_audit(args) -> int:
    audit = audit_session_capture(_session(args), write=not args.no_write)
    _print_audit(json.dumps(audit, ensure_ascii=True, indent=2) if args.json else format_audit_summary(audit))
    return 0 if audit['ok'] else 2


def add_session_commands(subparsers) -> None:
    session = subparsers.add_parser('session', help='inspect a recorded session')
    commands = session.add_subparsers(dest='action', required=True)
    audit = commands.add_parser('audit', help='check middle-window capture integrity')
    audit.add_argument('--session', type=Path, required=True)
    audit.add_argument('--no-write', action='store_true', help='do not update session.json')
    audit.add_argument('--json', action='store_true', help='emit the structured audit as JSON')
    audit.set_defaults(func=cmd_audit)


def report_capture_audit(session_dir: Path) -> int:
    try:
        audit = audit_session_capture(session_dir, write=True)
    except Exception:
        logging.getLogger(__name__).exception('采后审查无法完成，已落盘的数据保留于 %s', session_dir)
        return 1
    outcome = 'ok' if audit['ok'] else 'fail'
    print(f"=== ACQ AUDIT status={outcome} errors={audit['error_count']} warnings={audit['warning_count']}",
          flush=True)
    _print_audit(format_audit_summary(audit))
    if not audit['ok']:
        _print_audit('采集数据已保存，但中段 95% 完整度审查未通过。')
        return 2
    return 0


def _job_params(args) -> dict:
    return {name: value for name, value in vars(args).items()
            if name not in ('func', 'session', 'command', 'action')}


def _add_profile(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--profile', default=None,
                        help='YAML/JSON processing profile (optional)')
    parser.add_argument('--session', type=Path, required=True)
