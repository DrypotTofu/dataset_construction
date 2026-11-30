"""Non-destructive two-stage alignment check on a real four-camera session."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from application.alignment.adjuster import AlignmentAdjuster

from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.alignment_inputs import build_alignment


def build(adjuster: AlignmentAdjuster, offsets: dict[str, int]):
    return build_alignment(
        adjuster.session_dir,
        adjuster.manifest,
        anchor_stream_id=adjuster.anchor_stream_id,
        other_stream_ids=adjuster._image_stream_ids(),
        offsets_ns=offsets,
        max_match_gap_ns=adjuster.max_match_gap_ns,
        target_fps=adjuster._grid_fps(),
        joint_match=adjuster.joint_match,
        required_robot_signals=adjuster.required_robot_signals,
    )


def summary(result) -> dict:
    return {
        'rows': len(result.rows),
        'coverage': result.stats['coverage'],
        'camera_to_anchor_p95_ms': {
            stream: values['p95']
            for stream, values in result.stats['camera_to_anchor_error_ms'].items()
        },
        'camera_to_anchor_median_ms': {
            stream: values['median']
            for stream, values in result.stats['camera_to_anchor_error_ms'].items()
        },
        'robot_match_p95_ms': {
            stream: values['p95']
            for stream, values in result.stats['camera_error_ms'].items()
        },
    }


def main() -> int:
    session = Path(sys.argv[1])
    adjuster = create_alignment_adjuster(session)
    automatic = build(adjuster, {})

    # Median signed wrist-minus-endoscope offsets measured on this session.
    camera_offsets = {
        'wrist.arm_1': -14_771_220,
        'wrist.arm_3': -14_713_140,
    }
    stage_one = build(adjuster, camera_offsets)

    common_ns = 20_000_000
    final_offsets = {
        stream.id: common_ns + camera_offsets.get(stream.id, 0)
        for stream in adjuster.manifest.image_streams
    }
    stage_two = build(adjuster, final_offsets)
    anchor_changes = sum(
        before['anchor_sample_id'] != after['anchor_sample_id']
        for before, after in zip(stage_one.rows, stage_two.rows)
    )
    assert anchor_changes > 0, 'stage two did not reselect endoscope frames'
    assert all(
        final_offsets[stream.id] - common_ns == camera_offsets.get(stream.id, 0)
        for stream in adjuster.manifest.image_streams
    )
    print(json.dumps({
        'session': str(session),
        'automatic': summary(automatic),
        'stage_one': summary(stage_one),
        'stage_two_common_offset_ms': common_ns / 1e6,
        'stage_two': summary(stage_two),
        'stage_two_anchor_frames_reselected': anchor_changes,
        'final_offsets_ns': final_offsets,
        'writes': False,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
