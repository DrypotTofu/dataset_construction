"""Export-time data-quality policy (execution plan P4-06).

The legacy exporter silently replaced NaN with 0.  That turns a broken state
into a plausible training target, so the new path refuses by default:

* ``reject``          -> raise :class:`InvalidDataError` naming fields/samples;
* ``quarantine``      -> drop affected samples (and report them);
* ``keep_with_mask``  -> keep samples but set ``valid=False`` / mask feature.

No code path calls ``nan_to_num``.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from domain.constants import ARMS
from domain.episode_ir import EpisodeIR, SampleIR


class InvalidDataError(ValueError):
    """Episode contains non-finite state/action values."""


@dataclass
class InvalidSample:
    index: int
    fields: list[str]

    def to_dict(self) -> dict:
        return {'index': self.index, 'fields': self.fields}


def scan_invalid(ir: EpisodeIR) -> list[InvalidSample]:
    """Find samples whose state/action/chunk contain NaN or Inf."""
    found: list[InvalidSample] = []
    state_names = list(ir.state_spec.names) if ir.state_spec else []
    action_names = list(ir.action_spec.names) if ir.action_spec else []
    for sample in ir.samples:
        fields = list(sample.quality_flags or ('valid=false',)) if not sample.valid else []
        state = np.asarray(sample.state, dtype=np.float64)
        bad = ~np.isfinite(state) | (np.abs(state) > np.finfo(np.float32).max)
        fields.extend(state_names[i] if i < len(state_names) else f'state[{i}]'
                      for i in np.nonzero(bad)[0][:8])
        action = np.asarray(sample.action, dtype=np.float64)
        bad = ~np.isfinite(action) | (np.abs(action) > np.finfo(np.float32).max)
        fields.extend(action_names[i] if i < len(action_names) else f'action[{i}]'
                      for i in np.nonzero(bad)[0][:8])
        for step_index, step in enumerate(sample.chunk):
            arr = np.asarray(step, dtype=np.float64)
            bad = ~np.isfinite(arr) | (np.abs(arr) > np.finfo(np.float32).max)
            fields.extend(f'action_chunk[{step_index}].{action_names[i]}'
                          if i < len(action_names) else f'action_chunk[{step_index}][{i}]'
                          for i in np.nonzero(bad)[0][:8])
        if fields:
            found.append(InvalidSample(index=sample.index,
                                       fields=sorted(set(fields))))
    return found


def apply_invalid_policy(ir: EpisodeIR, policy: str | None = None
                         ) -> tuple[EpisodeIR, dict]:
    """Apply ``ir.spec.on_invalid``; returns the exportable IR and a report."""
    policy = policy or ir.spec.on_invalid
    invalid = scan_invalid(ir)
    report = {'policy': policy, 'invalid_samples': [s.to_dict() for s in invalid],
              'dropped_samples': 0}
    if not invalid:
        return ir, report
    if policy == 'reject':
        detail = '; '.join(f'#{s.index}: {", ".join(s.fields)}'
                           for s in invalid[:10])
        raise InvalidDataError(
            f'{ir.episode_id}: {len(invalid)} invalid sample(s) '
            f'(on_invalid=reject): {detail}')
    if policy == 'quarantine':
        bad = {s.index for s in invalid}
        valid = [s for s in ir.samples if s.index not in bad]
        kept = [replace(s, index=i) for i, s in enumerate(valid)]
        if not kept:
            raise InvalidDataError(
                f'{ir.episode_id}: every sample was quarantined')
        report['dropped_samples'] = len(ir.samples) - len(kept)
        return replace(ir, samples=kept), report
    if policy == 'keep_with_mask':
        bad = {s.index for s in invalid}
        samples: list[SampleIR] = [
            replace(s, valid=(s.valid and s.index not in bad))
            for s in ir.samples]
        report['kept_with_mask'] = len(bad)
        return replace(ir, samples=samples), report
    raise ValueError(f'unknown on_invalid policy {policy!r}')


def validate_export_shapes(ir: EpisodeIR) -> None:
    """Check the exact arrays that will be written by the exporter."""
    if (not ir.samples or ir.state_spec is None or ir.action_spec is None
            or ir.state_spec.dtype != 'float32' or ir.action_spec.dtype != 'float32'):
        raise InvalidDataError(f'{ir.episode_id}: expected samples and float32 signal specs')
    state_dim = len(ir.state_spec.names)
    action_dim = len(ir.action_spec.names)
    if not state_dim or not action_dim:
        raise InvalidDataError(f'{ir.episode_id}: empty signal spec')
    for sample in ir.samples:
        for key, values, shape in (
            ('state', sample.state, (state_dim,)),
            ('action', sample.action, (action_dim,)),
            ('action_chunk', sample.chunk, (ir.spec.chunk_steps, action_dim)),
            ('active_mask', sample.active_mask, (len(ARMS),)),
        ):
            try:
                arr = np.asarray(values)
            except (TypeError, ValueError) as exc:
                raise InvalidDataError(f'{ir.episode_id} sample {sample.index}: malformed {key}') from exc
            kinds = 'b' if key == 'active_mask' else 'fiu'
            if arr.shape != shape or arr.dtype.kind not in kinds:
                raise InvalidDataError(
                    f'{ir.episode_id} sample {sample.index}: {key} expected {shape} '
                    f'and dtype kind {kinds}, got {arr.shape} {arr.dtype}')
        if not isinstance(sample.valid, (bool, np.bool_)):
            raise InvalidDataError(f'{ir.episode_id} sample {sample.index}: valid must be boolean')


def validate_export_plan(plan: dict) -> list[str]:
    problems: list[str] = []
    episodes = plan.get('episodes') or []
    if not episodes:
        problems.append('plan has no episodes')
    for ep in episodes:
        if not ep.get('instruction'):
            problems.append(f'{ep.get("episode_id")}: empty instruction')
        if not ep.get('n_samples'):
            problems.append(f'{ep.get("episode_id")}: no samples')
    tasks = plan.get('tasks') or []
    if episodes and not tasks:
        problems.append('plan has no task strings')
    return problems
