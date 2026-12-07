"""Export planning, execution, and reporting commands."""
from __future__ import annotations

import json
from pathlib import Path
from domain.paths import path_component
from infrastructure.config.exporters import resolve_export_schemes
from infrastructure.config.web_settings import WebSettings
from infrastructure.persistence.batch_export import batch_name, run_batch_export, scan_batch_candidates
from infrastructure.process.job_execution import run_operation
from infrastructure.version import detect_code_version
from application.episode.builder import EpisodeBuildError
from infrastructure.persistence.export_report import write_export_report
from application.jobs.execution import report_job_progress, report_job_result
from infrastructure.persistence.input_snapshot import input_snapshot
from application.export.workbench import WorkbenchConflict
from infrastructure.persistence.workbench import create_dataset_workbench
from interfaces.cli.artifacts import _artifact_output
from infrastructure.persistence.episode_artifacts import write_episodes
from interfaces.cli.session import _profile, _session


def _acceptance_records(episodes) -> list[dict]:
    records = []
    for episode in episodes:
        acceptance = episode.metadata['episode_acceptance']
        method = acceptance['acceptance_method']
        decision = acceptance['human_review'] if method == 'human_review' else acceptance
        records.append({'episode_id': episode.episode_id, 'method': method,
                        'reviewer': decision.get('reviewer'), 'reviewed_at': decision.get('reviewed_at')})
    return records


def cmd_generate(args) -> int:
    from application.episode.builder import BuildResult

    if getattr(args, 'scheme', None):
        session = _session(args)
        out = Path(args.out) if args.out else Path(WebSettings.load().effective_export_root()) / session.name / batch_name()
        report = run_batch_export([session], resolve_export_schemes(args.scheme), out, report_job_progress,
                                  selection=(args.source_key, args.episode), profile=_profile(args))
        report_job_result({'out': report['summary']['out']})
        print(json.dumps(report['summary'], ensure_ascii=False))
        return 0

    snapshot = input_snapshot(_session(args))
    workbench = create_dataset_workbench(_session(args), _profile(args))
    report_job_progress('核对来源与验收', 10)
    print('Checking source versions and Episode acceptance')
    episodes = workbench.selected(args.source_key, args.episode, verify=True)
    acceptances = _acceptance_records(episodes)
    frame_digests = [episode.metadata['episode_acceptance']['frame_sha256'] for episode in episodes]
    adjuster, spec, doc = workbench.adjuster, workbench.spec, workbench.document
    exporter = workbench.exporter(episodes)
    plan = exporter.plan(episodes)
    if [item['episode_id'] for item in plan.episodes] != args.episode:
        raise WorkbenchConflict('export policy would change the approved Episode selection')

    def check_publication():
        fresh = create_dataset_workbench(workbench.session, _profile(args))
        checked = fresh.selected(args.source_key, args.episode, verify=True)
        if (_acceptance_records(checked) != acceptances or
                [ep.metadata['episode_acceptance']['frame_sha256'] for ep in checked] != frame_digests):
            raise WorkbenchConflict('Episode acceptance changed during dataset generation')

    with _artifact_output(args, adjuster, doc, snapshot, 'dataset_export',
                          check_publication=check_publication,
                          parameters={'episode_acceptance': acceptances, 'frame_digests': frame_digests}) as (out, stage):
        if stage is None:
            print(json.dumps({'out': str(out), 'reused': True}))
            return 0
        print('Building and validating Episode IR')
        report_job_progress('构建并验证 Episode', 30)
        stage.mkdir()
        write_episodes(stage / 'episode_ir', adjuster, spec, BuildResult(episodes=episodes),
                        doc, workbench.revision, compact_names=True)
        format_name = exporter.profile.format
        export_dir = stage / format_name
        print(f'Writing {format_name} dataset')
        report_job_progress(f'写入 {format_name} 数据', 50)
        report = exporter.export(episodes, export_dir)
        if report['episodes'] != len(episodes):
            raise EpisodeBuildError('exported Episode count does not match approval')
        roundtrip = None
        if format_name == 'lerobot':
            from infrastructure.exporters.lerobot_v3 import verify_roundtrip

            expected = sum(episode.n_samples for episode in episodes)
            if report['frames'] != expected:
                raise EpisodeBuildError('exported frame count does not match approval')
            print('Reading sampled frames through the official LeRobot loader')
            report_job_progress('LeRobot 官方回读', 80)
            try:
                roundtrip = verify_roundtrip(
                    export_dir, expected_frames=expected, expected_tasks=plan.tasks,
                    expected_features=plan.features,
                    sample_count=workbench.export_plan()['roundtrip_samples'],
                    expected_episode_tasks=[(ep.n_samples, ep.instruction) for ep in episodes])
            except Exception as exc:
                raise EpisodeBuildError(f'LeRobot roundtrip failed: {exc}') from exc
            if not roundtrip['ok']:
                raise EpisodeBuildError(f'LeRobot roundtrip failed: {roundtrip["problems"]}')
        report.update(out=str(out / format_name),
                      status='verified' if roundtrip is not None else 'written',
                      source=workbench.source, source_key=args.source_key,
                      episode_ids=args.episode, episode_acceptance=acceptances,
                      profile=exporter.profile.to_dict())
        if roundtrip is not None:
            report['roundtrip'] = roundtrip
        if report.get('file'):
            report['file'] = str(out / format_name / Path(report['file']).name)
        write_export_report(stage / 'export_report.json', report)
        report_job_progress('提交导出版本', 95)
    report_job_progress('生成完成', 100)
    print(json.dumps(report, ensure_ascii=False))
    return 0


def cmd_batch_export(args) -> int:
    settings = WebSettings.load()
    root = Path(args.root or settings.sessions_root).resolve()
    names = args.session or [item['name'] for item in scan_batch_candidates(root) if item['eligible']]
    sessions = []
    for name in names:
        directory = Path(name) if Path(name).is_absolute() else root / path_component(name)
        if not directory.is_dir():
            raise ValueError(f'会话不存在: {directory}')
        sessions.append(directory.resolve())
    if not sessions:
        raise ValueError('没有已验收的会话')
    schemes = resolve_export_schemes(args.scheme or ['lerobot_task'])
    out = Path(args.out or settings.export_root or root / '_exports')
    if args.batch_name is not None or not args.out:
        out /= path_component(args.batch_name if args.batch_name is not None else batch_name())

    def execute():
        report = run_batch_export(sessions, schemes, out, report_job_progress)
        report_job_result({'out': report['summary']['out']})
        print(json.dumps(report['summary'], ensure_ascii=False))
        return 0

    return run_operation(sessions[0], 'dataset-batch-export', dict(sessions=list(map(str, sessions)), out=str(out)),
                         key=None, config_hash='', code_version=detect_code_version(), operation=execute)


def cmd_quality(args) -> int:
    print('Checking Episode continuity, signals and camera files')
    report_job_progress('检查连续性、机器人信号与视频', 10)
    reports = create_dataset_workbench(_session(args), _profile(args)).reports(refresh=True)
    report_job_progress('检查完成', 100)
    print(json.dumps({'episodes': len(reports), 'checks': sum(len(r['checks']) for r in reports)}))
    return 0
