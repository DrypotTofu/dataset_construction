"""Canonical filesystem layout helpers for recorded sessions."""
from __future__ import annotations

import re
from pathlib import Path

_ARM_DIR_RE = re.compile(r'robot_pose_arm(?P<arm_id>\d+)$')


def robot_pose_root(session_dir: Path) -> Path:
    return Path(session_dir) / 'robot_pose'


def per_arm_robot_pose_path(session_dir: Path, arm_id: int) -> Path:
    return robot_pose_root(session_dir) / f'robot_pose_arm{arm_id}' / 'twincat_poses.csv'


def find_per_arm_robot_pose_csvs(session_dir: Path) -> dict[int, Path]:
    """Return current multi-arm robot CSVs keyed by arm id."""
    result: dict[int, Path] = {}
    root = robot_pose_root(session_dir)
    if not root.exists():
        return result
    for path in sorted(root.glob('robot_pose_arm*/twincat_poses.csv')):
        match = _ARM_DIR_RE.match(path.parent.name)
        if match:
            result[int(match.group('arm_id'))] = path
    return result


def resolve_robot_pose_csv(session_dir: Path, arm_id: int) -> Path | None:
    """Resolve the pose CSV for one arm, in the per-arm recording layout."""
    per_arm = per_arm_robot_pose_path(session_dir, arm_id)
    try:
        if per_arm.is_file() and per_arm.stat().st_size > 0:
            return per_arm
    except OSError:
        pass
    return None
