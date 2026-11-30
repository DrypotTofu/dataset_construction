"""Process-based HWS capture-card source with device frame timestamps."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from infrastructure.acquisition.camera_process import CameraProcessConfig, CameraProcessSource


@dataclass
class HWSCameraProcessConfig(CameraProcessConfig):
    """Configuration for an HWS input."""

    backend: str = 'hws_sdk'
    sdk_dll: str | None = None
    buffer_count: int = 4
    device_name: str = ''


class HWSCameraProcessSource(CameraProcessSource):
    """Reuse the robust process lifecycle; swap in the HWS callback worker."""

    WORKER_MODULE = 'infrastructure.acquisition.hws.hws_camera_worker'

    def __init__(self, config: HWSCameraProcessConfig | None = None, **kwargs):
        super().__init__(config=config or HWSCameraProcessConfig(), **kwargs)

    def _extra_worker_args(self) -> list[str]:
        args = ['--device-name', self.config.device_name,
                '--buffer-count', str(self.config.buffer_count)]
        if self.config.sdk_dll:
            args += ['--sdk-dll', self.config.sdk_dll]
        return args

    def get_summary(self) -> dict[str, Any]:
        summary = super().get_summary()
        summary.update({
            'backend': 'hws_sdk',
            'timestamp_source': 'hws_device_100ns_anchored_to_pc',
            'buffer_count': self.config.buffer_count,
            'device_name': self.config.device_name,
        })
        return summary
