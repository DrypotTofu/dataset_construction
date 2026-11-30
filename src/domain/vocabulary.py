"""Controlled vocabulary models and validation rules."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


class VocabularyError(ValueError):
    """Invalid vocabulary file / path."""


@dataclass(frozen=True)
class VocabularyNode:
    id: str
    label_zh: str = ''
    label_en: str = ''
    instructions: tuple[str, ...] = ()
    subtasks: tuple['VocabularyNode', ...] = ()
    instruction_ids: tuple[str, ...] = ()

    def instruction_id(self, index: int) -> str:
        return self.instruction_ids[index] if self.instruction_ids else str(index)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {'id': self.id, 'label_zh': self.label_zh,
                                'label_en': self.label_en}
        if self.instructions:
            data['instructions'] = (
                [{'id': key, 'text': text} for key, text in
                 zip(self.instruction_ids, self.instructions)]
                if self.instruction_ids else list(self.instructions))
        if self.subtasks:
            data['subtasks'] = [s.to_dict() for s in self.subtasks]
        return data


@dataclass
class Vocabulary:
    version: str = ''
    status: str = 'placeholder'
    levels: list[dict[str, Any]] = field(default_factory=list)
    tasks: tuple[VocabularyNode, ...] = ()
    schema_version: int = 1
    vocabulary_id: str = ''
    digest: str = ''

    def lock(self) -> dict[str, str]:
        return {'vocabulary_id': self.vocabulary_id, 'version': self.version,
                'sha256': self.digest}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'Vocabulary':
        if not isinstance(data, dict):
            raise VocabularyError('vocabulary must be a mapping')
        schema = data.get('schema_version', 1)
        if type(schema) is not int or schema not in (1, 2):
            raise VocabularyError(f'schema_version: unsupported value {schema!r}')
        formal = schema == 2
        if formal:
            for key in ('vocabulary_id', 'version'):
                _required_text(data, key, key)
            if data.get('status') != 'finalized':
                raise VocabularyError('status: must be finalized')
            if data.get('allow_custom_instruction') is not False:
                raise VocabularyError('allow_custom_instruction: must be false')
            entries = _entries(data.get('tasks'), 'tasks')
            tasks = tuple(_formal_node(item, f'tasks[{i}]', task=True)
                          for i, item in enumerate(entries))
        else:
            tasks = tuple(_node(item) for item in data.get('hierarchy', ()))
        vocab = cls(version=str(data.get('version', '')),
                    status=str(data.get('status', 'placeholder')),
                    levels=list(data.get('levels') or ()),
                    tasks=tasks, schema_version=schema,
                    vocabulary_id=str(data.get('vocabulary_id', '')))
        problems = vocab.validate()
        if problems:
            raise VocabularyError('invalid vocabulary:\n  ' + '\n  '.join(problems))
        return vocab

    # -- queries ----------------------------------------------------------
    @property
    def placeholder(self) -> bool:
        return self.status == 'placeholder'

    def task_ids(self) -> list[str]:
        return [t.id for t in self.tasks]

    def task(self, task_id: str) -> VocabularyNode | None:
        return next((t for t in self.tasks if t.id == task_id), None)

    def all_paths(self) -> list[list[str]]:
        out: list[list[str]] = []
        for task in self.tasks:
            if task.subtasks:
                out.extend([task.id, sub.id] for sub in task.subtasks)
            else:
                out.append([task.id])
        return out

    def node_for_path(self, path: str | Iterable[str] | None) -> VocabularyNode | None:
        parts = _normalise_path(path)
        if not parts:
            return None
        task = self.task(parts[0])
        if task is None:
            return None
        if len(parts) == 1:
            return task
        return (next((s for s in task.subtasks if s.id == parts[1]), None)
                if len(parts) == 2 else None)

    def is_valid_path(self, path: str | Iterable[str] | None) -> bool:
        return self.node_for_path(path) is not None

    def instructions_for(self, path: str | Iterable[str] | None) -> tuple[str, ...]:
        node = self.node_for_path(path)
        return node.instructions if node else ()

    def label_for_path(self, path: str | Iterable[str] | None,
                       sep: str = ' / ') -> str:
        parts = _normalise_path(path) or []
        labels: list[str] = []
        task = self.task(parts[0]) if parts else None
        if task is None:
            return ''
        labels.append(task.label_en or task.label_zh or task.id)
        if len(parts) > 1:
            sub = next((s for s in task.subtasks if s.id == parts[1]), None)
            if sub is not None:
                labels.append(sub.label_en or sub.label_zh or sub.id)
        return sep.join(labels)

    def instruction_id_for(self, path: str | Iterable[str] | None,
                           instruction: str) -> str:
        """Stable id for one template text under a path."""
        parts = _normalise_path(path) or []
        node = self.node_for_path(parts)
        prefix = '.'.join(parts) if parts else 'legacy'
        if node is None:
            return f'{prefix}.unknown'
        try:
            index = node.instructions.index(instruction.strip())
        except ValueError:
            return f'{prefix}.custom'
        return node.instruction_id(index) if node.instruction_ids else f'{prefix}.{index}'

    def resolve_instruction(self, path: str | Iterable[str] | None,
                            instruction_id: str) -> str | None:
        parts = _normalise_path(path) or []
        node = self.node_for_path(parts)
        if node is None:
            return None
        for index, instruction in enumerate(node.instructions):
            expected = (node.instruction_id(index) if node.instruction_ids
                        else '.'.join([*parts, str(index)]))
            if instruction_id == expected:
                return instruction
        return None

    # -- validation -------------------------------------------------------
    def validate(self) -> list[str]:
        problems: list[str] = []
        seen: set[str] = set()
        for task in self.tasks:
            if task.id in seen:
                problems.append(f'duplicate task id {task.id!r}')
            seen.add(task.id)
            if not task.subtasks and not task.instructions:
                problems.append(
                    f'{task.id}: leaf task needs instructions')
            sub_seen: set[str] = set()
            for sub in task.subtasks:
                key = f'{task.id}/{sub.id}'
                if sub.id in sub_seen:
                    problems.append(f'duplicate subtask id {key!r}')
                sub_seen.add(sub.id)
                if not sub.instructions:
                    problems.append(f'{key}: instructions missing or empty')
        for i, level in enumerate(self.levels):
            if not isinstance(level, dict) or not level.get('id'):
                problems.append(f'levels[{i}]: missing id')
        return problems

    def to_dict(self) -> dict[str, Any]:
        if self.schema_version == 2:
            return {'schema_version': 2, **self.lock(), 'status': self.status,
                    'allow_custom_instruction': False,
                    'tasks': [task.to_dict() for task in self.tasks]}
        return {'version': self.version, 'status': self.status,
                'levels': self.levels,
                'hierarchy': [t.to_dict() for t in self.tasks]}


def _required_text(data: dict[str, Any], key: str, field: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise VocabularyError(f'{field}: expected non-empty text without surrounding spaces')
    return value


def _entries(value: Any, field: str, *, allow_empty: bool = False) -> list:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise VocabularyError(f'{field}: expected a list' + ('' if allow_empty else ' with entries'))
    return value


def _formal_node(data: dict[str, Any], field: str, *, task: bool = False) -> VocabularyNode:
    if not isinstance(data, dict):
        raise VocabularyError(f'{field}: expected a mapping')
    key = _required_text(data, 'id', f'{field}.id')
    ids, instructions = [], []
    for i, item in enumerate(_entries(data.get('instructions'), f'{field}.instructions')):
        path = f'{field}.instructions[{i}]'
        if not isinstance(item, dict):
            raise VocabularyError(f'{path}: expected instruction id and text')
        instruction_id = _required_text(item, 'id', f'{path}.id')
        if instruction_id in ids:
            raise VocabularyError(f'{path}.id: duplicate instruction id {instruction_id!r}')
        ids.append(instruction_id)
        instructions.append(_required_text(item, 'text', f'{path}.text'))
    if not task and 'subtasks' in data:
        raise VocabularyError(f'{field}.subtasks: only tasks can define subtasks')
    children = _entries(data.get('subtasks', []), f'{field}.subtasks', allow_empty=True)
    return VocabularyNode(key, str(data.get('label_zh', '')), str(data.get('label_en', '')),
                          tuple(instructions),
                          tuple(_formal_node(item, f'{field}.subtasks[{i}]')
                                for i, item in enumerate(children)), tuple(ids))


def _node(data: dict[str, Any]) -> VocabularyNode:
    if not isinstance(data, dict) or not data.get('id'):
        raise VocabularyError('every hierarchy node needs an id')
    return VocabularyNode(
        id=str(data['id']),
        label_zh=str(data.get('label_zh', '')),
        label_en=str(data.get('label_en', '')),
        instructions=tuple(str(x) for x in data.get('instructions', ())
                           if str(x).strip()),
        subtasks=tuple(_node(s) for s in data.get('subtasks', ())),
    )


def _normalise_path(path: str | Iterable[str] | None) -> list[str] | None:
    if path is None:
        return None
    if isinstance(path, str):
        parts = [p for p in path.split('/') if p]
    elif isinstance(path, (list, tuple)):
        parts = [str(p) for p in path if str(p).strip()]
    else:
        return None
    return parts or None
