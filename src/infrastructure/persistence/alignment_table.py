"""Read/write helpers for alignment tables (legacy CSV and revision CSV)."""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Iterable

from infrastructure.persistence import session_layout as sl
from domain.timeline import parse_ns
from infrastructure.persistence.atomic_io import atomic_text_writer

TIMESTAMP_COLUMNS = ('timeline_timestamp_ns', 'anchor_timestamp_ns_plc',
                     'anchor_timestamp_ns_auto', 'anchor_timestamp_ns_pc')


class AlignmentTableError(ValueError):
    """The alignment table is missing or unusable."""


def read_rows(path: str | Path) -> list[dict[str, str]]:
    p = Path(path)
    if not p.is_file():
        raise AlignmentTableError(f'alignment table not found: {p}')
    with open(p, encoding='utf-8-sig', newline='') as fh:
        return list(csv.DictReader(fh))


def write_rows(path: str | Path, rows: Iterable[dict[str, Any]],
               *, fieldnames: list[str] | None = None) -> Path:
    p = Path(path)
    rows = list(rows)
    if not rows:
        raise AlignmentTableError('refusing to write an empty alignment table')
    if fieldnames is None:
        fieldnames = list(dict.fromkeys(key for row in rows for key in row))
    with atomic_text_writer(p) as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    return p


def row_timestamp_ns(row: dict[str, Any]) -> int:
    """Reference timestamp of one alignment row (integer ns)."""
    for column in TIMESTAMP_COLUMNS:
        value = row.get(column)
        if value in (None, '', 'nan'):
            continue
        try:
            return parse_ns(value)
        except (TypeError, ValueError):
            continue
    raise AlignmentTableError(
        f'row has no timestamp column from {TIMESTAMP_COLUMNS}')


def row_timestamps(rows: Iterable[dict[str, Any]]) -> list[int]:
    out = [row_timestamp_ns(r) for r in rows]
    if any(b < a for a, b in zip(out, out[1:])):
        raise AlignmentTableError('alignment rows are not ordered by timestamp')
    return out


def session_alignment_rows(session_dir: str | Path) -> list[dict[str, str]]:
    return read_rows(sl.alignment_path(Path(session_dir)))


def session_row_timestamps(session_dir: str | Path) -> list[int]:
    """Row -> reference timestamp mapping for v1 annotation migration."""
    rows = session_alignment_rows(session_dir)
    if not rows:
        raise AlignmentTableError('alignment table has no rows')
    return row_timestamps(rows)
