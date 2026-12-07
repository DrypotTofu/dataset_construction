"""On-disk alignment metadata and the transitional split-file reader."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from domain.fingerprints import sha256_json
from infrastructure.persistence.atomic_io import (
    atomic_write_json, file_fingerprint, read_json, sha256_file,
)


# LEGACY-COMPAT(remove-after-v2): split metadata and optional timeline in pre-meta sessions.
def metadata_files(directory: Path) -> list[Path]:
    meta = directory / 'meta.json'
    if meta.is_file():
        return [meta]
    return [directory / name for name in ('manifest.json', 'quality.json', 'timeline.csv')]


# LEGACY-COMPAT(remove-after-v2): load split blocks only when there is no canonical meta.
def _split_meta(directory: Path) -> dict:
    return {name: read_json(directory / f'{name}.json') or {}
            for name in ('manifest', 'quality', 'lineage')}


def read_meta(directory: Path) -> dict:
    meta = read_json(directory / 'meta.json')
    if meta is None:
        return _split_meta(directory)
    manifest = meta['manifest']
    metrics = meta['quality'].get('metrics', {})
    shared = manifest.pop('stats_from_metrics', ())
    manifest['stats'] = {**manifest.get('stats', {}), **{key: metrics[key] for key in shared}}
    return meta


# LEGACY-COMPAT(remove-after-v2): verify old content hashes once per unchanged file identity.
@lru_cache(maxsize=256)
def _old_digest(path: Path, size: int, mtime_ns: int) -> str:
    return sha256_file(path)


# LEGACY-COMPAT(remove-after-v2): keep a valid saved alignment review/cleaning key on split layouts.
def reviewed_alignment_key(session: Path, directory: Path, inputs: dict, review: dict) -> str:
    key = sha256_json(inputs)
    saved = review.get('key')
    if not saved or saved == key or 'meta.json' in inputs['derived']:
        return key
    def digest(path, stamp):
        return _old_digest(path.resolve(), **stamp) if stamp else None
    previous = {**inputs, 'capture': {name: digest(session / name, stamp)
                                     for name, stamp in inputs['capture'].items()},
                'grid': digest(directory / 'grid.csv', inputs['grid']),
                'derived': {name: digest(directory / name, stamp)
                            for name, stamp in inputs['derived'].items()}}
    return saved if sha256_json(previous) == saved else key


def matches_files(root: Path, stored: dict | None, actual: dict) -> bool:
    if stored is None or stored.keys() != actual.keys():
        return False
    return all(matches_file(root / name, stored[name], stamp) for name, stamp in actual.items())


def matches_file(path: Path, expected, stamp) -> bool:
    # LEGACY-COMPAT(remove-after-v2): SHA strings in old manifests, never trust a mismatching file.
    if isinstance(expected, str) and stamp:
        return _old_digest(path.resolve(), **stamp) == expected
    return expected == stamp


def save_meta(directory: Path, manifest: dict, quality: dict, lineage: dict, *, forced=False):
    manifest = dict(manifest, grid_fingerprint=file_fingerprint(directory / 'grid.csv'))
    metrics = quality.get('metrics', {})
    stats = manifest.get('stats', {})
    shared = [key for key in stats if key in metrics and stats[key] == metrics[key]]
    manifest['stats'] = {key: value for key, value in stats.items() if key not in shared}
    manifest['stats_from_metrics'] = shared
    summary = {'ok': quality['ok'], 'forced': forced, 'revision': manifest.get('revision', 0),
               'grid_semantics': manifest['grid_semantics'], 'grid_size': manifest['grid_size'],
               'coverage': metrics.get('coverage'), 'pose_coverage': metrics.get('pose_coverage'),
               'offsets_ns': manifest['offsets_ns'], 'failures': quality.get('gate', {}).get('failures', []),
               'warnings': quality.get('warnings', []), 'created_at': manifest['created_at']}
    atomic_write_json(directory / 'meta.json', {'summary': summary, 'manifest': manifest,
                      'quality': quality, 'lineage': lineage}, compact=True)
