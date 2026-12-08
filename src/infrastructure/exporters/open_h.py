"""Open-H-Embodiment mapping (execution plan P4-08).

The mapping is deliberately isolated from the LeRobot exporter: Open-H is a
research data schema, not a LeRobot variant.  This module produces a documented
JSONL target sample; it does not claim conformance to an unverified official
writer, and it does not share assumptions with ``lerobot_v3``.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from application.export.base import DatasetExporter, ExportPlan
from domain.episode_ir import EpisodeIR
from infrastructure.persistence.atomic_io import atomic_text_writer
from infrastructure.video.quality import inspect_frame

SCHEMA_VERSION = 0.1


def _frame_size(path: Path) -> tuple[int, int]:
    try:
        with Image.open(path) as image:
            return image.height, image.width
    except UnidentifiedImageError:
        size, _ = inspect_frame(path, metrics=False)
        return size


def _json_values(values) -> list[float | None]:
    return [float(value) if math.isfinite(value) else None for value in values]


class OpenHExporter(DatasetExporter):
    name = 'open_h'

    def to_episode(self, episode: EpisodeIR) -> dict[str, Any]:
        observations = []
        roots = {}
        sizes = dict(self.profile.image_sizes)
        checked = set()
        for sample in episode.samples:
            images = {}
            for stream_id in sample.frames:
                path = self._frame_path(episode, sample, stream_id)
                if (stream_id, path) not in checked:
                    size = _frame_size(path)
                    expected = sizes.setdefault(stream_id, size)
                    if size != tuple(expected):
                        raise ValueError(f'{path}: frame size {size} != {expected}')
                    checked.add((stream_id, path))
                root = self._frame_root(episode, stream_id)
                roots[stream_id] = str(root)
                images[stream_id] = path.relative_to(root).as_posix()
            observations.append({
                'timestamp_ns': sample.timeline_timestamp_ns,
                'state': _json_values(sample.state),
                'images': images,
                'valid': bool(sample.valid),
            })
        actions = [_json_values(sample.action) for sample in episode.samples]
        return {
            'schema_version': SCHEMA_VERSION,
            'episode_id': episode.episode_id,
            'language': {
                'task': episode.task_id,
                'subtask': episode.subtask_id,
                'instruction': episode.instruction,
                'instruction_id': episode.instruction_id,
            },
            'observations': observations,
            'actions': actions,
            **({'action_chunks': [[_json_values(step) for step in sample.chunk]
                                  for sample in episode.samples]}
               if episode.spec.chunk_steps > 1 else {}),
            'provenance': {
                'session_id': episode.session_id,
                'parent_session_id': episode.parent_session_id,
                'alignment_revision': episode.alignment_revision,
                'annotation_revision': episode.annotation_revision,
                'reference_timeline_id': episode.reference_timeline_id,
                'config_hash': episode.config_hash,
                'code_version': episode.code_version,
                'frame_roots': roots,
            },
            'metadata': episode.metadata,
        }

    def plan(self, episodes: list[EpisodeIR]) -> ExportPlan:
        prepared, reports = self.prepare(episodes)
        return ExportPlan(
            format='open_h',
            episodes=[{
                'episode_id': ep.episode_id,
                'task': ep.instruction,
                'subtask_id': ep.subtask_id,
                'n_samples': ep.n_samples,
                'n_observations': len(ep.samples),
                'language': {'task': ep.task_id, 'subtask': ep.subtask_id},
            } for ep in prepared],
            tasks=sorted({ep.instruction for ep in prepared}),
            policy_reports=reports,
            warnings=['Open-H mapping is a documented target sample, not yet '
                      'validated against an official loader'] + (
                          ['Export unavailable: no episodes passed the data policy']
                          if not prepared else []),
            profile=self.profile.to_dict(),
        )

    def export(self, episodes: list[EpisodeIR], out: Path) -> dict[str, Any]:
        prepared, reports = self.prepare(episodes)
        if not prepared:
            raise ValueError('no episodes to export after applying the invalid-data policy')
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        target = out / 'open_h_episodes.jsonl'
        with atomic_text_writer(target) as handle:
            for episode in prepared:
                handle.write(json.dumps(self.to_episode(episode), ensure_ascii=False, allow_nan=False))
                handle.write('\n')
        return {'out': str(out), 'format': 'open_h',
                'episodes': len(prepared), 'file': str(target),
                'policy_reports': reports}
