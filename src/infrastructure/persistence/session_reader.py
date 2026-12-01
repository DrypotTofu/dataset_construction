"""Build a session manifest from declared camera streams and per-arm robot data."""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from domain.session import SessionManifest
from domain.paths import path_component
from domain.streams import StreamSpec
from domain.timeline import parse_ns

ROBOT_STREAM_ID = 'robot.state'


class SessionReadError(ValueError):
    """The session directory cannot be mapped onto the v2 contract."""


# ---------------------------------------------------------------------------
# small CSV helpers (no pandas dependency for the contract layer)
# ---------------------------------------------------------------------------

def _csv_summary(path: Path, column: str = 'timestamp_ns', limit: int = 0):
    """Count CSV records and collect bounded samples and time bounds in one pass."""
    count = 0
    samples = []
    first = last = None
    with path.open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        header = list(reader.fieldnames or ())
        for row in reader:
            count += 1
            if len(samples) < limit:
                samples.append(row)
            try:
                value = parse_ns(row.get(column))
            except ValueError:
                continue
            first = value if first is None else min(first, value)
            last = value if last is None else max(last, value)
    return header, count, (first, last) if first is not None else None, samples


# ---------------------------------------------------------------------------
# discovery / mapping
# ---------------------------------------------------------------------------

def load_session_json(session_dir: Path) -> dict[str, Any]:
    path = session_dir / 'session.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def camera_bindings(metadata: dict[str, Any]) -> dict[str, dict[str, Any]]:
    declared = metadata.get('capture_streams')
    if declared is None:
        return {}
    if not isinstance(declared, list):
        raise SessionReadError('capture_streams must be an array')
    bindings = {}
    for index, binding in enumerate(declared):
        if not isinstance(binding, dict):
            raise SessionReadError(f'capture_streams[{index}] must be an object')
        try:
            stream_id = path_component(binding.get('stream_id'))
        except ValueError as exc:
            raise SessionReadError(f'capture_streams[{index}]: {exc}') from exc
        if stream_id in bindings:
            raise SessionReadError(f'duplicate camera stream {stream_id}')
        bindings[stream_id] = binding
    return bindings


