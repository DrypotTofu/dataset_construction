"""Compatibility helpers for the Beckhoff Windows ADS DLL loader.

Python 3.8+ no longer uses ``PATH`` to resolve native DLL dependencies. Prepare
TwinCAT's Common64/Common32 directory and preload ``AdsDll.dll`` *before*
importing pyads, whose import immediately loads ``TcAdsDll.dll``. The handles
remain alive for the process lifetime and no system setting is changed.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)
_ads_core_handle = None
_ads_search_handle = None


class ADSUnavailableError(RuntimeError):
    """The ADS Python package or its native runtime could not be loaded."""


def _runtime_dirs() -> list[Path]:
    """Return candidate TwinCAT runtime directories, most specific first."""
    configured = os.environ.get('DATACOLLECTION_ADS_DIR')
    if configured:
        return [Path(configured)]

    # Tests and applications with an already initialized pyads may expose an
    # explicit runtime location. Do not import pyads merely to discover it.
    pyads = sys.modules.get('pyads')
    pyads_ex = getattr(pyads, 'pyads_ex', None)
    explicit = getattr(pyads_ex, 'dll_path', None)
    if explicit:
        return [Path(explicit)]

    common = 'Common64' if sys.maxsize > 2**32 else 'Common32'
    twincat3 = os.environ.get('TWINCAT3DIR')
    root = Path(twincat3).parent if twincat3 else Path('C:/TwinCAT')
    return [root / common]


def ensure_ads_core_loaded() -> bool:
    """Prepare the DLL search path and preload ``AdsDll.dll`` once per process."""
    global _ads_core_handle, _ads_search_handle
    if sys.platform != 'win32' or _ads_core_handle is not None:
        return True

    candidates = _runtime_dirs()
    for directory in candidates:
        core_path = directory / 'AdsDll.dll'
        router_path = directory / 'TcAdsDll.dll'
        if not core_path.is_file() or not router_path.is_file():
            logger.warning('ADS runtime incomplete under %s', directory)
            continue
        try:
            if hasattr(os, 'add_dll_directory'):
                _ads_search_handle = os.add_dll_directory(str(directory))
            _ads_core_handle = ctypes.WinDLL(str(core_path))
            logger.info('Preloaded ADS core DLL: %s', core_path)
            return True
        except OSError as exc:
            logger.warning('Could not preload ADS core DLL %s: %s', core_path, exc)
    return False


def load_ads():
    """Load pyads only for an enabled TwinCAT source or a hardware check."""
    if not ensure_ads_core_loaded():
        raise ADSUnavailableError(
            'TwinCAT ADS 兼容运行库初始化失败。请确认 C:\\TwinCAT\\Common64 '
            '同时包含 AdsDll.dll 和 TcAdsDll.dll，且与 Python 位数一致；'
            '自定义运行库目录可通过 DATACOLLECTION_ADS_DIR 设置。'
        )
    try:
        import pyads
    except (ImportError, OSError) as exc:
        raise ADSUnavailableError(
            'TwinCAT ADS 不可用。请在采集环境安装 pyads，并确认 Beckhoff ADS '
            f'运行库可加载。原始错误: {exc}'
        ) from exc
    return pyads
