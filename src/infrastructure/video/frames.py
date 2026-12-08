"""JPEG preview frame service (T15 v0).

Serves alignment-row frames as downscaled JPEGs for the web frontend
(canvas frame-index rendering + whole-session preload). Encoded JPEGs are
written through to a per-session DISK cache (data/cache/web_preview), so a session
is encoded exactly once: every later request (playback, seek, preload) is a
fast disk read of a small JPEG instead of a full PNG decode.

Whole-session preload: ``PreloadRegistry.start`` encodes every row of all
cameras in the background (one 10-minute segment at a time for long
sessions), with progress consumed by the web player's progress bar.

Performance (measured 2026-08-28 on a 720p/480p session):
  serial cold encode ~17 ms/row (arm2) / ~5 ms/row (wrists); with the
  4-worker thread pool the batch endpoint sustains ~190 / ~600 rows/s,
  well above the 30 rows/s playback rate, so the client's lookahead
  preloader can keep the whole preview window warm.
"""
from __future__ import annotations

import logging
import shutil
import struct
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import lru_cache
from itertools import islice
from math import ceil
from pathlib import Path

from infrastructure import runtime_paths

import cv2

from domain.paths import path_component
from infrastructure.persistence.session_index import FrameGrid, SessionIndex

logger = logging.getLogger(__name__)

JPEG_QUALITY = 82
_JPEG_START = b'\xff\xd8'
_JPEG_END = b'\xff\xd9'
DEFAULT_MAX_WIDTH = 960
_BATCH_WORKERS = 4
PRELOAD_WORKERS = 8          # shared across sessions; playback has its own pool
PRELOAD_SEGMENT = 18000          # one preload segment = 10 minutes @ 30 Hz
# Every player stream uses the same 1280x720 canvas and request width. Cache
# keys include this width, so existing smaller previews remain isolated.
PREVIEW_MAX_W = 1280


class FrameService:
    """Frame server bound to one SessionIndex (which owns the active root)."""

    def __init__(self, index: SessionIndex):
        self.index = index

    def cache_dir(self, root: Path) -> Path:
        return runtime_paths.preview_cache_dir(root)

    def _source_cache(self, root: Path, session: str) -> Path:
        cache_root = self.cache_dir(root).resolve()
        session_cache = _contained(cache_root, cache_root / path_component(session))
        return _contained(session_cache, session_cache / 'by_source')

    def snapshot(self, session: str) -> tuple[FrameGrid, Path]:
        root = self.index.root.resolve()
        grid = self.index.frame_grid(session, root=root)
        return grid, self._source_cache(root, session)

    def jpeg(self, session: str, cam: str, row: int,
             max_width: int = DEFAULT_MAX_WIDTH) -> bytes:
        grid, cache = self.snapshot(session)
        return self._jpeg(grid, cache, cam, row, max_width)

    @staticmethod
    def _jpeg(grid: FrameGrid, cache: Path, cam: str, row: int, max_width: int) -> bytes:
        source = _frame_source(grid, cam, row)
        path = _source_preview_path(cache, cam, source.name, max_width)
        return _jpeg_cached(path, source, max_width)

    def _batch_jpegs(self, session: str, cam: str, rows: list[int],
                     max_width: int) -> list[tuple[int, bytes]]:
        grid, cache = self.snapshot(session)

        def one(row: int):
            try:
                row_index = int(row)
                return row_index, self._jpeg(grid, cache, cam, row_index, max_width)
            except (IndexError, OSError, ValueError, RuntimeError, cv2.error) as exc:
                logger.debug('Skipping JPEG for %s/%s row %s: %s', session, cam, row, exc)
                return None

        return [item for item in _EXECUTOR.map(one, rows) if item is not None]

    def batch_bin(self, session: str, cam: str, rows: list[int],
                  max_width: int = DEFAULT_MAX_WIDTH) -> bytes:
        """Binary frame batch: int32 count, then per image int32 row, int32
        length, raw JPEG bytes (little-endian).

        The player builds Blob URLs directly from the binary response.
        """
        if not rows:
            return struct.pack('<i', 0)

        items = self._batch_jpegs(session, cam, rows, max_width)
        out = bytearray(struct.pack('<i', len(items)))
        for row, data in items:
            out += struct.pack('<ii', row, len(data))
            out += data
        return bytes(out)

    def sample_batch_bin(self, session: str, cam: str,
                         samples: list[tuple[int, Path]],
                         max_width: int = DEFAULT_MAX_WIDTH, *, root: Path | None = None) -> bytes:
        """Encode explicitly matched source samples for a manual-alignment preview.

        Cache keys include the source filename rather than the timeline row: the same
        row can point to different images in successive adjustment drafts.  The
        cache lives under the normal web-preview root, never under ``alignment/``.
        """
        if not samples:
            return struct.pack('<i', 0)
        cache = self._source_cache(self.index.root if root is None else root, session)

        def one(item: tuple[int, Path]):
            row, source = item
            try:
                source = source.resolve()
                path = _source_preview_path(cache, cam, source.name, max_width)
                return int(row), _jpeg_cached(path, source, max_width)
            except (IndexError, FileNotFoundError, OSError, ValueError, RuntimeError, cv2.error):
                return None

        items = [it for it in _EXECUTOR.map(one, samples) if it is not None]
        out = bytearray(struct.pack('<i', len(items)))
        for row, data in items:
            out += struct.pack('<ii', row, len(data))
            out += data
        return bytes(out)


