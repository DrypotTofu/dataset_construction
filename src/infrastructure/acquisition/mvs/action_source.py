"""One process capturing two wrist cameras with unified Action Command triggers."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from infrastructure.acquisition.camera_process import CameraProcessConfig, CameraProcessSource
from infrastructure.runtime_paths import runtime_dir


@dataclass
class MVSActionCameraProcessConfig(CameraProcessConfig):
    backend: str = 'mvs_sdk'
    sdk_path: str | None = None
    timestamp_policy: str = 'exposure_end'
    cameras: list[dict[str, Any]] = field(default_factory=list)
    action_device_key: int = 1
    action_group_key: int = 1
    action_group_mask: int = 1
    action_broadcast_address: str = '255.255.255.255'
    action_ack_timeout_ms: int = 0
    trigger_fps: float = 30.0
    trigger_phase_ns: int = 0


class MVSActionCameraProcessSource(CameraProcessSource):
    WORKER_MODULE = 'infrastructure.acquisition.mvs.mvs_action_camera_worker'

    def _worker_directory(self) -> Path:
        return runtime_dir('logs', 'mvs')

    @property
    def device_selector(self) -> str:
        return ', '.join(str(camera.get('ip_address')) for camera in self.config.cameras)

    def _extra_worker_args(self) -> list[str]:
        args = ['--timestamp-policy', self.config.timestamp_policy,
                '--action-device-key', str(self.config.action_device_key),
                '--action-group-key', str(self.config.action_group_key),
                '--action-group-mask', str(self.config.action_group_mask),
                '--action-broadcast-address', self.config.action_broadcast_address,
                '--action-ack-timeout-ms', str(self.config.action_ack_timeout_ms),
                '--trigger-fps', str(self.config.trigger_fps),
                '--trigger-phase-ns', str(self.config.trigger_phase_ns),
                '--trigger-origin-ns', str(self._started_at_ns or 0)]
        if self.config.sdk_path:
            args += ['--sdk-path', str(Path(self.config.sdk_path).resolve())]
        for camera in self.config.cameras:
            args += ['--camera', f"{camera['stream_id']},{camera['ip_address']}"]
            if camera.get('packet_delay_ticks') is not None:
                args += ['--packet-delay-ticks',
                         f"{camera['stream_id']}={int(camera['packet_delay_ticks'])}"]
        return args

    def _read_frame_count(self) -> int:
        if self._out_dir is None:
            return 0
        from infrastructure.acquisition.capture_status import (
            read_capture_status,
        )
        total = 0
        for camera in self.config.cameras:
            camera_dir = self._out_dir.parent / camera['stream_id']
            status = read_capture_status(camera_dir)
            if status is not None:
                total += status['frames']
                continue
            path = camera_dir / 'metadata.csv'
            if not path.is_file():
                continue
            with path.open(encoding='utf-8-sig') as handle:
                total += max(0, sum(1 for _ in handle) - 1)
        return total

    def get_summary(self) -> dict:
        summary = super().get_summary()
        summary.update(cameras=self.config.cameras,
                       timestamp_policy=self.config.timestamp_policy,
                       action_device_key=self.config.action_device_key,
                       action_group_key=self.config.action_group_key,
                       action_group_mask=self.config.action_group_mask,
                       action_broadcast_address=self.config.action_broadcast_address,
                       action_ack_timeout_ms=self.config.action_ack_timeout_ms,
                       trigger_fps=self.config.trigger_fps,
                       trigger_phase_ns=self.config.trigger_phase_ns)
        return summary
