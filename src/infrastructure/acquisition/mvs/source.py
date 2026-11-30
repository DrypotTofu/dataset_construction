"""Process source for a Hikrobot GigE camera selected by IP."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from infrastructure.acquisition.camera_process import CameraProcessConfig, CameraProcessSource
from infrastructure.runtime_paths import runtime_dir


@dataclass
class MVSCameraProcessConfig(CameraProcessConfig):
    ip_address: str = ''
    backend: str = 'mvs_sdk'
    sdk_path: str | None = None
    timestamp_policy: str = 'exposure_end'
    packet_delay_ticks: int | None = None
    trigger_mode: str = 'continuous'
    trigger_source: str = 'Line0'
    trigger_activation: str = 'RisingEdge'


class MVSCameraProcessSource(CameraProcessSource):
    WORKER_MODULE = 'infrastructure.acquisition.mvs.mvs_camera_worker'

    def _worker_directory(self) -> Path:
        return runtime_dir('logs', 'mvs')

    def _extra_worker_args(self) -> list[str]:
        args = ['--ip-address', self.config.ip_address,
                '--timestamp-policy', self.config.timestamp_policy,
                '--trigger-mode', self.config.trigger_mode,
                '--trigger-source', self.config.trigger_source,
                '--trigger-activation', self.config.trigger_activation]
        if self.config.sdk_path:
            args += ['--sdk-path', str(Path(self.config.sdk_path).resolve())]
        if self.config.packet_delay_ticks is not None:
            args += ['--packet-delay-ticks', str(self.config.packet_delay_ticks)]
        return args

    def get_summary(self) -> dict:
        summary = super().get_summary()
        summary.update(ip_address=self.config.ip_address,
                       packet_delay_ticks=self.config.packet_delay_ticks,
                       timestamp_source=f'mvs_{self.config.timestamp_policy}',
                       trigger_mode=self.config.trigger_mode,
                       trigger_source=self.config.trigger_source,
                       trigger_activation=self.config.trigger_activation)
        return summary
