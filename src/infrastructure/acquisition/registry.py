"""Central registry for acquisition sources and their disk writers."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from application.acquisition.base_source import DataSource
from application.acquisition.session import AcquisitionSession, SessionConfig
from infrastructure.persistence.atomic_io import atomic_write_json
from infrastructure.acquisition.camera_process import CameraProcessSource
from infrastructure.acquisition.hws.source import HWSCameraProcessConfig, HWSCameraProcessSource
from infrastructure.acquisition.mvs.source import MVSCameraProcessConfig, MVSCameraProcessSource
from infrastructure.acquisition.mvs.action_source import MVSActionCameraProcessConfig, MVSActionCameraProcessSource
from infrastructure.acquisition.reserved.source import ReservedArmConfig, ReservedArmSource
from infrastructure.acquisition.twincat.source import TwinCATConfig, TwinCATSource, TwinCATWriter

SourceBuilder = Callable[[dict[str, Any]], DataSource]
WriterFactory = Callable[[DataSource, Path], Any | None]


def _build_twincat(source_cfg: dict[str, Any]) -> DataSource:
    name = source_cfg.get('name', 'twincat')
    cfg = TwinCATConfig(
        topic_name=source_cfg.get('topic_name', name),
        ams_net_id=source_cfg.get('ams_net_id', '169.254.226.99.1.1'),
        ams_port=source_cfg.get('ams_port', 851),
        ip_address=source_cfg.get('ip_address', '192.168.22.22'),
        local_ams_net_id=source_cfg.get('local_ams_net_id'),
        cycle_period_ms=source_cfg.get('cycle_period_ms', 1.0),
        symbols=source_cfg.get('symbols'),
        symbol_shapes=source_cfg.get('symbol_shapes'),
        selected_arm=source_cfg.get('selected_arm', 1),
        timestamp_mode=source_cfg.get('timestamp_mode', 'pc_arrival'),
        twincat_timestamp_symbol=source_cfg.get(
            'twincat_timestamp_symbol',
            'TwinCAT_SystemInfoVarList._TaskInfo[1].CycleCount',
        ),
        twincat_timestamp_cycle_time_symbol=source_cfg.get(
            'twincat_timestamp_cycle_time_symbol',
            'TwinCAT_SystemInfoVarList._TaskInfo[1].CycleTime',
        ),
        twincat_timestamp_cycles_per_ms=source_cfg.get(
            'twincat_timestamp_cycles_per_ms'
        ),
        twincat_master_sync_alpha=source_cfg.get(
            'twincat_master_sync_alpha', 0.05
        ),
        use_rtt_correction=source_cfg.get('use_rtt_correction', False),
        output_dual_timestamps=source_cfg.get('output_dual_timestamps', False),
        num_connections=source_cfg.get('num_connections', 1),
        output_all_arms=source_cfg.get('output_all_arms', False),
    )
    return TwinCATSource(config=cfg)


def _process_camera_kwargs(source_cfg: dict[str, Any]) -> dict[str, Any]:
    """Shared process-camera options; SDK sources only add their own controls."""
    name = source_cfg.get('name') or source_cfg['stream_id']
    return {
        'stream_id': source_cfg.get('stream_id'),
        'topic_name': source_cfg.get('topic_name', name),
        'width': source_cfg.get('width'),
        'height': source_cfg.get('height'),
        'fps': source_cfg.get('fps'),
        'image_format': source_cfg.get('image_format', 'png'),
        'stop_file': source_cfg.get('stop_file', '.stop'),
        'ready_file': source_cfg.get('ready_file', '.ready'),
        'ready_timeout': source_cfg.get('ready_timeout', 10.0),
        'warmup_s': source_cfg.get('warmup_s', 1.5),
        'target_fps': source_cfg.get('target_fps'),
        'png_compression': source_cfg.get('png_compression', 1),
        'writer_threads': source_cfg.get('writer_threads', 1),
        'arm_id': source_cfg.get('arm_id'),
    }


def _build_hws_camera(source_cfg: dict[str, Any]) -> DataSource:
    kwargs = _process_camera_kwargs(source_cfg)
    kwargs.update({
        'sdk_dll': source_cfg.get('sdk_dll'),
        'buffer_count': source_cfg.get('buffer_count', 4),
        'device_name': source_cfg.get('device_name'),
    })
    return HWSCameraProcessSource(config=HWSCameraProcessConfig(**kwargs))


def _build_mvs_camera(source_cfg: dict[str, Any]) -> DataSource:
    kwargs = _process_camera_kwargs(source_cfg)
    kwargs.update(ip_address=source_cfg['ip_address'],
                  packet_delay_ticks=source_cfg.get('packet_delay_ticks'),
                  sdk_path=source_cfg.get('sdk_path'),
                  timestamp_policy=source_cfg.get('timestamp_policy', 'exposure_end'),
                  trigger_mode=source_cfg.get('trigger_mode', 'continuous'),
                  trigger_source=source_cfg.get('trigger_source', 'Line0'),
                  trigger_activation=source_cfg.get('trigger_activation', 'RisingEdge'))
    return MVSCameraProcessSource(config=MVSCameraProcessConfig(**kwargs))


def _build_mvs_action_cameras(source_cfg: dict[str, Any]) -> DataSource:
    kwargs = _process_camera_kwargs(source_cfg)
    kwargs.update(cameras=source_cfg.get('cameras') or [],
                  sdk_path=source_cfg.get('sdk_path'),
                  timestamp_policy=source_cfg.get('timestamp_policy', 'exposure_end'),
                  action_device_key=source_cfg.get('action_device_key', 1),
                  action_group_key=source_cfg.get('action_group_key', 1),
                  action_group_mask=source_cfg.get('action_group_mask', 1),
                  action_broadcast_address=source_cfg.get(
                      'action_broadcast_address', '255.255.255.255'),
                  action_ack_timeout_ms=source_cfg.get('action_ack_timeout_ms', 0),
                  trigger_fps=source_cfg.get('trigger_fps', 30.0),
                  trigger_phase_ns=source_cfg.get('trigger_phase_ns', 0))
    return MVSActionCameraProcessSource(config=MVSActionCameraProcessConfig(**kwargs))


def _build_reserved_arm(source_cfg: dict[str, Any]) -> DataSource:
    name = source_cfg.get('name', 'reserved_arm')
    cfg = ReservedArmConfig(
        arm_id=source_cfg.get('arm_id'),
        topic_name=source_cfg.get('topic_name', name),
    )
    return ReservedArmSource(config=cfg)


SOURCE_BUILDERS: dict[str, SourceBuilder] = {
    'twincat': _build_twincat,
    'hws_camera_process': _build_hws_camera,
    'mvs_camera_process': _build_mvs_camera,
    'mvs_action_camera_process': _build_mvs_action_cameras,
    'reserved_arm': _build_reserved_arm,
}


def build_source_from_config(source_cfg: dict[str, Any]) -> DataSource:
    """Build a data source from one YAML source mapping."""
    kind = source_cfg.get('type')
    builder = SOURCE_BUILDERS.get(kind)
    if builder is None:
        known = ', '.join(sorted(SOURCE_BUILDERS))
        raise ValueError(f'Unknown source type: {kind}. Known types: {known}')
    return builder(source_cfg)


def _twincat_writer(source: DataSource, source_dir: Path) -> Any:
    return TwinCATWriter(source.name, source_dir)


WRITER_FACTORIES: list[tuple[type[DataSource], WriterFactory]] = [
    (TwinCATSource, _twincat_writer),
]

DIRECT_DISK_SOURCE_TYPES = (CameraProcessSource, ReservedArmSource)


def create_writer_for_source(source: DataSource, source_dir: Path) -> Any | None:
    """Create the session writer for a source, or None for direct-to-disk sources."""
    if isinstance(source, DIRECT_DISK_SOURCE_TYPES):
        return None
    for source_type, factory in WRITER_FACTORIES:
        if isinstance(source, source_type):
            return factory(source, source_dir)
    return None


def create_session(config: SessionConfig) -> AcquisitionSession:
    """Wire the acquisition use case to the configured sources and local writers."""
    sources = []
    for source_cfg in config.sources:
        if source_cfg.get('enabled') is False:
            logging.getLogger(__name__).info(
                'Source %s is disabled in config, skipping',
                source_cfg.get('name', source_cfg.get('type')))
            continue
        sources.append(build_source_from_config(source_cfg))

    session = AcquisitionSession(config, writer_factory=create_writer_for_source,
                                 save_metadata=atomic_write_json)
    for source in sources:
        session.register_source(source)
    session.save_session_metadata()
    return session
