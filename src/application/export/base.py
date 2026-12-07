"""Dataset exporter plugin contract (execution plan section 9.2)."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from application.export.profiles import ExportProfile
from application.export.validation import InvalidDataError, apply_invalid_policy, validate_export_shapes
from domain.episode_ir import EpisodeIR


@dataclass
class ExportPlan:
    format: str
    episodes: list[dict[str, Any]] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)
    features: dict[str, Any] = field(default_factory=dict)
    policy_reports: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    profile: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'format': self.format,
            'episodes': self.episodes,
            'tasks': self.tasks,
            'features': self.features,
            'policy_reports': self.policy_reports,
            'warnings': self.warnings,
            'profile': self.profile,
        }


class DatasetExporter:
    """Base class; one subclass per external format."""

    name = 'base'

    def __init__(self, profile: ExportProfile, *,
                 frame_roots: dict[str, Path] | None = None,
                 session_frame_roots: dict[str, dict[str, Path]] | None = None):
        self.session_frame_roots = {session: {stream: Path(root).resolve() for stream, root in roots.items()}
                                    for session, roots in (session_frame_roots or {}).items()}
        self.profile = profile
        self.frame_roots = {str(k): Path(v).resolve()
                            for k, v in (frame_roots or {}).items()}

    def prepare(self, episodes: list[EpisodeIR]) -> tuple[list[EpisodeIR],
                                                          list[dict[str, Any]]]:
        reports = []
        prepared = []
        for episode in episodes:
            acceptance = episode.metadata.get('episode_acceptance') or {}
            approved = (acceptance.get('status') == 'passed'
                        and acceptance.get('episode_id') == episode.episode_id
                        and bool(acceptance.get('source_key'))) if episode.vocabulary_lock else (
                            episode.metadata.get('review_status') == 'approved')
            if not approved:
                raise InvalidDataError(f'{episode.episode_id}: review must be approved')
            validate_export_shapes(episode)
            clean, report = apply_invalid_policy(episode,
                                                 self.profile.on_invalid)
            report['episode_id'] = episode.episode_id
            report['invalid_alignment_rows'] = deepcopy(episode.metadata.get('invalid_rows', []))
            report['quarantined_windows'] = episode.metadata.get('quarantined_windows', 0)
            reports.append(report)
            prepared.append(clean)
        return prepared, reports

    def plan(self, episodes: list[EpisodeIR]) -> ExportPlan:
        raise NotImplementedError

    def export(self, episodes: list[EpisodeIR], out: Path) -> dict[str, Any]:
        raise NotImplementedError

    def _frame_root(self, episode: EpisodeIR, stream_id: str) -> Path:
        root = self.session_frame_roots.get(episode.session_id, {}).get(stream_id, self.frame_roots.get(stream_id))
        if root is None:
            raise FileNotFoundError(f'no frame root configured for {episode.session_id}/{stream_id}')
        return root

    def _frame_path(self, episode: EpisodeIR, sample, stream_id: str) -> Path:
        frame = sample.frames.get(stream_id)
        if frame is None:
            raise FileNotFoundError(
                f'{episode.episode_id}: no frame reference for {stream_id}')
        root = self._frame_root(episode, stream_id)
        path = (root / frame.filename).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f'frame reference outside configured root: {frame.filename}')
        if not path.is_file():
            raise FileNotFoundError(f'frame not found: {path}')
        return path
