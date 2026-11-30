"""Canonical mapping from stream IDs to wide alignment-table columns."""
from __future__ import annotations


def stream_column_key(stream_id: str) -> str:
    """Return the stable, filesystem-independent column prefix for a stream.

    This mapping is intentionally lossy for compatibility with existing grids;
    producers must reject collisions between different stream IDs.
    """
    return stream_id.replace('.', '_').replace('-', '_').replace(':', '_')


def stream_column(stream_id: str, suffix: str) -> str:
    """Return one wide alignment-table column for ``stream_id``."""
    return f'{stream_column_key(stream_id)}.{suffix}'
