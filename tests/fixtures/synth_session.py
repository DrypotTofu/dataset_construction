"""Deterministic synthetic session fixtures for the refactor test suite.

The fixture mirrors the v1 directory layout (camera dirs, metadata.csv,
robot_pose_arm*/twincat_poses.csv, session.json, session_meta.json) so the
readers and the manual-adjustment pipeline can be exercised without hardware.

Two rig variants are provided:

* ``stereo=False`` -> endoscope.main + wrist.arm_1 + wrist.arm_3
* ``stereo=True``  -> endoscope.left + endoscope.right + wrist.arm_1
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path

T0_NS = 1_700_000_000_000_000_000
FPS = 30.0
PERIOD_NS = int(round(1e9 / FPS))
ROBOT_HZ = 300.0
ROBOT_PERIOD_NS = int(round(1e9 / ROBOT_HZ))
PC_OFFSET_NS = 5_000_000          # robot PC clock is 5 ms behind PLC
ARMS = (1, 2, 3, 4)


@dataclass
class SynthSession:
    root: Path
    session: Path
    frames: int
    stereo: bool

    @property
    def name(self) -> str:
        return self.session.name


def _write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8', newline='') as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _png(path: Path, size: tuple[int, int] = (16, 12)) -> None:
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        path.write_bytes(b'')
        return
    Image.new('RGB', size, (30, 60, 90)).save(path)


def _camera_rows(start_ns: int, frames: int, prefix: str) -> list[dict]:
    rows = []
    for i in range(frames):
        ts = start_ns + i * PERIOD_NS
        rows.append({
            'index': i,
            'timestamp_ns': ts + PC_OFFSET_NS,
            'pc_arrival_ns': ts + PC_OFFSET_NS + 200_000,
            'timestamp_beijing': '',
            'filename': f'{prefix}_{i:08d}.png',
            'width': 16,
            'height': 12,
        })
    return rows


def _robot_rows(robot_start: int, robot_end: int, arm: int) -> list[dict]:
    rows = []
    dt = ROBOT_PERIOD_NS
    n = int((robot_end - robot_start) // dt) + 1
    for i in range(n):
        plc = robot_start + i * dt
        t = (plc - T0_NS) / 1e9
        angle = 0.2 * t
        rows.append({
            'timestamp_ns': plc,
            'timestamp_ns_pc': plc - PC_OFFSET_NS,
            'arm': arm,
            'position_x': 100.0 + arm + 0.5 * t,
            'position_y': 200.0 + arm + 0.25 * t,
            'position_z': 300.0 + arm - 0.1 * t,
            'scope_position_x': 10.0 + 0.3 * t * (1 if arm == 1 else 0.5),
            'scope_position_y': 20.0 + 0.1 * t,
            'scope_position_z': 30.0 + 0.05 * t,
            'orientation_w': math.cos(angle / 2),
            'orientation_x': 0.0,
            'orientation_y': 0.0,
            'orientation_z': math.sin(angle / 2),
            'gripper_angle': 10.0 + arm + 5.0 * math.sin(t),
            'gripper_signal': 0,
            'instrument_type': 13 if arm == 2 else 4,
            'energy_instrument_status': 0,
        })
    return rows


def _legacy_alignment(session: Path, cameras: list[str], anchor: str,
                      frames: int) -> None:
    """Write a row-based alignment table (used by annotation migration tests)."""
    rows = []
    for i in range(frames):
        ts = T0_NS + 1_000_000_000 + i * PERIOD_NS
        row = {
            'anchor_frame_idx': i,
            'anchor_filename': f'{anchor}_{i:08d}.png',
            'anchor_timestamp_ns_pc': ts + PC_OFFSET_NS,
            'anchor_timestamp_ns_plc': ts,
            'pose_valid': True,
            'all_cameras_valid': True,
        }
        for cam in cameras:
            if cam == anchor:
                continue
            shift = -15 if i - 15 >= 0 else 0
            row[f'{cam}_frame_idx'] = max(0, i + shift)
            row[f'{cam}_filename'] = f'{cam}_{max(0, i + shift):08d}.png'
            row[f'{cam}_error_ms'] = abs(shift) * PERIOD_NS / 1e6
            row[f'{cam}_in_range'] = True
        for arm in ARMS:
            row[f'arm{arm}_position_x'] = 100.0 + arm
            row[f'arm{arm}_position_y'] = 200.0 + arm
            row[f'arm{arm}_position_z'] = 300.0 + arm
            row[f'arm{arm}_scope_position_x'] = float(i) * 0.01
            row[f'arm{arm}_scope_position_y'] = 0.0
            row[f'arm{arm}_scope_position_z'] = 0.0
            row[f'arm{arm}_orientation_w'] = 1.0
            row[f'arm{arm}_orientation_x'] = 0.0
            row[f'arm{arm}_orientation_y'] = 0.0
            row[f'arm{arm}_orientation_z'] = 0.0
            row[f'arm{arm}_gripper_angle'] = 10.0 + arm
            row[f'arm{arm}_instrument_type'] = 13 if arm == 2 else 4
        rows.append(row)
    _write_csv(session / 'camera_anchor_alignment' / 'camera_anchor_alignment.csv',
               rows, list(rows[0].keys()))


def build_synth_session(root: Path, *, stereo: bool = False,
                        frames: int = 90,
                        name: str | None = None,
                        wrists: tuple[int, ...] = (1,)) -> SynthSession:
    root = Path(root)
    name = name or ('synth_stereo' if stereo else 'synth_3cam')
    session = root / name
    if session.exists():
        import shutil
        shutil.rmtree(session)
    session.mkdir(parents=True)

    cameras = (['endoscope.left', 'endoscope.right']
               + [f'wrist.arm_{arm}' for arm in wrists] if stereo
               else ['endoscope.main', 'wrist.arm_1', 'wrist.arm_3'])
    dir_names = {
        'endoscope.left': 'camera_endoscope_left',
        'endoscope.right': 'camera_endoscope_right',
        'endoscope.main': 'camera_endoscope_main',
        'wrist.arm_1': 'camera_wrist_arm_1',
        'wrist.arm_3': 'camera_wrist_arm_3',
    }
    # use the production camera_arm_N names for the default 3-camera rig so the
    # default bindings are exercised; stereo uses dedicated dirs + bindings.
    if not stereo:
        dir_names.update({'endoscope.main': 'camera_arm_2',
                          'wrist.arm_1': 'camera_arm_1',
                          'wrist.arm_3': 'camera_arm_3'})

    cam_start = {
        'endoscope.left': T0_NS + 1_000_000_000,
        'endoscope.right': T0_NS + 1_000_000_000,
        'endoscope.main': T0_NS + 1_000_000_000,
        'wrist.arm_1': T0_NS + 500_000_000,
        'wrist.arm_3': T0_NS + 1_100_000_000,
    }
    if stereo:
        # The dual-wrist fixture models one simultaneous trigger and clock domain.
        cam_start['wrist.arm_3'] = cam_start['wrist.arm_1']
    span_end = T0_NS + 1_000_000_000 + frames * PERIOD_NS
    cam_frames = {
        stream: int(round((span_end - cam_start[stream]) / PERIOD_NS))
        for stream in cameras
    }
    for stream in cameras:
        d = session / dir_names[stream]
        d.mkdir(parents=True, exist_ok=True)
        rows = _camera_rows(cam_start[stream], cam_frames[stream], d.name)
        for row in rows:
            _png(d / row['filename'])
        _write_csv(d / 'metadata.csv', rows, list(rows[0].keys()))

    robot_start = T0_NS - 500_000_000
    robot_end = T0_NS + 1_000_000_000 + frames * PERIOD_NS + 500_000_000
    for arm in ARMS:
        d = session / 'robot_pose' / f'robot_pose_arm{arm}'
        rows = _robot_rows(robot_start, robot_end, arm)
        _write_csv(d / 'twincat_poses.csv', rows, list(rows[0].keys()))

    sources = [{
        'name': 'robot_pose', 'cycle_period_ms': 1.0,
        'timestamp_mode': 'twincat', 'symbols': {},
        'selected_arm': 1, 'output_all_arms': True,
    }]
    for stream in cameras:
        d = dir_names[stream]
        sources.append({'name': d, 'backend': 'hws_sdk',
                        'timestamp_source': 'hws_device_100ns_anchored_to_pc',
                        'fps': int(FPS), 'width': 16, 'height': 12})
    session_json = {
        'session_name': name,
        'session_dir': str(session),
        'started_at_ns': robot_start,
        'stopped_at_ns': robot_end,
        'clock_source': 'host_realtime',
        'clock_offset_ns': 0,
        'samples_written': {'robot_pose': 1},
        'sources': sources,
    }
    (session / 'session.json').write_text(
        json.dumps(session_json, ensure_ascii=False, indent=2), encoding='utf-8')
    meta = {
        'session_name': name,
        'task_instruction': 'Perform needle passing.',
        'task_type': 'needle_passing',
        'subtask_sequence': ['approach', 'grasp_needle'],
        'operator': 'fixture',
        'organ_model': 'synthetic',
        'instruments': {'arm_1': 'grasper'},
        'notes': '',
        'camera_calibration': '',
    }
    (session / 'session_meta.json').write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')

    # legacy v1 annotations (row based) for migration tests
    step = PERIOD_NS
    trim = {'start_row': 5, 'end_row': frames - 6}
    seg_rows = [
        {'start_row': 5, 'end_row': frames // 2, 'path': ['needle_passing', 'approach'],
         'instruction': '靠近持针位置', 'corrective': False},
        {'start_row': frames // 2 + 1, 'end_row': frames - 6,
         'path': ['needle_passing', 'grasp_needle'],
         'instruction': '夹持缝针', 'corrective': False},
    ]
    legacy = {
        'version': 1, 'reviewed_by': 'fixture', 'reviewed_at': '2026-11-20T10:00:00+08:00',
        'status': 'approved', 'reject_reason': '', 'trim': trim,
        'segments': seg_rows, 'flags': [], 'notes': 'fixture',
    }
    (session / 'annotations.json').write_text(
        json.dumps(legacy, ensure_ascii=False, indent=2), encoding='utf-8')
    _legacy_alignment(session, ['camera_arm_1', 'camera_arm_2', 'camera_arm_3']
                      if not stereo else
                      ['camera_endoscope_left', 'camera_endoscope_right',
                       'camera_wrist_arm_1'],
                      'camera_arm_2' if not stereo else 'camera_endoscope_left',
                      frames)
    del step
    return SynthSession(root=root, session=session, frames=frames, stereo=stereo)


def stereo_bindings(*, wrists: tuple[int, ...] = (1,)) -> dict[str, dict]:
    bindings = {
        'camera_endoscope_left': {
            'stream_id': 'endoscope.left', 'role': 'endoscope',
            'stereo_group': 'endoscope', 'side': 'left', 'arm_id': 2,
            'source_group': 'endoscope_rig',
        },
        'camera_endoscope_right': {
            'stream_id': 'endoscope.right', 'role': 'endoscope',
            'stereo_group': 'endoscope', 'side': 'right', 'arm_id': 2,
            'source_group': 'endoscope_rig',
        },
        'camera_wrist_arm_1': {
            'stream_id': 'wrist.arm_1', 'role': 'wrist', 'arm_id': 1,
            'source_group': 'wrist_rig',
        },
    }
    if 3 in wrists:
        bindings['camera_wrist_arm_3'] = {
            'stream_id': 'wrist.arm_3', 'role': 'wrist', 'arm_id': 3,
            'source_group': 'wrist_rig',
        }
    return bindings
