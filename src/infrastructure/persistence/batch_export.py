"""Assemble local workbenches, exporters and an atomic batch publication."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from application.export.batch import build_scheme, candidate, verified_inputs
from application.export.profiles import ExportProfile
from application.export.workbench import now
from application.jobs.execution import publish_job_output
from infrastructure.exporters import create_exporter, verify_roundtrip
from infrastructure.persistence.atomic_io import atomic_write_json, file_lock
from infrastructure.persistence.episode_artifacts import write_episode_directories
from infrastructure.persistence.session_detect import looks_like_session
from infrastructure.persistence.workbench import create_dataset_workbench


def batch_name():
    return datetime.now().strftime('batch_%Y%m%d_%H%M%S')


def scan_batch_candidates(sessions_root: Path):
    results = []
    for directory in sorted(Path(sessions_root).iterdir()):
        if (directory.name.startswith(('_', '.')) or not directory.is_dir()
                or not directory.resolve().is_relative_to(Path(sessions_root).resolve()) or not looks_like_session(directory)):
            continue
        try:
            entry = candidate(create_dataset_workbench(directory))
        except (ValueError, KeyError, OSError) as exc:
            entry = dict(name=directory.name, eligible=False, reason=str(exc), acceptance_methods=[], task_id=None,
                         task_instruction=None, n_samples=0, episode_count=0, subtask_count=0, fps=None,
                         source_key=None, episode_ids=[], alignment_revision=None, annotation_revision=None, warnings_count=0)
        results.append(entry)
    return results


def _write_scheme(directory, final, scheme, inputs, roots, sizes):
    directory.mkdir()
    episodes, skipped = [], []
    for work, parents in inputs:
        result = build_scheme(work, parents, scheme)
        episodes.extend(result.episodes)
        skipped.extend(result.skipped)
    entries = write_episode_directories(directory / 'episode_ir', episodes)
    for entry, episode in zip(entries, episodes):
        entry.update(session_id=episode.session_id, alignment_revision=episode.alignment_revision,
                     annotation_revision=episode.annotation_revision)
    atomic_write_json(directory / 'episode_ir' / 'manifest.json', dict(schema_version=1, episodes=entries, skipped=skipped), compact=True)
    frames = sum(ep.n_samples for ep in episodes)
    check = None
    if episodes:
        options = inputs[0][0].export_profile.to_dict()
        options.update({key: value for key, value in scheme.dataset.items() if key in ExportProfile.__dataclass_fields__})
        options.update(format=scheme.format, fps=episodes[0].spec.fps, image_sizes=sizes)
        exporter = create_exporter(ExportProfile.from_dict(options), session_frame_roots=roots)
        plan = exporter.plan(episodes)
        target = directory / scheme.format
        report = exporter.export(episodes, target)
        if report['episodes'] != len(episodes) or report.get('frames', frames) != frames:
            raise ValueError('导出 Episode 数或帧数不符')
        if scheme.format == 'lerobot':
            check = verify_roundtrip(target, expected_frames=frames, expected_tasks=plan.tasks, expected_features=plan.features,
                                     expected_episode_tasks=[(ep.n_samples, ep.instruction) for ep in episodes],
                                     sample_count=inputs[0][0].adjuster.profile.dataset['roundtrip_samples'])
            if not check['ok']:
                raise ValueError(f'LeRobot 回读失败: {check["problems"]}')
    summary = dict(id=scheme.id, status='skipped' if not episodes else 'verified' if check else 'written',
                   episodes=len(episodes), frames=frames, skipped_count=len(skipped), roundtrip_ok=check and check['ok'], out=str(final))
    atomic_write_json(directory / 'export_report.json', dict(summary=summary, skipped=skipped, roundtrip=check), compact=True)
    return summary


def run_batch_export(session_dirs, schemes, out_dir: Path, progress_cb=None, *, selection=None, profile=None):
    if not session_dirs or not schemes or (selection and len(session_dirs) != 1):
        raise ValueError('请选择有效会话和导出方案')
    target = Path(out_dir).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    progress = progress_cb or (lambda stage, percent: None)
    with file_lock(target, timeout_s=1):
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise FileExistsError(f'导出目录非空: {target}')
        progress('核对会话验收和帧指纹', 5)
        inputs, roots, sizes = verified_inputs((create_dataset_workbench(path, profile) for path in session_dirs), selection)
        with TemporaryDirectory(prefix='.batch-', dir=target.parent) as temp:
            stage = Path(temp) / 'batch'
            stage.mkdir()
            summaries = []
            for index, scheme in enumerate(schemes):
                progress(f'构建、导出和校验 {scheme.id}', 15 + 80 * index // len(schemes))
                summaries.append(_write_scheme(stage / scheme.id, target / scheme.id, scheme, inputs, roots, sizes))
            report = dict(summary=dict(exported_at=now(), session_count=len(inputs), schemes=summaries, out=str(target)),
                          sessions=list(roots))
            atomic_write_json(stage / 'batch_report.json', report, compact=True)
            progress('提交导出目录', 98)
            with publish_job_output():
                if target.exists():
                    target.rmdir()
                stage.rename(target)
    progress('导出完成', 100)
    return report