def _source_index(session_json: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for src in session_json.get('sources') or ():
        if isinstance(src, dict) and src.get('name'):
            out[str(src['name'])] = src
    return out


def _estimate_fps(timestamps: Iterable[int], *, max_samples: int = 2000) -> float | None:
    ts: list[int] = []
    for value in timestamps:
        ts.append(int(value))
        if len(ts) >= max_samples:
            break
    if len(ts) < 3:
        return None
    deltas = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a)
    if not deltas:
        return None
    median = deltas[len(deltas) // 2]
    return round(1e9 / median, 3) if median > 0 else None


def _camera_spec(cam_dir: Path,
                 binding: dict[str, Any],
                 sources: dict[str, dict[str, Any]]) -> StreamSpec:
    meta_path = cam_dir / 'metadata.csv'
    kind = binding.get('timestamp_kind')
    if kind == 'hws_capture_frame':
        column, scale = 'device_timestamp_100ns', 100
    elif kind:
        column, scale = 'device_timestamp_ns', 1
    else:
        column, scale = 'timestamp_ns', 1
    _, count, bounds, rows = _csv_summary(meta_path, column, limit=2000)
    fps = _estimate_fps(sorted(int(r[column]) * scale for r in rows
                               if str(r.get(column, '')).lstrip('-').isdigit()), max_samples=len(rows))
    width = height = None
    if rows:
        try:
            width = int(float(rows[0].get('width') or 0)) or None
            height = int(float(rows[0].get('height') or 0)) or None
        except (TypeError, ValueError):
            width = height = None
    src = sources.get(cam_dir.name, {})
    stream_id = binding['stream_id']
    quality: list[str] = []
    if count == 0:
        quality.append('missing_stream')
    timestamp_source = str(binding.get('timestamp_kind') or src.get('timestamp_source') or '')
    clock_domain = 'device' if (binding.get('timestamp_kind') or timestamp_source == 'device') else 'host_pc'
    return StreamSpec(
        stream_id=stream_id,
        modality=binding.get('modality', 'image'),
        role=binding.get('role', 'camera'),
        source_type=str(binding.get('source_type')
                        or ('hws_camera_process'
                            if 'hws' in str(src.get('backend', ''))
                            else 'camera')),
        path=cam_dir.name,
        clock_domain=clock_domain,
        fps=fps or (float(src['fps']) if src.get('fps') else None),
        frame_count=count,
        start_timestamp_ns=bounds[0] * scale if bounds else None,
        end_timestamp_ns=bounds[1] * scale if bounds else None,
        stereo_group=binding.get('stereo_group'),
        side=binding.get('side'),
        arm_id=binding.get('arm_id'),
        source_group=binding.get('source_group'),
        calibration_ref=binding.get('calibration_ref'),
        quality_flags=tuple(quality),
        metadata={
            'camera_dir': cam_dir.name,
            'width': width,
            'height': height,
            'timestamp_source': timestamp_source,
            **{key: binding[key] for key in ('device_name', 'ip_address', 'capture_delay_ns')
               if key in binding},
        },
    )


def _robot_spec(session_dir: Path,
                sources: dict[str, dict[str, Any]],
                session_json: dict[str, Any]) -> StreamSpec | None:
    from infrastructure.persistence.session_layout import find_per_arm_robot_pose_csvs

    csvs = find_per_arm_robot_pose_csvs(session_dir)
    rows: dict[str, int] = {}
    bounds: list[tuple[int, int]] = []
    columns: list[str] = []
    for arm, path in csvs.items():
        header, rows[str(arm)], span, _ = _csv_summary(path)
        if span:
            bounds.append(span)
        if not columns:
            columns = header
    if not rows:
        return None
    arms = sorted(int(arm) for arm in rows)
    start = min(b[0] for b in bounds) if bounds else None
    end = max(b[1] for b in bounds) if bounds else None
    src = sources.get('robot_pose', {})
    return StreamSpec(
        stream_id=ROBOT_STREAM_ID,
        modality='robot_state',
        role='robot_state',
        source_type='twincat',
        path='robot_pose',
        clock_domain='plc',
        fps=(1000.0 / float(src['cycle_period_ms'])
             if src.get('cycle_period_ms') else None),
        frame_count=max(rows.values()),
        start_timestamp_ns=start,
        end_timestamp_ns=end,
        robot_profile=str(session_json.get('robot_profile') or 'datacollection_4arm'),
        quality_flags=() if all(rows.values()) else ('missing_stream',),
        metadata={
            'arms': arms,
            'rows_per_arm': rows,
            'columns': columns,
            'symbols': src.get('symbols', {}),
        },
    )


def build_session_manifest(
    session_dir: str | Path,
    *,
    session_id: str | None = None,
    created_at: str | None = None,
) -> SessionManifest:
    session = Path(session_dir)
    if not session.is_dir():
        raise SessionReadError(f'not a session directory: {session}')
    session_json = load_session_json(session)
    declared = camera_bindings(session_json)
    if session_json.get('capture_error'):
        raise SessionReadError(f"{session}: {session_json['capture_error']}")
    sources = _source_index(session_json)

    streams: list[StreamSpec] = []
    root = session.resolve()
    for stream_id, binding in declared.items():
        camera = session / stream_id
        if not camera.resolve().is_relative_to(root) or not (camera / 'metadata.csv').is_file():
            raise SessionReadError(f'{session}: missing or invalid camera stream {stream_id}')
        spec = _camera_spec(camera, binding, sources)
        if not spec.frame_count:
            raise SessionReadError(f'{session}: camera stream {stream_id} has no frames')
        streams.append(spec)

    robot = _robot_spec(session, sources, session_json)
    if robot is not None:
        streams.append(robot)

    if not streams:
        raise SessionReadError(f'{session}: no declared camera streams or per-arm robot data')

    notes: dict[str, Any] = {
        'session_json': {
            'started_at_ns': session_json.get('started_at_ns'),
            'stopped_at_ns': session_json.get('stopped_at_ns'),
            'duration_s': session_json.get('duration_s'),
            'samples_written': session_json.get('samples_written', {}),
        },
        'source_types': {name: str(src.get('backend') or src.get('timestamp_mode') or '')
                         for name, src in sources.items()},
    }
    if declared and session_json.get('capture_processing'):
        notes['capture_processing'] = session_json['capture_processing']
    meta_path = session / 'session_meta.json'
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError):
            meta = {}
        if isinstance(meta, dict):
            for key in ('task_instruction', 'task_type', 'organ_model',
                        'subtask_sequence', 'instruments', 'operator'):
                if key in meta:
                    notes[key] = meta[key]

    reference = ROBOT_STREAM_ID if robot is not None else streams[0].stream_id
    return SessionManifest(
        session_id=session_id or session.name,
        streams=tuple(streams),
        reference_stream_id=reference,
        source_schema='v2' if declared else 'v1',
        created_at=created_at or datetime.now().astimezone().isoformat(
            timespec='seconds'),
        notes=notes,
    )


def read_manifest_file(path: str | Path) -> SessionManifest:
    p = Path(path)
    return SessionManifest.from_dict(json.loads(p.read_text(encoding='utf-8')))


def write_manifest_file(manifest: SessionManifest, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(manifest.to_json() + '\n', encoding='utf-8')
    return p
