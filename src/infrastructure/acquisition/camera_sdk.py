"""Discover SDK cameras and preview individual configured streams."""
from __future__ import annotations

import time
from threading import Lock

HWS_ACCESS = Lock()
MVS_ACCESS = Lock()


def sdk_frame(source: dict):
    if source['type'] == 'hws_camera_process':
        from infrastructure.acquisition.hws.hws_capture import grab_frame
        selector = source['device_name']
        with HWS_ACCESS:
            frame = grab_frame(selector, source.get('width') or 1280, source.get('height') or 720,
                               source.get('fps') or 60, dll_path=source.get('sdk_dll'))
        if frame is None:
            raise RuntimeError(f'HWS {selector} 取不到帧，请检查信号和设备占用状态')
        return frame
    if source['type'] == 'mvs_camera_process':
        from infrastructure.acquisition.mvs.mvs_capture import grab_frame
        with MVS_ACCESS:
            return grab_frame(source['ip_address'], source.get('sdk_path'),
                              source.get('timestamp_policy', 'exposure_end'),
                              source.get('packet_delay_ticks'),
                              width=source.get('width'), height=source.get('height'),
                              fps=source.get('fps'),
                              trigger_mode=source.get('trigger_mode', 'continuous'),
                              trigger_source=source.get('trigger_source', 'Line0'),
                              trigger_activation=source.get('trigger_activation', 'RisingEdge'))
    raise RuntimeError('请选择 HWS 或 MVS 数据源')


def scan_cameras() -> dict:
    """Enumerate the devices exposed by the two vendor SDKs."""
    t0 = time.perf_counter()
    from infrastructure.acquisition.hws.hws_capture import HwsCapture
    from infrastructure.acquisition.mvs.mvs_capture import list_devices

    entries, errors = [], {}
    try:
        with HWS_ACCESS:
            capture = HwsCapture()
            try:
                entries.extend(dict(device, backend='hws_sdk', selector=device['name'])
                               for device in capture.devices())
            finally:
                capture.close()
    except (RuntimeError, OSError, AttributeError) as exc:
        errors['HWS'] = str(exc)
    try:
        with MVS_ACCESS:
            entries.extend(dict(device, backend='mvs_sdk', selector=device['ip_address'])
                           for device in list_devices())
    except (RuntimeError, OSError, AttributeError) as exc:
        errors['MVS'] = str(exc)
    return {'backend': 'sdk', 'entries': entries, 'errors': errors,
            'found': [entry['selector'] for entry in entries],
            'elapsed_s': round(time.perf_counter() - t0, 2)}
