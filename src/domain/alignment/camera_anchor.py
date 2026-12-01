"""Camera and robot clock mapping, reference grids and timestamp matching."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from domain.alignment.columns import stream_column_key
from domain.alignment.matching import (
    ClockFit, bracket, fit_linear_clock, identity_fit, interp_linear,
    joint_nearest_indices, nearest_index, slerp,
)
from domain.constants import ARMS
from domain.quality import Flags
from domain.robot_signals import ORIENTATION_COLUMNS, robot_signal_errors, valid_quaternion
from domain.session import SessionManifest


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

    @property
    def frame_count(self) -> int:
        return int(self.source_timestamps_ns.size)

    def sample_id(self, index: int) -> str:
        raw = int(self.frame_indices[index])
        return f'{raw:06d}'


@dataclass
class ArmTrack:
    """Robot samples of one arm with precomputed interpolation arrays."""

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

    def interpolate(self, t_ns: int, *, max_gap_ns: int | None = None
                    ) -> tuple[dict[str, Any] | None, list[str]]:
        """Interpolate every signal at ``t_ns``.

        Continuous signals use linear interpolation, orientation uses SLERP,
        discrete signals use nearest-neighbour.  No extrapolation.  Returns
        ``(values, flags)``; ``values is None`` when the timestamp is outside
        the arm coverage or the interpolation bracket exceeds ``max_gap_ns``.
        """
        ts = self.timestamps_ns
        if ts.size < 2 or t_ns < ts[0] or t_ns > ts[-1]:
            return None, [Flags.OUTSIDE_ROBOT_COVERAGE]
        br = bracket(ts, t_ns)
        if br is None:
            return None, [Flags.OUTSIDE_ROBOT_COVERAGE]
        i0, i1, alpha = br
        flags: list[str] = []
        if max_gap_ns is not None and (ts[i1] - ts[i0]) > max_gap_ns:
            return None, [Flags.MATCH_GAP_EXCEEDED]
        out: dict[str, Any] = {}
        for name, values in self.continuous.items():
            value = interp_linear(ts, values, t_ns, index=br)
            out[name] = value
        if self.quaternion is not None:
            q0, q1 = self.quaternion[i0], self.quaternion[i1]
            if valid_quaternion(q0) and valid_quaternion(q1):
                q = slerp(q0, q1, alpha)
                for name, value in zip(ORIENTATION_COLUMNS, q):
                    out[name] = float(value)
        nearest, err_ns = nearest_index(ts, t_ns)
        if max_gap_ns is not None and err_ns > max_gap_ns:
            flags.append(Flags.MATCH_GAP_EXCEEDED)
            for name in self.discrete:
                out[name] = None
        else:
            for name, values in self.discrete.items():
                out[name] = values[nearest]
        for name, values in self.joints.items():
            value = interp_linear(ts, values, t_ns, index=br)
            if value is not None:
                out[name] = value
        return out, flags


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


def _stereo_offsets(manifest: SessionManifest,
                    offsets: dict[str, int]) -> dict[str, int]:
    """Relative offset difference inside each stereo group (>0 = broken)."""
    out: dict[str, int] = {}
    for name, members in manifest.stereo_groups().items():
        values = {offsets.get(s.stream_id, 0) for s in members}
        if len(values) > 1:
            out[name] = max(values) - min(values)
    return out


def resolve_streams(manifest: SessionManifest, anchor_stream_id: str | None,
                    other_stream_ids: Iterable[str] | None, *, context: str):
    streams = {s.stream_id: s for s in manifest.streams}
    anchor_id = anchor_stream_id or (manifest.image_streams[0].stream_id
                                     if manifest.image_streams else None)
    if anchor_id is None:
        raise AlignmentError(f'{context}: manifest has no image stream')
    anchor_spec = streams.get(anchor_id)
    if anchor_spec is None:
        raise AlignmentError(f'{context}: unknown anchor stream {anchor_id!r}')

    if other_stream_ids is None:
        other_ids = [s.stream_id for s in manifest.image_streams
                     if s.stream_id != anchor_id]
    else:
        other_ids = [sid for sid in other_stream_ids if sid != anchor_id]
    for sid in other_ids:
        if sid not in streams:
            raise AlignmentError(f'{context}: unknown stream {sid!r}')

    return streams, anchor_id, other_ids


def align_tracks(
    manifest: SessionManifest,
    anchor_id: str,
    other_ids: list[str],
    tracks: dict[int, ArmTrack],
    camera_tracks: dict[str, CameraTrack],
    clock_fit: ClockFit,
    *,
    offsets_ns: dict[str, int] | None = None,
    max_match_gap_ns: int | None = None,
    target_fps: float | None = None,
    joint_match: bool = True,
    include_joints: bool = False,
    required_robot_signals: Iterable[str] = (),
    row_window: tuple[int, int] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> AlignmentResult:
    """Map timestamps into the reference clock and match the selected streams."""
    offsets = {key: int(value) for key, value in (offsets_ns or {}).items()}
    camera_ids = [anchor_id, *other_ids]
    for stream_id in camera_ids:
        track = camera_tracks.get(stream_id)
        if track is None or not len(track.source_timestamps_ns):
            raise AlignmentError(f'camera track is missing or empty: {stream_id}')
    for arm, track in tracks.items():
        if not len(track.timestamps_ns):
            raise AlignmentError(f'robot track is empty: arm {arm}')
    prefixes = [stream_column_key(stream_id) for stream_id in camera_ids]
    if len(set(prefixes)) != len(prefixes):
        raise AlignmentError('camera stream IDs map to duplicate alignment column names')

    def auto_timestamps(track: CameraTrack) -> np.ndarray:
        if track.clock_domain == 'host_pc':
            return np.asarray(
                [clock_fit.predict_ns(int(t)) for t in track.source_timestamps_ns],
                dtype=np.int64)
        return np.asarray(track.source_timestamps_ns, dtype=np.int64)

    automatic = {sid: auto_timestamps(track)
                 for sid, track in camera_tracks.items()}
    aligned = {sid: arr + np.int64(offsets.get(sid, 0))
               for sid, arr in automatic.items()}
    reference_grid = automatic[anchor_id]
    anchor_indices = np.arange(reference_grid.size, dtype=np.int64)
    if target_fps is not None:
        rate = Fraction(str(target_fps))
        period = 1_000_000_000 / rate
        origin = int(reference_grid[0])
        coverage = [*automatic.values(), *(track.timestamps_ns for track in tracks.values())]
        first = max(int(times[0]) for times in coverage)
        last = min(int(times[-1]) for times in coverage)
        start_grid = math.ceil((first - origin) / period)
        end_grid = int((last - origin) // period)
        if start_grid > end_grid:
            raise AlignmentError('camera and robot tracks have no shared reference grid')
        ideal_grid = [origin + round(i * period)
                      for i in range(start_grid, end_grid + 1)]
        # Use real anchor-camera frames, not synthetic timestamps on an ideal
        # grid.  A 60 FPS endoscope therefore becomes a true 30 FPS frame
        # sequence while retaining each selected frame's measured timestamp.
        selected: dict[int, None] = {}
        for t in ideal_grid:
            index, _ = nearest_index(reference_grid, t)
            selected.setdefault(index, None)
        anchor_indices = np.asarray(list(selected), dtype=np.int64)
        reference_grid = reference_grid[anchor_indices]

    stereo_broken = _stereo_offsets(manifest, offsets)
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
    out_of_range = {sid: 0 for sid in camera_ids}
    gap_count = {sid: 0 for sid in camera_ids}
    pose_valid_rows = 0
    valid_rows = 0
    invalid_robot_fields: dict[str, int] = {}
    required_robot_signals = tuple(required_robot_signals)

    previous_selected: dict[str, int] = {}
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
        use_joint_match = bool(joint_match and target_fps is not None)
        if use_joint_match:
            joint_anchor_index = int(anchor_indices[i])
            if offsets.get(anchor_id):
                # Stage two moves the complete camera group against the fixed
                # robot grid.  Reselect the anchor as well; keeping its original
                # index would leave the endoscope behind while the wrists move.
                joint_anchor_index, _ = nearest_index(aligned[anchor_id], t)
            selected_indices, _ = joint_nearest_indices(
                aligned, anchor_id, joint_anchor_index, other_ids)
        else:
            selected_indices = {}
        for sid in camera_ids:
            track = camera_tracks[sid]
            arr = aligned[sid]
            key = keys[sid]
            is_anchor = sid == anchor_id and not offsets.get(sid)
            if use_joint_match or is_anchor:
                j = (selected_indices[sid] if use_joint_match
                     else int(anchor_indices[i]))
                err_ns = abs(int(arr[j]) - t)
            else:
                j, err_ns = nearest_index(arr, t)
            selected_indices[sid] = j
            in_range = bool(arr[0] <= t <= arr[-1])
            gap_ok = max_match_gap_ns is None or err_ns <= max_match_gap_ns
            if target_fps is not None and previous_selected:
                gap_ok = gap_ok and previous_selected[sid] != j
            err_ms = err_ns / 1e6
            host_ns = int(track.source_timestamps_ns[j])
            source_ns = (int(track.device_timestamps_ns[j])
                         if track.device_timestamps_ns is not None else host_ns)
            auto_ns = int(automatic[sid][j])
            final_ns = int(arr[j])
            row[f'{key}.source_sample_id'] = track.sample_id(j)
            row[f'{key}.filename'] = track.filenames[j]
            row[f'{key}.source_timestamp_ns'] = source_ns
            if track.timestamp_kind:
                row[f'{key}.timestamp_kind'] = track.timestamp_kind
                row[f'{key}.host_timestamp_ns'] = host_ns
            row[f'{key}.auto_timestamp_ns'] = auto_ns
            row[f'{key}.manual_offset_ns'] = int(offsets.get(sid, 0))
            row[f'{key}.aligned_timestamp_ns'] = final_ns
            row[f'{key}.match_error_ms'] = round(float(err_ms), 6)
            row[f'{key}.in_range'] = in_range
            row[f'{key}.gap_ok'] = gap_ok
            row[f'{key}.interpolation'] = (
                'anchor' if is_anchor else
                'joint_min_spread' if use_joint_match else 'nearest')
            if sid == anchor_id:
                row.update(anchor_sample_id=track.sample_id(j),
                           anchor_frame_idx=int(track.frame_indices[j]),
                           anchor_filename=track.filenames[j],
                           anchor_source_timestamp_ns=source_ns,
                           anchor_auto_timestamp_ns=auto_ns,
                           anchor_aligned_timestamp_ns=final_ns,
                           anchor_timestamp_ns_pc=host_ns,
                           anchor_timestamp_ns_auto=auto_ns,
                           anchor_timestamp_ns_plc=t,
                           anchor_manual_offset_ns=int(offsets.get(sid, 0)))
            camera_errors[sid].append(err_ms)
            if not in_range:
                out_of_range[sid] += 1
                all_streams_ok = False
                if Flags.CAMERA_OUT_OF_RANGE not in flags:
                    flags.append(Flags.CAMERA_OUT_OF_RANGE)
            elif not gap_ok:
                gap_count[sid] += 1
                all_streams_ok = False
                if Flags.MATCH_GAP_EXCEEDED not in flags:
                    flags.append(Flags.MATCH_GAP_EXCEEDED)

        selected_times = [int(aligned[sid][j]) for sid, j in selected_indices.items()]
        spread_ns = max(selected_times) - min(selected_times)
        row['camera_spread_ns'] = spread_ns
        row['camera_spread_ms'] = round(spread_ns / 1e6, 6)
        camera_spreads.append(spread_ns / 1e6)
        anchor_time = int(aligned[anchor_id][selected_indices[anchor_id]])
        for sid, j in selected_indices.items():
            relative_ms = abs(int(aligned[sid][j]) - anchor_time) / 1e6
            row[f'{keys[sid]}.camera_match_error_ms'] = round(relative_ms, 6)
            camera_to_anchor_errors[sid].append(relative_ms)
        previous_selected = selected_indices

        robot_values: dict[str, Any] = {}
        invalid_fields = []
        pose_valid = True
        for arm_id in sorted(set(ARMS) | tracks.keys()):
            track = tracks.get(arm_id)
            if track is None:
                invalid_fields.append(f'arm{arm_id}_missing')
                continue
            values, arm_flags = track.interpolate(t, max_gap_ns=max_match_gap_ns)
            for flag in arm_flags:
                if flag not in flags:
                    flags.append(flag)
            if values is None:
                pose_valid = False
                continue
            invalid_fields.extend(f'arm{arm_id}_{name}' for name in
                                  robot_signal_errors(values, additional=required_robot_signals))
            for name, value in values.items():
                if name.startswith('joint_') and not include_joints and name not in required_robot_signals:
                    continue
                robot_values[f'arm{arm_id}_{name}'] = value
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
        robot_spec = manifest.robot_stream
        if robot_spec is not None:
            ref_track = max(tracks.values(), key=lambda tr: tr.frame_count) \
                if tracks else None
            robot_key = keys[robot_spec.stream_id]
            if ref_track is not None and ref_track.timestamps_ns.size:
                nearest, err_ns = nearest_index(ref_track.timestamps_ns, t)
                robot_sample_id = f'arm{ref_track.arm_id}:{nearest:09d}'
                robot_source_ts = int(ref_track.timestamps_ns[nearest])
            else:
                robot_sample_id = ''
                robot_source_ts = t
                err_ns = 0
            row[f'{robot_key}.source_sample_id'] = robot_sample_id
            row[f'{robot_key}.source_timestamp_ns'] = robot_source_ts
            # The robot stream is the reference: its coordinate is already the
            # final timeline instant, so auto == t and the manual offset is 0.
            row[f'{robot_key}.auto_timestamp_ns'] = t
            row[f'{robot_key}.manual_offset_ns'] = 0
            row[f'{robot_key}.aligned_timestamp_ns'] = t
            row[f'{robot_key}.match_error_ms'] = round(err_ns / 1e6, 6)
            row[f'{robot_key}.in_range'] = pose_valid
            row[f'{robot_key}.gap_ok'] = pose_valid
            row[f'{robot_key}.interpolation'] = 'linear+slerp'
        row['pose_valid'] = bool(pose_valid)
        row['invalid_robot_fields'] = ';'.join(invalid_fields)
        row['all_cameras_valid'] = bool(all_streams_ok)
        if pose_valid:
            pose_valid_rows += 1
        if stereo_broken:
            if Flags.STEREO_SYNC_BROKEN not in flags:
                flags.append(Flags.STEREO_SYNC_BROKEN)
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
        'grid_target_fps': target_fps,
        'anchor_sampling': 'actual_frames' if target_fps is not None else 'all_anchor_frames',
        'matching_strategy': ('joint_min_spread' if joint_match and target_fps is not None
                              else 'nearest'),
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
        'out_of_range_rows': sum(out_of_range.values()),
        'gap_rows': sum(gap_count.values()),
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
        'stereo_relative_offset_ns': stereo_broken,
        'max_match_gap_ns': max_match_gap_ns,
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
                           streams=tuple(other_ids),
                           clock_fit=clock_fit,
                           grid_timestamps_ns=[int(r['timeline_timestamp_ns'])
                                               for r in rows])
