"""Dataset exporter plugins."""
from application.export.base import DatasetExporter, ExportPlan
from infrastructure.exporters.lerobot_v3 import (
    LeRobotExportError,
    LeRobotV3Exporter,
    verify_roundtrip,
)
from infrastructure.exporters.open_h import OpenHExporter
from application.export.profiles import ExportProfile


def create_exporter(profile: ExportProfile, *,
                    frame_roots=None, session_frame_roots=None) -> DatasetExporter:
    """Factory used by CLI/web; raises for unknown formats."""
    if profile.format == 'lerobot':
        return LeRobotV3Exporter(profile, frame_roots=frame_roots, session_frame_roots=session_frame_roots)
    if profile.format == 'open_h':
        return OpenHExporter(profile, frame_roots=frame_roots, session_frame_roots=session_frame_roots)
    raise ValueError(f'unknown dataset format {profile.format!r}')


__all__ = ['DatasetExporter', 'ExportPlan', 'LeRobotExportError',
           'LeRobotV3Exporter', 'OpenHExporter', 'create_exporter',
           'verify_roundtrip']
