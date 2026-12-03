"""Configuration profiles with explicit defaults, merging and validation.

Execution plan section 9.1::

    system defaults < robot/rig profile < processing/export profile < run overrides

Profiles are plain mappings so they can be loaded from YAML (PyYAML) or JSON
without pulling a validation framework into the core package.  The effective
configuration is always written next to the derived artifacts together with its
SHA-256 hash, so a dataset can be reproduced exactly.
"""
from __future__ import annotations

import hashlib
import math
import json
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from domain.constants import ALIGN_ERROR_THRESHOLD_MS, CHUNK_STEPS, TARGET_FPS

SCHEMA_VERSION = 2


class ConfigError(ValueError):
    """Invalid configuration profile."""


DEFAULTS: dict[str, Any] = {
    'schema_version': SCHEMA_VERSION,
    'alignment': {
        'reference_stream': 'robot.state',
        'anchor_stream': 'endoscope.main',
        'target_fps': TARGET_FPS,
        'clock_fit': 'linear',
        'orientation_interpolation': 'slerp',
        'discrete_signal_policy': 'nearest',
        'max_match_gap_ms': ALIGN_ERROR_THRESHOLD_MS,
        'joint_match': True,
        'allow_extrapolation': False,
        'max_clock_residual_ms': 2.0,
        'min_coverage': 0.5,
        'required_robot_signals': [],
        'manual': {
            'default_scope': 'stereo_group',
            'allow_individual_stereo_adjustment': False,
            'preview_window_s': 2.0,
            'residual_drift_warning_ms': 30.0,
            'max_coverage_drop': 0.1,
            'min_robot_coverage': 0.99,
            'stage_gates': {
                'camera': {'max_anchor_coverage_drop': 0.0},
                'robot': {'max_coverage_drop': None},
            },
            'max_stereo_offset_ms': 0.0,
        },
    },
    'cleaning': {
        'interval_convention': 'left_closed_right_open',
        'auto_static_detection': {
            'enabled': False,
            'position_threshold_mm': 0.2,
            'min_duration_s': 2.0,
            'jaw_change_threshold_deg': 1.0,
        },
        'image_quality': {
            'enabled': False,
            'black_mean_max': 12.0,
            'overexposed_mean_min': 244.0,
            'blur_variance_min': 12.0,
        },
    },
    'dataset': {
        'format': 'lerobot',
        'format_version': '3.0',
        'episode_granularity': 'task',
        'instruction_level': 'task',
        'video_codec': 'libx264',
        'on_invalid': 'reject',
        'action_layout': 'per_arm',
        'preserve_source_timestamps': True,
        'chunk_steps': CHUNK_STEPS,
        'min_duration_s': 0.0,
        'vocabulary_path': '',
        'image_sizes': {},
        'roundtrip_samples': 5,
        'warn_match_gap_fraction': 0.9,
        'warn_active_ratio_below': 0.05,
        'estimated_video_mbps_per_stream': 8.0,
    },
}

_ENUMS = {
    ('alignment', 'clock_fit'): ('linear', 'none'),
    ('alignment', 'orientation_interpolation'): ('slerp', 'linear', 'nearest'),
    ('alignment', 'discrete_signal_policy'): ('nearest',),
    ('alignment', 'manual', 'default_scope'): ('stream', 'stereo_group',
                                                'source_group'),
    ('cleaning', 'interval_convention'): ('left_closed_right_open',),
    ('dataset', 'format'): ('lerobot', 'open_h'),
    ('dataset', 'episode_granularity'): ('task', 'subtask'),
    ('dataset', 'instruction_level'): ('task', 'subtask'),
    ('dataset', 'on_invalid'): ('reject', 'quarantine', 'keep_with_mask'),
    ('dataset', 'action_layout'): ('per_arm',),
}


_MISSING = object()


def _dig(data: dict[str, Any], keys: Iterable[str], missing: Any = None) -> Any:
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return missing
        cur = cur[key]
    return cur


def _leaf_keys(data: dict[str, Any], prefix: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    for key, value in data.items():
        path = prefix + (key,)
        if isinstance(value, dict):
            out |= _leaf_keys(value, path)
        else:
            out.add(path)
    return out


_DEFAULT_LEAVES = _leaf_keys(DEFAULTS)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    out = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = deepcopy(value)
    return out


def load_profile(path: str | Path) -> dict[str, Any]:
    """Load a YAML or JSON profile file."""
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f'profile not found: {p}')
    text = p.read_text(encoding='utf-8')
    if p.suffix.lower() in ('.json',):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f'{p}: invalid JSON: {exc}') from exc
    elif p.suffix.lower() in ('.yaml', '.yml'):
        try:
            import yaml  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise ConfigError(
                f'{p}: PyYAML is not installed; use a .json profile or install '
                'pyyaml (dependency group "core")') from exc
        try:
            data = yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 - surface parser error
            raise ConfigError(f'{p}: invalid YAML: {exc}') from exc
    else:
        raise ConfigError(f'{p}: unsupported profile extension {p.suffix!r}')
    if not isinstance(data, dict):
        raise ConfigError(f'{p}: profile must be a mapping at top level')
    return data


