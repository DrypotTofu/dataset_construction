"""Persistent console/file logging shared by the Web service entry points."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from infrastructure.runtime_paths import runtime_dir

LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 3
UVICORN_LOG_CONFIG = {
    'version': 1,
    'disable_existing_loggers': False,
}


def configure_logging(log_dir: str | Path | None = None) -> Path:
    """Write Web service logs to both the console and a rotating UTF-8 file."""
    directory = Path(log_dir) if log_dir is not None else runtime_dir('logs', 'web')
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    path = directory / f'web_{stamp}_{os.getpid()}.log'
    suffix = 1
    while path.exists():
        path = directory / f'web_{stamp}_{os.getpid()}_{suffix}.log'
        suffix += 1

    formatter = logging.Formatter(
        '%(asctime)s %(levelname)s [%(process)d:%(threadName)s] '
        '%(name)s: %(message)s')
    file_handler = RotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding='utf-8')
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    logger = logging.getLogger()
    # Repeated configuration (tests or an in-process restart) must not duplicate
    # lines or leak file descriptors. Handlers owned by other applications stay.
    for handler in list(logger.handlers):
        if getattr(handler, '_datacollection_web_handler', False):
            logger.removeHandler(handler)
            handler.close()
    for handler in (file_handler, console_handler):
        handler._datacollection_web_handler = True
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return path
