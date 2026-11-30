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

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, path: Path | None = None) -> 'WebSettings':
        """Load persisted settings; never raises (bad file -> defaults)."""
        p = Path(path) if path else SETTINGS_PATH
        s = cls(path=p)
        source = p
        if path is None and not p.exists():
            legacy = runtime_paths.workspace_root() / 'var'
            source = next((candidate for candidate in (
                legacy / 'state' / 'web_settings.json', legacy / 'web_settings.json',
            ) if candidate.is_file()), p)
        try:
            raw = json.loads(source.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return s
        if not isinstance(raw, dict):
            return s
        root = raw.get('sessions_root')
        if isinstance(root, str) and root.strip():
            s.sessions_root = root.strip()
        recent = raw.get('recent_roots')
        if isinstance(recent, list):
            s.recent_roots = [r for r in recent if isinstance(r, str) and r.strip()]
        return s

    def save(self) -> None:
        payload = {'version': VERSION,
                   'sessions_root': self.sessions_root,
                   'recent_roots': self.recent_roots}
        try:
            atomic_write_json(self.path, payload)
        except OSError:
            logger.warning('Could not persist Web settings to %s', self.path, exc_info=True)

    # ----------------------------------------------------------------- write
    def remember(self, root: str | Path) -> None:
        """Remember ``root`` as current + most recent (dedup, most-recent-first)."""
        r = str(Path(root))
        self.sessions_root = r
        self.recent_roots = [r] + [x for x in self.recent_roots if x != r]
        del self.recent_roots[MAX_RECENT:]

    def existing_recent(self) -> list[str]:
        existing = []
        for root in self.recent_roots:
            try:
                if Path(root).is_dir():
                    existing.append(root)
            except OSError:
                continue
        return existing
