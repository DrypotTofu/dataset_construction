"""Persisted Web-platform settings (T15 extension).

The operator can point the web platform at any data folder (another disk,
an archive drive, an external SSD) instead of the default ``data/sessions/``
folder — the choice is persisted here so a restart reopens the same data
root, and the recent list makes switching back a single click.

Stored at ``data/state/web_settings.json`` (gitignored, repo-local, tiny):
    {"version": 1, "sessions_root": "D:\\\\datacollection_sessions", "recent_roots": [...]}
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from infrastructure import runtime_paths

from infrastructure.persistence.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

DEFAULT_ROOT = runtime_paths.default_sessions_dir()
SETTINGS_PATH = runtime_paths.data_dir('state', 'web_settings.json')
MAX_RECENT = 8
VERSION = 1

@dataclass
class WebSettings:
    sessions_root: str = str(DEFAULT_ROOT)
    recent_roots: list[str] = field(default_factory=list)
    path: Path = SETTINGS_PATH
    export_root: str = ''
    recent_export_roots: list[str] = field(default_factory=list)

    def effective_export_root(self) -> str:
        return self.export_root or str(Path(self.sessions_root) / '_exports')

    def remember_export_root(self, root: str | Path) -> None:
        if not str(root).strip():
            raise ValueError('导出路径不能为空')
        self.recent_export_roots = self._recent_roots([str(root), *self.recent_export_roots])
        self.export_root = self.recent_export_roots[0]

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, path: Path | None = None) -> 'WebSettings':
        """Load persisted settings; never raises (bad file -> defaults)."""
        p = Path(path) if path else SETTINGS_PATH
        s = cls(path=p)
        try:
            raw = json.loads(p.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return s
        except (OSError, ValueError):
            logger.warning('Could not read Web settings from %s', p, exc_info=True)
            return s
        if not isinstance(raw, dict):
            logger.warning('Expected a Web settings object in %s', p)
            return s
        root = raw.get('sessions_root')
        if isinstance(root, str) and root.strip():
            s.sessions_root = root.strip()
        recent = raw.get('recent_roots')
        s.export_root = next(iter(cls._recent_roots([raw.get('export_root')])), '')
        if isinstance(raw.get('recent_export_roots'), list):
            s.recent_export_roots = cls._recent_roots(raw['recent_export_roots'])
        if isinstance(recent, list):
            s.recent_roots = cls._recent_roots(recent)
        return s

    def save(self, *, require_success: bool = False) -> None:
        payload = {'version': VERSION,
                   'export_root': self.export_root, 'recent_export_roots': self.recent_export_roots,
                   'sessions_root': self.sessions_root,
                   'recent_roots': self.recent_roots}
        try:
            atomic_write_json(self.path, payload)
        except OSError:
            if require_success:
                raise
            logger.warning('Could not persist Web settings to %s', self.path, exc_info=True)

    # ----------------------------------------------------------------- write
    def remember(self, root: str | Path) -> None:
        """Remember ``root`` as current + most recent (dedup, most-recent-first)."""
        r = os.path.abspath(os.path.expanduser(str(root)))
        self.sessions_root = r
        self.recent_roots = self._recent_roots([r, *self.recent_roots])

    @staticmethod
    def _recent_roots(values: list) -> list[str]:
        roots = []
        seen = set()
        for value in values:
            if not isinstance(value, str) or not value.strip():
                continue
            root = os.path.abspath(os.path.expanduser(value.strip()))
            key = os.path.normcase(root)
            if key in seen:
                continue
            seen.add(key)
            roots.append(root)
            if len(roots) == MAX_RECENT:
                break
        return roots

    def existing_recent(self) -> list[str]:
        existing = []
        for root in self.recent_roots:
            try:
                if Path(root).is_dir():
                    existing.append(root)
            except OSError:
                continue
        return existing
