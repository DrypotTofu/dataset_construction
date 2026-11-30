"""Shared worker arguments and Windows scheduling helpers."""
from __future__ import annotations

import argparse
import ctypes
import logging

logger = logging.getLogger(__name__)


def _enable_high_resolution_timer() -> None:
    """Request 1 ms timer resolution to make time.sleep() more accurate."""
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception as e:
        logger.warning('Could not set timer resolution: %s', e)


def _disable_high_resolution_timer() -> None:
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


def _set_capture_thread_priority() -> None:
    """Raise the capture thread priority to reduce scheduling jitter."""
    try:
        kernel32 = ctypes.windll.kernel32
        THREAD_PRIORITY_TIME_CRITICAL = 15
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), THREAD_PRIORITY_TIME_CRITICAL)
    except Exception as e:
        logger.debug('Could not set thread priority: %s', e)


def add_camera_worker_arguments(parser: argparse.ArgumentParser) -> None:
    """Add options shared by SDK camera workers."""
    parser.add_argument('--width', type=int, default=1280)
    parser.add_argument('--height', type=int, default=720)
    parser.add_argument('--fps', type=int, default=None)
    parser.add_argument('--topic', type=str, required=True)
    parser.add_argument('--source-name', type=str, default=None)
    parser.add_argument('--out-dir', type=str, required=True)
    parser.add_argument('--duration', type=float, default=None)
    parser.add_argument('--image-format', type=str, default='png')
    parser.add_argument('--png-compression', type=int, default=1)
    parser.add_argument('--writer-threads', type=int, default=1)
    parser.add_argument('--warmup-s', type=float, default=1.5)
    parser.add_argument('--open-attempts', type=int, default=20)
    parser.add_argument('--open-retry-s', type=float, default=1.0)
    parser.add_argument('--target-fps', type=float, default=None)
    parser.add_argument('--clock-offset-ns', type=int, default=0)
    parser.add_argument('--stop-file', type=str, default='.stop')
    parser.add_argument('--ready-file', type=str, default='.ready')
