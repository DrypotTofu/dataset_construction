"""Load vocabulary configuration from YAML or JSON."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml

from domain.vocabulary import Vocabulary, VocabularyError
from infrastructure.runtime_paths import config_path

DEFAULT_VOCABULARY_REL = Path('vocabularies/task_vocabulary.json')
FORMAL_VOCABULARY_REL = Path('vocabularies/task_vocabulary.yaml')


def load_vocabulary(path: str | Path | None = None) -> 'Vocabulary':
    p = Path(path) if path is not None else config_path(DEFAULT_VOCABULARY_REL)
    if not p.is_file():
        raise VocabularyError(f'vocabulary not found: {p}')

    try:
        raw = p.read_bytes()
        data = (yaml.safe_load(raw.decode('utf-8-sig'))
                if p.suffix.lower() in ('.yaml', '.yml')
                else json.loads(raw))
        vocabulary = Vocabulary.from_dict(data)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
        raise VocabularyError(f'{p}: {exc}') from exc
    vocabulary.digest = hashlib.sha256(raw).hexdigest()
    return vocabulary

def load_formal_vocabulary(path: str | Path | None = None) -> 'Vocabulary':
    vocabulary = load_vocabulary(path or config_path(FORMAL_VOCABULARY_REL))
    if vocabulary.schema_version != 2:
        raise VocabularyError(f'{path or FORMAL_VOCABULARY_REL}: schema_version must be 2')
    return vocabulary
