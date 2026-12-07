"""Publish the stored Episode IR, signal arrays and validation results."""
from __future__ import annotations

import csv

import numpy as np

from application.episode.builder import EpisodeBuildError
from application.episode.validator import validate_episode
from application.export.validation import InvalidDataError, validate_export_shapes
from domain.paths import path_component
from infrastructure.persistence.atomic_io import atomic_write_json


def write_episodes(out, adjuster, spec, result, doc, revision, *, compact_names=False):
    manifest_entries = write_episode_directories(out, result.episodes, compact_names=compact_names)
    atomic_write_json(out / 'manifest.json', {
        'schema_version': 1, 'session_id': adjuster.manifest.session_id,
        'alignment_revision': revision, 'annotation_revision': doc.revision,
        'spec': spec.to_dict(), 'episodes': manifest_entries, 'skipped': result.skipped,
    })
    return manifest_entries


def write_episode_directories(out, episodes, *, compact_names=True):
    validated = []
    names = set()
    for index, episode in enumerate(episodes):
        try:
            name = f'{index:06d}' if compact_names else path_component(episode.episode_id)
            validate_export_shapes(episode)
        except (InvalidDataError, ValueError) as exc:
            raise EpisodeBuildError(f'{episode.episode_id}: {exc}') from exc
        if name.casefold() in names:
            raise EpisodeBuildError(f'duplicate episode directory: {name}')
        names.add(name.casefold())
        validation = validate_episode(episode)
        if not validation.ok:
            raise EpisodeBuildError(f'{episode.episode_id}: {validation.problems}')
        validated.append((episode, name, validation))

    out.mkdir()
    manifest_entries = []
    for episode, name, validation in validated:
        target = out / name
        target.mkdir()
        atomic_write_json(target / 'ir.json',
                          episode.to_dict(include_chunks=False))
        if episode.spec.chunk_steps > 1:
            np.save(target / 'action_chunks.npy',
                    np.asarray([s.chunk for s in episode.samples], dtype=np.float32))
        with open(target / 'state.csv', 'w', encoding='utf-8', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(['index', 'timeline_timestamp_ns', *episode.state_spec.names])
            for sample in episode.samples:
                writer.writerow([sample.index, sample.timeline_timestamp_ns,
                                 *sample.state])
        with open(target / 'action.csv', 'w', encoding='utf-8', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(['index', 'timeline_timestamp_ns',
                             *episode.action_spec.names])
            for sample in episode.samples:
                writer.writerow([sample.index, sample.timeline_timestamp_ns,
                                 *sample.action])
        atomic_write_json(target / 'validation.json', validation.to_dict())
        manifest_entries.append({
            'episode_id': episode.episode_id,
            'directory': target.name,
            'n_samples': episode.n_samples,
            'instruction': episode.instruction,
            'subtask_id': episode.subtask_id,
            'validation_ok': validation.ok,
        })
    return manifest_entries
