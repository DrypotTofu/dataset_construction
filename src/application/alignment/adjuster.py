"""Manual time-axis adjustment: calculate, preview, rebuild, roll back.

Execution plan section 6 / P3.  The service is the only implementation of the
manual-offset workflow; CLI and web both call it.

Guarantees
----------
* preview never writes to the session (no revision, no ``current.json``);
* a rebuild writes a new revision and only then atomically switches
  ``current.json``; on any failure the old revision stays active;
* ``base_revision`` is checked under a file lock (optimistic concurrency);
* the append-only log records the previous and the new absolute offsets, so a
  repeated adjustment is idempotent rather than additive;
* raw timestamps and raw media are never modified.
"""
from __future__ import annotations

import statistics
from datetime import datetime
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Any, ContextManager, Iterable, Protocol

import numpy as np

from domain.alignment.camera_anchor import AlignmentResult, CameraTrack, camera_groups, endoscope_pairs
from domain.alignment.columns import stream_column_key
from domain.alignment.frame_quality import update_camera_matches
from domain.alignment.matching import nearest_index, nearest_indices_batch
from domain.alignment.revision import (
    GRID_SEMANTICS,
    SUPPORTED_GRID_SEMANTICS,
    RevisionConflict,
    RevisionError,
    RevisionInfo,
    RevisionNotFound,
    iter_timeline_rows,
    timeline_rows_from_grid,
)
from domain.adjustments import (
    DEFAULT_ADJUSTMENT_REASON,
    AdjustmentError,
    AdjustmentPreview,
    AdjustmentScope,
    AlignmentStage,
    ManualAdjustment,
    calculate_offset,
)
from domain.quality import Flags, QualityReport, severity
from domain.diagnostics import lookup_diagnostic, make_diagnostic
from domain.robot_signals import robot_row_arms
from domain.session import SessionManifest
from domain.timeline import NS_PER_MS, Timeline, TimeRange
from domain.fingerprints import sha256_json
from domain.streams import StreamSpec
from application.jobs.execution import current_job_id, publish_job_output, require_running_job

REFERENCE_TIMELINE_ID = 'robot-reference-v1'


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def reference_grid_hash(timestamps) -> str:
    return 'i64:' + sha256(np.asarray(timestamps, dtype=np.int64).tobytes()).hexdigest()


def _matches_grid(expected, timestamps) -> bool:
    if isinstance(expected, str) and expected.startswith('i64:'):
        return expected == reference_grid_hash(timestamps)
    # LEGACY-COMPAT(remove-after-v2): old grids used canonical JSON timestamp lists.
    return expected == sha256_json(timestamps)


def _flag_set(row: dict[str, Any]) -> set[str]:
    raw = row.get('quality_flags') or ''
    if isinstance(raw, (list, tuple)):
        return set(raw)
    return {flag for flag in str(raw).split(';') if flag}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('true', '1', 'yes')


def _row_valid(row: dict[str, Any]) -> bool:
    return _as_bool(row.get('valid'))


class ProcessingProfile(Protocol):
    data: dict[str, Any]
    hash: str
    alignment: dict[str, Any]
    dataset: dict[str, Any]

    def get(self, *path: str, default: Any = None) -> Any: ...


class AlignmentWorkspace(Protocol):
    def align(self, manifest: SessionManifest, **options: Any) -> AlignmentResult: ...
    def load_camera(self, stream: StreamSpec) -> CameraTrack: ...
    def baseline_manifest(self) -> dict: ...
    def save_baseline(self, rows: list[dict], quality: dict,
                      manifest: dict) -> Path: ...
    def revision_lineage(self, revision: int, metadata: dict, previous: RevisionInfo | None) -> dict: ...
    def matches_capture(self, manifest: dict, actual: dict) -> bool: ...
    def prune_history(self) -> None: ...
    def revision_profiles(self) -> dict: ...
    def legacy_timeline(self, revision: int) -> list[dict] | None: ...
    def stale_artifacts(self, revision: int) -> list[str]: ...
    def input_hashes(self, manifest: SessionManifest) -> dict[str, dict[str, int]]: ...
    def capture_hashes(self) -> dict[str, dict[str, int]]: ...
    def rebuild_lock(self, timeout_s: float) -> ContextManager: ...


