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
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, ContextManager, Iterable, Protocol

import numpy as np

from domain.alignment.camera_anchor import AlignmentResult, CameraTrack
from domain.alignment.columns import stream_column_key
from domain.alignment.matching import nearest_index
from domain.alignment.revision import (
    GRID_SEMANTICS,
    RevisionConflict,
    RevisionInfo,
    RevisionNotFound,
    timeline_rows_from_grid,
)
from domain.adjustments import (
    AdjustmentError,
    AdjustmentPreview,
    AdjustmentScope,
    AlignmentStage,
    ManualAdjustment,
    ScopeError,
    adjustment_from_request,
)
from domain.quality import Flags, QualityReport, severity
from domain.session import SessionManifest
from domain.timeline import NS_PER_MS, Timeline, TimeRange
from domain.fingerprints import sha256_json
from domain.streams import StreamSpec
from application.jobs.execution import current_job_id, publish_job_output, require_running_job

REFERENCE_TIMELINE_ID = 'robot-reference-v1'


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _flag_set(row: dict[str, Any]) -> set[str]:
    raw = row.get('quality_flags') or ''
    if isinstance(raw, (list, tuple)):
        return set(raw)
    return {flag for flag in str(raw).split(';') if flag}


def _row_valid(row: dict[str, Any]) -> bool:
    value = row.get('valid')
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('true', '1', 'yes')


@dataclass
class PreviewComparison:
    before: AlignmentResult
    after: AlignmentResult
    window: tuple[int, int]

    def to_dict(self) -> dict[str, Any]:
        return {'window': list(self.window),
                'before': self.before.stats,
                'after': self.after.stats}


class ProcessingProfile(Protocol):
    data: dict[str, Any]
    hash: str
    alignment: dict[str, Any]
    dataset: dict[str, Any]

    def get(self, *path: str, default: Any = None) -> Any: ...


