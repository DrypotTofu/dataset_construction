"""Hardware and storage adapters for recording preflight."""
from __future__ import annotations

import math
import shutil
import time
from ctypes import Array
from pathlib import Path

import cv2

from application.acquisition.preflight import DEFAULT_RESERVE_MINUTES, EST_GB_PER_MINUTE, GB, run_preflight
from domain.acquisition_config import CAMERA_SOURCE_TYPES, iter_camera_sources
from infrastructure.acquisition.camera_sdk import sdk_frame
from infrastructure.config.acquisition import load_config, read_base_dir
from infrastructure.persistence import session_layout as sl
from infrastructure.runtime_paths import workspace_root

PREVIEW_MAX_W = 640
JPEG_QUALITY = 82


def preview_jpeg(source: dict) -> tuple[bytes, dict]:
    """Grab one frame from the configured SDK device and encode a preview."""
    t0 = time.perf_counter()
    frame = sdk_frame(source)
    h, w = frame.shape[:2]
    if w > PREVIEW_MAX_W:
        scale = PREVIEW_MAX_W / w
        frame = cv2.resize(frame, (PREVIEW_MAX_W, max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise RuntimeError('JPEG encode failed')
    return buf.tobytes(), {'width': w, 'height': h,
                           'elapsed_s': round(time.perf_counter() - t0, 2)}


def config_cameras(path: str | Path) -> dict:
    """Camera sources of one acquisition config."""
    p = Path(path)
    out: dict = {'path': str(p), 'exists': p.is_file(),
                 'base_dir': read_base_dir(p), 'cameras': [], 'errors': []}
    if not p.is_file():
        return out
    try:
        cfg = load_config(p)
    except (OSError, ValueError) as e:
        out['errors'].append(str(e))
        return out
    for source in iter_camera_sources(cfg.sources):
        if source.get('type') not in CAMERA_SOURCE_TYPES:
            continue
        out['cameras'].append({
            'name': source.get('name') or source.get('type'),
            'type': source.get('type'),
            'arm_id': source.get('arm_id'),
            'width': source.get('width'), 'height': source.get('height'),
            'fps': source.get('fps'), 'target_fps': source.get('target_fps'),
            'sdk_dll': source.get('sdk_dll'),
            'device_name': source.get('device_name'),
            'ip_address': source.get('ip_address'),
            'stream_id': source.get('stream_id'),
            'timestamp_policy': source.get('timestamp_policy'),
            'image_format': source.get('image_format'),
            'enabled': source.get('enabled') is not False,
        })
    return out


def _robot_check(source: dict, timeout_s: float = 5.0) -> dict:
    """Connect over ADS and read one symbol (read-only, no side effects)."""
    from infrastructure.acquisition.twincat.ads_compat import ADSUnavailableError, load_ads

    ams_net_id = source.get('ams_net_id', '169.254.226.99.1.1')
    ams_port = int(source.get('ams_port', 851))
    ip = source.get('ip_address', '192.168.22.22')
    symbols = source.get('symbols') or {}
    symbol_key = next((key for key in ('joint_angles', 'armframe_positions')
                       if symbols.get(key)), None)
    symbol = symbols[symbol_key] if symbol_key else 'MAIN.MonitorTask'
    shape = (source.get('symbol_shapes') or {}).get(symbol_key)
    try:
        ads = load_ads()
    except ADSUnavailableError as e:
        return {'ok': False, 'detail': str(e), 'code': 'ads_unavailable'}
    t0 = time.perf_counter()
    plc = None
    try:
        plc = ads.Connection(ams_net_id, ams_port, ip)
        plc.open()
        plc.set_timeout(int(timeout_s * 1000))
        if shape:
            n = math.prod(int(dimension) for dimension in shape)
            value = plc.read_by_name(symbol, ads.PLCTYPE_ARR_REAL(n))
        else:
            value = plc.read_by_name(symbol)
        dt = (time.perf_counter() - t0) * 1000
        values = value[:3] if isinstance(value, (Array, list, tuple)) else [value]
        preview = [round(item, 3) if isinstance(item, float) else item for item in values]
        return {'ok': True, 'symbol': symbol,
                'detail': f'ADS 连接成功 {ams_net_id}:{ams_port} via {ip}，'
                          f'读取 {symbol} 用时 {dt:.0f} ms（前 3 值 '
                          f'{preview}）'}
    except Exception as e:                       # noqa: BLE001 — report, never raise
        return {'ok': False, 'symbol': symbol,
                'detail': f'ADS 连接/读取失败 {ams_net_id}:{ams_port} via {ip}: {e}'}
    finally:
        if plc is not None:
            try:
                plc.close()
            except Exception:                    # noqa: BLE001
                pass


def _disk_check(base_dir: str | None, reserve_minutes: float,
                rate: dict | None = None) -> dict:
    if not base_dir:
        return {'ok': False, 'detail': '配置里没有 base_dir，无法预估磁盘占用'}
    p = Path(base_dir).expanduser()
    if not p.is_absolute():
        p = (workspace_root() / p).resolve()
    probe_dir = p
    while not probe_dir.exists() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    try:
        usage = shutil.disk_usage(str(probe_dir))
    except OSError as e:
        return {'ok': False, 'detail': f'无法读取磁盘信息 {probe_dir}: {e}'}
    gb_per_min = (rate or {}).get('gb_per_minute', EST_GB_PER_MINUTE)
    need_gb = gb_per_min * float(reserve_minutes)
    free_gb = usage.free / GB
    detail = (f'{probe_dir} 剩余 {free_gb:.0f} GB；按 {gb_per_min} GB/分钟'
              f'（{(rate or {}).get("basis", "整机默认")}）'
              f' 预留 {reserve_minutes:.0f} 分钟 ≈ 需 {need_gb:.0f} GB')
    return {'ok': free_gb >= need_gb, 'detail': detail,
            'free_gb': round(free_gb, 1), 'need_gb': round(need_gb, 1),
            'available_minutes': round(free_gb / gb_per_min, 1) if gb_per_min else None,
            'reserve_minutes': float(reserve_minutes),
            'gb_per_minute': gb_per_min, 'target_dir': str(p)}


def session_dir_for(base_dir: str | None, name: str) -> Path | None:
    if not base_dir:
        return None
    p = Path(base_dir).expanduser()
    if not p.is_absolute():
        p = (workspace_root() / p).resolve()
    return p / name


def preflight(config_path: str | Path, reserve_minutes: float = DEFAULT_RESERVE_MINUTES,
              session_name: str | None = None,
              check_cameras: bool = True, check_robot: bool = True, *,
              hardware: list[dict] | None = None, target: str | None = None) -> dict:
    return run_preflight(
        config_path, reserve_minutes, session_name, check_cameras, check_robot,
        hardware=hardware, target=target, load_config=load_config, grab_frame=sdk_frame,
        check_ads=_robot_check, disk_check=_disk_check, session_path=session_dir_for,
        alignment_hint=f'{sl.ALIGNMENT_REL} 需在录制后生成')
