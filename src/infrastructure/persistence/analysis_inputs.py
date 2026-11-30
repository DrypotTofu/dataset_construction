"""Read session inputs for timing and gripper analysis."""
from pathlib import Path

import pandas as pd

from infrastructure.persistence.alignment_inputs import load_camera_track
from infrastructure.persistence.session_layout import (
    find_per_arm_robot_pose_csvs, legacy_robot_pose_path, resolve_robot_pose_csv,
)
from infrastructure.persistence.session_reader import build_session_manifest, load_session_json


def load_session_data(session_dir: Path) -> tuple[dict, pd.DataFrame | None, dict[str, pd.DataFrame]]:
    """Load session.json, robot_pose CSV, and camera metadata CSVs."""
    session_info = load_session_json(session_dir)
    manifest = build_session_manifest(session_dir)
    robot_path = resolve_robot_pose_csv(session_dir, arm_id=1)
    robot_df = pd.read_csv(robot_path) if robot_path is not None else None

    cameras = {}
    for stream in manifest.image_streams:
        track = load_camera_track(session_dir, stream)
        timestamps = {'timestamp_ns': track.source_timestamps_ns}
        if track.device_timestamps_ns is not None:
            timestamps['device_timestamp_ns'] = track.device_timestamps_ns
        cameras[stream.stream_id] = pd.DataFrame(timestamps)

    return session_info, robot_df, cameras


def load_gripper_arms(session_dir: Path) -> dict[int, pd.DataFrame]:
    arms = find_per_arm_robot_pose_csvs(session_dir)
    if not arms:
        legacy = legacy_robot_pose_path(session_dir)
        if legacy is not None:
            df = pd.read_csv(legacy)
            if 'arm' in df.columns:
                arms = {int(arm_id): legacy for arm_id in sorted(df['arm'].unique())}
            else:
                arms = {1: legacy}
    frames = {}
    for arm_id in sorted(arms):
        path = arms[arm_id]
        df = pd.read_csv(path)
        if 'arm' in df.columns:
            df = df[df['arm'] == arm_id]
        frames[arm_id] = df
    return frames
