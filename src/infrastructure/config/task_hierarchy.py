"""Load the legacy task hierarchy used by v1 annotations."""
from pathlib import Path

import yaml

from domain.task_hierarchy import TaskHierarchy
from infrastructure.runtime_paths import config_path


def load_task_hierarchy(path: Path | None = None) -> TaskHierarchy:
    file = Path(path) if path is not None else config_path('vocabularies/archive/task_hierarchy.yaml')
    data = yaml.safe_load(file.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'{file}: expected a YAML mapping at top level')
    return TaskHierarchy(data)
