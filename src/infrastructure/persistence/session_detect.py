"""Recognize recorded sessions and resolve their versioned alignment grids."""
from __future__ import annotations

import json
from pathlib import Path

from infrastructure.persistence.session_layout import find_per_arm_robot_pose_csvs

ALIGNMENT_DIRNAME = 'alignment'
CURRENT_JSON = 'current.json'
AUTO_GRID = Path(ALIGNMENT_DIRNAME) / 'auto' / 'grid.csv'


def _read_current_revision(session: Path) -> int | None:
    path = session / ALIGNMENT_DIRNAME / CURRENT_JSON
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    revision = data.get('revision')
    if isinstance(revision, str):
        try:
            revision = int(revision)
        except ValueError:
            return None
    return revision if type(revision) is int and revision >= 0 else None


def revision_grid(session: Path, revision: int) -> Path:
    return session / ALIGNMENT_DIRNAME / 'revisions' / f'v{revision:04d}' / 'grid.csv'


def versioned_grid(session: str | Path) -> Path | None:
    """Current revision grid, automatic grid, or newest existing revision."""
    session = Path(session)
    current = _read_current_revision(session)
    if current is not None:
        path = revision_grid(session, current)
        if path.is_file():
            return path
    auto = session / AUTO_GRID
    if auto.is_file():
        return auto
    revisions = session / ALIGNMENT_DIRNAME / 'revisions'
    if revisions.is_dir():
        candidates = sorted((p for p in revisions.glob('v*/grid.csv') if p.is_file()),
                            reverse=True)
        if candidates:
            return candidates[0]
    return None


def is_recorded_session(session: str | Path) -> bool:
    """A recorded session directory, even if alignment has not run yet.

    The sidebar already listed such directories as "未对齐"; the picker must
    use the same predicate so its count cannot disagree with the list.
    """
    path = Path(session)
    if not path.is_dir():
        return False
    return ((path / 'session.json').is_file()
            or versioned_grid(path) is not None
            or bool(find_per_arm_robot_pose_csvs(path)))


def looks_like_session(session: str | Path) -> bool:
    """True for recorded sessions, including sessions awaiting alignment.

    This is the single predicate used by ``fs_browse`` and ``SessionIndex``.
    """
    return is_recorded_session(session)
