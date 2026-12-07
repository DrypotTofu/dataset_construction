"""Camera matching and frame reuse checks on a reference grid."""
from __future__ import annotations

from itertools import pairwise
from typing import Any, Iterable, Iterator

from domain.alignment.columns import stream_column_key
from domain.constants import CAMERA_MATCH_GAP_NS
from domain.quality import Flags


def _flag(value: Any) -> bool:
    return str(value).strip().lower() in ('true', '1', 'yes')


def update_camera_matches(rows: list[dict], stream_ids: Iterable[str]) -> list[dict]:
    """Re-evaluate saved frame matches without changing frame IDs or row times."""
    prefixes = [stream_column_key(stream_id) for stream_id in stream_ids]
    for row in rows:
        if 'pose_valid' not in row or not prefixes:
            continue
        timestamp = int(row['timeline_timestamp_ns'])
        pose_valid = _flag(row['pose_valid'])
        flags = str(row.get('quality_flags') or '').split(';')
        flags = [name for name in flags if name and name not in
                 (Flags.CAMERA_OUT_OF_RANGE, Flags.UNPAIRED_CAMERA_FRAME)
                 and (name != Flags.MATCH_GAP_EXCEEDED or not pose_valid)]
        outside = over_limit = unpaired = False
        for prefix in prefixes:
            pair_missing = _flag(row.get(f'{prefix}.pair_missing'))
            in_range = _flag(row.get(f'{prefix}.in_range'))
            aligned = row.get(f'{prefix}.pair_reference_timestamp_ns')
            matches = (not pair_missing and aligned not in (None, '')
                       and abs(int(aligned) - timestamp) <= CAMERA_MATCH_GAP_NS)
            row[f'{prefix}.gap_ok'] = matches
            outside |= not in_range and not pair_missing
            over_limit |= in_range and not matches and not pair_missing
            unpaired |= pair_missing
        if outside:
            flags.append(Flags.CAMERA_OUT_OF_RANGE)
        if over_limit and Flags.MATCH_GAP_EXCEEDED not in flags:
            flags.append(Flags.MATCH_GAP_EXCEEDED)
        if unpaired:
            flags.append(Flags.UNPAIRED_CAMERA_FRAME)
        row['all_cameras_valid'] = not (outside or over_limit or unpaired)
        row['valid'] = pose_valid and row['all_cameras_valid']
        row['quality_flags'] = ';'.join(flags)
    return rows


def reused_frame_count(rows: list[dict], stream_ids: Iterable[str]) -> int:
    """Count rows that reuse any camera's previous frame within the interval."""
    return sum(1 for _ in reused_frame_rows(rows, stream_ids))


def reused_frame_rows(rows: list[dict], stream_ids: Iterable[str]) -> Iterator[dict]:
    """Yield rows that reuse any camera's previous frame within the interval."""
    fields = [stream_column_key(stream_id) + '.source_sample_id' for stream_id in stream_ids]
    for previous, current in pairwise(rows):
        if any(current.get(field) not in (None, '') and current[field] == previous.get(field)
               for field in fields):
            yield current
