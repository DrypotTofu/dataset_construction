"""Decode frame dimensions and optional image quality metrics."""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def _camera_rgb(path: Path, image: Image.Image) -> np.ndarray | None:
    if image.format not in ('PNG', 'JPEG') or image.mode not in ('RGB', 'L'):
        return None
    data = np.fromfile(path, dtype=np.uint8)
    # OpenCV can silently conceal truncation. Delegate atypical containers
    # (including legal trailing data) to the original validating decoder.
    trailer = (bytes.fromhex('ffd9') if image.format == 'JPEG'
               else bytes.fromhex('0000000049454e44ae426082'))
    if data[-len(trailer):].tobytes() != trailer:
        if image.format == 'PNG' and trailer not in data.tobytes():
            raise OSError('truncated PNG image')
        return None
    if image.format == 'PNG' and data[24] != 8:
        return None
    try:
        bgr = cv2.imdecode(data, cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    except cv2.error:
        return None
    if bgr is None:
        return None
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)


def read_rgb(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        rgb = _camera_rgb(path, image)
        return rgb if rgb is not None else np.asarray(image.convert('RGB'))


def inspect_frame(path: Path, *, metrics: bool) -> tuple[tuple[int, int], tuple[float, float] | None]:
    with Image.open(path) as image:
        rgb = _camera_rgb(path, image)
        if rgb is None:
            image.load()
        size = (image.height, image.width)
        if not metrics:
            return size, None
        source = image if rgb is None else Image.fromarray(rgb)
        gray = np.asarray(source.convert('L').resize((160, 90)))
        return size, (float(gray.mean()), float(cv2.Laplacian(gray, cv2.CV_64F).var()))
