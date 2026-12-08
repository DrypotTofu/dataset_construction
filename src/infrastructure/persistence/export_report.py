"""Lossless compact export report storage; callers receive the original payload."""
from pathlib import Path

from infrastructure.persistence.atomic_io import atomic_write_json, read_json


def write_export_report(path: Path, report: dict):
    stored = dict(report)
    policies = report.get('policy_reports', [])
    if policies:
        common = {key: value for key, value in policies[0].items() if key != 'episode_id'
                  and all(key in policy and policy[key] == value for policy in policies)}
        stored['policy_defaults'] = common
        stored['policy_reports'] = [{key: value for key, value in policy.items() if key not in common}
                                    for policy in policies]
    acceptance = stored.get('episode_acceptance')
    if acceptance is not None and stored.get('episode_ids') == [
            entry['episode_id'] for entry in acceptance]:
        del stored['episode_ids']
    atomic_write_json(path, stored, compact=True)


def read_export_report(path: Path) -> dict:
    report = read_json(path) or {}
    defaults = report.pop('policy_defaults', {})
    if defaults:
        report['policy_reports'] = [{**defaults, **policy} for policy in report['policy_reports']]
    if 'episode_acceptance' in report and 'episode_ids' not in report:
        report['episode_ids'] = [entry['episode_id'] for entry in report['episode_acceptance']]
    return report
