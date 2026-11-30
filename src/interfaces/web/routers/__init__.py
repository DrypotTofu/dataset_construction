"""v1 REST routers (alignment adjustments and annotations).

Mounted by :func:`interfaces.web.app.create_app`; the legacy ``/api/...`` routes stay
untouched for backward compatibility (execution plan P2/P3-09).
"""
from __future__ import annotations

import logging

from fastapi import FastAPI

logger = logging.getLogger(__name__)


def register_v1_routers(app: FastAPI, index, profile=None) -> None:
    """Attach every ``/api/v1`` router; failures are logged, not fatal."""
    try:
        from interfaces.web.routers.alignment_v1 import create_router as create_alignment
        app.include_router(create_alignment(index, profile=profile))
    except Exception as exc:  # noqa: BLE001 - keep the legacy platform usable
        logger.warning('alignment v1 router not mounted: %s', exc)
    try:
        from interfaces.web.routers.annotations_v1 import create_router as create_annotations
        app.include_router(create_annotations(index, profile=profile))
    except Exception as exc:  # noqa: BLE001
        logger.warning('annotations v1 router not mounted: %s', exc)
    from interfaces.web.routers.workbench import create_router as create_workbench
    app.include_router(create_workbench(index, profile=profile))
