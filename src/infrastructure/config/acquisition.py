"""Configuration loading and validation for acquisition sessions."""
from __future__ import annotations

import math
import re
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

import yaml

from domain.acquisition_config import CAMERA_SOURCE_TYPES, iter_camera_sources
from infrastructure.persistence.atomic_io import atomic_write_text

from infrastructure.acquisition.registry import SOURCE_BUILDERS
from application.acquisition.session import SessionConfig

_STREAM_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*')


def _source_label(source_cfg: dict[str, Any], index: int) -> str:
    return str(source_cfg.get('name') or source_cfg.get('type') or f'source[{index}]')


def validate_session_config(config: SessionConfig) -> None:
    """Fail fast on ambiguous or contradictory source configuration."""
    errors: list[str] = []
    limits = {'alignment_fps': (1, 240), 'max_match_gap_ms': (0.1, 1000),
              'chunk_steps': (1, 600)}
    if not isinstance(config.processing, dict):
        errors.append('processing must be a mapping')
    else:
        for key, value in config.processing.items():
            if key not in limits:
                errors.append(f'unknown acquisition processing key: {key}')
                continue
            minimum, maximum = limits[key]
            allowed_type = (int, float) if key == 'max_match_gap_ms' else (int,)
            if (not isinstance(value, allowed_type) or isinstance(value, bool)
                    or not minimum <= value <= maximum):
                errors.append(f'invalid processing.{key}: {value!r}')
    sources = config.sources
    if not isinstance(sources, list):
        errors.append('sources must be a list of mappings')
        sources = []
    elif not sources:
        errors.append('at least one source is required')

    for index, source_cfg in enumerate(sources):
        if not isinstance(source_cfg, dict):
            errors.append(f'source[{index}]: source entries must be mappings')

    enabled_sources = [
        (i, s) for i, s in enumerate(sources)
        if isinstance(s, dict) and s.get('enabled') is not False
    ]
    if not enabled_sources:
        errors.append('at least one source must be enabled')

    names: set[str] = set()
    arm_ids: dict[int, str] = {}
    devices: dict[tuple[str, int | str], str] = {}
    stream_ids: set[str] = set()

    for index, source_cfg in enabled_sources:
        label = _source_label(source_cfg, index)
        kind = source_cfg.get('type')
        if not isinstance(kind, str) or kind not in SOURCE_BUILDERS:
            errors.append(f'{label}: unknown source type {kind!r}')
            continue

        name = str(source_cfg.get('name') or kind)
        if name in names:
            errors.append(f'{label}: duplicate source name {name!r}')
        names.add(name)
        stream_id = source_cfg.get('stream_id')
        if stream_id is not None:
            if not isinstance(stream_id, str) or not _STREAM_ID.fullmatch(stream_id) or stream_id.endswith('.'):
                errors.append(f'{label}: invalid stream_id {stream_id!r}')
            elif stream_id in stream_ids:
                errors.append(f'{label}: duplicate stream_id {stream_id!r}')
            else:
                stream_ids.add(stream_id)

        arm_id = source_cfg.get('arm_id')
        if arm_id is not None:
            if not isinstance(arm_id, int) or not 1 <= arm_id <= 4:
                errors.append(f'{label}: arm_id must be an integer in 1..4')
            elif stream_id is None and arm_id in arm_ids:
                errors.append(
                    f'{label}: arm_id {arm_id} is already used by {arm_ids[arm_id]!r}'
                )
            elif stream_id is None:
                arm_ids[arm_id] = label

        if kind in CAMERA_SOURCE_TYPES:
            if stream_id is None:
                errors.append(f'{label}: camera stream_id is required')
            if kind == 'mvs_action_camera_process':
                selector = None
                cameras = source_cfg.get('cameras')
                if not isinstance(cameras, list) or len(cameras) != 2:
                    errors.append(f'{label}: cameras must contain exactly two wrist cameras')
                    cameras = []
                for camera in cameras:
                    if not isinstance(camera, dict):
                        errors.append(f'{label}: each camera must be a mapping')
                        continue
                    child_id = camera.get('stream_id')
                    child_label = f'{label}/{child_id}'
                    if (not isinstance(child_id, str) or not _STREAM_ID.fullmatch(child_id)
                            or child_id.endswith('.')):
                        errors.append(f'{label}: invalid child camera stream_id {child_id!r}')
                    elif child_id in stream_ids:
                        errors.append(f'{child_label}: duplicate stream_id {child_id!r}')
                    else:
                        stream_ids.add(child_id)
                    try:
                        child_selector = ('mvs_sdk', str(IPv4Address(str(camera.get('ip_address')))))
                    except ValueError:
                        errors.append(f'{child_label}: ip_address must be a camera IPv4 address')
                    else:
                        if child_selector in devices:
                            errors.append(f'{child_label}: camera is already used by {devices[child_selector]!r}')
                        else:
                            devices[child_selector] = child_label
                    delay = camera.get('packet_delay_ticks')
                    if delay is not None and (not isinstance(delay, int) or delay < 0):
                        errors.append(f'{child_label}: packet_delay_ticks must be a non-negative integer')
                if source_cfg.get('timestamp_policy', 'exposure_end') not in ('exposure_end', 'device_frame'):
                    errors.append(f'{label}: invalid MVS timestamp_policy')
                trigger_fps = source_cfg.get('trigger_fps', 30.0)
                if isinstance(trigger_fps, bool) or not isinstance(trigger_fps, (int, float)) \
                        or not 1 <= trigger_fps <= 240:
                    errors.append(f'{label}: trigger_fps must be in 1..240')
                    trigger_fps = 30.0
                phase = source_cfg.get('trigger_phase_ns', 0)
                if not isinstance(phase, int) or isinstance(phase, bool) or not 0 <= phase < 1e9 / trigger_fps:
                    errors.append(f'{label}: trigger_phase_ns must be within one trigger period')
                for key in ('action_device_key', 'action_group_key', 'action_group_mask'):
                    value = source_cfg.get(key, 1)
                    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= 0xffffffff:
                        errors.append(f'{label}: {key} must be a positive uint32')
                try:
                    IPv4Address(str(source_cfg.get('action_broadcast_address', '255.255.255.255')))
                except ValueError:
                    errors.append(f'{label}: invalid action_broadcast_address')
                ack_timeout = source_cfg.get('action_ack_timeout_ms', 0)
                if not isinstance(ack_timeout, int) or isinstance(ack_timeout, bool) \
                        or not 0 <= ack_timeout <= 1000:
                    errors.append(f'{label}: action_ack_timeout_ms must be in 0..1000')
            elif kind == 'mvs_camera_process':
                try:
                    selector = ('mvs_sdk', str(IPv4Address(str(source_cfg.get('ip_address')))))
                except ValueError:
                    errors.append(f'{label}: ip_address must be a camera IPv4 address')
                    selector = None
                if source_cfg.get('timestamp_policy', 'exposure_end') not in ('exposure_end', 'device_frame'):
                    errors.append(f'{label}: invalid MVS timestamp_policy')
                if source_cfg.get('trigger_mode', 'continuous') not in ('continuous', 'hardware'):
                    errors.append(f'{label}: trigger_mode must be continuous or hardware')
                if source_cfg.get('trigger_source', 'Line0') not in ('Line0', 'Line1'):
                    errors.append(f'{label}: trigger_source must be Line0 or Line1')
                if source_cfg.get('trigger_activation', 'RisingEdge') not in ('RisingEdge', 'FallingEdge'):
                    errors.append(f'{label}: trigger_activation must be RisingEdge or FallingEdge')
                delay = source_cfg.get('packet_delay_ticks')
                if delay is not None and (not isinstance(delay, int) or delay < 0):
                    errors.append(f'{label}: packet_delay_ticks must be a non-negative integer')
            else:
                device_name = source_cfg.get('device_name')
                if not isinstance(device_name, str) or not device_name.strip():
                    errors.append(f'{label}: HWS device_name is required')
                    selector = None
                else:
                    selector = ('hws_sdk', re.sub(r'\s+', '', device_name).casefold())
            if selector is not None:
                if selector in devices:
                    errors.append(f'{label}: device {selector!r} is already used by {devices[selector]!r}')
                else:
                    devices[selector] = label

            for key in ('width', 'height'):
                value = source_cfg.get(key)
                if value is not None and (not isinstance(value, int) or value <= 0):
                    errors.append(f'{label}: {key} must be a positive integer')

            target_fps = source_cfg.get('target_fps')
            if kind == 'mvs_action_camera_process' and target_fps is not None:
                errors.append(f'{label}: target_fps is unsupported; use trigger_fps for Action Command capture')
            elif target_fps is not None and (
                    type(target_fps) not in (int, float) or not 0 < target_fps < math.inf):
                errors.append(f'{label}: target_fps must be positive and finite')

            png_compression = source_cfg.get('png_compression', 1)
            if type(png_compression) is not int or not 0 <= png_compression <= 9:
                errors.append(f'{label}: png_compression must be in 0..9')

            writer_threads = source_cfg.get('writer_threads', 1)
            if not isinstance(writer_threads, int) or writer_threads < 1:
                errors.append(f'{label}: writer_threads must be a positive integer')

            if kind == 'hws_camera_process':
                delay = source_cfg.get('capture_delay_ns')
                if delay is not None and (not isinstance(delay, int) or delay < 0):
                    errors.append(f'{label}: capture_delay_ns must be a non-negative integer')
                buffer_count = source_cfg.get('buffer_count', 4)
                if not isinstance(buffer_count, int) or buffer_count < 1:
                    errors.append(f'{label}: buffer_count must be a positive integer')

        if kind == 'twincat':
            if source_cfg.get('timestamp_mode', 'pc_arrival') not in ('pc_arrival', 'pc_cycle', 'twincat'):
                errors.append(f'{label}: invalid timestamp_mode')
            alpha = source_cfg.get('twincat_master_sync_alpha', 0.05)
            if type(alpha) not in (int, float) or not 0 <= alpha <= 1:
                errors.append(f'{label}: twincat_master_sync_alpha must be in [0, 1]')
            cycles_per_ms = source_cfg.get('twincat_timestamp_cycles_per_ms')
            if cycles_per_ms is not None and (
                    type(cycles_per_ms) not in (int, float) or not 0 < cycles_per_ms <= 1_000_000):
                errors.append(f'{label}: twincat_timestamp_cycles_per_ms must produce a positive cycle time in nanoseconds')
            selected_arm = source_cfg.get('selected_arm', 1)
            if not isinstance(selected_arm, int) or not 1 <= selected_arm <= 4:
                errors.append(f'{label}: selected_arm must be an integer in 1..4')
            num_connections = source_cfg.get('num_connections', 1)
            if not isinstance(num_connections, int) or num_connections < 1:
                errors.append(f'{label}: num_connections must be a positive integer')

    if errors:
        details = '\n'.join(f'  - {error}' for error in errors)
        raise ValueError(f'Invalid acquisition configuration:\n{details}')


