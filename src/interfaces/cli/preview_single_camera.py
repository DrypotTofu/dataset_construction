"""Preview one configured HWS or MVS stream."""

import argparse
from pathlib import Path

import cv2

from infrastructure.acquisition.camera_sdk import sdk_frame
from infrastructure.config.acquisition import CAMERA_SOURCE_TYPES, iter_camera_sources, load_config
from infrastructure.runtime_paths import config_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path,
                        default=config_path('acquisition/default.yaml'))
    parser.add_argument('--stream', default='endoscope.left')
    args = parser.parse_args()
    try:
        sources = load_config(args.config).sources
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    source = next((item for item in iter_camera_sources(sources)
                   if item.get('type') in CAMERA_SOURCE_TYPES
                   and item.get('stream_id') == args.stream
                   and item.get('enabled') is not False), None)
    if source is None:
        parser.error(f'Unknown stream {args.stream!r}')
    try:
        frame = sdk_frame(source)
    except (OSError, RuntimeError) as exc:
        print(exc)
        return 1
    try:
        cv2.namedWindow(args.stream, cv2.WINDOW_NORMAL)
        cv2.imshow(args.stream, frame)
        cv2.waitKey(0)
    finally:
        cv2.destroyAllWindows()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