class PreloadRegistry:
    """Background whole-session preview preload with progress.

    One background thread encodes every row of every camera (skipping rows
    already on the disk cache, so restarts resume where they stopped) in
    segments of PRELOAD_SEGMENT rows (= 10 minutes @ 30 Hz); the web player
    polls ``status`` to drive its progress bar.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}

    def start(self, frames: FrameService, session: str) -> dict:
        grid, cache = frames.snapshot(session)
        grid_key = (grid.grid_path, grid.fingerprint)
        cams = [cam for cam, column in grid.columns.items() if column in grid.rows]
        widths = {cam: PREVIEW_MAX_W for cam in cams}
        total = len(grid.rows)
        with self._lock:
            j = self._jobs.get(session)
            if j and j['cache'] == cache and j['grid_key'] == grid_key and j['running']:
                return self._snapshot(j)
            if j:
                j['cancel'].set()
            segments = max(1, ceil(total / PRELOAD_SEGMENT))
            j = {'running': True, 'current': 0,
                 'total': total * len(cams), 'cams': cams,
                 'segment': 0, 'segments': segments, 'error': None, 'cache': cache,
                 'grid_key': grid_key,
                 'log_path': runtime_paths.log_dir(
                     'web', 'preload', runtime_paths.data_root_key(cache), 'preload.log'), 'cancel': threading.Event()}
            self._jobs[session] = j
        _append_preload_log(j, f'开始预加载：{total} 行 × {len(cams)} 路，缓存目录 {cache}')
        threading.Thread(target=self._run, args=(grid, cache, j, widths),
                         daemon=True).start()
        return self._snapshot(j)

    def status(self, session: str) -> dict:
        with self._lock:
            j = self._jobs.get(session)
        if not j:
            return {'status': 'idle', 'current': 0, 'total': 0,
                    'segment': 0, 'segments': 1}
        return self._snapshot(j)

    def reset(self) -> None:
        """Stop scheduling batches for the old root and retain its cached frames."""
        with self._lock:
            for job in self._jobs.values():
                job['cancel'].set()
            self._jobs.clear()

    def running(self) -> list[str]:
        """Sessions with a preload still running (root-switch guard)."""
        with self._lock:
            return [k for k, j in self._jobs.items() if j['running']]

    # ------------------------------------------------------------------ impl
    # Snapshot WITHOUT taking the lock: it only reads int/bool fields of a
    # job dict (atomic under the GIL); callers take the lock to pick the
    # dict, never to read inside it (avoids non-reentrant Lock deadlocks).
    def _snapshot(self, j: dict) -> dict:
        if j.get('error'):
            status = 'error'
        else:
            status = 'running' if j['running'] else 'done'
        return {'status': status, 'current': j['current'], 'total': j['total'],
                'segment': j['segment'], 'segments': j['segments'],
                'cams': j.get('cams', []), 'error': j.get('error'),
                'cache_dir': str(j['cache']), 'log': str(j['log_path'])}

    def _run(self, grid: FrameGrid, cache: Path, j: dict,
             widths: dict[str, int]) -> None:
        def cache_frame(item: tuple[Path, tuple[Path, int, int]]) -> int:
            if j['cancel'].is_set():
                return 0
            path, (source, width, count) = item
            try:
                return count if _ensure_cached_jpeg(path, source, width) else 0
            except (OSError, ValueError, RuntimeError, cv2.error):
                return 0

        error = None
        try:
            if not widths:
                error = '没有可预加载的图像流'
                return
            total = len(grid.rows)
            for seg in range(j['segments']):
                if j['cancel'].is_set():
                    return
                start = seg * PRELOAD_SEGMENT
                end = min(total, start + PRELOAD_SEGMENT)
                with self._lock:
                    j['segment'] = seg
                # Cache all cameras for a row before advancing further into the video.
                frames = ((cam, row) for row in range(start, end) for cam in widths)
                while not j['cancel'].is_set():
                    chunk = list(islice(frames, 4 * PRELOAD_WORKERS))
                    if not chunk:
                        break
                    batch: dict[Path, tuple[Path, int, int]] = {}
                    for cam, row in chunk:
                        width = widths[cam]
                        try:
                            source = _frame_source(grid, cam, row)
                            path = _source_preview_path(cache, cam, source.name, width)
                        except (OSError, ValueError, RuntimeError):
                            continue
                        first_source, first_width, count = batch.get(path, (source, width, 0))
                        batch[path] = first_source, first_width, count + 1
                    done = sum(_PRELOAD_EXECUTOR.map(cache_frame, batch.items()))
                    with self._lock:
                        j['current'] += done
        except Exception as e:  # noqa: BLE001 — never leave the job 'running'
            import traceback
            traceback.print_exc()
            error = f'{type(e).__name__}: {e}'
        finally:
            with self._lock:
                cancelled = j['cancel'].is_set()
                if cancelled:
                    error = None
                elif not error and j['current'] != j['total']:
                    error = f"{j['total'] - j['current']} 个预览帧未缓存"
                j.update(running=False, error=error)
            result = '已取消' if cancelled else error or '全部缓存完成'
            _append_preload_log(
                j, f"结束：{j['current']}/{j['total']} 帧；{result}")


def _append_preload_log(job: dict, message: str) -> None:
    """Best-effort diagnostics beside the disposable preview cache."""
    from datetime import datetime
    try:
        path = job['log_path']
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as handle:
            handle.write(f'{datetime.now().astimezone().isoformat(timespec="seconds")} {message}\n')
    except OSError:
        pass


def _contained(root: Path, path: Path) -> Path:
    target = path.resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f'preview path escapes its root: {path}')
    return target


def _frame_source(grid: FrameGrid, cam: str, row: int) -> Path:
    return _contained(grid.session_dir, grid.session_dir / path_component(cam) / grid.filename(cam, row))


def _source_preview_path(cache: Path, cam: str, filename: str, max_width: int) -> Path:
    return _contained(cache, cache / path_component(cam) / f'w{int(max_width)}' /
                      f'{path_component(filename)}.jpg')


_EXECUTOR = ThreadPoolExecutor(max_workers=_BATCH_WORKERS)
_PRELOAD_EXECUTOR = ThreadPoolExecutor(max_workers=PRELOAD_WORKERS)
_JPEG_LOCKS = tuple(threading.Lock() for _ in range(64))


def _has_cached_jpeg(path: Path) -> bool:
    """Check the same JPEG markers as playback without reading the whole file."""
    try:
        with path.open('rb', buffering=0) as file:
            if file.read(2) != _JPEG_START or file.seek(-2, 2) < 2:
                return False
            return file.read(2) == _JPEG_END
    except OSError:
        return False


def _jpeg_cached(path: Path, source: Path, max_width: int) -> bytes:
    with _JPEG_LOCKS[hash(path) % len(_JPEG_LOCKS)]:
        return _jpeg_lru(path, source, max_width)


def _ensure_cached_jpeg(path: Path, source: Path, max_width: int) -> bool:
    with _JPEG_LOCKS[hash(path) % len(_JPEG_LOCKS)]:
        if _has_cached_jpeg(path):
            return True
        _encode_preview_fname(path, source, max_width)
        return _has_cached_jpeg(path)


@lru_cache(maxsize=2048)
def _jpeg_lru(path: Path, source: Path, max_width: int) -> bytes:
    return _read_cached_jpeg(path) or _encode_preview_fname(path, source, max_width)


def _read_cached_jpeg(path: Path) -> bytes | None:
    """Cached bytes if they are a complete JPEG, else None.

    The cache lives on a data disk (external SSD / archive drive), so a crash
    or an unplug mid-write can leave a truncated file; serving it forever would
    show a broken frame with no way to recover except deleting the folder.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 4 or not data.startswith(_JPEG_START) or not data.endswith(_JPEG_END):
        return None
    return data