class AlignmentAdjuster:
    """Session-scoped manual alignment service."""

    def __init__(self, session_dir: Path, *, manifest: SessionManifest,
                 profile: ProcessingProfile, code_version: str,
                 workspace: AlignmentWorkspace):
        self.session_dir = session_dir
        self.manifest = manifest
        self.profile = profile
        self.code_version = code_version
        self.store = workspace
        self.max_match_gap_ns = int(round(
            float(self.profile.get('alignment', 'max_match_gap_ms', default=15.0))
            * NS_PER_MS))
        self.required_robot_signals = tuple(
            self.profile.get('alignment', 'required_robot_signals', default=[]))
        self.eyes, self.wrists = camera_groups(manifest)
        self.anchor_stream_id = self.wrists[0]
        self._auto: AlignmentResult | None = None
        self._eye_pair_times: dict[tuple[str, str], int] | None = None

    def _grid_fps(self) -> float:
        return float(self.profile.get('alignment', 'target_fps'))

    # -- automatic baseline ----------------------------------------------
    def _align_offsets(self, offsets: dict[str, int]) -> AlignmentResult:
        return self.store.align(
            self.manifest, offsets_ns=offsets, max_match_gap_ns=self.max_match_gap_ns,
            required_robot_signals=self.required_robot_signals)

    def auto_result(self) -> AlignmentResult:
        if self._auto is None:
            self._auto = self._align_offsets({})
        return self._auto

    def auto_timeline(self) -> Timeline:
        return self.timeline_for_revision(0)

    def materialize_auto(self) -> Path:
        """Write the automatic baseline under ``alignment/auto`` (idempotent)."""
        result = self.auto_result()

        if not next(iter_timeline_rows(result.rows, self.manifest.stream_ids), None):
            raise ValueError('automatic alignment has no matched timeline samples')
        quality = self._quality_for(result)
        return self.store.save_baseline(result.rows, quality, {
            'schema_version': 2,
            'session_id': self.manifest.session_id,
            'reference_timeline_id': REFERENCE_TIMELINE_ID,
            'grid_semantics': GRID_SEMANTICS,
            'reference_grid_hash': reference_grid_hash(result.grid_timestamps_ns),
            'anchor_stream_id': self.anchor_stream_id,
            'offsets_ns': {},
            'stats': result.stats,
            'config_summary': self.config_summary(),
            'config_hash': self.config_hash,
            'capture_sha256': self.store.capture_hashes(),
            'code_version': self.code_version,
            'created_at': _now(),
        })

    # -- revision helpers -------------------------------------------------
    def current_revision(self) -> int:
        return self.store.current_revision()

    def current_offsets(self) -> dict[str, int]:
        info = self.store.current()
        return info.offsets_ns if info else {}

    @property
    def config_hash(self) -> str:
        return self.profile.hash or sha256_json(self.profile.data)

    def config_summary(self) -> dict:
        return {'target_fps': self._grid_fps(), 'max_match_gap_ns': self.max_match_gap_ns,
                'reference_stream': self.profile.alignment['reference_stream'],
                'required_robot_signals': list(self.required_robot_signals)}

    def matches_alignment_config(self, manifest: dict) -> bool:
        return (manifest.get('grid_semantics') == GRID_SEMANTICS
                and manifest.get('config_hash') == self.config_hash)

    def revisions(self) -> list[RevisionInfo]:
        out = []
        for revision in self.store.list_revisions():
            info = self.store.read_info(revision)
            if info.manifest.get('grid_semantics') == GRID_SEMANTICS:
                out.append(info)
        return out

    def revisions_payload(self) -> list[dict[str, Any]]:
        profiles = self.store.revision_profiles()
        result = []
        for info in self.revisions():
            manifest = dict(info.manifest)
            if manifest.get('config_hash') in profiles:
                manifest.setdefault('config', profiles[manifest['config_hash']])
            for field in ('capture_sha256', 'input_hashes'):
                if field in manifest:
                    manifest[field] = {name: sha256_json(value) if isinstance(value, dict) else value
                                       for name, value in manifest[field].items()}
            result.append({**info.to_dict(), 'manifest': manifest, 'can_force': self._can_force_revision(info)})
        return result

    # -- sample lookup ----------------------------------------------------
    def _find_sample(self, stream_id: str, sample_id: str, *,
                     track=None) -> tuple[int, int]:
        """Return ``(frame_index, position)`` for a camera sample id."""
        spec = self.manifest.require(stream_id)
        if spec.modality != 'image':
            raise AdjustmentError(
                f'{stream_id}: manual adjustment targets image streams, not '
                f'{spec.modality!r}')
        track = self.store.load_camera(spec) if track is None else track
        raw = str(sample_id).strip()
        try:
            index = int(raw)
        except ValueError:
            position = track.filename_positions.get(raw)
            if position is None:
                raise AdjustmentError(f'{stream_id}: unknown sample_id {sample_id!r}') from None
            return int(track.frame_indices[position]), position
        position = track.frame_positions.get(index)
        if position is not None:
            return index, position
        raise AdjustmentError(
            f'{stream_id}: frame index {index} not present in metadata')

    def auto_timestamp_for_sample(self, stream_id: str, sample_id: str) -> int:
        if stream_id not in self.eyes:
            raise AdjustmentError('choose a sample from the endoscope pair')
        if self._eye_pair_times is None:
            first, second = [self.store.load_camera(self.manifest.require(sid)) for sid in self.eyes]
            a, b, times = endoscope_pairs(first, second, self.auto_result().clock_fit)
            self._eye_pair_times = {
                (sid, track.sample_id(i)): int(t)
                for sid, track, indices in zip(self.eyes, (first, second), (a, b))
                for i, t in zip(indices, times)
            }
        try:
            return self._eye_pair_times[(stream_id, str(sample_id))]
        except KeyError as exc:
            raise AdjustmentError('the selected endoscope frame has no locked partner') from exc

    def calculate_offset(self, stream_id: str, sample_id: str,
                         target_robot_timestamp_ns: int) -> int:
        """``delta = target_robot - auto_timestamp`` for one anchor sample."""
        auto = self.auto_timestamp_for_sample(stream_id, sample_id)
        return calculate_offset(auto, target_robot_timestamp_ns)

    def make_adjustment(self, *, scope: str, anchor_stream_id: str,
                        anchor_sample_id: str,
                        target_robot_timestamp_ns: int,
                        base_revision: int | None = None,
                        group_id: str | None = None,
                        reason: str = DEFAULT_ADJUSTMENT_REASON,
                        created_by: str = '',
                        stage: str = AlignmentStage.CAMERA) -> ManualAdjustment:
        if scope != AdjustmentScope.STEREO_GROUP or stage != AlignmentStage.CAMERA:
            raise AdjustmentError('manual alignment only permits moving the locked endoscope pair')
        if anchor_stream_id not in self.eyes:
            raise AdjustmentError('choose one eye of the endoscope pair')
        group = self.manifest.require(anchor_stream_id).stereo_group
        if group_id is not None and group_id != group:
            raise AdjustmentError('the selected group is not the endoscope stereo group')
        if base_revision is None:
            base_revision = self.current_revision()
        self._check_base_revision(base_revision)
        base = (self.store.read_info(base_revision).manifest
                if base_revision else self.store.baseline_manifest())
        if base.get('grid_semantics') != GRID_SEMANTICS:
            raise AdjustmentError('run automatic alignment before adjusting the endoscope')
        auto = self.auto_timestamp_for_sample(anchor_stream_id, anchor_sample_id)
        return ManualAdjustment.create(
            scope=scope, stream_ids=self.eyes, anchor_stream_id=anchor_stream_id,
            anchor_sample_id=anchor_sample_id, auto_timestamp_ns=auto,
            target_robot_timestamp_ns=target_robot_timestamp_ns, base_revision=base_revision,
            group_id=group, reason=reason, created_by=created_by, stage=stage)

    # -- preview ----------------------------------------------------------
    def _grid_step_ns(self, rows: list[dict] | None = None) -> int:
        if rows is None:
            rows = self.reference_rows()
        if len(rows) < 2:
            return int(33 * NS_PER_MS)
        ts = [int(r['timeline_timestamp_ns']) for r in rows]
        deltas = [b - a for a, b in zip(ts, ts[1:]) if b > a]
        return int(statistics.median(deltas)) if deltas else int(33 * NS_PER_MS)

    def preview(self, adjustment: ManualAdjustment, *,
                window_ns: int | None = None,
                anchor_targets: Iterable[tuple[str, int]] | None = None
                ) -> AdjustmentPreview:
        """Non-destructive preview around the adjusted anchor frame."""
        self._check_base_revision(adjustment.base_revision)
        if window_ns is None:
            window_ns = int(round(float(self.profile.get(
                'alignment', 'manual', 'preview_window_s', default=2.0))
                * 1_000_000_000))
        if window_ns <= 0:
            raise AdjustmentError('window_ns must be > 0')
        before_rows = self.reference_rows(adjustment.base_revision)
        before_times = np.array([int(row['timeline_timestamp_ns']) for row in before_rows], dtype=np.int64)
        center, _ = nearest_index(
            before_times, adjustment.target_robot_timestamp_ns)
        step = self._grid_step_ns(before_rows)
        half = max(2, int(round(window_ns / max(step, 1))))
        start = max(0, center - half)
        end = min(len(before_rows), center + half + 1)
        after_offsets = adjustment.offsets()
        after = self._align_offsets(after_offsets)
        self._check_base_revision(adjustment.base_revision)
        quality = self._quality_for(after, stage=adjustment.stage, base_rows=before_rows)
        after_times = np.array(after.grid_timestamps_ns, dtype=np.int64)
        # Playback uses active row numbers. Compare both revisions over the same
        # PLC times, mapping each displayed row to its closest new reference row.
        start = max(start, int(np.searchsorted(before_times, int(after_times[0]) - step)))
        end = min(end, int(np.searchsorted(before_times, int(after_times[-1]) + step, side='right')))
        if start >= end:
            raise AdjustmentError('preview window does not overlap the adjusted timeline')
        before_window = before_rows[start:end]
        projected = nearest_indices_batch(after_times, before_times[start:end])[0].tolist()
        after_window = [after.rows[i] for i in projected]

        frame_index = max(0, min(len(before_window) - 1, center - start))
        frame_before = before_window[frame_index]
        frame_after = after_window[frame_index]
        before_cov = sum(map(_row_valid, before_window)) / len(before_window)
        after_cov = sum(map(_row_valid, after_window)) / len(after_window)
        over_gap = 0
        for b_row, a_row in zip(before_window, after_window):
            if _row_valid(b_row) and not _row_valid(a_row) \
                    and Flags.MATCH_GAP_EXCEEDED in _flag_set(a_row):
                over_gap += 1

        out_ranges: list[dict[str, int]] = []
        error_flags = {Flags.CAMERA_OUT_OF_RANGE, Flags.OUTSIDE_ROBOT_COVERAGE,
                       Flags.MATCH_GAP_EXCEEDED, Flags.UNPAIRED_CAMERA_FRAME}
        for rng in _ranges_for_flags(after_window, error_flags, before_times[start:end].tolist()):
            out_ranges.append({'start_ns': rng.start_ns, 'end_ns': rng.end_ns})

        warnings: list[str] = []
        warnings.extend(quality['warnings'])

        residual = self._residual_drift(adjustment, anchor_targets, warnings)
        if residual and residual.get('issue'):
            quality['issues'].append(residual['issue'])
            quality['warnings'] = warnings

        return AdjustmentPreview(
            delta_ns=adjustment.delta_ns,
            affected_stream_ids=adjustment.stream_ids,
            anchor={
                'stream_id': adjustment.anchor_stream_id,
                'stage': adjustment.stage,
                'reference_stream_id': self.anchor_stream_id,
                'sample_id': adjustment.anchor_sample_id,
                'auto_timestamp_ns': adjustment.auto_timestamp_ns,
                'target_robot_timestamp_ns': adjustment.target_robot_timestamp_ns,
                'frame_index': frame_before.get('anchor_frame_idx'),
            },
            frame={
                'before': _row_summary(frame_before, self.manifest),
                'after': _row_summary(frame_after, self.manifest),
            },
            window_rows=[{'row': start + offset, **_row_summary(after.rows[i], self.manifest),
                          'arms': robot_row_arms(after.rows[i], after.rows[i - 1] if i else None)}
                         for offset, i in enumerate(projected)],
            coverage_before=before_cov,
            coverage_after=after_cov,
            over_gap_count=over_gap,
            out_of_range_ranges=out_ranges,
            warnings=warnings,
            residual_drift=residual,
            quality=quality,
        )

    def _residual_drift(self, adjustment: ManualAdjustment,
                        targets: Iterable[tuple[str, int]] | None,
                        warnings: list[str]) -> dict[str, Any] | None:
        deltas = []
        for sample_id, target_ns in targets if targets is not None else ():
            delta = self.calculate_offset(adjustment.anchor_stream_id,
                                          sample_id, int(target_ns))
            deltas.append({'sample_id': str(sample_id),
                           'target_ns': int(target_ns),
                           'delta_ns': int(delta)})
        if not deltas:
            return None
        values = [item['delta_ns'] for item in deltas]
        spread = max(values) - min(values)
        threshold = int(round(float(self.profile.get(
            'alignment', 'manual', 'residual_drift_warning_ms', default=30.0))
            * NS_PER_MS))
        suspected = spread > threshold
        result = {'anchors': deltas, 'spread_ns': spread,
                  'threshold_ns': threshold, 'suspected': suspected}
        if suspected:
            times = sorted(item['target_ns'] for item in deltas)
            issue = make_diagnostic(
                'residual_drift_suspected', stream=adjustment.anchor_stream_id,
                start_ns=times[0], end_ns=times[-1],
                samples=({'start_ns': timestamp} for timestamp in times),
                actual=spread / NS_PER_MS, threshold=threshold / NS_PER_MS,
                actual_text=f'{spread / NS_PER_MS:.1f} ms', threshold_text=f'{threshold / NS_PER_MS:.1f} ms',
                message=f'首尾所需偏移相差 {spread / NS_PER_MS:.1f} ms，超过 {threshold / NS_PER_MS:.1f} ms。')
            result['issue'] = {'severity': 'warning', **issue}
            warnings.append(issue['message'])
        return result

    # -- rebuild ----------------------------------------------------------
    def reference_rows(self, revision: int | None = None) -> list[dict[str, Any]]:
        revision = self.current_revision() if revision is None else revision
        manifest = self.store.read_info(revision).manifest if revision else self.store.baseline_manifest()
        if manifest.get('grid_semantics') != GRID_SEMANTICS:
            if not revision and not manifest:
                return self.auto_result().rows
            raise RevisionError('reference grid uses old alignment rules; run automatic alignment again')
        try:
            rows = self.store.read_grid(revision)
        except RevisionNotFound:
            if revision:
                raise
            return self.auto_result().rows
        return self.review_camera_matches(rows)

    def review_camera_matches(self, rows: list[dict]) -> list[dict]:
        return update_camera_matches(rows, (stream.id for stream in self.manifest.image_streams))

    def rebuild(self, adjustment: ManualAdjustment, *,
                activate: bool = True, force: bool = False, force_reason: str = '',
                timeout_s: float = 60.0) -> RevisionInfo:
        """Full derived rebuild of the alignment revision and optional switch."""
        if force:
            force_reason = adjustment.override_reason(force_reason)
            if not activate or not force_reason:
                raise AdjustmentError('forced rebuild requires activation and an explicit reason')
        with self.store.rebuild_lock(timeout_s):
            self._check_base_revision(adjustment.base_revision)
            current = self.current_revision()
            revision = self.store.next_revision()
            if revision <= current:
                revision = current + 1
            current_info = self.store.current()
            before_offsets = current_info.offsets_ns if current_info else {}
            after_offsets = adjustment.offsets()
            result = self._align_offsets(after_offsets)
            timeline_count = sum(1 for _ in iter_timeline_rows(result.rows, self.manifest.stream_ids))
            quality = self._quality_for(result, stage=adjustment.stage,
                                        base_rows=self.reference_rows(current))
            if force and activate and not quality['ok'] and not quality['gate']['can_force']:
                raise AdjustmentError('alignment quality gate cannot be overridden')
            forced = force and quality['gate']['can_force']
            require_running_job()
            manifest = {
                'schema_version': 2,
                'session_id': self.manifest.session_id,
                'source_schema': self.manifest.source_schema,
                'reference_timeline_id': REFERENCE_TIMELINE_ID,
                'grid_semantics': GRID_SEMANTICS,
                'reference_grid_hash': reference_grid_hash(result.grid_timestamps_ns),
                'anchor_stream_id': self.anchor_stream_id,
                'base_revision': adjustment.base_revision,
                'adjustment': adjustment.to_dict(),
                'offsets_ns': {k: int(v) for k, v in after_offsets.items()},
                'previous_offsets_ns': {k: int(v) for k, v in before_offsets.items()},
                'stats': result.stats,
                'quality_ok': quality['ok'],
                'config_summary': self.config_summary(),
                'config_hash': self.config_hash,
                'code_version': self.code_version,
                'job_id': current_job_id(),
                'input_hashes': self.store.input_hashes(self.manifest),
                'capture_sha256': self.store.capture_hashes(),
                'created_at': _now(),
            }
            with publish_job_output():
                info = self.store.write_revision(
                    revision, grid_rows=result.rows, timeline_count=timeline_count,
                    manifest=manifest, quality=quality, forced=forced, profile=self.profile.data,
                    lineage=self.store.revision_lineage(revision, manifest, current_info))
                self.store.append_adjustment({
                    'schema_version': 1,
                    'event': 'apply',
                    'revision': revision,
                    'base_revision': adjustment.base_revision,
                    'adjustment': adjustment.to_dict(),
                    'previous_offsets_ns': before_offsets,
                    'new_offsets_ns': after_offsets,
                    'quality_ok': quality['ok'],
                    'forced': forced,
                    **({'force_reason': force_reason.strip()} if forced else {}),
                    'created_at': _now(),
                })
                if activate and (quality['ok'] or forced):
                    info = self._switch_revision(revision)
                else:
                    self.store.prune_history()
            return info

    def _coverages(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        counts = {}
        all_matched = np.ones(len(rows), dtype=bool)
        for stream in self.manifest.image_streams:
            key = stream_column_key(stream.stream_id)
            in_range, gap_ok = f'{key}.in_range', f'{key}.gap_ok'
            matched = np.fromiter((_as_bool(row.get(in_range)) and _as_bool(row.get(gap_ok))
                                   for row in rows), dtype=bool, count=len(rows))
            counts[stream.stream_id] = int(matched.sum())
            all_matched &= matched
        valid_cameras = int(all_matched.sum())
        n = len(rows)
        return {
            'coverage': sum(map(_row_valid, rows)) / n if n else 0.0,
            'camera_match_coverage': valid_cameras / n if n else 0.0,
            'camera_coverage': {stream_id: count / n if n else 0.0
                                for stream_id, count in counts.items()},
        }

    def _quality_for(self, result: AlignmentResult, *, stage: str = 'auto',
                     base_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        stats = result.stats
        evaluated = len(result.rows)
        valid_rows = stats.get('valid_rows', 0)
        pose_rows = stats.get('pose_valid_rows', 0)
        invalid_rows = evaluated - valid_rows
        coverage = stats.get('coverage', 0.0)
        pose_coverage = pose_rows / evaluated if evaluated else 0.0
        camera_coverage = {sid: (evaluated - missing) / evaluated if evaluated else 0.0
                           for sid, missing in stats['unpaired_camera_rows'].items()}
        camera_ratio = min(camera_coverage.values(), default=0.0)
        min_coverage = float(self.profile.get('alignment', 'min_coverage',
                                              default=0.5))
        min_robot = self.profile.get('alignment', 'manual', 'min_robot_coverage', default=0.99)
        max_drop = self.profile.get('alignment', 'manual', 'max_coverage_drop', default=0.1)
        baseline = self._coverages(base_rows) if base_rows is not None else None
        base = baseline['coverage'] if baseline is not None else None
        failures = []
        warnings: list[str] = []
        issues = []

        def add_issue(code, *, legacy_warning=False, **fields):
            issue = make_diagnostic(code, **fields)
            issues.append({'severity': 'error' if issue['status'] == 'fail' else 'warning', **issue})
            if legacy_warning:
                warnings.append(issue['message'])

        def gate_failure(gate, code, actual, threshold, message):
            failures.append(gate)
            add_issue(code, legacy_warning=True, message=message, actual=actual, threshold=threshold,
                      actual_text=f'{actual:.1%}', threshold_text=f'{threshold:.1%}')

        if pose_rows == 0 or pose_coverage < min_robot:
            gate_failure('robot_coverage', 'robot_coverage_low', pose_coverage, min_robot,
                         f'机器人有效覆盖率为 {pose_coverage:.1%}，要求至少 {min_robot:.1%}。')
        if valid_rows == 0 or coverage < min_coverage:
            gate_failure('min_coverage', 'min_coverage_low', coverage, min_coverage,
                         f'整段有效率为 {coverage:.1%}，要求至少 {min_coverage:.1%}。')
        if base is not None and base - coverage > max_drop + 1e-12:
            gate_failure('coverage_drop', 'coverage_drop_exceeded', base - coverage, max_drop,
                         f'有效率从 {base:.1%} 降至 {coverage:.1%}，允许降幅为 {max_drop:.1%}。')

        flags: dict[str, int] = {}
        for row in result.rows:
            for flag in _flag_set(row):
                flags[flag] = flags.get(flag, 0) + 1

        if camera_coverage and camera_ratio < 0.5:
            warnings.append(f'相机最低有效匹配率为 {camera_ratio:.2%}。')
        limit = float(self.profile.get('alignment', 'max_clock_residual_ms'))
        clocks = {'PC → PLC': stats.get('clock_fit', {}), **stats.get('camera_clocks', {})}
        for name, clock in clocks.items():
            residual = clock.get('residual_max_abs_ms', 0)
            if residual > limit:
                add_issue('clock_residual_high', legacy_warning=True, stream=name,
                          message=f'{name} 的时钟拟合残差为 {residual:.1f} ms，超过 {limit:.1f} ms。',
                          actual=residual, threshold=limit, actual_text=f'{residual:.1f} ms',
                          threshold_text=f'{limit:.1f} ms')

        report = QualityReport(metrics={
            'rows': evaluated,
            'valid_rows': valid_rows,
            'invalid_rows': invalid_rows,
            'coverage': coverage,
            'pose_coverage': pose_coverage,
            'camera_coverage': camera_coverage,
            'base_camera_coverage': baseline['camera_coverage'] if baseline else None,
            'invalid_robot_fields': stats.get('invalid_robot_fields', {}),
            'camera_valid_ratio': camera_ratio,
            'out_of_range_rows': stats.get('out_of_range_rows', 0),
            'gap_rows': stats.get('gap_rows', 0),
            'camera_error_ms': stats.get('camera_error_ms', {}),
            'camera_to_anchor_error_ms': stats.get('camera_to_anchor_error_ms', {}),
            'camera_spread_ms': stats.get('camera_spread_ms', {}),
            'locked_frame_pairs': stats.get('locked_frame_pairs', {}),
            'wrist_pairing_basis': stats.get('wrist_pairing_basis'),
            'unpaired_camera_rows': stats.get('unpaired_camera_rows', {}),
            'omitted_camera_frames': stats.get('omitted_camera_frames', {}),
            'clock_fit': stats.get('clock_fit', {}),
            'camera_clocks': stats.get('camera_clocks', {}),
            'anchor_stream_id': self.anchor_stream_id,
        }, flags=dict(sorted(flags.items())))
        report.ok = not failures
        report.generated_at = _now()
        payload = report.to_dict()
        payload['warnings'] = warnings
        payload['gate'] = {
            'stage': stage,
            'metric': 'coverage',
            'coverage': coverage,
            'base_coverage': base,
            'min_coverage': min_coverage,
            'min_robot_coverage': min_robot,
            'max_coverage_drop': max_drop,
            'failures': failures,
            'can_force': failures == ['coverage_drop'],
        }
        # Surface the strongest problems as explicit issues for the UI.  Edge
        # rows outside robot coverage are expected; the gate is coverage-based.
        for flag, count in sorted(flags.items(), key=lambda pair: (-pair[1], pair[0])):
            level = severity(flag)
            if level == 'info':
                continue
            code = {'invalid_state': 'invalid_samples_present', 'invalid_action': 'invalid_samples_present',
                    'nan_value': 'non_finite', 'inf_value': 'non_finite'}.get(flag, flag)
            spec = lookup_diagnostic(code)
            add_issue(code, category='alignment', count=count,
                      status=spec.default_status if spec else ('fail' if level == 'error' else 'warn'),
                      actual=count, actual_text=f'{count} 个样本')
            issues[-1]['code'] = flag
        payload['issues'] = issues
        return payload

    def _stale_for_revision(self, revision: int) -> dict[str, Any] | None:
        stale = self.store.stale_artifacts(revision)
        return {'alignment_revision': revision, 'artifacts': stale,
                'reason': f'alignment revision {revision}',
                'marked_at': _now()} if stale else None

    def _can_force_revision(self, info: RevisionInfo) -> bool:
        minimum_robot = self.profile.get('alignment', 'manual', 'min_robot_coverage', default=0.99)
        return info.can_force and info.quality.get('metrics', {}).get('pose_coverage', 0) >= minimum_robot

    def _switch_revision(self, revision: int, *,
                         redo: list[int] | None = None, force_reason: str = '',
                         operator: str = '') -> RevisionInfo | None:
        if revision == 0 and self.store.baseline_manifest().get('grid_semantics') != GRID_SEMANTICS:
            raise RevisionError('run automatic alignment before activating the baseline')
        if revision > 0:
            info = self.store.read_info(revision) if force_reason else self.store.require_usable(revision)
            if info.manifest.get('grid_semantics') not in SUPPORTED_GRID_SEMANTICS:
                raise RevisionError('revision has an unsupported reference grid; rebuild it')
            if not _matches_grid(info.manifest.get('reference_grid_hash'),
                    [int(row['timeline_timestamp_ns']) for row in self.reference_rows(revision)]):
                raise RevisionConflict('revision reference timestamps no longer match its manifest')
            if not self.store.matches_capture(info.manifest, self.store.capture_hashes()):
                raise RevisionConflict('revision uses different capture inputs; rebuild it')
            if force_reason and not info.quality_ok:
                if not self._can_force_revision(info):
                    raise RevisionError('this revision has a quality failure that cannot be overridden')
                self.store.append_adjustment({
                    'schema_version': 1, 'event': 'force_activate', 'revision': revision,
                    'base_revision': self.current_revision(), 'forced': True,
                    'force_reason': force_reason, 'operator': operator,
                    'quality_ok': False, 'created_at': _now(),
                })
        if revision == self.current_revision():
            return self.store.current()
        return self.store.switch_current(
            revision, redo=redo or [], stale=self._stale_for_revision(revision))

    def _revision_lock(self):
        return self.store.rebuild_lock(60.0)

    def _check_base_revision(self, base_revision: int) -> None:
        current = self.current_revision()
        if int(base_revision) != current:
            raise RevisionConflict(
                f'base_revision {base_revision} does not match current '
                f'revision {current}; reload and retry')

    # -- activation / undo / redo ----------------------------------------
    def activate(self, revision: int, *, force: bool = False, force_reason: str = '',
                 operator: str = '', base_revision: int | None = None) -> RevisionInfo | None:
        if force and (revision == 0 or not force_reason.strip()):
            raise AdjustmentError('forced activation requires a manual revision and an explicit reason')
        with self._revision_lock():
            if revision < 0:
                raise RevisionNotFound('revision must be >= 0')
            if base_revision is not None:
                self._check_base_revision(base_revision)
            return self._switch_revision(revision, force_reason=force_reason.strip() if force else '',
                                         operator=operator)

    def revert_to_auto(self) -> None:
        self.activate(0)

    def delete_failed_revision(self, revision: int) -> None:
        with self._revision_lock():
            self.store.delete_failed(revision)

    def undo(self) -> RevisionInfo | None:
        with self._revision_lock():
            current = self.store.current()
            if current is None:
                raise RevisionNotFound('no manual revision to undo')
            parent = int(current.manifest['base_revision'])
            return self._switch_revision(
                parent, redo=[current.revision, *self.store.redo_history()])

    def redo(self) -> RevisionInfo:
        with self._revision_lock():
            history = self.store.redo_history()
            if not history:
                raise RevisionNotFound('no revision to redo on this branch')
            revision, *rest = history
            info = self.store.require_usable(revision)
            if int(info.manifest['base_revision']) != self.current_revision():
                raise RevisionConflict('redo history no longer matches the current revision')
            return self._switch_revision(revision, redo=rest)

    def compare(self, from_revision: int, to_revision: int) -> dict[str, Any]:
        return self.store.compare(from_revision, to_revision)

    # -- annotation time mapping -----------------------------------------
    def timeline_for_revision(self, revision: int | None = None) -> Timeline:
        revision = self.current_revision() if revision is None else revision
        rows = self.store.legacy_timeline(revision)
        if rows is None:
            grid = self.reference_rows(revision)
            rows = timeline_rows_from_grid(grid, self.manifest.stream_ids)
            size = len(grid)
        else:
            size = len({row['timeline_timestamp_ns'] for row in rows})
        return Timeline.from_rows(rows, reference_timeline_id=REFERENCE_TIMELINE_ID,
                                  alignment_revision=revision, grid_size=size)


# ---------------------------------------------------------------------------
# row summaries / ranges
# ---------------------------------------------------------------------------

def _row_summary(row: dict[str, Any], manifest: SessionManifest) -> dict[str, Any]:
    def number(value: Any, convert=float) -> Any:
        parsed = None if value in (None, '') else convert(value)
        return None if isinstance(parsed, float) and not isfinite(parsed) else parsed

    streams: dict[str, Any] = {}
    for spec in manifest.image_streams:
        key = stream_column_key(spec.stream_id)
        streams[spec.stream_id] = {
            'sample_id': row.get(f'{key}.source_sample_id'),
            'error_ms': number(row.get(f'{key}.match_error_ms')),
            'camera_error_ms': number(row.get(f'{key}.camera_match_error_ms')),
            'in_range': number(row.get(f'{key}.in_range'), _as_bool),
            'gap_ok': number(row.get(f'{key}.gap_ok'), _as_bool),
            'pair_missing': _as_bool(row.get(f'{key}.pair_missing')),
            'timestamp_kind': row.get(f'{key}.timestamp_kind'),
            'source_timestamp_ns': (str(row[f'{key}.source_timestamp_ns'])
                                    if row.get(f'{key}.source_timestamp_ns') is not None else None),
            'auto_timestamp_ns': (str(row[f'{key}.auto_timestamp_ns'])
                                  if row.get(f'{key}.auto_timestamp_ns') is not None else None),
            'aligned_timestamp_ns': (str(row[f'{key}.aligned_timestamp_ns'])
                                     if row.get(f'{key}.aligned_timestamp_ns') is not None else None),
            'manual_offset_ns': str(row.get(f'{key}.manual_offset_ns', 0)),
        }
    robot: dict[str, Any] = {}
    for arm in range(1, 5):
        values = [number(row.get(f'arm{arm}_scope_position_{c}')) for c in ('x', 'y', 'z')]
        if any(v is not None for v in values):
            robot[f'arm{arm}'] = values
    return {
        'timeline_timestamp_ns': int(row['timeline_timestamp_ns']),
        'endoscope_reference_timestamp_ns': str(row['endoscope_reference_timestamp_ns'])
        if row.get('endoscope_reference_timestamp_ns') not in (None, '') else None,
        'valid': _row_valid(row),
        'quality_flags': sorted(_flag_set(row)),
        'streams': streams,
        'robot_scope_position_mm': robot,
        'anchor_frame_idx': number(row.get('anchor_frame_idx'), int),
    }


def _ranges_for_flags(rows: list[dict[str, Any]], flags: set[str],
                      playback_times: list[int]) -> list[TimeRange]:
    if not rows:
        return []
    ts = playback_times
    if len(ts) > 1:
        step = int(statistics.median([b - a for a, b in zip(ts, ts[1:])
                                      if b > a] or [1]))
    else:
        step = 1
    step = max(step, 1)
    hits = [bool(_flag_set(row) & flags) for row in rows]
    out: list[TimeRange] = []
    start: int | None = None
    for i, hit in enumerate(hits):
        if hit and start is None:
            start = ts[i]
        if start is not None and (i + 1 == len(hits) or not hits[i + 1]):
            end = ts[i + 1] if i + 1 < len(ts) else ts[i] + step
            out.append(TimeRange(start, end))
            start = None
    return out
