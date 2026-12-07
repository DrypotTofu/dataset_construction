"""Register the alignment and workbench APIs."""
from __future__ import annotations

from fastapi import FastAPI
from infrastructure.config.profiles import default_processing_profile

from interfaces.web.routers.alignment_v1 import create_router as create_alignment
from interfaces.web.routers.workbench import create_router as create_workbench


def register_v1_routers(app: FastAPI, index, profile=None, *, settings=None) -> None:
    profile = profile or default_processing_profile()
    app.include_router(create_alignment(index, profile=profile))
    app.include_router(create_workbench(index, profile=profile, settings=settings))
