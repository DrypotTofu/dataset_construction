"""Read alignment tracks from a session and build the reference grid."""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Callable, Iterable

import numpy as np

from domain.alignment.camera_anchor import (
    AlignmentError, AlignmentResult, ArmTrack, CameraTrack, DISCRETE_COLUMNS,
    align_tracks, fit_clock_from_robots, resolve_streams,
)
from domain.alignment.matching import ClockFit, fit_linear_clock, unwrap_quaternions
from domain.robot_signals import ORIENTATION_COLUMNS
from domain.session import SessionManifest
from domain.streams import StreamSpec
from domain.timeline import parse_ns
from infrastructure.persistence import session_layout as sl
from infrastructure.persistence.session_reader import build_session_manifest


def _camera_clock_fit(path: Path, device: list[int], arrivals: list[int],
                      kind: str, offset: int) -> ClockFit:
    if kind.startswith('mvs_'):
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
    else:
        buckets: dict[int, tuple[int, int]] = {}
        origin = min(device)
        for dev, host in zip(device, arrivals):
            key = (dev - origin) // 1_000_000_000
            old = buckets.get(key)
            if old is None or host - dev < old[1] - old[0]:
                buckets[key] = (dev, host)
        samples = sorted(buckets.values())
        diagnostics = {'capture_latency_uncalibrated': 1.0}
    dev, host = min(samples, key=lambda item: item[1] - item[0])
    if samples[-1][0] - samples[0][0] >= 4_000_000_000:
        x, y = (np.asarray(column, dtype=np.int64) for column in zip(*samples))
        fit = fit_linear_clock(x, y)
        if 0.999 <= fit.slope <= 1.001:
            fit.diagnostics.update(diagnostics)
            return fit
        if kind.startswith('mvs_'):
            raise AlignmentError(f'{path}: unstable MVS device clock fit')
    return ClockFit(1.0, host - dev, samples=len(samples), x_origin=dev,
                    y_origin=host, diagnostics=diagnostics)


def _read_camera_metadata(path: Path, kind: str = '',
                          capture_delay_ns: int | None = None) -> CameraTrack:
    if not path.is_file():
        raise AlignmentError(f'camera metadata not found: {path}')
    indices: list[int] = []
    timestamps: list[int] = []
    filenames: list[str] = []
    device: list[int] = []
    arrivals: list[int] = []
    offset = 0
    with open(path, encoding='utf-8-sig', newline='') as fh:
        for row in csv.DictReader(fh):
            try:
                ts = parse_ns(row['timestamp_ns'])
            except (KeyError, TypeError, ValueError):
                continue
            try:
                index = int(float(row.get('index', len(indices))))
            except (TypeError, ValueError):
                index = len(indices)
            indices.append(index)
            timestamps.append(ts)
            filenames.append(str(row.get('filename', '')))
            if kind:
                try:
                    if row['timestamp_kind'] != kind:
                        raise ValueError('timestamp kind mismatch')
                    offset = int(row.get('clock_offset_ns') or 0)
                    if kind == 'hws_capture_frame':
                        device.append(int(row['device_timestamp_100ns']) * 100)
                        arrivals.append(int(row['pc_arrival_ns']) + offset)
                    else:
                        device.append(int(row['device_timestamp_ns']))
                except (KeyError, ValueError) as exc:
                    raise AlignmentError(f'{path}: invalid hardware timestamp for frame {index}') from exc
    if not timestamps:
        raise AlignmentError(f'{path}: no usable rows')
    fit = _camera_clock_fit(path, device, arrivals, kind, offset) if kind else None
    if fit:
        if kind == 'hws_capture_frame' and capture_delay_ns is not None:
            fit.diagnostics.pop('capture_latency_uncalibrated', None)
            fit.diagnostics['applied_capture_delay_ms'] = capture_delay_ns / 1e6
        timestamps = [fit.predict_ns(t) - (capture_delay_ns or 0) for t in device]
    order = sorted(range(len(timestamps)), key=timestamps.__getitem__)
    return CameraTrack(
        stream_id=path.parent.name,
        path=path.parent,
        frame_indices=np.asarray([indices[i] for i in order], dtype=np.int64),
        source_timestamps_ns=np.asarray([timestamps[i] for i in order],
                                        dtype=np.int64),
        filenames=[filenames[i] for i in order],
        device_timestamps_ns=np.asarray([device[i] for i in order], dtype=np.int64) if kind else None,
        timestamp_kind=kind,
        camera_clock_fit=fit,
    )


def load_camera_track(session_dir: Path, spec: StreamSpec) -> CameraTrack:
    kind = str(spec.metadata.get('timestamp_source') or '')
    if kind not in ('hws_capture_frame', 'mvs_exposure_end', 'mvs_device_frame'):
        kind = ''
    session = Path(session_dir).resolve()
    metadata_path = (session / spec.path / 'metadata.csv').resolve()
    if not metadata_path.is_relative_to(session):
        raise AlignmentError(f'{spec.stream_id}: camera metadata escapes the session directory')
    track = _read_camera_metadata(
        metadata_path, kind,
        spec.metadata.get('capture_delay_ns') if kind == 'hws_capture_frame' else None)
    track.stream_id = spec.stream_id
    track.clock_domain = 'host_pc' if track.camera_clock_fit else spec.clock_domain
    return track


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
        quaternion = unwrap_quaternions(np.asarray(quat_values, dtype=np.float64))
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
    anchor_stream_id: str | None = None,
    other_stream_ids: Iterable[str] | None = None,
    offsets_ns: dict[str, int] | None = None,
    max_match_gap_ns: int | None = None,
    target_fps: float | None = None,
    joint_match: bool = True,
    include_joints: bool = False,
    required_robot_signals: Iterable[str] = (),
    row_window: tuple[int, int] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> AlignmentResult:
    """Load the selected tracks and build one alignment grid."""
    session = Path(session_dir)
    streams, anchor_id, other_ids = resolve_streams(
        manifest, anchor_stream_id, other_stream_ids, context=str(session))
    tracks = load_arm_tracks(manifest, session)
    clock_fit = fit_clock_from_robots(tracks)
    if progress_cb:
        progress_cb('robot', len(tracks), max(1, len(tracks)))
    camera_tracks = {sid: load_camera_track(session, streams[sid])
                     for sid in (anchor_id, *other_ids)}
    if progress_cb:
        progress_cb('cameras', len(camera_tracks), len(camera_tracks))
    return align_tracks(
        manifest, anchor_id, other_ids, tracks, camera_tracks, clock_fit,
        offsets_ns=offsets_ns, max_match_gap_ns=max_match_gap_ns,
        target_fps=target_fps, joint_match=joint_match, include_joints=include_joints,
        required_robot_signals=required_robot_signals, row_window=row_window, progress_cb=progress_cb)


def build_default_alignment(
    session_dir: str | Path,
    *,
    anchor_stream_id: str | None = None,
    offsets_ns: dict[str, int] | None = None,
    max_match_gap_ns: int | None = 15_000_000,
    row_window: tuple[int, int] | None = None,
) -> AlignmentResult:
    """Convenience wrapper for the default v1 rig."""
    session = Path(session_dir)
    manifest = build_session_manifest(session)
    return build_alignment(session, manifest,
                           anchor_stream_id=anchor_stream_id,
                           offsets_ns=offsets_ns,
                           max_match_gap_ns=max_match_gap_ns,
                           row_window=row_window)