def validate_profile(data: dict[str, Any], *, strict: bool = True) -> list[str]:
    """Return human-readable problems; empty list means valid."""
    problems: list[str] = []
    if not isinstance(data, dict):
        return [f'profile must be a mapping, got {type(data).__name__}']

    unknown = {path for path in _leaf_keys(data) - _DEFAULT_LEAVES
               if path[:2] != ('dataset', 'image_sizes')}
    for name in sorted('.'.join(map(str, path)) for path in unknown):
        problems.append(f'unknown config field: {name}')

    if data.get('schema_version') != SCHEMA_VERSION:
        problems.append(
            f'schema_version must be {SCHEMA_VERSION}, got '
            f'{data.get("schema_version")!r}')

    for path, allowed in _ENUMS.items():
        value = _dig(data, path, _MISSING)
        if value is not _MISSING and value not in allowed:
            problems.append(
                f'{".".join(path)} must be one of {list(allowed)}, got {value!r}')

    for path in sorted(_DEFAULT_LEAVES):
        if not isinstance(_dig(DEFAULTS, path), bool):
            continue
        value = _dig(data, path, _MISSING)
        if value is not _MISSING and not isinstance(value, bool):
            problems.append(f'{".".join(path)} must be a boolean')

    required_signals = _dig(data, ('alignment', 'required_robot_signals'), _MISSING)
    if required_signals is not _MISSING and (
            not isinstance(required_signals, list)
            or any(not isinstance(name, str) or not name for name in required_signals)):
        problems.append('alignment.required_robot_signals must be a list of signal names')

    def number(path: tuple[str, ...], *, minimum: float | None = None,
               maximum: float | None = None, integer: bool = False) -> None:
        value = _dig(data, path, _MISSING)
        if value is _MISSING:
            return
        name = '.'.join(path)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f'{name} must be a number, got {type(value).__name__}')
            return
        if isinstance(value, float) and not math.isfinite(value):
            problems.append(f'{name} must be finite, got {value!r}')
            return
        if integer and int(value) != value:
            problems.append(f'{name} must be an integer, got {value!r}')
        if minimum is not None and value < minimum:
            problems.append(f'{name} must be >= {minimum}, got {value!r}')
        if maximum is not None and value > maximum:
            problems.append(f'{name} must be <= {maximum}, got {value!r}')

    number(('alignment', 'target_fps'), minimum=1.0, maximum=1000.0)
    number(('alignment', 'max_match_gap_ms'), minimum=0.1, maximum=1000.0)
    number(('alignment', 'max_clock_residual_ms'), minimum=0.0)
    number(('alignment', 'min_coverage'), minimum=0.0, maximum=1.0)
    number(('alignment', 'manual', 'preview_window_s'), minimum=0.1,
           maximum=600.0)
    number(('alignment', 'manual', 'residual_drift_warning_ms'), minimum=0.0)
    number(('alignment', 'manual', 'max_coverage_drop'), minimum=0.0,
           maximum=1.0)
    number(('alignment', 'manual', 'min_robot_coverage'), minimum=0.0, maximum=1.0)
    number(('alignment', 'manual', 'stage_gates', 'camera', 'max_anchor_coverage_drop'),
           minimum=0.0, maximum=1.0)
    robot_drop = ('alignment', 'manual', 'stage_gates', 'robot', 'max_coverage_drop')
    if _dig(data, robot_drop) is not None:
        number(robot_drop, minimum=0.0, maximum=1.0)
    number(('alignment', 'manual', 'max_stereo_offset_ms'), minimum=0.0)
    number(('cleaning', 'auto_static_detection', 'position_threshold_mm'),
           minimum=0.0)
    number(('cleaning', 'auto_static_detection', 'min_duration_s'), minimum=0.0)
    number(('cleaning', 'auto_static_detection', 'jaw_change_threshold_deg'), minimum=0.0)
    number(('dataset', 'chunk_steps'), minimum=1, maximum=10000, integer=True)
    number(('dataset', 'min_duration_s'), minimum=0.0)
    number(('dataset', 'roundtrip_samples'), minimum=1, integer=True)
    number(('dataset', 'warn_match_gap_fraction'), minimum=0.0, maximum=1.0)
    number(('dataset', 'warn_active_ratio_below'), minimum=0.0, maximum=1.0)
    number(('dataset', 'estimated_video_mbps_per_stream'), minimum=0.0)
    number(('cleaning', 'image_quality', 'black_mean_max'), minimum=0.0, maximum=255.0)
    number(('cleaning', 'image_quality', 'overexposed_mean_min'), minimum=0.0, maximum=255.0)
    number(('cleaning', 'image_quality', 'blur_variance_min'), minimum=0.0)
    image_sizes = _dig(data, ('dataset', 'image_sizes'), _MISSING)
    if image_sizes is not _MISSING and (not isinstance(image_sizes, dict) or any(
            not isinstance(size, (list, tuple)) or len(size) != 2
            or any(type(n) is not int or n <= 0 for n in size)
            for size in image_sizes.values())):
        problems.append('dataset.image_sizes must map streams to [height, width]')

    for path in (('alignment', 'reference_stream'), ('alignment', 'anchor_stream'),
                 ('dataset', 'video_codec'), ('dataset', 'format_version')):
        value = _dig(data, path)
        if not isinstance(value, str) or not value.strip():
            problems.append(f'{".".join(path)} must be a non-empty string')
    if not isinstance(_dig(data, ('dataset', 'vocabulary_path')), str):
        problems.append('dataset.vocabulary_path must be a string')
    dark = _dig(data, ('cleaning', 'image_quality', 'black_mean_max'))
    light = _dig(data, ('cleaning', 'image_quality', 'overexposed_mean_min'))
    if type(dark) in (int, float) and type(light) in (int, float) and dark >= light:
        problems.append('cleaning.image_quality requires black_mean_max < overexposed_mean_min')

    if _dig(data, ('dataset', 'episode_granularity')) == 'subtask' \
            and not _dig(data, ('dataset', 'instruction_level')):
        problems.append(
            'dataset.instruction_level is required for subtask granularity')
    return problems