class AlignmentWorkspace(Protocol):
    def align(self, manifest: SessionManifest, **options: Any) -> AlignmentResult: ...
    def load_camera(self, stream: StreamSpec) -> CameraTrack: ...
    def save_baseline(self, rows: list[dict], timeline: list[dict], quality: dict,
                      manifest: dict) -> Path: ...
    def write_lineage(self, current: RevisionInfo, previous: RevisionInfo | None) -> None: ...
    def stale_artifacts(self, revision: int) -> list[str]: ...
    def input_hashes(self, manifest: SessionManifest) -> dict[str, str]: ...
    def capture_hashes(self) -> dict[str, str]: ...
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
        self.joint_match = bool(self.profile.get('alignment', 'joint_match', default=True))
        self.anchor_stream_id = self._resolve_grid_anchor()
        self._auto: AlignmentResult | None = None

    # -- manifests / anchors ---------------------------------------------
    def _resolve_grid_anchor(self) -> str:
        configured = str(self.profile.get('alignment', 'anchor_stream',
                                          default='') or '')
        if configured and self.manifest.get(configured) is not None:
            return configured
        if self.manifest.get('endoscope.left') is not None:
            return 'endoscope.left'
        images = self.manifest.image_streams
        if not images:
            raise AdjustmentError(
                f'{self.session_dir}: no image stream to anchor the grid on')
        return images[0].stream_id

    def _image_stream_ids(self) -> list[str]:
        return [s.stream_id for s in self.manifest.image_streams
                if s.stream_id != self.anchor_stream_id]

    def _grid_fps(self) -> float | None:
        if self.manifest.source_schema == 'v2':
            return float(self.profile.get('alignment', 'target_fps'))
        return None

    # -- automatic baseline ----------------------------------------------
    def auto_result(self) -> AlignmentResult:
        if self._auto is None:
            self._auto = self.store.align(
                self.manifest,
                anchor_stream_id=self.anchor_stream_id,
                other_stream_ids=self._image_stream_ids(),
                offsets_ns={},
                max_match_gap_ns=self.max_match_gap_ns,
                target_fps=self._grid_fps(),
                joint_match=self.joint_match,
                required_robot_signals=self.required_robot_signals)
        return self._auto

    def auto_timeline(self) -> Timeline:
        rows = timeline_rows_from_grid(self.auto_result().rows,
                                       self.manifest.stream_ids)
        return Timeline.from_rows(rows,
                                  reference_timeline_id=REFERENCE_TIMELINE_ID,
                                  alignment_revision=0,
                                  grid_size=len(self.auto_result().rows))

    def materialize_auto(self) -> Path:
        """Write the automatic baseline under ``alignment/auto`` (idempotent)."""
        result = self.auto_result()

        timeline_rows = timeline_rows_from_grid(result.rows, self.manifest.stream_ids)
        if not timeline_rows:
            raise ValueError('automatic alignment has no matched timeline samples')
        quality = self._quality_for(result, base_coverage=None)
        return self.store.save_baseline(result.rows, timeline_rows, quality, {
            'schema_version': 2,
            'session_id': self.manifest.session_id,
            'reference_timeline_id': REFERENCE_TIMELINE_ID,
            'anchor_stream_id': self.anchor_stream_id,
            'offsets_ns': {},
            'stats': result.stats,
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

    def revisions(self) -> list[RevisionInfo]:
        out = []
        for revision in self.store.list_revisions():
            out.append(self.store.read_info(revision))
        return out

    def revisions_payload(self) -> list[dict[str, Any]]:
        return [info.to_dict() for info in self.revisions()]

    # -- sample lookup ----------------------------------------------------
    def _find_sample(self, stream_id: str, sample_id: str, *,
                     track=None) -> tuple[int, int]:
        """Return ``(frame_index, position)`` for a camera sample id."""
        spec = self.manifest.require(stream_id)
        if spec.modality != 'image':
            raise AdjustmentError(
                f'{stream_id}: manual adjustment targets image streams, not '
                f'{spec.modality!r}')
        track = track or self.store.load_camera(spec)
        raw = str(sample_id).strip()
        try:
            index = int(raw)
        except ValueError:
            matches = [i for i, name in enumerate(track.filenames)
                       if name == raw]
            if not matches:
                raise AdjustmentError(
                    f'{stream_id}: unknown sample_id {sample_id!r}') from None
            position = matches[0]
            return int(track.frame_indices[position]), position
        positions = np.nonzero(track.frame_indices == index)[0]
        if positions.size:
            return index, int(positions[0])
        raise AdjustmentError(
            f'{stream_id}: frame index {index} not present in metadata')

    def auto_timestamp_for_sample(self, stream_id: str, sample_id: str) -> int:
        spec = self.manifest.require(stream_id)
        track = self.store.load_camera(spec)
        _, position = self._find_sample(stream_id, sample_id)
        source_ts = int(track.source_timestamps_ns[position])
        if track.clock_domain == 'host_pc':
            return self.auto_result().clock_fit.predict_ns(source_ts)
        return source_ts

    def calculate_offset(self, stream_id: str, sample_id: str,
                         target_robot_timestamp_ns: int) -> int:
        """``delta = target_robot - auto_timestamp`` for one anchor sample."""
        auto = self.auto_timestamp_for_sample(stream_id, sample_id)
        if not isinstance(target_robot_timestamp_ns, int):
            raise AdjustmentError('target_robot_timestamp_ns must be int ns')
        return int(target_robot_timestamp_ns) - auto

    def make_adjustment(self, *, scope: str, anchor_stream_id: str,
                        anchor_sample_id: str,
                        target_robot_timestamp_ns: int,
                        base_revision: int | None = None,
                        stream_id: str | None = None,
                        group_id: str | None = None,
                        allow_individual_stereo_adjustment: bool | None = None,
                        reason: str = 'manual visual synchronization',
                        created_by: str = '',
                        stage: str = AlignmentStage.ROBOT) -> ManualAdjustment:
        if stage not in AlignmentStage.ALL:
            raise AdjustmentError(f'unknown alignment stage {stage!r}')
        if stage == AlignmentStage.CAMERA:
            spec = self.manifest.require(anchor_stream_id)
            if anchor_stream_id == self.anchor_stream_id or spec.role != 'wrist':
                raise AdjustmentError(
                    '相机间对齐只调整腕部相机，目标参考为内窥镜主视角')
            if scope != AdjustmentScope.WRIST_GROUP:
                raise AdjustmentError(
                    '相机间对齐必须使用 scope=wrist_group，同时调整两台腕部相机')
        if scope == AdjustmentScope.CAMERA_GROUP and (
                stage != AlignmentStage.ROBOT or anchor_stream_id != self.anchor_stream_id):
            raise AdjustmentError(
                '四路图像与机器人对齐必须以内窥镜主视角作为整体锚点')
        if base_revision is None:
            base_revision = self.current_revision()
        auto = self.auto_timestamp_for_sample(anchor_stream_id,
                                              anchor_sample_id)
        if allow_individual_stereo_adjustment is None:
            allow_individual_stereo_adjustment = bool(
                self.profile.get('alignment', 'manual',
                                 'allow_individual_stereo_adjustment',
                                 default=False))
        adjustment = adjustment_from_request(
            self.manifest,
            base_revision=base_revision,
            scope=scope,
            anchor_stream_id=anchor_stream_id,
            anchor_sample_id=str(anchor_sample_id),
            auto_timestamp_ns=auto,
            target_robot_timestamp_ns=int(target_robot_timestamp_ns),
            stream_id=stream_id or anchor_stream_id,
            group_id=group_id,
            allow_individual_stereo_adjustment=allow_individual_stereo_adjustment,
            reason=reason,
            created_by=created_by,
            stage=stage)
        return adjustment

    # -- preview ----------------------------------------------------------
    def _grid_step_ns(self) -> int:
        rows = self.auto_result().rows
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
        rows = self.auto_result().rows
        n = len(rows)
        center, _ = nearest_index(
            np.asarray(self.auto_result().grid_timestamps_ns, dtype=np.int64),
            adjustment.target_robot_timestamp_ns)
        step = self._grid_step_ns()
        half = max(2, int(round(window_ns / max(step, 1))))
        start = max(0, center - half)
        end = min(n, center + half + 1)
        before_offsets = self.current_offsets()
        after_offsets = adjustment.offsets(before_offsets)

        before = self.store.align(
            self.manifest,
            anchor_stream_id=self.anchor_stream_id,
            other_stream_ids=self._image_stream_ids(),
            offsets_ns=before_offsets,
            max_match_gap_ns=self.max_match_gap_ns,
            target_fps=self._grid_fps(),
            joint_match=self.joint_match,
            required_robot_signals=self.required_robot_signals,
            row_window=(start, end))
        after = self.store.align(
            self.manifest,
            anchor_stream_id=self.anchor_stream_id,
            other_stream_ids=self._image_stream_ids(),
            offsets_ns=after_offsets,
            max_match_gap_ns=self.max_match_gap_ns,
            target_fps=self._grid_fps(),
            joint_match=self.joint_match,
            required_robot_signals=self.required_robot_signals,
            row_window=(start, end))
        if not before.rows or not after.rows:
            raise AdjustmentError('preview window produced no rows')

        frame_index = max(0, min(center - start, len(after.rows) - 1))
        frame_before = before.rows[frame_index]
        frame_after = after.rows[frame_index]

        def coverage(result: AlignmentResult) -> float:
            if not result.rows:
                return 0.0
            return sum(1 for r in result.rows if _row_valid(r)) / len(result.rows)

        before_cov = coverage(before)
        after_cov = coverage(after)
        over_gap = 0
        for b_row, a_row in zip(before.rows, after.rows):
            if _row_valid(b_row) and not _row_valid(a_row) \
                    and Flags.MATCH_GAP_EXCEEDED in _flag_set(a_row):
                over_gap += 1

        out_ranges: list[dict[str, int]] = []
        error_flags = {Flags.CAMERA_OUT_OF_RANGE, Flags.OUTSIDE_ROBOT_COVERAGE,
                       Flags.MATCH_GAP_EXCEEDED}
        for rng in _ranges_for_flags(after.rows, error_flags):
            out_ranges.append({'start_ns': rng.start_ns, 'end_ns': rng.end_ns})

        warnings: list[str] = []
        if adjustment.stereo_sync_broken:
            warnings.append(
                '双目相对同步已被破坏：只调整了单目，请确认这是有意操作')
        for name, members in self.manifest.stereo_groups().items():
            values = {after_offsets.get(s.stream_id, 0) for s in members}
            if len(values) > 1:
                warnings.append(
                    f'双目组 {name} 各目偏移不一致 ({sorted(values)} ns)')
        max_drop = float(self.profile.get('alignment', 'manual',
                                          'max_coverage_drop', default=0.1))
        if after_cov < before_cov - max_drop:
            warnings.append(
                f'预览窗口有效率下降 {before_cov - after_cov:.1%}，超过阈值 '
                f'{max_drop:.1%}')

        residual = self._residual_drift(adjustment, anchor_targets, warnings)

        return AdjustmentPreview(
            delta_ns=adjustment.delta_ns,
            affected_stream_ids=adjustment.stream_ids,
            anchor={
                'stream_id': adjustment.anchor_stream_id,
                'stage': adjustment.stage,
                'reference_stream_id': (self.anchor_stream_id
                                        if adjustment.stage == AlignmentStage.CAMERA
                                        else self.manifest.reference_stream_id),
                'sample_id': adjustment.anchor_sample_id,
                'auto_timestamp_ns': adjustment.auto_timestamp_ns,
                'target_robot_timestamp_ns': adjustment.target_robot_timestamp_ns,
                'frame_index': before.rows[frame_index].get('anchor_frame_idx'),
            },
            frame={
                'before': _row_summary(frame_before, self.manifest),
                'after': _row_summary(frame_after, self.manifest),
            },
            window_rows=[{'row': start + offset, **_row_summary(r, self.manifest)}
                         for offset, r in enumerate(after.rows)],
            coverage_before=before_cov,
            coverage_after=after_cov,
            over_gap_count=over_gap,
            out_of_range_ranges=out_ranges,
            warnings=warnings,
            residual_drift=residual,
        )

    def _residual_drift(self, adjustment: ManualAdjustment,
                        targets: Iterable[tuple[str, int]] | None,
                        warnings: list[str]) -> dict[str, Any] | None:
        if not targets:
            return None
        deltas = []
        for sample_id, target_ns in targets:
            delta = self.calculate_offset(adjustment.anchor_stream_id,
                                          sample_id, int(target_ns))
            deltas.append({'sample_id': str(sample_id),
                           'target_ns': int(target_ns),
                           'delta_ns': int(delta)})
        values = [item['delta_ns'] for item in deltas]
        spread = max(values) - min(values)
        threshold = int(round(float(self.profile.get(
            'alignment', 'manual', 'residual_drift_warning_ms', default=30.0))
            * NS_PER_MS))
        suspected = spread > threshold
        if suspected:
            warnings.append(
                f'首尾所需偏移相差 {spread / NS_PER_MS:.1f} ms，超过 '
                f'{threshold / NS_PER_MS:.1f} ms：可能仍存在时钟漂移或非线性误差，'
                '单次全局平移无法完全校正')
        return {'anchors': deltas, 'spread_ns': spread,
                'threshold_ns': threshold, 'suspected': suspected}

    # -- rebuild ----------------------------------------------------------
    def rebuild(self, adjustment: ManualAdjustment, *,
                activate: bool = True, timeout_s: float = 60.0) -> RevisionInfo:
        """Full derived rebuild of the alignment revision and optional switch."""
        with self.store.rebuild_lock(timeout_s):
            self._check_base_revision(adjustment.base_revision)
            current = self.current_revision()
            revision = self.store.next_revision()
            if revision <= current:
                revision = current + 1
            before_offsets = self.current_offsets()
            after_offsets = adjustment.offsets(before_offsets)
            result = self.store.align(
                self.manifest,
                anchor_stream_id=self.anchor_stream_id,
                other_stream_ids=self._image_stream_ids(),
                offsets_ns=after_offsets,
                max_match_gap_ns=self.max_match_gap_ns,
                target_fps=self._grid_fps(),
                joint_match=self.joint_match,
                required_robot_signals=self.required_robot_signals)
            timeline_rows = timeline_rows_from_grid(result.rows,
                                                    self.manifest.stream_ids)
            current_info = self.store.current()
            grid_hash = sha256_json(result.grid_timestamps_ns)
            if current_info is not None:
                self.store.require_usable(current)
                if current_info.manifest.get('reference_grid_hash') != grid_hash:
                    raise RevisionConflict('reference grid changed; revert to auto before rebuilding')
            base_coverage = None
            if current_info is not None:
                base_coverage = float(
                    current_info.quality.get('metrics', {}).get('coverage', 0.0))
            else:
                # first manual revision: compare against the automatic baseline
                base_coverage = float(self.auto_result().stats.get('coverage', 0.0))
            quality = self._quality_for(result, base_coverage=base_coverage)
            require_running_job()
            manifest = {
                'schema_version': 2,
                'session_id': self.manifest.session_id,
                'source_schema': self.manifest.source_schema,
                'reference_timeline_id': REFERENCE_TIMELINE_ID,
                'grid_semantics': GRID_SEMANTICS,
                'reference_grid_hash': grid_hash,
                'anchor_stream_id': self.anchor_stream_id,
                'base_revision': adjustment.base_revision,
                'adjustment': adjustment.to_dict(),
                'offsets_ns': {k: int(v) for k, v in after_offsets.items()},
                'previous_offsets_ns': {k: int(v) for k, v in before_offsets.items()},
                'stats': result.stats,
                'quality_ok': quality['ok'],
                'config': self.profile.data,
                'config_hash': self.config_hash,
                'code_version': self.code_version,
                'job_id': current_job_id(),
                'input_hashes': self.store.input_hashes(self.manifest),
                'capture_sha256': self.store.capture_hashes(),
                'created_at': _now(),
            }
            info = self.store.write_revision(
                revision, grid_rows=result.rows,
                timeline_rows=timeline_rows,
                manifest=manifest, quality=quality)
            self.store.write_lineage(info, current_info)
            self.store.append_adjustment({
                'schema_version': 1,
                'event': 'apply',
                'revision': revision,
                'base_revision': adjustment.base_revision,
                'adjustment': adjustment.to_dict(),
                'previous_offsets_ns': before_offsets,
                'new_offsets_ns': after_offsets,
                'quality_ok': quality['ok'],
                'created_at': _now(),
            })
            if activate and quality['ok']:
                with publish_job_output():
                    info = self._switch_revision(revision)
            return info

    def _quality_for(self, result: AlignmentResult,
                     *, base_coverage: float | None) -> dict[str, Any]:
        stats = result.stats
        evaluated = len(result.rows)
        valid_rows = stats.get('valid_rows', 0)
        pose_rows = stats.get('pose_valid_rows', 0)
        invalid_rows = evaluated - valid_rows
        coverage = stats.get('coverage', 0.0)
        camera_ratio = (valid_rows / pose_rows) if pose_rows else 0.0
        min_coverage = float(self.profile.get('alignment', 'min_coverage',
                                              default=0.5))
        max_drop = float(self.profile.get('alignment', 'manual',
                                          'max_coverage_drop', default=0.1))

        flags: dict[str, int] = {}
        for row in result.rows:
            for flag in _flag_set(row):
                flags[flag] = flags.get(flag, 0) + 1

        warnings: list[str] = []
        ok = valid_rows > 0 and coverage >= min_coverage
        if coverage < min_coverage:
            warnings.append(
                f'coverage {coverage:.1%} < required {min_coverage:.1%}')
        if base_coverage is not None and coverage < base_coverage - max_drop:
            ok = False
            warnings.append(
                f'coverage dropped from {base_coverage:.1%} to {coverage:.1%} '
                f'(max drop {max_drop:.1%})')
        if pose_rows and camera_ratio < 0.5:
            warnings.append(
                f'camera match validity {camera_ratio:.2%} is low')
        if self._grid_fps() is not None:
            limit = float(self.profile.get('alignment', 'max_clock_residual_ms'))
            clocks = {'PC to PLC': stats.get('clock_fit', {}), **stats.get('camera_clocks', {})}
            for name, clock in clocks.items():
                if clock.get('residual_max_abs_ms', 0) > limit:
                    warnings.append(f'{name}: clock residual exceeds {limit:g} ms')
                if clock.get('capture_latency_uncalibrated'):
                    warnings.append(f'{name}: capture-to-exposure delay has not been measured')
        for group, relative in stats.get('stereo_relative_offset_ns', {}).items():
            warnings.append(
                f'stereo group {group} has relative offset {relative / NS_PER_MS:.1f} ms')

        report = QualityReport(metrics={
            'rows': evaluated,
            'valid_rows': valid_rows,
            'invalid_rows': invalid_rows,
            'coverage': coverage,
            'pose_coverage': stats.get('pose_coverage', 0.0),
            'invalid_robot_fields': stats.get('invalid_robot_fields', {}),
            'camera_valid_ratio': camera_ratio,
            'out_of_range_rows': stats.get('out_of_range_rows', 0),
            'gap_rows': stats.get('gap_rows', 0),
            'camera_error_ms': stats.get('camera_error_ms', {}),
            'camera_to_anchor_error_ms': stats.get('camera_to_anchor_error_ms', {}),
            'camera_spread_ms': stats.get('camera_spread_ms', {}),
            'clock_fit': stats.get('clock_fit', {}),
            'camera_clocks': stats.get('camera_clocks', {}),
            'anchor_stream_id': self.anchor_stream_id,
        }, flags=dict(sorted(flags.items())))
        report.ok = ok
        report.generated_at = _now()
        payload = report.to_dict()
        payload['warnings'] = warnings
        payload['gate'] = {
            'min_coverage': min_coverage,
            'max_coverage_drop': max_drop,
        }
        # Surface the strongest problems as explicit issues for the UI.  Edge
        # rows outside robot coverage are expected; the gate is coverage-based.
        for flag, count in sorted(flags.items(), key=lambda kv: -kv[1])[:8]:
            if severity(flag) == 'info':
                continue
            payload['issues'].append({
                'code': flag, 'severity': severity(flag),
                'message': f'{flag}: {count} sample(s)', 'count': count,
            })
        return payload

    def _stale_for_revision(self, revision: int) -> dict[str, Any] | None:
        stale = self.store.stale_artifacts(revision)
        return {'alignment_revision': revision, 'artifacts': stale,
                'reason': f'alignment revision {revision}',
                'marked_at': _now()} if stale else None

    def _switch_revision(self, revision: int, *,
                         redo: list[int] | None = None) -> RevisionInfo | None:
        if revision > 0:
            info = self.store.require_usable(revision)
            if info.manifest.get('reference_grid_hash') != sha256_json(
                    self.auto_result().grid_timestamps_ns):
                raise RevisionConflict('revision uses a different automatic reference grid')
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
    def activate(self, revision: int) -> RevisionInfo | None:
        with self._revision_lock():
            if revision < 0:
                raise RevisionNotFound('revision must be >= 0')
            return self._switch_revision(revision)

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
        if revision <= 0:
            return self.auto_timeline()
        rows = self.store.read_timeline_rows(revision)
        return Timeline.from_rows(
            rows, reference_timeline_id=REFERENCE_TIMELINE_ID,
            alignment_revision=revision,
            grid_size=int(self.store.read_info(revision).manifest.get(
                'grid_size', len(rows))))


# ---------------------------------------------------------------------------
# row summaries / ranges
# ---------------------------------------------------------------------------

def _row_summary(row: dict[str, Any], manifest: SessionManifest) -> dict[str, Any]:
    streams: dict[str, Any] = {}
    for spec in manifest.image_streams:
        key = stream_column_key(spec.stream_id)
        streams[spec.stream_id] = {
            'sample_id': row.get(f'{key}.source_sample_id'),
            'error_ms': row.get(f'{key}.match_error_ms'),
            'camera_error_ms': row.get(f'{key}.camera_match_error_ms'),
            'in_range': row.get(f'{key}.in_range'),
            'gap_ok': row.get(f'{key}.gap_ok'),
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
        values = [row.get(f'arm{arm}_scope_position_{c}') for c in ('x', 'y', 'z')]
        if any(v is not None for v in values):
            robot[f'arm{arm}'] = values
    return {
        'timeline_timestamp_ns': int(row['timeline_timestamp_ns']),
        'valid': _row_valid(row),
        'quality_flags': sorted(_flag_set(row)),
        'streams': streams,
        'robot_scope_position_mm': robot,
        'anchor_frame_idx': row.get('anchor_frame_idx'),
    }


def _ranges_for_flags(rows: Iterable[dict[str, Any]],
                      flags: set[str]) -> list[TimeRange]:
    rows = list(rows)
    if not rows:
        return []
    ts = [int(r['timeline_timestamp_ns']) for r in rows]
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