def load_config(path: str | Path) -> SessionConfig:
    """Load and validate a YAML acquisition config."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ValueError(f'Invalid acquisition YAML in {path}: {exc}') from exc
    if not isinstance(data, dict):
        raise ValueError(f'Invalid acquisition configuration: {path} must contain a mapping')
    try:
        config = SessionConfig(**data)
    except TypeError as exc:
        raise ValueError(f'Invalid acquisition configuration: {exc}') from exc
    validate_session_config(config)
    return config


def read_base_dir(path: str | Path) -> str | None:
    """``base_dir`` value of an acquisition config (None when absent)."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get('base_dir')
    return None if value is None else str(value)


def set_base_dir(path: str | Path, base_dir: str) -> None:
    """Rewrite the top-level ``base_dir:`` line of an acquisition config.

    Line-level rewrite on purpose: a full yaml.safe_dump would delete every
    comment in these hand-maintained configs (device selectors and format notes).
    Creates the key right after the leading comment block when missing.

    ``base_dir`` is resolved by the acquisition session relative to the
    process CWD, so an absolute path is what the picker writes.
    """
    p = Path(path)
    with p.open(encoding='utf-8', newline='') as source:
        text = source.read()
    eol = '\r\n' if '\r\n' in text else '\n'
    scalar = yaml.safe_dump(base_dir, default_style='"', allow_unicode=True,
                            width=float('inf')).rstrip('\n')
    lines = text.splitlines(keepends=True)
    for i in reversed(range(len(lines))):
        if not re.match(r"""^(?:base_dir|'base_dir'|"base_dir")\s*:""", lines[i]):
            continue
        lines[i] = f'base_dir: {scalar}{eol}'
        break
    else:
        insert_at = 0
        while insert_at < len(lines) and (
                not lines[insert_at].strip() or lines[insert_at].lstrip().startswith('#')):
            insert_at += 1
        lines.insert(insert_at, f'base_dir: {scalar}{eol}')
    updated = ''.join(lines)
    if not isinstance(parsed := yaml.safe_load(updated), dict) or parsed.get('base_dir') != base_dir:
        raise ValueError(f'Could not update top-level base_dir in {p}')
    atomic_write_text(p, updated)
