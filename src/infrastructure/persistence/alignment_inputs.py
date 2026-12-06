"""Read alignment tracks from a session and build the reference grid."""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Callable, Iterable

import numpy as np

from domain.alignment.camera_anchor import (
    AlignmentError, AlignmentResult, ArmTrack, CameraTrack, DISCRETE_COLUMNS,
    align_tracks, camera_groups, fit_clock_from_robots,
)
from domain.alignment.matching import ClockFit, fit_linear_clock
from domain.robot_signals import ORIENTATION_COLUMNS
from domain.session import SessionManifest
from domain.streams import StreamSpec
from domain.timeline import parse_ns
from infrastructure.persistence import session_layout as sl


def _wrist_clock_fit(path: Path, offset: int) -> ClockFit:
    latch_path = path.parent / 'clock_sync.csv'
    try:
        with latch_path.open(encoding='utf-8-sig', newline='') as fh:
            pairs = [(int(row['device_timestamp_ns']), int(row['host_before_ns']),
                      int(row['host_after_ns'])) for row in csv.DictReader(fh)]
    except (OSError, ValueError, TypeError, KeyError, csv.Error) as exc:
        raise AlignmentError(f'{latch_path}: invalid MVS clock latch table: {exc}') from exc
    if not pairs or any(after < before for _, before, after in pairs):
        raise AlignmentError(f'{path}: invalid MVS clock latch samples')
    best = min(pairs, key=lambda row: row[2] - row[1])
    limit = max(1_000_000, (best[2] - best[1]) * 3)
    accepted = {}
    for dev, before, after in sorted(pairs, key=lambda row: row[2] - row[1]):
        if after - before <= limit:
            accepted.setdefault(dev, (before + after) // 2 + offset)
    samples = sorted(accepted.items())
    if any(after < before for (_, before), (_, after) in zip(samples, samples[1:])):
        raise AlignmentError(f'{latch_path}: discontinuous MVS device clock')
    diagnostics = {'min_latch_rtt_ms': (best[2] - best[1]) / 1e6}
    if samples[-1][0] - samples[0][0] >= 4_000_000_000:
        x, y = (np.asarray(column, dtype=np.int64) for column in zip(*samples))
        fit = fit_linear_clock(x, y)
        if not 0.999 <= fit.slope <= 1.001:
            raise AlignmentError(f'{path}: unstable MVS device clock fit')
        fit.diagnostics.update(diagnostics)
        return fit
    dev, host = min(samples, key=lambda item: item[1] - item[0])
    return ClockFit(1.0, host - dev, samples=len(samples), x_origin=dev,
                    y_origin=host, diagnostics=diagnostics)


def load_camera_track(session_dir: Path, spec: StreamSpec) -> CameraTrack:
    session = Path(session_dir).resolve()
    path = (session / spec.path / 'metadata.csv').resolve()
    if not path.is_relative_to(session) or not path.is_file():
        raise AlignmentError(f'{spec.stream_id}: camera metadata is unavailable')
    wrist = spec.role == 'wrist'
    rows = []
    omitted = 0
    clock_offsets = set()
    trigger_modes = set()
    with path.open(encoding='utf-8-sig', newline='') as fh:
        for row in csv.DictReader(fh):
            try:
                index = int(row['index'])
                offset = int(row.get('clock_offset_ns') or 0)
                if wrist:
                    if row.get('timestamp_kind') != 'mvs_exposure_end':
                        raise ValueError('expected a measured exposure end')
                    hz = int(row['timestamp_frequency_hz'])
                    start_ticks = int(row['exposure_start_ticks'])
                    start = start_ticks * 1_000_000_000 // hz
                    end = int(row['device_timestamp_ns'])
                    if hz <= 0 or start_ticks <= 0 or end <= start:
                        raise ValueError('invalid exposure interval')
                    clock_offsets.add(offset)
                    trigger_modes.add(row.get('trigger_mode'))
                else:
                    start = end = int(row['pc_arrival_ns']) + offset
                rows.append((start, end, index, row['filename']))
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                omitted += 1
    if not rows:
        expected = 'exposure start and end' if wrist else 'PC image arrival'
        raise AlignmentError(f'{spec.stream_id}: no usable {expected} timestamps in {path.name}')
    if len(clock_offsets) > 1:
        raise AlignmentError(f'{spec.stream_id}: acquisition clock offset changed during recording')

    rows.sort()
    starts, ends, indices, filenames = zip(*rows)
    fit = _wrist_clock_fit(path, next(iter(clock_offsets))) if wrist else None
    return CameraTrack(
        stream_id=spec.stream_id, path=path.parent,
        frame_indices=np.asarray(indices, dtype=np.int64),
        source_timestamps_ns=np.asarray([fit.predict_ns(t) for t in ends] if fit else ends, dtype=np.int64),
        filenames=list(filenames), clock_domain='host_pc',
        device_timestamps_ns=np.asarray(ends, dtype=np.int64) if wrist else None,
        timestamp_kind='mvs_exposure_end' if wrist else 'pc_image_arrival',
        camera_clock_fit=fit,
        exposure_start_host_ns=np.asarray([fit.predict_ns(t) for t in starts], dtype=np.int64) if fit else None,
        exposure_start_device_ns=np.asarray(starts, dtype=np.int64) if wrist else None,
        soft_trigger=trigger_modes == {'action'},
        omitted_frames=omitted,
    )


def load_arm_track(path: Path, arm_id: int) -> ArmTrack:
    if not path.is_file():
        raise AlignmentError(f'robot data not found: {path}')
    columns: list[str] = []
    timestamps: list[int] = []
    pc_timestamps: list[int] = []
    values: dict[str, list[float]] = {}
    with open(path, encoding='utf-8-sig', newline='') as fh:
        reader = csv.DictReader(fh)
        columns = list(reader.fieldnames or ())
        for row in reader:
            try:
                if 'arm' in columns and int(row.get('arm')) != arm_id:
                    continue
                ts = parse_ns(row['timestamp_ns'])
            except (KeyError, TypeError, ValueError):
                continue
            timestamps.append(ts)
            try:
                pc_timestamps.append(parse_ns(row.get('timestamp_ns_pc', ts)))
            except (TypeError, ValueError):
                pc_timestamps.append(ts)
            for name in columns:
                if name in ('timestamp_ns', 'timestamp_ns_pc', 'arm'):
                    continue
                if name not in values:
                    values[name] = []
                raw = row.get(name, '')
                try:
                    values[name].append(float(raw))
                except (TypeError, ValueError):
                    values[name].append(float('nan'))
    if not timestamps:
        raise AlignmentError(f'{path}: no usable robot rows')
    order = sorted(range(len(timestamps)), key=lambda i: timestamps[i])
    ts_arr = np.asarray([timestamps[i] for i in order], dtype=np.int64)
    pc_arr = np.asarray([pc_timestamps[i] for i in order], dtype=np.int64)
    continuous: dict[str, np.ndarray] = {}
    discrete: dict[str, np.ndarray] = {}
    joints: dict[str, np.ndarray] = {}
    quat_values: list[np.ndarray] = []
    has_quat = all(c in values for c in ORIENTATION_COLUMNS)
    if has_quat:
        for i in order:
            quat_values.append(np.array([values[c][i] for c in ORIENTATION_COLUMNS],
                                        dtype=np.float64))
    for name in columns:
        if name not in values or name in ORIENTATION_COLUMNS:
            continue
        arr = np.asarray([values[name][i] for i in order], dtype=np.float64)
        if name in DISCRETE_COLUMNS:
            discrete[name] = arr
        elif name.startswith('joint_'):
            joints[name] = arr
        else:
            continuous[name] = arr
    quaternion = None
    if has_quat:
        quaternion = np.asarray(quat_values, dtype=np.float64)
    return ArmTrack(arm_id=arm_id, timestamps_ns=ts_arr, pc_timestamps_ns=pc_arr,
                    continuous=continuous, quaternion=quaternion,
                    discrete=discrete, joints=joints)


def load_arm_tracks(manifest: SessionManifest, session_dir: Path) -> dict[int, ArmTrack]:
    spec = manifest.robot_stream
    if spec is None:
        return {}
    arms = list((spec.metadata or {}).get('arms') or [])
    per_arm = sl.find_per_arm_robot_pose_csvs(Path(session_dir))
    if not arms:
        arms = sorted(per_arm)
    tracks: dict[int, ArmTrack] = {}
    for arm in arms:
        path = per_arm.get(int(arm))
        if path is None:
            continue
        tracks[int(arm)] = load_arm_track(path, int(arm))
    if not tracks:
        raise AlignmentError(f'{session_dir}: no robot pose CSV found')
    return tracks


def build_alignment(
    session_dir: str | Path,
    manifest: SessionManifest,
    *,
    offsets_ns: dict[str, int] | None = None,
    max_match_gap_ns: int | None = None,
    include_joints: bool = True,
    required_robot_signals: Iterable[str] = (),
    row_window: tuple[int, int] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> AlignmentResult:
    """Load the selected tracks and build one alignment grid."""
    session = Path(session_dir)
    eyes, wrists = camera_groups(manifest)
    tracks = load_arm_tracks(manifest, session)
    clock_fit = fit_clock_from_robots(tracks)
    if progress_cb:
        progress_cb('robot', len(tracks), max(1, len(tracks)))
    camera_tracks = {sid: load_camera_track(session, manifest.require(sid))
                     for sid in (*eyes, *wrists)}
    if progress_cb:
        progress_cb('cameras', len(camera_tracks), len(camera_tracks))
    return align_tracks(
        manifest, tracks, camera_tracks, clock_fit,
        offsets_ns=offsets_ns, max_match_gap_ns=max_match_gap_ns,
        include_joints=include_joints,
        required_robot_signals=required_robot_signals, row_window=row_window, progress_cb=progress_cb)
