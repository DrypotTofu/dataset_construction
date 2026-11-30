"""Decode frame dimensions and optional image quality metrics."""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def inspect_frame(path: Path, *, metrics: bool) -> tuple[tuple[int, int], tuple[float, float] | None]:
    with Image.open(path) as image:
        image.load()
        size = (image.height, image.width)
        if not metrics:
            return size, None
        gray = np.asarray(image.convert('L').resize((160, 90)))
        return size, (float(gray.mean()), float(cv2.Laplacian(gray, cv2.CV_64F).var()))
