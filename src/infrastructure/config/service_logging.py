"""Persistent console and file logging for project entry points."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from infrastructure.runtime_paths import log_dir as project_log_dir

ACQUISITION_LOG_REDIRECTED = 'DATACOLLECTION_ACQUISITION_LOG_REDIRECTED'
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 3
UVICORN_LOG_CONFIG = {
    'version': 1,
    'disable_existing_loggers': False,
}


def configure_logging(log_dir: str | Path | None = None, *, component: str = 'web') -> Path:
    """Write logs to the console and a rotating UTF-8 file."""
    directory = Path(log_dir) if log_dir is not None else project_log_dir(component)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    path = directory / f'{component}_{stamp}_{os.getpid()}.log'
    suffix = 1
    while path.exists():
        path = directory / f'{component}_{stamp}_{os.getpid()}_{suffix}.log'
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
        if getattr(handler, '_datacollection_file_console_handler', False):
            logger.removeHandler(handler)
            handler.close()
    for handler in (file_handler, console_handler):
        handler._datacollection_file_console_handler = True
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return path