def reset_frame_cache() -> None:
    """Drop the RAM JPEG cache (data-root switch: same session names may now
    resolve to different files, and the cached bytes belong to the old root)."""
    _jpeg_lru.cache_clear()


def cache_roots(index: SessionIndex) -> list[Path]:
    return [index.preview_root]


def _dir_stats(path: Path) -> tuple[int, int]:
    """(files, bytes) under ``path`` — see infrastructure.persistence.fs_browse.dir_stats
    (os.scandir + DirEntry.stat: no syscall per file)."""
    from infrastructure.persistence.fs_browse import dir_stats
    return dir_stats(path)


def scan_cache(index: SessionIndex) -> dict:
    """Preview-cache usage per session, flagging sessions that no longer exist.

    A full preload leaves ~0.9 GB per 10-minute 3-camera session on disk, so
    caches of deleted sessions are the main way the platform wastes space.
    """
    existing = {s['name'] for s in index.list_sessions()}
    dirs: list[dict] = []
    for croot in cache_roots(index):
        if not croot.is_dir():
            continue
        for d in sorted(croot.iterdir()):
            if not d.is_dir():
                continue
            files, total = _dir_stats(d)
            dirs.append({'session': d.name, 'path': str(d), 'files': files,
                         'mb': round(total / (1024 * 1024), 1),
                         'stale': d.name not in existing})
    stale = [d for d in dirs if d['stale']]
    return {'cache_roots': [str(r) for r in cache_roots(index)],
            'dirs': dirs,
            'stale_count': len(stale),
            'stale_mb': round(sum(d['mb'] for d in stale), 1),
            'total_mb': round(sum(d['mb'] for d in dirs), 1)}


