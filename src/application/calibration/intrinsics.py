"""Estimate and publish intrinsics for the selected streams."""
from pathlib import Path
from typing import Callable

from domain.streams import StreamSpec


def collect_intrinsics(session: Path, streams: dict[str, StreamSpec], ids: list[str],
                       board_size: tuple[int, int], square_mm: float, *,
                       estimate: Callable[[Path, tuple[int, int], float], dict],
                       save_camera: Callable[[str, dict], None]) -> dict[str, dict]:
    results = {}
    for stream_id in dict.fromkeys(ids):
        stream = streams[stream_id]
        try:
            result = estimate(session / stream.path, board_size, square_mm)
            if 'error' not in result:
                save_camera(stream_id, result)
        except (OSError, ValueError) as exc:
            result = {'error': str(exc)}
        results[stream_id] = result
    return results
