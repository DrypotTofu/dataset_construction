"""Test support: workspace-scoped temporary directories.

The sandboxed test environment cannot create arbitrary subdirectories under the
platform temp area, so tests create disposable directories under
``<repo>/var/tmp/tests`` instead.  Nothing here touches real session data.
"""
from __future__ import annotations

import contextlib
import shutil
import uuid
from pathlib import Path

from infrastructure.runtime_paths import runtime_dir, workspace_root

REPO_ROOT = workspace_root()
TMP_ROOT = runtime_dir('tmp', 'tests')


def new_tmp_dir(prefix: str = 'case_') -> Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    path = TMP_ROOT / f'{prefix}{uuid.uuid4().hex[:10]}'
    path.mkdir()
    return path


def cleanup(path: str | Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def workspace_tmp(prefix: str = 'case_'):
    path = new_tmp_dir(prefix)
    try:
        yield path
    finally:
        cleanup(path)
