"""Atomic, bounded workbench state. Compact checks are expanded only on read."""
from __future__ import annotations

from pathlib import Path

from application.export.workbench import DatasetWorkbench, now
from infrastructure.persistence.atomic_io import atomic_write_json, file_lock, read_json

_SECTIONS = ('alignment_review', 'cleaning', 'quality', 'human_reviews')


# LEGACY-COMPAT(remove-after-v2): standalone sections before the first consolidated write.
def _legacy_section(directory: Path, section: str):
    return read_json(directory / f'{section}.json')


def _pack_quality(quality: dict) -> dict:
    reports = []
    fields = []
    source = quality.get('source', {})
    for entry in quality['reports']:
        report = dict(entry)
        source = report.pop('source')
        checks = []
        for check in report['checks']:
            if check['status'] != 'pass':
                checks.append(check)
                continue
            keys = [key for key in check if key != 'status']
            if keys not in fields:
                fields.append(keys)
            checks.append([fields.index(keys), *(check[key] for key in keys)])
        reports.append({**report, 'checks': checks})
    return {**quality, 'source': source, 'pass_fields': fields, 'reports': reports}


def _expand_quality(quality: dict) -> dict:
    fields = quality['pass_fields']

    def expand(check):
        return ({'status': 'pass', **dict(zip(fields[check[0]], check[1:]))}
                if isinstance(check, list) else check)

    return {'key': quality['key'], 'reports': [
        {**report, 'source': quality['source'], 'checks': [expand(check) for check in report['checks']]}
        for report in quality['reports']]}


class WorkbenchState:
    def __init__(self, session: Path):
        self.path = session / 'annotations' / 'workbench' / 'state.json'

    def read(self, section: str):
        state = read_json(self.path)
        if state is None:
            return _legacy_section(self.path.parent, section)
        value = state.get(section)
        return _expand_quality(value) if section == 'quality' and value else value

    def _load_for_write(self):
        state = read_json(self.path)
        if state is not None:
            return state
        sections = {key: value for key in _SECTIONS
                    if (value := _legacy_section(self.path.parent, key)) is not None}
        if sections.get('quality'):
            sections['quality'] = _pack_quality(sections['quality'])
        return {'summary': {}, **sections, 'history': []}

    def write(self, section: str, data: dict, *, event: dict, reviewed: bool):
        with file_lock(self.path):
            state = self._load_for_write()
            if section in _SECTIONS:
                state[section] = _pack_quality(data) if section == 'quality' else data
            timestamp = now()
            state['history'] = [*state['history'][-9:], {'event': section, **event, 'at': timestamp}]
            review_key = (state.get('alignment_review') or {}).get('key')
            cleaning = state.get('cleaning') or {}
            ready = bool(reviewed and cleaning and cleaning.get('alignment_key') == review_key)
            quality = state.get('quality')
            reports = _expand_quality(quality)['reports'] if quality else []
            decorated = DatasetWorkbench.decorate_reports(reports, state.get('human_reviews', {}))
            stale = (section in ('annotation', 'vocabulary_migration', 'cleaning') or
                     (quality and quality['source'].get('alignment') != review_key) or
                     (state['summary'].get('quality_stale', False) and section != 'quality'))
            errors = []
            warnings = 0
            for report in reports:
                for check in report['checks']:
                    if check['status'] == 'fail':
                        errors.append({'episode_id': report['episode_id'], **{key: check.get(key)
                                      for key in ('code', 'stream', 'message', 'start_ns', 'end_ns')}})
                    warnings += check['status'] == 'warn'
            state['summary'] = {'alignment_reviewed': reviewed, 'cleaning_ready': ready,
                                'episodes_total': len(reports), 'episodes_exportable': sum(
                                    bool(report['export_eligibility']['method']) for report in decorated
                                ) if ready and not stale else 0,
                                'blocking_errors': errors, 'warnings_count': warnings,
                                'quality_stale': bool(stale and quality), 'updated_at': timestamp}
            atomic_write_json(self.path, state, compact=True)
