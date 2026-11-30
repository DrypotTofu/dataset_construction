"""One authoritative definition of "this directory is a usable session".

Historically the Web platform only recognised the legacy
``camera_anchor_alignment/camera_anchor_alignment.csv`` file.  Versioned
sessions keep their grid under ``alignment/`` instead, so the data-root picker
(``fs_browse``), the session index and the delete preview disagreed: the picker
reported "0 sessions" while the sidebar listed one.  Both layers now call this
module.

A session is "usable" when it has *any* alignment grid:

* legacy CSV (v1 sessions);
* ``alignment/current.json`` -> ``alignment/revisions/vNNNN/grid.csv``;
* ``alignment/auto/grid.csv`` (automatic baseline, no manual revision yet);
* any ``alignment/revisions/v*/grid.csv`` when the pointer is missing.
"""
from __future__ import annotations

import json
from pathlib import Path

from infrastructure.persistence import session_layout as sl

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


def versioned_grid(session: Path) -> Path | None:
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


def alignment_location(session: str | Path) -> Path | None:
    """Current versioned grid, legacy CSV, or ``None`` when unaligned.

    A v2 session may retain its original legacy CSV after materializing a new
    automatic grid. Prefer the versioned result so its stream-specific columns
    and revision metadata cannot be shadowed by that stale legacy file.
    """
    session = Path(session)
    versioned = versioned_grid(session)
    if versioned is not None:
        return versioned
    legacy = sl.alignment_path(session)
    return legacy if legacy.is_file() else None


def has_alignment(session: str | Path) -> bool:
    return alignment_location(session) is not None


def is_recorded_session(session: str | Path) -> bool:
    """A recorded session directory, even if alignment has not run yet.

    The sidebar already listed such directories as "未对齐"; the picker must
    use the same predicate so its count cannot disagree with the list.
    """
    path = Path(session)
    if not path.is_dir():
        return False
    if has_alignment(path):
        return True
    if (path / 'session.json').is_file() or (path / 'robot_pose').is_dir():
        return True
    try:
        return any((child / 'metadata.csv').is_file()
                   for child in path.iterdir() if child.is_dir())
    except OSError:
        return False


def looks_like_session(session: str | Path) -> bool:
    """True for aligned legacy/versioned sessions *and* recorded unaligned ones.

    This is the single predicate used by ``fs_browse`` and ``SessionIndex``.
    """
    return is_recorded_session(session)


def alignment_revision(session: str | Path) -> int:
    """Active manual revision; 0 means the automatic baseline."""
    return _read_current_revision(Path(session)) or 0
