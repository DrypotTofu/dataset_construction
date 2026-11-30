"""Domain contracts for the datacollection data-production platform (schema v2).

The modules in this package are deliberately free of FastAPI / pandas /
PyYAML imports so that CLI, web and tests can share one authoritative model
(execution plan P1-01).  Optional I/O dependencies live in the adapter
packages (``acquisition``, ``alignment``, ``annotations``...).

Public surface::

    from domain import (
        SessionManifest, StreamSpec,              # session.py / streams.py
        Timeline, TimelineSample, TimeRange,      # timeline.py
        ManualAdjustment, AdjustmentScope,        # adjustments.py
        AnnotationDocument, SegmentAnnotation,    # annotations.py
        QualityReport, Flags,                     # quality.py
        EpisodeSpec,                              # episode.py
    )
"""
from domain.adjustments import (
    AdjustmentError,
    AdjustmentScope,
    ManualAdjustment,
    StereoLockedError,
    calculate_offset,
    resolve_scope,
)
from domain.annotations import (
    AnnotationDocument,
    AnnotationError,
    InstructionRef,
    SegmentAnnotation,
    migrate_legacy_annotation,
)
from domain.episode import EpisodeSpec, EpisodeSummary
from domain.quality import Flags, QualityIssue, QualityReport
from domain.session import ManifestError, SessionManifest
from domain.streams import StreamSpec
from domain.timeline import (
    NS_PER_MS,
    NS_PER_S,
    TimeRange,
    Timeline,
    TimelineError,
    TimelineSample,
    ms_to_ns,
    ns_to_ms,
)

__all__ = [
    'AdjustmentError', 'AdjustmentScope', 'AnnotationDocument', 'AnnotationError',
    'EpisodeSpec', 'EpisodeSummary', 'Flags', 'InstructionRef', 'ManifestError',
    'ManualAdjustment', 'NS_PER_MS', 'NS_PER_S', 'QualityIssue', 'QualityReport',
    'SegmentAnnotation', 'SessionManifest', 'StereoLockedError', 'StreamSpec',
    'TimeRange', 'Timeline', 'TimelineError', 'TimelineSample', 'calculate_offset',
    'migrate_legacy_annotation', 'ms_to_ns', 'ns_to_ms', 'resolve_scope',
]
