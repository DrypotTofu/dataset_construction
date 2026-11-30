"""Run SDK integration tests in the minimal runtime using a Pillow cv2 shim.

This is a test-environment adapter, not a production OpenCV replacement.
"""
from __future__ import annotations

import io
import sys
import types
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT))

cv2 = types.ModuleType('cv2')
cv2.error = type('Cv2Error', (RuntimeError,), {})
cv2.IMREAD_REDUCED_COLOR_2 = 1
cv2.IMWRITE_JPEG_QUALITY = 2
cv2.IMWRITE_PNG_COMPRESSION = 3
cv2.INTER_AREA = 4


def imread(path, flag=None):
    try:
        image = Image.open(path).convert('RGB')
    except (OSError, ValueError):
        return None
    array = np.asarray(image)[:, :, ::-1].copy()
    return array[::2, ::2] if flag == cv2.IMREAD_REDUCED_COLOR_2 else array


def resize(array, size, interpolation=None):
    image = Image.fromarray(array[:, :, ::-1])
    return np.asarray(image.resize(size))[:, :, ::-1].copy()


def imencode(extension, array, params=None):
    output = io.BytesIO()
    Image.fromarray(array[:, :, ::-1]).save(output, format='JPEG')
    return True, np.frombuffer(output.getvalue(), dtype=np.uint8)


def imwrite(path, array, params=None):
    Image.fromarray(array[:, :, ::-1]).save(path)
    return True


cv2.imread = imread
cv2.resize = resize
cv2.imencode = imencode
cv2.imwrite = imwrite
sys.modules['cv2'] = cv2

from tests.integration.test_sdk_capture import SDKCaptureTests  # noqa: E402

result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(
    SDKCaptureTests))
raise SystemExit(0 if result.wasSuccessful() else 1)
