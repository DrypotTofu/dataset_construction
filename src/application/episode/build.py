"""Build Episodes from an aligned and annotated session."""
from __future__ import annotations

from application.episode.builder import EpisodeBuildError, EpisodeBuilder
from domain.episode import EpisodeSpec


class MissingAnnotations(EpisodeBuildError):
    """The session has no annotations to build from."""


def build_episodes(adjuster, repository, *, alignment_revision=None, granularity=None,
                   instruction_level=None, fps=None, on_invalid=None, chunk_steps=None,
                   allow_unapproved=False):
    """Build legacy annotation Episodes against the active alignment revision."""
    doc, _ = repository.read_or_migrate(write=False)
    if doc is None:
        raise MissingAnnotations('no annotations: run `annotate migrate --write` first')
    if doc.vocabulary_lock:
        raise EpisodeBuildError('this session uses Episode acceptance; use dataset generate')
    revision = alignment_revision
    if revision is None:
        revision = adjuster.current_revision()
    if revision != adjuster.current_revision():
        raise EpisodeBuildError('activate the selected alignment revision before building')
    if revision > 0:
        adjuster.store.require_usable(revision)
    validation = repository.validate(doc, require_task=True)
    if not validation.ok:
        raise EpisodeBuildError('; '.join(validation.problems))
    rows = (adjuster.store.read_grid(revision) if revision > 0
            else adjuster.auto_result().rows)
    grid_fps = adjuster._grid_fps()
    if grid_fps is not None and fps is not None and fps != grid_fps:
        raise EpisodeBuildError(f'SDK alignment uses {grid_fps:g} Hz. Rebuild the alignment to change its rate.')
    spec = EpisodeSpec(
        episode_granularity=granularity or adjuster.profile.dataset['episode_granularity'],
        instruction_level=instruction_level or adjuster.profile.dataset['instruction_level'],
        fps=fps if fps is not None else (grid_fps or round(1_000_000_000 / adjuster._grid_step_ns())),
        on_invalid=on_invalid or adjuster.profile.dataset['on_invalid'],
        chunk_steps=(chunk_steps if chunk_steps is not None
                     else adjuster.profile.dataset['chunk_steps']),
        camera_streams=tuple(s.stream_id
                             for s in adjuster.manifest.image_streams))
    builder = EpisodeBuilder(spec, config_hash=adjuster.config_hash,
                             code_version=adjuster.code_version,
                             required_robot_signals=adjuster.required_robot_signals)
    result = builder.build(rows, session_id=adjuster.manifest.session_id,
                           document=doc, alignment_revision=max(revision, 0),
                           reference_timeline_id='robot-reference-v1',
                           allow_unapproved=allow_unapproved)
    return spec, result, doc, revision
