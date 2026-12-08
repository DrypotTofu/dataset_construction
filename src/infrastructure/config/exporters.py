"""Discover validated export profiles in the bundled configuration directory."""
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from domain.paths import path_component
from infrastructure.config.profiles import build_effective_profile
from infrastructure.runtime_paths import config_path


@dataclass(frozen=True)
class ExportScheme:
    id: str
    name: str
    description: str
    format: str
    format_version: str
    episode_granularity: str
    instruction_level: str
    on_invalid: str
    video_codec: str
    dataset: dict
    path: Path

    def public(self) -> dict:
        return {key: value for key, value in vars(self).items() if key not in ('dataset', 'path')}


def list_export_schemes() -> list[ExportScheme]:
    schemes = []
    seen = set()
    for path in config_path('exporters').glob('*.json'):
        raw = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict) or not isinstance(raw.get('dataset'), dict):
            raise ValueError(f'{path}: 缺少 dataset 配置')
        meta = raw.pop('scheme', {})
        if not isinstance(meta, dict) or not all(isinstance(meta.get(key, ''), str) for key in ('id', 'name', 'description')):
            raise ValueError(f'{path}: 无效的 scheme 配置')
        dataset = build_effective_profile(raw).dataset
        scheme_id = path_component(meta.get('id', path.stem))
        if scheme_id.casefold() in seen:
            raise ValueError(f'重复导出方案: {scheme_id}')
        seen.add(scheme_id.casefold())
        schemes.append(ExportScheme(scheme_id, meta.get('name', scheme_id), meta.get('description', ''),
                                    **{key: dataset[key] for key in ('format', 'format_version', 'episode_granularity',
                                       'instruction_level', 'on_invalid', 'video_codec')}, dataset=raw['dataset'], path=path))
    priority = {'lerobot_task': 0, 'lerobot_subtask': 1}
    return sorted(schemes, key=lambda scheme: (priority.get(scheme.id, 2), scheme.id))


def resolve_export_schemes(ids: Iterable[str]) -> list[ExportScheme]:
    registry = {scheme.id.casefold(): scheme for scheme in list_export_schemes()}
    requested = {}
    for scheme_id in ids:
        requested.setdefault(scheme_id.casefold(), scheme_id)
    try:
        return [registry[key] for key in requested]
    except KeyError as exc:
        raise ValueError(f'未知导出方案: {requested[exc.args[0]]}') from exc