@dataclass
class EffectiveProfile:
    """Validated merged configuration plus provenance."""

    data: dict[str, Any]
    sources: tuple[str, ...] = ()
    hash: str = ''
    problems: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.hash:
            try:
                self.hash = profile_hash(self.data)
            except (ValueError, TypeError) as exc:
                self.problems.append(f'configuration cannot be serialized: {exc}')

    @property
    def ok(self) -> bool:
        return not self.problems

    def get(self, *keys: str, default: Any = None) -> Any:
        value = _dig(self.data, keys)
        return default if value is None else value

    @property
    def alignment(self) -> dict[str, Any]:
        return self.data['alignment']

    @property
    def dataset(self) -> dict[str, Any]:
        return self.data['dataset']

    def to_dict(self) -> dict[str, Any]:
        return {'profile': deepcopy(self.data), 'sources': list(self.sources),
                'hash': self.hash, 'problems': list(self.problems)}

    def write_snapshot(self, path: str | Path) -> Path:
        if self.problems:
            raise ConfigError('cannot write an invalid profile: ' + ', '.join(self.problems))
        from infrastructure.persistence.atomic_io import atomic_write_json

        return atomic_write_json(path, self.to_dict())


def profile_hash(data: dict[str, Any]) -> str:
    """Stable SHA-256 of the effective configuration."""
    canonical = json.dumps(data, sort_keys=True, separators=(',', ':'),
                           ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def build_effective_profile(*layers: dict[str, Any] | str | Path | None,
                            overrides: dict[str, Any] | None = None,
                            strict: bool = True) -> EffectiveProfile:
    """Merge layers onto :data:`DEFAULTS` and validate the result.

    Layers may be mappings, file paths, or ``None`` (ignored).  Later layers
    win.  Invalid configuration raises :class:`ConfigError`; callers that want
    to collect problems can pass ``strict=False`` and inspect ``problems``.
    """
    merged = deepcopy(DEFAULTS)
    sources: list[str] = ['defaults']
    for layer in layers:
        if layer is None:
            continue
        if isinstance(layer, (str, Path)):
            merged = deep_merge(merged, load_profile(layer))
            sources.append(str(layer))
        elif isinstance(layer, dict):
            merged = deep_merge(merged, layer)
            sources.append('<mapping>')
        else:
            raise ConfigError(f'unsupported profile layer {type(layer)!r}')
    if overrides:
        merged = deep_merge(merged, overrides)
        sources.append('<run overrides>')
    problems = validate_profile(merged, strict=strict)
    if problems and strict:
        raise ConfigError('invalid configuration:\n  ' + '\n  '.join(problems))
    profile = EffectiveProfile(data=merged, sources=tuple(sources), problems=problems)
    if strict and profile.problems:
        raise ConfigError('invalid configuration:\n  ' + '\n  '.join(profile.problems))
    return profile


def read_json_mapping(path: str | Path) -> dict[str, Any]:
    """Read a JSON/YAML mapping (used for vocabularies and export profiles)."""
    return load_profile(path)


def default_processing_profile() -> EffectiveProfile:
    from infrastructure.runtime_paths import config_path

    path = config_path('processing/alignment_default.json')
    return build_effective_profile(path if path.is_file() else None)
