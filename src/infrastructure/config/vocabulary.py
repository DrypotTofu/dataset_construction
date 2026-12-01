"""Load a finalized vocabulary from YAML."""
from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

from domain.vocabulary import Vocabulary, VocabularyError
from infrastructure.runtime_paths import config_path

FORMAL_VOCABULARY_REL = Path('vocabularies/task_vocabulary.yaml')


def load_formal_vocabulary(path: str | Path | None = None) -> 'Vocabulary':
    p = Path(path) if path is not None else config_path(FORMAL_VOCABULARY_REL)
    if not p.is_file():
        raise VocabularyError(f'vocabulary not found: {p}')

    try:
        raw = p.read_bytes()
        data = yaml.safe_load(raw.decode('utf-8-sig'))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise VocabularyError(f'{p}: {exc}') from exc
    vocabulary = Vocabulary.from_dict(data)
    vocabulary.digest = hashlib.sha256(raw).hexdigest()
    return vocabulary
