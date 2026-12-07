"""Build derived Episodes only within a verified parent acceptance interval."""
from dataclasses import replace

from application.episode.builder import BuildResult, EpisodeBuilder


def verified_inputs(workbenches, selection):
    inputs = []
    roots = {}
    signature = None
    for work in workbenches:
        if selection is None:
            quality = work.files.state.read('quality') or {}
            reports = work.decorate_reports(quality.get('reports', []), work.files.state.read('human_reviews') or {})
            key = quality.get('key')
            ids = [row['episode_id'] for row in reports if row['export_eligibility']['method']]
        else:
            key, ids = selection
        work, parents = work.verified_selection(key, ids)
        session_id = parents[0].session_id
        if session_id in roots:
            raise ValueError(f'重复会话标识: {session_id}')
        roots[session_id] = {camera.id: work.session / camera.path for camera in work.cameras}
        sizes = work.exporter(parents).profile.image_sizes
        for parent in parents:
            current = dict(fps=parent.spec.fps, cameras=set(roots[session_id]), image_sizes=sizes,
                           state=parent.state_spec, action=parent.action_spec)
            if signature is not None:
                for field in current:
                    if current[field] != signature[field]:
                        raise ValueError(f'会话 {session_id} 的 {field} 与其他会话不兼容')
            signature = current
        inputs.append((work, parents))
    return inputs, roots, signature['image_sizes']


def candidate(work):
    reports = work.reports()
    ready = [item for item in reports if item['export_eligibility']['method']]
    document = work.document
    task = document.task if document else None
    return dict(name=work.session.name, eligible=bool(ready),
                reason='' if ready else ', '.join(dict.fromkeys(
                    item['export_eligibility']['blocker'] for item in reports)) or '尚未验收',
                acceptance_methods=list(dict.fromkeys(item['export_eligibility']['method'] for item in ready)),
                task_id=task.task_id if task else None, task_instruction=task.instruction if task else None,
                n_samples=sum(item['n_samples'] for item in ready), episode_count=len(ready),
                subtask_count=len(document.segments) if document else 0, fps=work.spec.fps,
                source_key=ready[0]['source_key'] if ready else None,
                episode_ids=[item['episode_id'] for item in ready], alignment_revision=work.revision,
                annotation_revision=document.revision if document else None,
                warnings_count=sum(check['status'] == 'warn' for item in reports for check in item['checks']))


def build_scheme(work, parents, scheme):
    session_id = parents[0].session_id
    document = work.document
    if scheme.episode_granularity == 'subtask' and not document.segments:
        return BuildResult(skipped=[dict(session_id=session_id, subtask_id=None, interval=None, reason='未标注子任务')])
    spec = replace(work.spec, chunk_steps=1, episode_granularity=scheme.episode_granularity,
                   instruction_level=scheme.instruction_level, on_invalid=scheme.on_invalid,
                   min_duration_ns=round(scheme.dataset.get('min_duration_s', work.spec.min_duration_ns / 1e9) * 1e9),
                   preserve_source_timestamps=scheme.dataset.get('preserve_source_timestamps', work.spec.preserve_source_timestamps))
    builder = EpisodeBuilder(spec, config_hash=work.adjuster.config_hash, code_version=work.adjuster.code_version,
                             required_robot_signals=work.adjuster.required_robot_signals,
                             robot_stream_id=work.adjuster.profile.alignment['reference_stream'])
    result = builder.build(work.rows, session_id=session_id, document=document, alignment_revision=work.revision,
                           grid_step_ns=work.grid_step_ns, allow_unapproved=True, allow_empty=True)
    derived = BuildResult(skipped=[dict(item, session_id=session_id) for item in result.skipped])
    for episode in result.episodes:
        parent = next((item for item in parents if item.start_ns <= episode.start_ns and episode.end_ns <= item.end_ns), None)
        if parent is None:
            derived.skipped.append(dict(session_id=session_id, subtask_id=episode.subtask_id,
                                        interval=dict(start_ns=episode.start_ns, end_ns=episode.end_ns), reason='不在已验收区间内'))
            continue
        acceptance = parent.metadata['episode_acceptance']
        method = acceptance['acceptance_method']
        decision = acceptance['human_review'] if method == 'human_review' else acceptance
        episode.metadata['episode_acceptance'] = dict(status='passed', episode_id=episode.episode_id,
            source_key=work.source_key, acceptance_method=method, reviewer=decision.get('reviewer'),
            reviewed_at=decision.get('reviewed_at'), source_episode_ids=[parent.episode_id],
            source_frame_sha256=acceptance['frame_sha256'])
        derived.episodes.append(episode)
    return derived
