"""Export Episode IR using the LeRobotDataset v3 writer."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import gc
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from domain.constants import ARMS
from infrastructure.video.quality import read_rgb as _read_rgb
from application.export.base import DatasetExporter, ExportPlan
from application.export.profiles import ExportProfile
from application.export.validation import InvalidDataError, validate_export_plan
from domain.episode_ir import EpisodeIR


class LeRobotExportError(RuntimeError):
    """LeRobot is unavailable or the export failed."""


class LeRobotV3Exporter(DatasetExporter):
    name = 'lerobot_v3'

    def feature_key(self, stream_id: str) -> str:
        return 'observation.images.' + stream_id.replace('.', '_')

    def plan(self, episodes: list[EpisodeIR]) -> ExportPlan:
        prepared, reports = self.prepare(episodes)
        return self._plan_prepared(prepared, reports)

    def prepare(self, episodes: list[EpisodeIR]) -> tuple[list[EpisodeIR], list[dict[str, Any]]]:
        if self.profile.on_invalid == 'keep_with_mask':
            raise InvalidDataError('LeRobot export requires reject or quarantine')
        prepared, reports = super().prepare(episodes)
        expected_step = 1e9 / self.profile.fps
        for episode in prepared:
            if episode.spec.chunk_steps == 1:
                continue
            has_device_time = any(frame.timestamp_kind for sample in episode.samples
                                  for frame in sample.frames.values())
            if has_device_time and any(
                    abs(b.timeline_timestamp_ns - a.timeline_timestamp_ns - expected_step) > 1_000
                    for a, b in zip(episode.samples, episode.samples[1:])):
                raise InvalidDataError(f'{episode.episode_id}: SDK samples are not a contiguous '
                                       f'{self.profile.fps:g} Hz timeline; split the valid ranges')
        return prepared, reports

    def _plan_prepared(self, prepared: list[EpisodeIR],
                       reports: list[dict[str, Any]]) -> ExportPlan:
        if not prepared:
            raise ValueError('no episodes to export')
        state_names = prepared[0].state_spec.names
        action_names = prepared[0].action_spec.names
        for episode in prepared:
            if episode.state_spec.names != state_names or episode.action_spec.names != action_names:
                raise InvalidDataError(f'{episode.episode_id}: inconsistent state or action schema')
        state_dim, action_dim = len(state_names), len(action_names)
        features: dict[str, Any] = {
            'observation.state': {'dtype': 'float32',
                                  'shape': (state_dim,),
                                  'names': list(prepared[0].state_spec.names)},
            'observation.active_mask': {'dtype': 'bool',
                                        'shape': (len(ARMS),),
                                        'names': [f'arm{a}' for a in ARMS]},
            'action': {'dtype': 'float32', 'shape': (action_dim,),
                       'names': list(prepared[0].action_spec.names)},
        }
        for stream_id, size in self.profile.image_sizes.items():
            features[self.feature_key(stream_id)] = {
                'dtype': 'video',
                'shape': (int(size[0]), int(size[1]), 3),
                'names': ['height', 'width', 'channel'],
            }
        planned_episodes = [{
            'episode_id': ep.episode_id,
            'task': ep.instruction,
            'instruction': ep.instruction,
            'instruction_id': ep.instruction_id,
            'task_id': ep.task_id,
            'subtask_id': ep.subtask_id,
            'n_samples': ep.n_samples,
            'start_ns': ep.start_ns,
            'end_ns': ep.end_ns,
            'alignment_revision': ep.alignment_revision,
            'annotation_revision': ep.annotation_revision,
            'is_complete_task': ep.is_complete_task,
            'parent_task_id': ep.parent_task_id,
            'vocabulary_lock': ep.vocabulary_lock,
        } for ep in prepared]
        tasks = sorted({ep.instruction for ep in prepared})
        plan = ExportPlan(format='lerobot', episodes=planned_episodes,
                          tasks=tasks, features=features,
                          policy_reports=reports,
                          profile=self.profile.to_dict())
        problems = validate_export_plan(plan.to_dict())
        if problems:
            raise ValueError('invalid export plan:\n  ' + '\n  '.join(problems))
        return plan

    def export(self, episodes: list[EpisodeIR], out: Path) -> dict[str, Any]:
        prepared, reports = self.prepare(episodes)
        plan = self._plan_prepared(prepared, reports)
        out = Path(out)
        if out.exists():
            raise FileExistsError(f'output already exists: {out}')
        try:
            from lerobot.datasets.lerobot_dataset import LeRobotDataset
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise LeRobotExportError(
                'lerobot is not installed; install the "lerobot" dependency '
                'group or use --dry-run') from exc

        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f'.{out.name}-', dir=out.parent) as stage:
            staged = Path(stage) / 'dataset'
            image_archive = Path(stage) / 'frames'
            dataset = LeRobotDataset.create(
                self.profile.repo_id, fps=int(round(self.profile.fps)),
                features=plan.features, robot_type=self.profile.robot_type,
                root=staged, use_videos=bool(self.profile.image_sizes), streaming_encoding=False,
                vcodec={'libx264': 'h264'}.get(self.profile.video_codec, self.profile.video_codec))
            try:
                total = self._save_episodes(dataset, prepared, image_archive)
            except BaseException:
                try:
                    dataset.finalize()
                except Exception:
                    logging.getLogger(__name__).exception('LeRobot finalization also failed')
                raise
            else:
                dataset.finalize()
            finally:
                del dataset
                if os.name == 'nt':
                    gc.collect()  # release parquet memory maps before publishing
            staged.rename(out)
        return {'out': str(out), 'format': 'lerobot',
                'episodes': len(prepared), 'frames': total,
                'tasks': plan.tasks, 'policy_reports': reports}

    def _frame(self, episode, sample):
        frame: dict[str, Any] = {
            'task': episode.instruction,
            'observation.state': np.asarray(sample.state, dtype=np.float32),
            'observation.active_mask': np.asarray(sample.active_mask,
                                                  dtype=bool),
            'action': np.asarray(sample.action, dtype=np.float32),
        }
        for stream_id, (height, width) in self.profile.image_sizes.items():
            path = self._frame_path(episode, sample, stream_id)
            rgb = _read_rgb(path)
            if rgb.shape != (height, width, 3):
                raise InvalidDataError(
                    f'{episode.episode_id} sample {sample.index}: '
                    f'{stream_id} image shape {rgb.shape} != {(height, width, 3)}')
            frame[self.feature_key(stream_id)] = rgb
        return frame

    def _save_episodes(self, dataset, episodes: list[EpisodeIR], image_archive: Path) -> int:
        total = 0
        for episode in episodes:
            with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
                for start in range(0, len(episode.samples), 16):
                    pending = [pool.submit(self._frame, episode, sample)
                               for sample in episode.samples[start:start + 16]]
                    for future in pending:
                        dataset.add_frame(future.result())
                        total += 1
            saved_images = []
            for stream_id in self.profile.image_sizes:
                paths = dataset.episode_buffer[self.feature_key(stream_id)]
                image_dir = Path(paths[0]).parent
                retained_dir = image_archive / image_dir.relative_to(dataset.root)
                # LeRobot deletes this episode's PNGs after encoding the video.
                shutil.copytree(image_dir, retained_dir, copy_function=_link_or_copy)
                saved_images.append((retained_dir, image_dir))
            dataset.save_episode(parallel_encoding=False)
            for retained_dir, image_dir in saved_images:
                image_dir.parent.mkdir(parents=True, exist_ok=True)
                retained_dir.rename(image_dir)
        return total


def _link_or_copy(source: str, target: str) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def verify_roundtrip(root: str | Path, *, expected_frames: int | None = None,
                     expected_tasks: list[str] | None = None,
                     expected_features: dict | None = None,
                     sample_count: int = 0,
                     expected_episode_tasks: list[tuple[int, str]] | None = None) -> dict[str, Any]:
    """Read an exported dataset back with the official loader."""
    try:
        from lerobot.datasets.lerobot_dataset import LeRobotDataset
    except ImportError as exc:  # pragma: no cover
        raise LeRobotExportError('lerobot is not installed') from exc
    dataset = LeRobotDataset(repo_id='local', root=Path(root), video_backend='pyav')
    report: dict[str, Any] = {
        'ok': True,
        'length': len(dataset),
        'features': sorted(dataset.features),
        'problems': [],
    }
    if expected_frames is not None and len(dataset) != expected_frames:
        report['ok'] = False
        report['problems'].append(
            f'frame count {len(dataset)} != expected {expected_frames}')
    if expected_tasks is not None:
        tasks = getattr(dataset.meta, 'tasks', None)
        actual = sorted(tasks.index.tolist()) if tasks is not None else []
        if actual != sorted(expected_tasks):
            report['ok'] = False
            report['problems'].append(
                f'tasks {actual} != expected {sorted(expected_tasks)}')
    if not report['features']:
        report['ok'] = False
        report['problems'].append('dataset exposes no features')
    if sample_count < 0:
        raise ValueError('sample_count must be non-negative')
    count = min(len(dataset), sample_count or int(bool(expected_features)))
    indices = {round(i * (len(dataset) - 1) / max(1, count - 1))
               for i in range(count)}
    if expected_features and not len(dataset):
        report['problems'].append('cannot verify feature shapes without frames')
    expected_by_index = {}
    expected_episode_index = {}
    if expected_episode_tasks is not None and dataset.meta.total_episodes != len(expected_episode_tasks):
        report['problems'].append('episode count does not match expected lengths')
    offset = 0
    for episode_index, (length, task) in enumerate(expected_episode_tasks or []):
        if type(length) is not int or length <= 0 or offset + length > len(dataset):
            report['problems'].append(f'episode {episode_index}: invalid length {length}')
            break
        for index in (offset, offset + length - 1):
            indices.add(index)
            expected_by_index[index] = task
            expected_episode_index[index] = episode_index
        offset += length
    else:
        if expected_episode_tasks is not None and offset != len(dataset):
            report['problems'].append(
                f'episode lengths cover {offset} frames, dataset has {len(dataset)}')
    if indices:
        report['sampled_indices'] = sorted(indices)
        for index in report['sampled_indices']:
            sample = dataset[index]
            if index in expected_episode_index and int(sample['episode_index']) != expected_episode_index[index]:
                report['problems'].append(f'frame {index}: incorrect episode boundary')
            if index in expected_by_index and sample.get('task') != expected_by_index[index]:
                report['problems'].append(f'frame {index}: incorrect task mapping')
            for key, spec in (expected_features or {}).items():
                expected = tuple(spec['shape'])
                if spec['dtype'] == 'video':
                    expected = (expected[2], expected[0], expected[1])
                if key not in sample or tuple(sample[key].shape) != expected:
                    report['problems'].append(f'frame {index}: {key} expected shape {expected}')
    report['ok'] = not report['problems']
    return report


__all__ = ['LeRobotV3Exporter', 'LeRobotExportError', 'verify_roundtrip',
           'ExportProfile']
