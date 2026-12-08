"""Source types and logical camera expansion for recording configurations."""
from __future__ import annotations

from typing import Any

CAMERA_SOURCE_TYPES = frozenset({
    'hws_camera_process', 'mvs_camera_process', 'mvs_action_camera_process'})


def iter_camera_sources(sources: list[dict[str, Any]]):
    """Yield single-camera views, expanding a dual Action Command source."""
    for source in sources:
        if source.get('type') != 'mvs_action_camera_process':
            yield source
            continue
        for camera in source.get('cameras') or []:
            child = {key: source[key] for key in (
                'width', 'height', 'fps', 'trigger_fps', 'image_format', 'timestamp_policy',
                'enabled') if key in source}
            child.update(camera)
            child.update(type='mvs_camera_process', name=camera['stream_id'],
                         trigger_mode='continuous')
            yield child
