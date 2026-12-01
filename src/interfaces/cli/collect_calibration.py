"""Estimate checkerboard intrinsics from a recorded SDK capture session."""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

from application.calibration.intrinsics import collect_intrinsics
from infrastructure import runtime_paths

import yaml

from infrastructure.video.calibration import calibrate_camera_frames


def parse_board(spec: str) -> tuple[int, int]:
    """Parse 'WxH' inner-corner spec, e.g. '9x6' -> (9, 6)."""
    try:
        w, h = (int(v) for v in spec.lower().split('x'))
    except ValueError as exc:
        raise SystemExit(f'Invalid --board spec {spec!r}; expected e.g. 9x6') from exc
    if w < 2 or h < 2:
        raise SystemExit(f'Invalid board size {w}x{h}')
    return w, h


def write_intrinsics_yaml(camera_dir: Path, result: dict) -> None:
    """Write intrinsics.yaml into a camera directory."""
    if 'error' in result:
        print(f'  WARNING: {camera_dir.name}: {result["error"]}')
        return
    path = camera_dir / 'intrinsics.yaml'
    payload = {
        'camera_matrix': result['camera_matrix'],
        'dist_coeffs': result['dist_coeffs'],
        'reprojection_error_rms_px': result['rms_px'],
        'image_size': result['image_size'],
        'frames_used': result['frames_used'],
        'square_mm': result['square_mm'],
    }
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
                    encoding='utf-8')
    print(f'  wrote {path} (RMS={result["rms_px"]:.3f} px, {result["frames_used"]} frames)')


def main() -> int:
    from infrastructure.persistence.session_reader import build_session_manifest

    parser = argparse.ArgumentParser(description='Calibrate intrinsics from SDK checkerboard frames')
    parser.add_argument('--session', type=Path, required=True, help='Recorded checkerboard session')
    parser.add_argument('--cameras', help='Comma-separated stream IDs (default: all image streams)')
    parser.add_argument('--board', default='9x6', help='Checkerboard inner corners WxH')
    parser.add_argument('--square-mm', type=float, default=22.5)
    parser.add_argument('--out-dir', type=Path, help='Calibration output directory')
    args = parser.parse_args()
    if not math.isfinite(args.square_mm) or args.square_mm <= 0:
        parser.error('--square-mm must be positive and finite')

    manifest = build_session_manifest(args.session)
    streams = {stream.stream_id: stream for stream in manifest.image_streams}
    ids = [item.strip() for item in args.cameras.split(',')] if args.cameras else list(streams)
    if not ids or set(ids) - streams.keys():
        parser.error(f'unknown camera stream, available cameras: {", ".join(streams)}')
    board_size = parse_board(args.board)
    now = datetime.now(timezone.utc)
    output = args.out_dir or runtime_paths.data_dir('calibrations') / f'calib_{now:%Y%m%d_%H%M%S}'
    try:
        output.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        parser.error(f'{output}: {exc}')

    def save_camera(stream_id, result):
        camera_dir = output / stream_id
        camera_dir.mkdir()
        write_intrinsics_yaml(camera_dir, result)

    results = collect_intrinsics(
        args.session, streams, ids, board_size, args.square_mm,
        estimate=calibrate_camera_frames, save_camera=save_camera)

    meta = {'session_id': manifest.session_id,
            'created_at': now.isoformat(timespec='seconds'),
            'board': {'type': 'checkerboard', 'inner_corners': list(board_size),
                      'square_mm': args.square_mm},
            'cameras': results}
    (output / 'calibration.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                             encoding='utf-8')
    return 1 if any('error' in result for result in results.values()) else 0


if __name__ == '__main__':
    raise SystemExit(main())
