"""Read alignment tracks from a session and build the reference grid."""
from __future__ import annotations

import csv
import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterable

import numpy as np
import pandas as pd

from domain.alignment.camera_anchor import (
    AlignmentError, AlignmentResult, ArmTrack, CameraTrack, DISCRETE_COLUMNS,
    align_tracks, prepare_alignment, camera_groups, fit_clock_from_robots,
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
    track = _camera_track(session_dir, spec)
    # Shallow copies isolate the two dictionaries of immutable keys and positions.
    indices = (track.frame_positions, track.filename_positions)
    return deepcopy(track, {id(index): index.copy() for index in indices})


def camera_sample_lookup(session_dir: Path, spec: StreamSpec):
    track = _camera_track(session_dir, spec)
    return (track.path, tuple(track.filenames), MappingProxyType(track.frame_positions),
            MappingProxyType(track.filename_positions))


def _camera_track(session_dir: Path, spec: StreamSpec) -> CameraTrack:
    session = Path(session_dir).resolve()
    path = (session / spec.path / 'metadata.csv').resolve()
    if not path.is_relative_to(session) or not path.is_file():
        raise AlignmentError(f'{spec.stream_id}: camera metadata is unavailable')
    wrist = spec.role == 'wrist'
    latch = path.with_name('clock_sync.csv')
    return _camera(_fingerprint(path), spec.stream_id, wrist,
                   _fingerprint(latch) if wrist and latch.is_file() else None)


def _fingerprint(path):
    stat = path.stat()
    return path.resolve(), stat.st_size, stat.st_mtime_ns


def _integers(column, parse=int):
    """Keep integer precision even when malformed rows need a nullable mask."""
    if column.dtype == np.int64:
        return column
    try:
        return column.astype('int64')
    except (TypeError, ValueError, OverflowError):
        def optional(raw):
            try:
                return parse(raw)
            except (TypeError, ValueError, OverflowError):
                return None
        return pd.Series(pd.array([optional(raw) for raw in column], dtype='Int64'),
                         index=column.index)


def _read_table(path, fields=None):
    try:
        return pd.read_csv(path, engine='c', encoding='utf-8-sig', dtype=str,
                           keep_default_na=False, index_col=False,
                           usecols=None if fields is None else lambda c: c in fields)
    except pd.errors.EmptyDataError:
        return pd.DataFrame()
    except pd.errors.ParserError:
        # DictReader tolerates ragged legacy rows. Keep only named signal columns.
        with path.open(encoding='utf-8-sig', newline='') as fh:
            reader = csv.DictReader(fh)
            return pd.DataFrame(reader, columns=reader.fieldnames, dtype=object)


@lru_cache(maxsize=24)
def _camera(fingerprint, stream_id, wrist, latch_fingerprint):
    path = fingerprint[0]
    fields = {'index', 'clock_offset_ns', 'pc_arrival_ns', 'timestamp_frequency_hz',
              'exposure_start_ticks', 'device_timestamp_ns', 'filename', 'timestamp_kind',
              'trigger_mode'}
    table = _read_table(path, fields)

    valid = np.ones(len(table), dtype=bool)

    def integers(name, *, default_zero=False):
        if name not in table:
            if not default_zero:
                valid.fill(False)
            return np.zeros(len(table), dtype=np.int64)
        column = table[name]
        if default_zero:
            column = column.replace('', '0')
        values = _integers(column)
        if values.dtype != np.int64:
            valid[:] &= values.notna().to_numpy()
        return values.to_numpy(dtype=np.int64, na_value=0)

    indices = integers('index')
    offsets = integers('clock_offset_ns', default_zero=True)
    if wrist:
        hz = integers('timestamp_frequency_hz')
        ticks = integers('exposure_start_ticks')
        ends = integers('device_timestamp_ns')
        # Divide out a common tick frequency before multiplying where possible.
        if len(hz) and hz[0] > 0 and np.all(hz == hz[0]) and 1_000_000_000 % hz[0] == 0:
            scale = 1_000_000_000 // hz[0]
            safe = np.all((ticks >= 0) & (ticks <= np.iinfo(np.int64).max // scale))
            starts = (ticks if safe else ticks.astype(object)) * scale
        else:
            starts = ticks.astype(object) * 1_000_000_000 // np.maximum(hz, 1)
        valid &= (hz > 0) & (ticks > 0) & (ends > starts)
        valid &= ('timestamp_kind' in table and
                  table['timestamp_kind'].to_numpy() == 'mvs_exposure_end')
    else:
        arrivals = integers('pc_arrival_ns')
        starts = ends = arrivals if not offsets.any() else arrivals.astype(object) + offsets
    valid &= 'filename' in table
    order = np.flatnonzero(valid)
    if not order.size:
        expected = 'exposure start and end' if wrist else 'PC image arrival'
        raise AlignmentError(f'{stream_id}: no usable {expected} timestamps in {path.name}')
    if wrist and np.any(offsets[order] != offsets[order[0]]):
        raise AlignmentError(f'{stream_id}: acquisition clock offset changed during recording')
    filenames = table['filename'].to_numpy()
    if np.any(starts[order[1:]] <= starts[order[:-1]]):
        order = order[np.lexsort((filenames[order], indices[order], ends[order], starts[order]))]
    starts, ends, indices = (values[order].astype(np.int64) for values in (starts, ends, indices))
    filenames = filenames[order].tolist()
    fit = _wrist_clock_fit(path, int(offsets[order[0]])) if wrist else None
    omitted = len(table) - len(order)
    soft_trigger = (wrist and 'trigger_mode' in table and
                    bool(np.all(table['trigger_mode'].to_numpy()[order] == 'action')))
    return CameraTrack(
        stream_id=stream_id, path=path.parent,
        frame_indices=np.asarray(indices, dtype=np.int64),
        source_timestamps_ns=fit.predict_ns_array(ends) if fit else ends,
        filenames=list(filenames), clock_domain='host_pc',
        device_timestamps_ns=np.asarray(ends, dtype=np.int64) if wrist else None,
        timestamp_kind='mvs_exposure_end' if wrist else 'pc_image_arrival',
        camera_clock_fit=fit,
        exposure_start_host_ns=fit.predict_ns_array(starts) if fit else None,
        exposure_start_device_ns=np.asarray(starts, dtype=np.int64) if wrist else None,
        soft_trigger=soft_trigger,
        omitted_frames=omitted,
    )


def load_arm_track(path: Path, arm_id: int) -> ArmTrack:
    if not path.is_file():
        raise AlignmentError(f'robot data not found: {path}')
    return deepcopy(_arm(_fingerprint(path), arm_id))


@lru_cache(maxsize=12)
def _arm(fingerprint, arm_id):
    path = fingerprint[0]
    # The C parser handles the common all-numeric signal table in one pass.
    # Keep timestamps as text so invalid fields cannot promote epoch ns to floats.
    try:
        names = pd.read_csv(path, nrows=0, encoding='utf-8-sig').columns
        types = {name: str if name in ('arm', 'timestamp_ns', 'timestamp_ns_pc')
                 else np.float64 for name in names}
        table = pd.read_csv(path, engine='c', encoding='utf-8-sig', dtype=types,
                            float_precision='round_trip', keep_default_na=False)
    except (pd.errors.EmptyDataError, ValueError):
        table = _read_table(path)
    if 'arm' in table:
        table = table.loc[(_integers(table.pop('arm')) == arm_id).fillna(False)]
    stamps = _integers(table.get('timestamp_ns', pd.Series(dtype=str)), parse_ns)
    stamps = stamps.dropna().sort_values(kind='stable')
    if stamps.empty:
        raise AlignmentError(f'{path}: no usable robot rows')
    table = table.loc[stamps.index].drop(columns='timestamp_ns')
    pc = (_integers(table.pop('timestamp_ns_pc'), parse_ns).fillna(stamps)
          if 'timestamp_ns_pc' in table else stamps)
    ts_arr, pc_arr = (col.to_numpy(dtype=np.int64) for col in (stamps, pc))
    continuous, discrete, joints = {}, {}, {}
    values = {}
    for name, col in table.items():
        try:
            arr = col.to_numpy(dtype=np.float64)
        except ValueError:
            def number(raw):
                try:
                    return float(raw)
                except (ValueError, TypeError):
                    return np.nan
            arr = col.map(number).to_numpy(dtype=np.float64)
        if name in ORIENTATION_COLUMNS:
            values[name] = arr
        elif name in DISCRETE_COLUMNS:
            discrete[name] = arr
        elif name.startswith('joint_'):
            joints[name] = arr
        else:
            continuous[name] = arr
    quaternion = (np.column_stack([values[c] for c in ORIENTATION_COLUMNS])
                  if len(values) == len(ORIENTATION_COLUMNS) else None)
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
    required_robot_signals = tuple(required_robot_signals)
    paths = [(session / manifest.require(sid).path / name)
             for sid in (*eyes, *wrists) for name in ('metadata.csv', 'clock_sync.csv')]
    paths.extend(sl.find_per_arm_robot_pose_csvs(session).values())
    paths.append(session / 'session.json')
    fingerprints = tuple(_fingerprint(path) for path in paths if path.is_file())
    tracks, camera_tracks, clock_fit, prepared = _prepared(
        session.resolve(), json.dumps(manifest.to_dict()), fingerprints,
        max_match_gap_ns, required_robot_signals, include_joints)
    if progress_cb:
        progress_cb('robot', len(tracks), max(1, len(tracks)))
        progress_cb('cameras', len(camera_tracks), len(camera_tracks))
    result = align_tracks(
        manifest, tracks, camera_tracks, clock_fit,
        prepared=prepared, offsets_ns=offsets_ns, max_match_gap_ns=max_match_gap_ns,
        include_joints=include_joints,
        required_robot_signals=required_robot_signals, row_window=row_window, progress_cb=progress_cb)

    result.clock_fit = deepcopy(clock_fit)
    return result


@lru_cache(maxsize=3)
def _prepared(session, manifest_json, fingerprints, gap, required, joints):
    manifest = SessionManifest.from_dict(json.loads(manifest_json))
    tracks = load_arm_tracks(manifest, session)
    fit = fit_clock_from_robots(tracks)
    eyes, wrists = camera_groups(manifest)
    cameras = {sid: load_camera_track(session, manifest.require(sid)) for sid in (*eyes, *wrists)}
    prepared = prepare_alignment(manifest, tracks, cameras, fit, gap, required, joints)
    return tracks, cameras, fit, prepared
