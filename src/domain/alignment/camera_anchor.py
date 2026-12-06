"""Camera and robot clock mapping, reference grids and timestamp matching."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from domain.alignment.columns import stream_column_key
from domain.alignment.camera_pairs import pair_frame_indices, pair_midpoints
from domain.alignment.matching import (
    ClockFit, fit_linear_clock, identity_fit, nearest_index,
)
from domain.constants import ARMS, CAMERA_MATCH_GAP_NS
from domain.quality import Flags
from domain.robot_signals import ORIENTATION_COLUMNS, robot_signal_errors
from domain.session import SessionManifest
from domain.timeline import MIN_TIMESTAMP_NS, MAX_TIMESTAMP_NS


DISCRETE_COLUMNS = ('instrument_type', 'energy_instrument_status')


class AlignmentError(ValueError):
    """Alignment inputs are missing or inconsistent."""


@dataclass
class CameraTrack:
    """Frame metadata of one image stream."""

    stream_id: str
    path: Path
    frame_indices: np.ndarray
    source_timestamps_ns: np.ndarray
    filenames: list[str]
    clock_domain: str = 'host_pc'
    device_timestamps_ns: np.ndarray | None = None
    timestamp_kind: str = ''
    camera_clock_fit: ClockFit | None = None
    exposure_start_host_ns: np.ndarray | None = None
    exposure_start_device_ns: np.ndarray | None = None
    soft_trigger: bool = False
    omitted_frames: int = 0

    @property
    def frame_count(self) -> int:
        return int(self.source_timestamps_ns.size)

    def sample_id(self, index: int) -> str:
        raw = int(self.frame_indices[index])
        return f'{raw:06d}'


@dataclass
class ArmTrack:
    """Raw, time-ordered robot samples for one arm."""

    arm_id: int
    timestamps_ns: np.ndarray
    pc_timestamps_ns: np.ndarray | None = None
    continuous: dict[str, np.ndarray] = field(default_factory=dict)
    quaternion: np.ndarray | None = None
    discrete: dict[str, np.ndarray] = field(default_factory=dict)
    joints: dict[str, np.ndarray] = field(default_factory=dict)

    @property
    def frame_count(self) -> int:
        return int(self.timestamps_ns.size)

    def nearest_sample(self, t_ns: int, *, max_gap_ns: int | None = None
                       ) -> tuple[int | None, str | None]:
        """Select one recorded row, with ties going to the earlier sample."""
        ts = self.timestamps_ns
        if not ts.size or t_ns < ts[0] or t_ns > ts[-1]:
            return None, Flags.OUTSIDE_ROBOT_COVERAGE
        index, error = nearest_index(ts, t_ns)
        if max_gap_ns is not None and error > max_gap_ns:
            return None, Flags.MATCH_GAP_EXCEEDED
        return index, None

    def sample_values(self, index: int) -> dict[str, float]:
        values = {name: float(column[index])
                  for signals in (self.continuous, self.discrete, self.joints)
                  for name, column in signals.items()}
        if self.quaternion is not None:
            values.update(zip(ORIENTATION_COLUMNS, map(float, self.quaternion[index])))
        return values


@dataclass
class AlignmentResult:
    """Rows plus provenance of one alignment build."""

    rows: list[dict[str, Any]]
    stats: dict[str, Any]
    streams: tuple[str, ...]
    clock_fit: ClockFit
    grid_timestamps_ns: list[int] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)


def fit_clock_from_robots(tracks: dict[int, ArmTrack]) -> ClockFit:
    """Fit the PC -> PLC model on the arm with most paired samples."""
    candidates = [(len(t.timestamps_ns), t) for t in tracks.values()
                  if t.pc_timestamps_ns is not None]
    if not candidates:
        return identity_fit()
    _, track = max(candidates, key=lambda item: item[0])
    pc = track.pc_timestamps_ns
    plc = track.timestamps_ns
    if pc is None or np.array_equal(pc, plc):
        return identity_fit(samples=int(plc.size))
    return fit_linear_clock(pc, plc)


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

_stream_key = stream_column_key


def camera_groups(manifest: SessionManifest) -> tuple[tuple[str, str], tuple[str, str]]:
    eyes = manifest.streams_of_role('endoscope')
    wrists = manifest.streams_of_role('wrist')
    left = next((spec for spec in eyes if spec.side == 'left'), None)
    right = next((spec for spec in eyes if spec.side == 'right'), None)
    arm1 = next((spec for spec in wrists if spec.arm_id == 1), None)
    arm3 = next((spec for spec in wrists if spec.arm_id == 3), None)
    if len(eyes) != 2 or len(wrists) != 2 or None in (left, right, arm1, arm3):
        raise AlignmentError('alignment requires a left/right endoscope and Arm1/Arm3 wrist cameras')
    if not left.stereo_group or left.stereo_group != right.stereo_group:
        raise AlignmentError('the two endoscope streams must declare one stereo group')
    return (left.id, right.id), (arm1.id, arm3.id)


def plc_timestamps(host: np.ndarray, clock_fit: ClockFit) -> np.ndarray:
    return np.asarray([clock_fit.predict_ns(int(t)) for t in host], dtype=np.int64)


def endoscope_pairs(first: CameraTrack, second: CameraTrack,
                    clock_fit: ClockFit) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    a, b = first.source_timestamps_ns, second.source_timestamps_ns
    i, j = pair_frame_indices(a, b)
    return i, j, plc_timestamps(pair_midpoints(a[i], b[j]), clock_fit)


def align_tracks(
    manifest: SessionManifest,
    tracks: dict[int, ArmTrack],
    camera_tracks: dict[str, CameraTrack],
    clock_fit: ClockFit,
    *,
    offsets_ns: dict[str, int] | None = None,
    max_match_gap_ns: int | None = None,
    include_joints: bool = False,
    required_robot_signals: Iterable[str] = (),
    row_window: tuple[int, int] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> AlignmentResult:
    """Build one PLC row per wrist pair and attach unique endoscope pairs."""
    eyes, wrists = camera_groups(manifest)
    camera_ids = (*eyes, *wrists)
    anchor_id = wrists[0]
    offsets = {key: int(value) for key, value in (offsets_ns or {}).items()}
    shift = offsets.get(eyes[0], 0)
    if (offsets.get(eyes[1], 0) != shift
            or any(value for sid, value in offsets.items() if sid not in eyes)):
        raise AlignmentError('only a shared endoscope offset may be applied')
    for sid in camera_ids:
        if sid not in camera_tracks or not camera_tracks[sid].frame_count:
            raise AlignmentError(f'camera track is missing or empty: {sid}')
    if not tracks or any(not track.frame_count for track in tracks.values()):
        raise AlignmentError('robot state tracks are required')
    automatic = {sid: plc_timestamps(camera_tracks[sid].source_timestamps_ns, clock_fit)
                 for sid in camera_ids}
    starts = {}
    midpoints = {}
    for sid in wrists:
        start_times = camera_tracks[sid].exposure_start_host_ns
        if (start_times is None or camera_tracks[sid].exposure_start_device_ns is None
                or camera_tracks[sid].device_timestamps_ns is None):
            raise AlignmentError(f'{sid}: exposure start and end timestamps are required')
        starts[sid] = plc_timestamps(start_times, clock_fit)
        midpoints[sid] = pair_midpoints(starts[sid], automatic[sid])

    if all(camera_tracks[sid].soft_trigger for sid in wrists):
        wrist_pairing_basis = 'exposure_start'
        wrist1, wrist3 = pair_frame_indices(*(camera_tracks[sid].exposure_start_host_ns for sid in wrists))
        reference_grid = np.asarray([
            sum(int(t) for t in (starts[wrists[0]][i], starts[wrists[1]][j],
                                 automatic[wrists[0]][i], automatic[wrists[1]][j])) // 4
            for i, j in zip(wrist1, wrist3)
        ], dtype=np.int64)
    else:
        wrist_pairing_basis = 'exposure_midpoint'
        # With varying exposure lengths, midpoint order can differ from start order.
        orders = [np.argsort(midpoints[sid], kind='stable') for sid in wrists]
        first, second = [midpoints[sid][order] for sid, order in zip(wrists, orders)]
        i, j = pair_frame_indices(first, second)
        wrist1, wrist3 = orders[0][i], orders[1][j]
        reference_grid = pair_midpoints(first[i], second[j])
    eye_left, eye_right, eye_reference = endoscope_pairs(*(camera_tracks[sid] for sid in eyes), clock_fit)
    if not len(wrist1) or not len(eye_left):
        raise AlignmentError('both camera groups must contain at least one complete frame pair')

    if np.any(reference_grid[1:] <= reference_grid[:-1]):
        raise AlignmentError('wrist exposure-midpoint times must be strictly increasing')
    wrist_pair_count = len(reference_grid)
    robot_first = max(int(track.timestamps_ns[0]) for track in tracks.values())
    robot_last = min(int(track.timestamps_ns[-1]) for track in tracks.values())
    overlap = (reference_grid >= robot_first) & (reference_grid <= robot_last)
    if not overlap.any():
        raise AlignmentError('wrist frame pairs do not overlap the robot recording')
    reference_grid, wrist1, wrist3 = reference_grid[overlap], wrist1[overlap], wrist3[overlap]
    if (not MIN_TIMESTAMP_NS <= shift <= MAX_TIMESTAMP_NS or any(
            int(automatic[sid][0]) + shift < MIN_TIMESTAMP_NS
            or int(automatic[sid][-1]) + shift > MAX_TIMESTAMP_NS for sid in eyes)):
        raise AlignmentError('endoscope offset exceeds the signed 64-bit nanosecond range')
    eye_aligned = eye_reference + np.int64(shift)
    matched_wrist, matched_eye = pair_frame_indices(reference_grid, eye_aligned, CAMERA_MATCH_GAP_NS)
    eye_for_wrist = dict(zip(matched_wrist.tolist(), matched_eye.tolist()))
    matching_strategy = 'monotonic_unique_pairs'
    n = len(reference_grid)
    start, end = (0, n) if row_window is None else (
        max(0, int(row_window[0])), min(n, int(row_window[1])))
    if end <= start:
        raise AlignmentError(f'empty row window [{start}, {end}) for {n} rows')

    keys = {sid: _stream_key(sid) for sid in manifest.stream_ids}
    duplicate_keys = {k for k in keys.values() if list(keys.values()).count(k) > 1}
    if duplicate_keys:
        raise AlignmentError(f'stream column key collision: {sorted(duplicate_keys)}')

    rows: list[dict[str, Any]] = []
    camera_errors: dict[str, list[float]] = {sid: [] for sid in camera_ids}
    camera_to_anchor_errors: dict[str, list[float]] = {sid: [] for sid in camera_ids}
    unpaired = {sid: 0 for sid in camera_ids}
    pose_valid_rows = 0
    valid_rows = 0
    invalid_robot_fields: dict[str, int] = {}
    required_robot_signals = tuple(required_robot_signals)
    ref_track = max(tracks.values(), key=lambda track: track.frame_count, default=None)
    robot_spec = manifest.robot_stream

    camera_spreads: list[float] = []
    for i in range(start, end):
        t = int(reference_grid[i])
        row: dict[str, Any] = {
            'timeline_timestamp_ns': t,
            'grid_row': i,
            'anchor_stream_id': anchor_id,
        }

        flags: list[str] = []
        all_streams_ok = True
        wrist_indices = (int(wrist1[i]), int(wrist3[i]))
        selected_indices = dict(zip(wrists, wrist_indices))
        eye_pair = eye_for_wrist.get(i)
        if eye_pair is not None:
            selected_indices.update(zip(eyes, (int(eye_left[eye_pair]), int(eye_right[eye_pair]))))
        eye_time = int(eye_aligned[eye_pair]) if eye_pair is not None else None
        row['wrist_reference_timestamp_ns'] = t
        row['endoscope_reference_timestamp_ns'] = eye_time
        row['endoscope_auto_reference_timestamp_ns'] = (
            int(eye_reference[eye_pair]) if eye_pair is not None else None)
        for sid in camera_ids:
            track = camera_tracks[sid]
            key = keys[sid]
            is_wrist = sid in wrists
            j = selected_indices.get(sid)
            if j is None:
                row[f'{key}.in_range'] = False
                row[f'{key}.gap_ok'] = False
                row[f'{key}.pair_missing'] = True
                unpaired[sid] += 1
                all_streams_ok = False
                if Flags.UNPAIRED_CAMERA_FRAME not in flags:
                    flags.append(Flags.UNPAIRED_CAMERA_FRAME)
                continue
            pair_time = t if is_wrist else eye_time
            err_ms = abs(pair_time - t) / 1e6
            host_ns = int(track.source_timestamps_ns[j])
            source_ns = int(track.device_timestamps_ns[j]) if is_wrist else host_ns
            auto_ns = int(automatic[sid][j])
            offset = 0 if is_wrist else shift
            final_ns = auto_ns + offset
            row[f'{key}.source_sample_id'] = track.sample_id(j)
            row[f'{key}.filename'] = track.filenames[j]
            row[f'{key}.source_timestamp_ns'] = source_ns
            row[f'{key}.timestamp_kind'] = track.timestamp_kind
            row[f'{key}.host_timestamp_ns'] = host_ns
            row[f'{key}.auto_timestamp_ns'] = auto_ns
            row[f'{key}.manual_offset_ns'] = offset
            row[f'{key}.aligned_timestamp_ns'] = final_ns
            row[f'{key}.pair_reference_timestamp_ns'] = pair_time
            row[f'{key}.match_error_ms'] = err_ms
            row[f'{key}.camera_match_error_ms'] = err_ms
            row[f'{key}.in_range'] = True
            row[f'{key}.gap_ok'] = True
            row[f'{key}.interpolation'] = 'locked_pair'
            if is_wrist:
                row[f'{key}.exposure_start_device_timestamp_ns'] = int(track.exposure_start_device_ns[j])
                row[f'{key}.exposure_start_timestamp_ns'] = int(starts[sid][j])
                row[f'{key}.exposure_end_timestamp_ns'] = auto_ns
                row[f'{key}.exposure_midpoint_timestamp_ns'] = int(midpoints[sid][j])
            if sid == anchor_id:
                row.update(anchor_sample_id=track.sample_id(j),
                           anchor_frame_idx=int(track.frame_indices[j]),
                           anchor_filename=track.filenames[j],
                           anchor_source_timestamp_ns=source_ns,
                           anchor_auto_timestamp_ns=t,
                           anchor_aligned_timestamp_ns=t,
                           anchor_timestamp_ns_pc=host_ns,
                           anchor_timestamp_ns_auto=t,
                           anchor_timestamp_ns_plc=t,
                           anchor_manual_offset_ns=0)
            camera_errors[sid].append(err_ms)
            camera_to_anchor_errors[sid].append(err_ms)
        spread_ns = abs(eye_time - t) if eye_time is not None else None
        row['camera_spread_ns'] = spread_ns
        row['camera_spread_ms'] = spread_ns / 1e6 if spread_ns is not None else None
        if spread_ns is not None:
            camera_spreads.append(spread_ns / 1e6)

        robot_values: dict[str, Any] = {}
        invalid_fields = []
        pose_valid = True
        robot_sample_id = ''
        robot_source_ts = None
        for arm_id in sorted(set(ARMS) | tracks.keys()):
            prefix = f'arm{arm_id}_'
            row[prefix + 'source_timestamp_ns'] = None
            row[prefix + 'source_sample_index'] = None
            track = tracks.get(arm_id)
            if track is None:
                invalid_fields.append(prefix + 'missing')
                continue
            index, match_flag = track.nearest_sample(t, max_gap_ns=max_match_gap_ns)
            if index is None:
                if match_flag and match_flag not in flags:
                    flags.append(match_flag)
                pose_valid = False
                continue
            source_ts = int(track.timestamps_ns[index])
            row[prefix + 'source_timestamp_ns'] = source_ts
            row[prefix + 'source_sample_index'] = index
            if track is ref_track:
                robot_sample_id = f'arm{arm_id}:{index:09d}'
                robot_source_ts = source_ts
            values = track.sample_values(index)
            invalid_fields.extend(prefix + name for name in
                                  robot_signal_errors(values, additional=required_robot_signals))
            for name, value in values.items():
                if name.startswith('joint_') and not include_joints and name not in required_robot_signals:
                    continue
                robot_values[prefix + name] = value
        if invalid_fields:
            pose_valid = False
            flags.append(Flags.INVALID_STATE)
            for name in invalid_fields:
                invalid_robot_fields[name] = invalid_robot_fields.get(name, 0) + 1
        if not tracks:
            pose_valid = False
            if Flags.MISSING_STREAM not in flags:
                flags.append(Flags.MISSING_STREAM)
        row.update(robot_values)
        if robot_spec is not None:
            robot_key = keys[robot_spec.stream_id]
            row[f'{robot_key}.source_sample_id'] = robot_sample_id
            row[f'{robot_key}.source_timestamp_ns'] = robot_source_ts
            row[f'{robot_key}.auto_timestamp_ns'] = robot_source_ts
            row[f'{robot_key}.manual_offset_ns'] = 0
            row[f'{robot_key}.aligned_timestamp_ns'] = robot_source_ts
            row[f'{robot_key}.match_error_ms'] = (
                None if robot_source_ts is None else abs(robot_source_ts - t) / 1e6)
            row[f'{robot_key}.in_range'] = pose_valid
            row[f'{robot_key}.gap_ok'] = pose_valid
            row[f'{robot_key}.interpolation'] = 'nearest'
        row['pose_valid'] = bool(pose_valid)
        row['invalid_robot_fields'] = ';'.join(invalid_fields)
        row['all_cameras_valid'] = bool(all_streams_ok)
        if pose_valid:
            pose_valid_rows += 1
        valid = bool(pose_valid and all_streams_ok)
        row['valid'] = valid
        row['quality_flags'] = ';'.join(flags)
        if valid:
            valid_rows += 1
        rows.append(row)

    if progress_cb:
        progress_cb('grid', len(rows), len(rows))

    evaluated = len(rows)
    stats: dict[str, Any] = {
        'anchor_stream_id': anchor_id,
        'anchor_rows': n,
        'anchor_sampling': 'wrist_exposure_mean',
        'wrist_pairing_basis': wrist_pairing_basis,
        'matching_strategy': matching_strategy,
        'robot_matching': 'nearest',
        'locked_frame_pairs': {'|'.join(eyes): len(eye_left), '|'.join(wrists): wrist_pair_count},
        'omitted_camera_frames': {sid: camera_tracks[sid].omitted_frames for sid in camera_ids},
        'unpaired_camera_rows': unpaired,
        'camera_spread_ms': {
            'mean': float(np.mean(camera_spreads)) if camera_spreads else 0.0,
            'median': float(np.median(camera_spreads)) if camera_spreads else 0.0,
            'p95': float(np.percentile(camera_spreads, 95)) if camera_spreads else 0.0,
            'max': float(np.max(camera_spreads)) if camera_spreads else 0.0,
            'count': len(camera_spreads),
        },
        'evaluated_rows': evaluated,
        'row_window': [start, end],
        'pose_valid_rows': pose_valid_rows,
        'valid_rows': valid_rows,
        'coverage': valid_rows / evaluated if evaluated else 0.0,
        'pose_coverage': pose_valid_rows / evaluated if evaluated else 0.0,
        'invalid_robot_fields': invalid_robot_fields,
        'camera_error_ms': {},
        'camera_to_anchor_error_ms': {},
        'camera_clocks': {
            sid: {'timestamp_kind': track.timestamp_kind,
                  'samples': track.camera_clock_fit.samples,
                  'slope': track.camera_clock_fit.slope,
                  **track.camera_clock_fit.diagnostics}
            for sid, track in camera_tracks.items() if track.camera_clock_fit is not None
        },
        'clock_fit': {
            'slope': clock_fit.slope,
            'intercept_ns': clock_fit.intercept,
            'samples': clock_fit.samples,
            'residual_std_ms': clock_fit.residual_std / 1e6,
            'residual_max_abs_ms': clock_fit.residual_max_abs / 1e6,
            'identity': clock_fit.is_identity(),
        },
        'offsets_ns': dict(offsets),
        'max_match_gap_ns': max_match_gap_ns,
        'camera_max_match_gap_ns': CAMERA_MATCH_GAP_NS,
        'streams': list(manifest.stream_ids),
    }
    for metric, samples in (('camera_error_ms', camera_errors),
                            ('camera_to_anchor_error_ms', camera_to_anchor_errors)):
        for sid, errors in samples.items():
            if not errors:
                continue
            arr = np.asarray(errors, dtype=np.float64)
            stats[metric][sid] = {
                'mean': float(np.mean(arr)),
                'median': float(np.median(arr)),
                'p95': float(np.percentile(arr, 95)),
                'max': float(np.max(arr)),
                'count': int(arr.size),
            }
    return AlignmentResult(rows=rows, stats=stats,
                           streams=tuple(sid for sid in camera_ids if sid != anchor_id),
                           clock_fit=clock_fit,
                           grid_timestamps_ns=[int(r['timeline_timestamp_ns'])
                                               for r in rows])
