"""Export planning, execution, and reporting commands."""
from __future__ import annotations

import json
from pathlib import Path
from application.export.profiles import ExportProfile
from infrastructure.exporters import create_exporter
from infrastructure.exporters.open_h import OpenHExporter
from application.export.validation import InvalidDataError
from application.episode.builder import EpisodeBuildError
from infrastructure.persistence.atomic_io import atomic_write_json
from application.jobs.execution import report_job_progress
from infrastructure.persistence.input_snapshot import input_snapshot
from application.export.workbench import DatasetWorkbench, WorkbenchConflict
from infrastructure.persistence.workbench import create_dataset_workbench
from interfaces.cli.artifacts import _artifact_output
from interfaces.cli.episode import _build_episodes
from infrastructure.persistence.episode_artifacts import write_episodes
from interfaces.cli.session import _profile, _session


def cmd_export(args) -> int:
    snapshot = input_snapshot(_session(args))
    adjuster, spec, result, doc, revision = _build_episodes(args)
    if not result.episodes or not any(episode.samples for episode in result.episodes):
        raise ValueError('No exportable episodes were built')
    dataset_section = dict(adjuster.profile.dataset)
    if args.format:
        dataset_section['format'] = args.format
    dataset_section['episode_granularity'] = spec.episode_granularity
    dataset_section['instruction_level'] = spec.instruction_level
    dataset_section['on_invalid'] = spec.on_invalid
    dataset_section['fps'] = spec.fps
    image_sizes = {}
    for camera in adjuster.manifest.image_streams:
        width = (camera.metadata or {}).get('width')
        height = (camera.metadata or {}).get('height')
        if width and height:
            image_sizes[camera.stream_id] = (int(height), int(width))
        elif dataset_section['format'] == 'lerobot':
            from PIL import Image
            first = next((sample.frames[camera.stream_id]
                          for episode in result.episodes for sample in episode.samples
                          if camera.stream_id in sample.frames), None)
            if first is None:
                raise ValueError(f'No exportable frames for {camera.stream_id}')
            root = (adjuster.session_dir / camera.path).resolve()
            path = (root / first.filename).resolve()
            if not path.is_relative_to(root):
                raise InvalidDataError(f'frame reference outside configured root: {first.filename}')
            with Image.open(path) as image:
                image_sizes[camera.stream_id] = (image.height, image.width)
    dataset_section['image_sizes'] = image_sizes
    allowed = set(ExportProfile.__dataclass_fields__)  # type: ignore[attr-defined]
    profile = ExportProfile.from_dict(
        {k: v for k, v in dataset_section.items() if k in allowed})
    frame_roots = {s.stream_id: adjuster.session_dir / s.path
                   for s in adjuster.manifest.image_streams}
    exporter = (OpenHExporter(profile, frame_roots=frame_roots)
                if profile.format == 'open_h'
                else create_exporter(profile, frame_roots=frame_roots))
    if args.action == 'plan' or args.dry_run:
        plan = exporter.plan(result.episodes)
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        return 0
    with _artifact_output(args, adjuster, doc, snapshot, 'dataset_export') as (out, stage):
        if stage is None:
            print(json.dumps({'out': str(out), 'reused': True}))
            return 0
        report = exporter.export(result.episodes, stage)
    report['out'] = str(out)
    if report.get('file'):
        report['file'] = str(out / Path(report['file']).name)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_generate(args) -> int:
    from application.episode.builder import BuildResult

    snapshot = input_snapshot(_session(args))
    workbench = create_dataset_workbench(_session(args), _profile(args))
    report_job_progress('核对来源与验收', 10)
    print('Checking source versions and Episode acceptance')
    episodes = workbench.selected(args.source_key, args.episode, verify=True)
    adjuster, spec, doc = workbench.adjuster, workbench.spec, workbench.document
    exporter = workbench.exporter(episodes)
    plan = exporter.plan(episodes)
    if [item['episode_id'] for item in plan.episodes] != args.episode:
        raise WorkbenchConflict('export policy would change the approved Episode selection')

    def check_publication():
        fresh = create_dataset_workbench(workbench.session, _profile(args))
        fresh.selected(args.source_key, args.episode, verify=True)

    with _artifact_output(args, adjuster, doc, snapshot, 'dataset_export',
                          check_publication=check_publication) as (out, stage):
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
                      episode_ids=args.episode, profile=exporter.profile.to_dict())
        if roundtrip is not None:
            report['roundtrip'] = roundtrip
        if report.get('file'):
            report['file'] = str(out / format_name / Path(report['file']).name)
        atomic_write_json(stage / 'export_report.json', report)
        report_job_progress('提交导出版本', 95)
    report_job_progress('生成完成', 100)
    print(json.dumps(report, ensure_ascii=False))
    return 0


def cmd_quality(args) -> int:
    print('Checking Episode continuity, signals and camera files')
    report_job_progress('检查连续性、机器人信号与视频', 10)
    reports = create_dataset_workbench(_session(args), _profile(args)).reports(refresh=True)
    report_job_progress('检查完成', 100)
    print(json.dumps({'episodes': len(reports), 'checks': sum(len(r['checks']) for r in reports)}))
    return 0
