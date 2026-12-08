"""Paths shared by source checkouts, installed wheels, and worker processes."""
from __future__ import annotations

import os
from hashlib import sha256
from pathlib import Path

from domain.paths import path_component


_SOURCE_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT_ENV = 'DATACOLLECTION_WORKSPACE_ROOT'


def repository_root() -> Path | None:
    root = _SOURCE_DIR.parent
    if _SOURCE_DIR.name == 'src' and (root / 'pyproject.toml').is_file():
        return root
    return None


def source_dir() -> Path | None:
    return _SOURCE_DIR if repository_root() is not None else None


def workspace_root() -> Path:
    root = repository_root()
    if root is not None:
        return root
    inherited = os.environ.get(WORKSPACE_ROOT_ENV)
    return Path(inherited).resolve() if inherited else Path.cwd()


def config_dir() -> Path:
    root = repository_root()
    return root / 'config' if root is not None else _SOURCE_DIR / 'resources' / 'configs'


def config_path(relative: str | Path) -> Path:
    path = Path(relative)
    if path.is_absolute() or path.anchor or '..' in path.parts:
        raise ValueError(f'configuration path must be relative and contained: {relative!r}')
    return config_dir() / path


def data_dir(*parts: str) -> Path:
    return workspace_root().joinpath('data', *parts)


def default_sessions_dir() -> Path:
    return data_dir('sessions')


def log_dir(*parts: str) -> Path:
    return workspace_root().joinpath('log', *parts)


def data_root_key(root: Path | None) -> str:
    if root is None:
        return 'default'
    normalized = os.path.normcase(os.fspath(root.resolve()))
    return sha256(os.fsencode(normalized)).hexdigest()[:24]


def preview_cache_dir(root: Path) -> Path:
    return data_dir('cache', 'web_preview', data_root_key(root))


def job_state_dir(root: Path | None, namespace: str) -> Path:
    return data_dir('state', 'jobs', data_root_key(root), path_component(namespace))


def job_log_dir(root: Path | None, namespace: str) -> Path:
    return log_dir('jobs', data_root_key(root), path_component(namespace))