def clean_cache(index: SessionIndex, confirm: bool = False) -> dict:
    """Delete cached previews of sessions that are gone from the active root.

    Only ever removes directories that are direct children of a known cache
    root (a stale name must not be able to reach outside the cache tree).
    Deleting tens of thousands of small files takes a while — the caller shows
    a confirmation before this runs.
    """
    if not confirm:
        raise ValueError('删除缓存需要 confirm=true')
    allowed = [r.resolve() for r in cache_roots(index)]
    existing = {s['name'] for s in index.list_sessions()}
    removed, freed, failed = [], 0, []
    for root in allowed:
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            if not d.is_dir() or d.name in existing:
                continue
            try:
                if d.resolve().parent != root:
                    failed.append({'path': str(d), 'error': 'not a direct child'})
                    continue
                _files, size = _dir_stats(d)
                shutil.rmtree(d)
                removed.append({'session': d.name, 'mb': round(size / 1048576, 1)})
                freed += size
            except OSError as e:
                failed.append({'path': str(d), 'error': str(e)})
    return {'removed': removed, 'failed': failed,
            'removed_count': len(removed),
            'freed_mb': round(freed / 1048576, 1)}


def _encode_preview_fname(path: Path, source: Path, max_width: int) -> bytes:
    """Decode, downscale and cache a frame for a pinned grid."""
    img = cv2.imread(str(source), cv2.IMREAD_REDUCED_COLOR_2)
    if img is None or img.shape[1] < max_width:
        img = cv2.imread(str(source))
    if img is None:
        raise FileNotFoundError(f'{source} unreadable')
    h, w = img.shape[:2]
    if w > max_width:
        scale = max_width / w
        img = cv2.resize(img, (max_width, max(1, int(h * scale))),
                         interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise RuntimeError('JPEG encode failed')
    data = buf.tobytes()
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        temporary.replace(path)
    except OSError:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()
    return data
