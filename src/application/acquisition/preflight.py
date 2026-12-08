"""Recording preflight and capacity estimates."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Callable

from domain.acquisition_config import CAMERA_SOURCE_TYPES, iter_camera_sources

# Calibration: MB written per alignment row with the FULL rig enabled
# (1280x720 endoscope + 2 x 640x480 wrists, PNG, 30 Hz) — see module docstring.
EST_MB_PER_ROW_FULL_RIG = 1.8
FULL_RIG_PIXELS = 1280 * 720 + 2 * (640 * 480)
DEFAULT_ROWS_PER_S = 30.0
EST_GB_PER_MINUTE = round(EST_MB_PER_ROW_FULL_RIG * DEFAULT_ROWS_PER_S * 60 / 1024, 2)  # 3.16 (legacy constant)
DEFAULT_RESERVE_MINUTES = 20.0
GB = 1024 ** 3


def camera_failure_summary(detail: str) -> str:
    if 'Could not load MVS SDK' in detail:
        return 'MVS 运行库加载失败'
    return '无法取帧'


def estimate_rate(cfg) -> dict:
    """Estimated write rate for a config's ENABLED camera sources.

    Scales the calibrated full-rig rate by the captured pixel count, so an
    endoscope-only run reserves ~1.9 GB/min instead of the 3.2 GB/min the full
    three-camera rig needs. Assumes PNG output (this rig's format).
    """
    pixels = 0
    pixels_per_s = 0.0
    cams = []
    rows_per_s = DEFAULT_ROWS_PER_S
    for source in iter_camera_sources(cfg.sources):
        if source.get('type') not in CAMERA_SOURCE_TYPES:
            continue
        if source.get('enabled') is False:
            continue
        mvs = source.get('type') == 'mvs_camera_process'
        w = int(source.get('width') or (2048 if mvs else 1280))
        h = int(source.get('height') or (1536 if mvs else 720))
        pixels += w * h
        fps = float(source.get('target_fps') or source.get('trigger_fps') or
                    source.get('fps') or DEFAULT_ROWS_PER_S)
        pixels_per_s += w * h * fps
        rows_per_s = max(rows_per_s, fps)
        cams.append(f"{source.get('name')} {w}x{h}")
    if not pixels:
        return {'gb_per_minute': EST_GB_PER_MINUTE, 'mb_per_row': None,
                'pixels': 0, 'cameras': [], 'rows_per_s': None, 'basis': '无启用相机：按整机默认值'}
    mb_per_row = EST_MB_PER_ROW_FULL_RIG * pixels / FULL_RIG_PIXELS
    gb_per_min = EST_MB_PER_ROW_FULL_RIG * pixels_per_s / FULL_RIG_PIXELS * 60 / 1024
    return {'gb_per_minute': round(gb_per_min, 2),
            'mb_per_row': round(mb_per_row, 3),
            'pixels': pixels, 'cameras': cams, 'rows_per_s': rows_per_s,
            'basis': f"启用 {len(cams)} 路相机（{'/'.join(cams)}），按各路分辨率和帧率折算"}


def suggest_session_name(prefix: str = 'test') -> str:
    return datetime.now().strftime(f'{prefix}_%Y%m%d_%H%M%S')


def valid_session_name(name: str) -> bool:
    return (bool(name) and name not in ('.', '..')
            and not name.endswith(('.', ' '))
            and not any(c in '\\/:*?"<>|' or ord(c) < 32 for c in name))


def run_preflight(config_path: str | Path, reserve_minutes: float = DEFAULT_RESERVE_MINUTES,
              session_name: str | None = None,
              check_cameras: bool = True,
              check_robot: bool = True, *,
              hardware: list[dict] | None = None, target: str | None = None,
              load_config: Callable, grab_frame: Callable, check_ads: Callable,
              disk_check: Callable, session_path: Callable, alignment_hint: str) -> dict:
    """Pre-recording checks (cameras / PLC link / free space / name clash)."""
    p = Path(config_path)
    checks: list[dict] = []
    try:
        cfg = load_config(p)
        load_error = None
    except (OSError, ValueError) as e:
        cfg, load_error = None, str(e)
    if load_error:
        return {'ok': False, 'config': str(p),
                'failed': ['config'],
                'checks': [{'id': 'config', 'label': '配置可加载', 'status': 'fail',
                            'detail': load_error}],
                'estimate': {'gb_per_minute': EST_GB_PER_MINUTE,
                             'reserve_minutes': float(reserve_minutes)}}

    checks.append({'id': 'config', 'label': '配置可加载', 'status': 'ok',
                   'detail': f'{len(cfg.sources)} 个源，时钟={cfg.clock_source}'})

    if target is None:
        if hardware is None:
            hardware = _hardware_checks(cfg, check_cameras, check_robot, grab_frame, check_ads)
        checks.extend(hardware)

    rate = None
    disk = None
    if target != 'name':
        rate = estimate_rate(cfg)
        disk = disk_check(cfg.base_dir, reserve_minutes, rate)
        checks.append({'id': 'disk', 'label': '磁盘余量',
                       'status': 'ok' if disk['ok'] else 'fail',
                       'detail': disk['detail']})

    name = (session_name or suggest_session_name()).strip()
    sess_dir = session_path(cfg.base_dir, name) if valid_session_name(name) else None
    if target != 'disk':
        if sess_dir is None:
            name_error = '会话名无效或采集目录未设置'
        elif sess_dir.exists():
            name_error = f'{sess_dir} 已存在，请使用新会话名'
        else:
            name_error = None
        checks.append({'id': 'name', 'label': '会话目录',
                       'status': 'fail' if name_error else 'ok',
                       'detail': name_error or f'{sess_dir} 可用'})

    failed = [c['id'] for c in checks if c['status'] == 'fail']
    return {'ok': not failed, 'config': str(p), 'checks': checks,
            'failed': failed, 'disk': disk,
            'session_name': name, 'session_dir': str(sess_dir) if sess_dir else None,
            'base_dir': cfg.base_dir, 'rate': rate,
            'estimate': {'gb_per_minute': rate['gb_per_minute'],
                         'reserve_minutes': float(reserve_minutes),
                         'reserve_gb': round(rate['gb_per_minute'] * float(reserve_minutes), 1),
                         'basis': rate.get('basis')} if rate else None,
            'alignment_hint': (alignment_hint
                               if sess_dir else None)}


def _hardware_checks(cfg, check_cameras: bool, check_robot: bool,
                     grab_frame: Callable, check_ads: Callable) -> list[dict]:
    checks = []
    cameras = [s for s in iter_camera_sources(cfg.sources)
               if s.get('type') in CAMERA_SOURCE_TYPES and s.get('enabled') is not False]
    if not cameras:
        checks.append({'id': 'cameras', 'label': '相机', 'status': 'warn',
                       'detail': '配置中没有启用的相机源'})
    elif not check_cameras:
        checks.append({'id': 'cameras', 'label': '相机', 'status': 'warn',
                       'detail': '已跳过相机自检'})
    else:
        devices = []
        for cam in cameras:
            selector = cam.get('device_name') or cam.get('ip_address')
            device = {'id': cam.get('stream_id') or cam.get('name'), 'selector': selector}
            try:
                frame = grab_frame(cam)
                h, w = frame.shape[:2]
                device.update(status='ok', summary=f'已取帧 · {w} × {h}')
            except (RuntimeError, OSError, AttributeError, ValueError) as exc:
                detail = str(exc)
                device.update(status='fail', summary=camera_failure_summary(detail),
                              detail=detail)
            devices.append(device)
        bad = [d for d in devices if d['status'] == 'fail']
        checks.append({'id': 'cameras', 'label': '相机自检',
                       'status': 'ok' if not bad else 'fail',
                       'detail': '；'.join(f"{d['id']}: {d['summary']}" for d in devices),
                       'devices': devices})

    # ---- B. robot link
    twincats = [s for s in cfg.sources
                if s.get('type') == 'twincat' and s.get('enabled') is not False]
    if not twincats:
        checks.append({'id': 'robot', 'label': '机器人链路', 'status': 'warn',
                       'detail': '配置中没有启用的 twincat 源'})
    elif not check_robot:
        checks.append({'id': 'robot', 'label': '机器人链路', 'status': 'warn',
                       'detail': '已跳过机器人自检'})
    else:
        robots = [check_ads(source) for source in twincats]
        unavailable = next((r for r in robots if r.get('code') == 'ads_unavailable'), None)
        ok = all(r['ok'] for r in robots)
        checks.append({
            'id': 'robot', 'label': '机器人 PLC',
            'status': 'ok' if ok else 'fail',
            'summary': ('ADS 连接正常' if ok else
                        'ADS 运行库加载失败' if unavailable else 'ADS 连接或读取失败'),
            'detail': '；'.join(r['detail'] for r in robots),
            'code': 'ads_unavailable' if unavailable else None,
        })
    return checks
