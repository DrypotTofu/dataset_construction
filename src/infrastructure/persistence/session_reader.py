"""v1 session reader: existing directory layout -> :class:`SessionManifest`.

Execution plan P1-02.  Historical sessions stay exactly where they are; this
module only *maps* them onto the v2 logical stream contract.  No raw file is
moved, renamed or rewritten.

Default mapping of the current rig::

    camera_arm_2 -> endoscope.main    (image, role=endoscope)
    camera_arm_1 -> wrist.arm_1      (image, role=wrist, arm_id=1)
    camera_arm_3 -> wrist.arm_3      (image, role=wrist, arm_id=3)
    robot_pose   -> robot.state      (robot_state)

A rig with two synchronised endoscope channels can pass ``bindings`` to declare
``endoscope.left`` / ``endoscope.right`` without touching the reader::

    build_session_manifest(session, bindings={
        'camera_endo_left':  {'stream_id': 'endoscope.left', 'role': 'endoscope',
                              'stereo_group': 'endoscope', 'side': 'left'},
        'camera_endo_right': {'stream_id': 'endoscope.right', 'role': 'endoscope',
                              'stereo_group': 'endoscope', 'side': 'right'},
    })
"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from domain.session import SessionManifest
from domain.streams import StreamSpec
from domain.timeline import parse_ns

_CAMERA_ARM_RE = re.compile(r'^camera_arm(?P<arm>\d+)$')
_NON_CAMERA_DIRS = frozenset({
    'robot_pose', 'camera_anchor_alignment', 'annotations',
    'episodes', 'dataset_export', 'previews',
    'alignment', 'lerobot_dataset', '_web_preview', '_web_logs', 'packed',
    '__pycache__', '_trash',
})

#: Default logical binding for the shipped three-camera rig.
DEFAULT_BINDINGS: dict[str, dict[str, Any]] = {
    'camera_arm_2': {
        'stream_id': 'endoscope.main',
        'modality': 'image',
        'role': 'endoscope',
        'arm_id': 2,
        'source_group': 'endoscope_rig',
    },
    'camera_arm_1': {
        'stream_id': 'wrist.arm_1',
        'modality': 'image',
        'role': 'wrist',
        'arm_id': 1,
        'source_group': 'wrist_rig',
    },
    'camera_arm_3': {
        'stream_id': 'wrist.arm_3',
        'modality': 'image',
        'role': 'wrist',
        'arm_id': 3,
        'source_group': 'wrist_rig',
    },
}

ROBOT_STREAM_ID = 'robot.state'


class SessionReadError(ValueError):
    """The session directory cannot be mapped onto the v2 contract."""


# ---------------------------------------------------------------------------
# small CSV helpers (no pandas dependency for the contract layer)
# ---------------------------------------------------------------------------

def _read_csv_rows(path: Path, limit: int | None = None) -> list[dict[str, str]]:
    with open(path, encoding='utf-8-sig', newline='') as fh:
        reader = csv.DictReader(fh)
        rows: list[dict[str, str]] = []
        for row in reader:
            rows.append(row)
            if limit is not None and len(rows) >= limit:
                break
    return rows


def _csv_header(path: Path) -> list[str]:
    with open(path, encoding='utf-8-sig', newline='') as fh:
        reader = csv.reader(fh)
        try:
            return next(reader)
        except StopIteration:
            return []


def _csv_row_count(path: Path) -> int:
    """Data rows without parsing (same approach as the web session index)."""
    count = 0
    last = b''
    with open(path, 'rb') as fh:
        while chunk := fh.read(1 << 20):
            count += chunk.count(b'\n')
            last = chunk[-1:]
    if last != b'\n':
        count += 1
    return max(0, count - 1)


def _csv_time_bounds(path: Path, column: str = 'timestamp_ns') -> tuple[int, int] | None:
    """First/last timestamp of a CSV written in chronological order."""
    header = _csv_header(path)
    if column not in header:
        return None
    idx = header.index(column)
    first: int | None = None
    last: int | None = None
    with open(path, encoding='utf-8-sig', newline='') as fh:
        reader = csv.reader(fh)
        next(reader, None)
        for row in reader:
            if idx >= len(row):
                continue
            try:
                value = parse_ns(row[idx])
            except ValueError:
                continue
            first = value if first is None else min(first, value)
            last = value if last is None else max(last, value)
    if first is None or last is None:
        return None
    return first, last


# ---------------------------------------------------------------------------
# discovery / mapping
# ---------------------------------------------------------------------------

def discover_camera_dirs(session_dir: Path) -> list[Path]:
    """Directories that look like a camera stream (contain ``metadata.csv``)."""
    out: list[Path] = []
    for child in sorted(session_dir.iterdir()):
        if not child.is_dir() or child.name.startswith('_') \
                or child.name.startswith('.'):
            continue
        if child.name in _NON_CAMERA_DIRS:
            continue
        if (child / 'metadata.csv').is_file():
            out.append(child)
    return out


def load_session_json(session_dir: Path) -> dict[str, Any]:
    for name in ('session.json', 'session_meta.json'):
        path = session_dir / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return {}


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


def _camera_spec(session_dir: Path, cam_dir: Path,
                 binding: dict[str, Any],
                 sources: dict[str, dict[str, Any]]) -> StreamSpec:
    meta_path = cam_dir / 'metadata.csv'
    rows = _read_csv_rows(meta_path, limit=2000)
    count = _csv_row_count(meta_path)
    kind = binding.get('timestamp_kind')
    if kind == 'hws_capture_frame':
        column, scale = 'device_timestamp_100ns', 100
    elif kind:
        column, scale = 'device_timestamp_ns', 1
    else:
        column, scale = 'timestamp_ns', 1
    bounds = _csv_time_bounds(meta_path, column)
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
    stream_id = binding.get('stream_id') or _default_stream_id(cam_dir)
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
        arm_id=binding.get('arm_id', _arm_id_from_name(cam_dir.name)),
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


def _default_stream_id(cam_dir: Path) -> str:
    arm = _arm_id_from_name(cam_dir.name)
    return f'camera.arm_{arm}' if arm is not None else f'camera.{cam_dir.name}'


def _arm_id_from_name(name: str) -> int | None:
    match = _CAMERA_ARM_RE.match(name)
    return int(match.group('arm')) if match else None


def _robot_spec(session_dir: Path,
                sources: dict[str, dict[str, Any]],
                session_json: dict[str, Any]) -> StreamSpec | None:
    from infrastructure.persistence.session_layout import find_per_arm_robot_pose_csvs

    csvs = find_per_arm_robot_pose_csvs(session_dir)
    if not csvs:
        return None
    arms = sorted(csvs)
    rows: dict[str, int] = {}
    bounds: list[tuple[int, int]] = []
    columns: list[str] = []
    for arm, path in csvs.items():
        rows[str(arm)] = _csv_row_count(path)
        b = _csv_time_bounds(path)
        if b:
            bounds.append(b)
        if not columns:
            columns = _csv_header(path)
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
        frame_count=max(rows.values()) if rows else 0,
        start_timestamp_ns=start,
        end_timestamp_ns=end,
        robot_profile=str(session_json.get('robot_profile') or 'datacollection_4arm'),
        quality_flags=() if rows else ('missing_stream',),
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
    bindings: dict[str, dict[str, Any]] | None = None,
    session_id: str | None = None,
    created_at: str | None = None,
) -> SessionManifest:
    """Read recorded stream identities, falling back to legacy directory bindings."""
    session = Path(session_dir)
    if not session.is_dir():
        raise SessionReadError(f'not a session directory: {session}')
    session_json = load_session_json(session)
    declared = session_json.get('capture_streams') or []
    if declared and session_json.get('capture_error'):
        raise SessionReadError(f"{session}: {session_json['capture_error']}")
    sources = _source_index(session_json)
    mapping = dict(DEFAULT_BINDINGS)
    for cam_name, override in (bindings or {}).items():
        base = dict(DEFAULT_BINDINGS.get(cam_name, {}))
        base.update(override)
        mapping[cam_name] = base

    streams: list[StreamSpec] = []
    camera_dirs = discover_camera_dirs(session)
    if declared:
        folders = {path.name: path for path in camera_dirs}
        camera_dirs = []
        for binding in declared:
            stream_id = binding['stream_id']
            if stream_id not in folders:
                raise SessionReadError(f'{session}: missing camera stream {stream_id}')
            mapping[stream_id] = binding
            camera_dirs.append(folders[stream_id])
    for cam_dir in camera_dirs:
        binding = mapping.get(cam_dir.name, {})
        spec = _camera_spec(session, cam_dir, binding, sources)
        if declared and not spec.frame_count:
            raise SessionReadError(f'{session}: camera stream {spec.stream_id} has no frames')
        streams.append(spec)

    robot = _robot_spec(session, sources, session_json)
    if robot is not None:
        streams.append(robot)

    if not streams:
        raise SessionReadError(f'{session}: no camera metadata.csv or robot_pose data')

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
