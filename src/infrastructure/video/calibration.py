"""Compute camera intrinsics from stored checkerboard frames."""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np


def calibrate_camera_frames(frames_dir: Path, board_size: tuple[int, int],
                            square_mm: float) -> dict:
    """Estimate intrinsics from checkerboard frames in ``frames_dir``.

    Returns a dict with camera_matrix, dist_coeffs, rms, used_frames.
    """
    pattern_size = tuple(board_size)
    objp = np.zeros((pattern_size[0] * pattern_size[1], 3), np.float32)
    objp[:, :2] = np.mgrid[0:pattern_size[0], 0:pattern_size[1]].T.reshape(-1, 2)
    objp *= square_mm

    obj_points: list[np.ndarray] = []
    img_points: list[np.ndarray] = []
    image_size = None
    used_frames: list[str] = []

    images = sorted(p for p in frames_dir.iterdir() if p.suffix.lower() in ('.png', '.jpg', '.jpeg'))
    for path in images:
        img = cv2.imread(str(path))
        if img is None:
            continue
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        if image_size is None:
            image_size = gray.shape[::-1]
        if gray.shape[::-1] != image_size:
            raise ValueError(f'Image size changed in {frames_dir}')
        found, corners = cv2.findChessboardCorners(gray, pattern_size, None)
        if not found:
            continue
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.001)
        corners = cv2.cornerSubPix(gray, corners, (11, 11), (-1, -1), criteria)
        obj_points.append(objp)
        img_points.append(corners)
        used_frames.append(path.name)

    if len(obj_points) < 3:
        return {'error': f'not enough detected frames ({len(obj_points)} < 3)'}

    rms, camera_matrix, dist_coeffs, rvecs, tvecs = cv2.calibrateCamera(
        obj_points, img_points, image_size, None, None)

    return {
        'camera_matrix': camera_matrix.tolist(),
        'dist_coeffs': dist_coeffs.tolist(),
        'rms_px': float(rms),
        'image_size': list(image_size),
        'frames_used': len(used_frames),
        'frames_total': len(images),
        'frames': used_frames,
        'square_mm': square_mm,
    }
