"""Compare lossless PNG levels and JPEG on a real captured endoscope frame."""
from __future__ import annotations

import statistics
import time
from pathlib import Path

import cv2
import numpy as np

path = Path(__file__).resolve().parents[2] / 'var' / 'hws_repeat_verification' / 'sample-left.png'
image = cv2.imread(str(path), cv2.IMREAD_COLOR)
if image is None:
    raise SystemExit(f'Cannot read {path}')
settings = [('png0', '.png', [cv2.IMWRITE_PNG_COMPRESSION, 0]),
            ('png1', '.png', [cv2.IMWRITE_PNG_COMPRESSION, 1]),
            ('jpg95', '.jpg', [cv2.IMWRITE_JPEG_QUALITY, 95])]
for name, extension, options in settings:
    for _ in range(3):
        ok, encoded = cv2.imencode(extension, image, options)
    durations = []
    for _ in range(30):
        started = time.perf_counter()
        ok, encoded = cv2.imencode(extension, image, options)
        durations.append((time.perf_counter() - started) * 1000)
    if not ok:
        raise RuntimeError(name)
    print(f'{name}: median={statistics.median(durations):.2f} ms, '
          f'mean={statistics.fmean(durations):.2f} ms, '
          f'size={len(encoded) / 1024:.1f} KiB')
