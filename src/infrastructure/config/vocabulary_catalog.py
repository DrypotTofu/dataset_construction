"""Discover and resolve the controlled English task vocabularies.

Only YAML files inside the configured catalog are accepted.  API callers select
an opaque ``vocabulary_id`` rather than supplying a filesystem path.  Annotation
locks are resolved by id, version and content hash so historical instructions
cannot change when the default vocabulary is upgraded.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from infrastructure.config.vocabulary import load_formal_vocabulary
from domain.vocabulary import Vocabulary, VocabularyError
from infrastructure.runtime_paths import config_dir

DEFAULT_CATALOG_DIR = config_dir() / 'vocabularies'


@dataclass(frozen=True)
class CatalogEntry:
    path: Path
    vocabulary: Vocabulary

    def to_dict(self) -> dict[str, Any]:
        tasks = self.vocabulary.tasks
        names = [task.label_en or task.label_zh or task.id for task in tasks]
        return {
            **self.vocabulary.lock(),
            'file': self.path.name,
            'name': ', '.join(names) or self.vocabulary.vocabulary_id,
            'task_ids': list(self.vocabulary.task_ids()),
        }


class VocabularyCatalog:
    """A per-request snapshot of the vocabulary directory."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root is not None else DEFAULT_CATALOG_DIR

    @staticmethod
    def _yaml_files(root: Path) -> list[Path]:
        if not root.is_dir():
            return []
        return sorted((*root.glob('*.yaml'), *root.glob('*.yml')),
                      key=lambda path: path.name.lower())

    def scan(self) -> tuple[list[CatalogEntry], list[dict[str, str]]]:
        entries: list[CatalogEntry] = []
        rejected: list[dict[str, str]] = []
        for path in self._yaml_files(self.root):
            try:
                entries.append(CatalogEntry(path, load_formal_vocabulary(path)))
            except VocabularyError as exc:
                rejected.append({'file': path.name, 'error': str(exc)})
        grouped: dict[str, list[CatalogEntry]] = defaultdict(list)
        for entry in entries:
            grouped[entry.vocabulary.vocabulary_id].append(entry)
        unique: list[CatalogEntry] = []
        for vocabulary_id, matches in grouped.items():
            if len(matches) == 1:
                unique.append(matches[0])
                continue
            for entry in matches:
                rejected.append({'file': entry.path.name,
                                 'error': f'duplicate vocabulary_id: {vocabulary_id}'})
        return sorted(unique, key=lambda entry: entry.vocabulary.vocabulary_id), rejected

    def resolve(self, vocabulary_id: str) -> Vocabulary:
        if not isinstance(vocabulary_id, str) or not vocabulary_id.strip():
            raise VocabularyError('vocabulary_id is required')
        vocabulary_id = vocabulary_id.strip()
        entries, _ = self.scan()
        matches = [entry for entry in entries
                   if entry.vocabulary.vocabulary_id == vocabulary_id]
        if not matches:
            raise VocabularyError(f'unknown or invalid vocabulary_id: {vocabulary_id}')
        return matches[0].vocabulary

    def resolve_lock(self, lock: dict[str, str]) -> Vocabulary:
        if not isinstance(lock, dict):
            raise VocabularyError('invalid vocabulary lock')
        expected = {key: lock.get(key) for key in ('vocabulary_id', 'version', 'sha256')}
        if any(not isinstance(value, str) or not value.strip() for value in expected.values()):
            raise VocabularyError('incomplete vocabulary lock')
        # Archived versions are not selectable for new work, but remain readable
        # when an existing annotation lock matches their exact content hash.
        errors = []
        for path in [*self._yaml_files(self.root), *self._yaml_files(self.root / 'archive')]:
            try:
                vocabulary = load_formal_vocabulary(path)
            except VocabularyError as exc:
                errors.append(f'{path}: {exc}')
                continue
            if vocabulary.lock() == expected:
                return vocabulary
        raise VocabularyError(
            'locked vocabulary is unavailable or its version/hash does not match: '
            + str(expected) + (f'; unreadable entries: {errors}' if errors else ''))

    def payload(self, selected: dict[str, str] | None = None) -> dict[str, Any]:
        entries, rejected = self.scan()
        return {
            'vocabularies': [entry.to_dict() for entry in entries],
            'rejected': rejected,
            'selected': selected,
        }
