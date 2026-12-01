"""Read session inputs for timing and gripper analysis."""
from pathlib import Path

import pandas as pd

from infrastructure.persistence.alignment_inputs import load_camera_track
from infrastructure.persistence.session_layout import (
    find_per_arm_robot_pose_csvs, resolve_robot_pose_csv,
)
from infrastructure.persistence.session_reader import build_session_manifest, load_session_json


def load_session_data(session_dir: Path) -> tuple[dict, pd.DataFrame | None, dict[str, pd.DataFrame]]:
    """Load session.json, robot_pose CSV, and camera metadata CSVs."""
    session_info = load_session_json(session_dir)
    manifest = build_session_manifest(session_dir)
    robot_path = resolve_robot_pose_csv(session_dir, arm_id=1)
    robot_df = _read_pose(robot_path) if robot_path is not None else None
    if robot_df is not None and 'arm' in robot_df:
        robot_df = robot_df[pd.to_numeric(robot_df['arm'], errors='coerce') == 1]

    cameras = {}
    for stream in manifest.image_streams:
        track = load_camera_track(session_dir, stream)
        timestamps = {'timestamp_ns': track.source_timestamps_ns}
        if track.device_timestamps_ns is not None:
            timestamps['device_timestamp_ns'] = track.device_timestamps_ns
        cameras[stream.stream_id] = pd.DataFrame(timestamps)

    return session_info, robot_df, cameras


def _read_pose(path: Path) -> pd.DataFrame:
    try:
        return pd.read_csv(path)
    except pd.errors.EmptyDataError:
        return pd.DataFrame()


def load_gripper_arms(session_dir: Path) -> dict[int, pd.DataFrame]:
    arms = find_per_arm_robot_pose_csvs(session_dir)
    frames = {}
    for arm_id, path in sorted(arms.items()):
        rows = _read_pose(path)
        if 'arm' in rows:
            rows = rows[pd.to_numeric(rows['arm'], errors='coerce') == arm_id]
        if not rows.empty:
            frames[arm_id] = rows
    return frames
