"""Infrastructure: atomic writes, advisory locks, hashing.

Execution plan sections 8.3 / 13: every persisted derived state is written to a
temporary file in the destination directory and atomically replaced, and
concurrent writers take an advisory lock.  Raw data is never written here.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import logging
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator, TextIO
from uuid import uuid4


logger = logging.getLogger(__name__)

if os.name == 'nt':
    import msvcrt
else:
    import fcntl


class AtomicWriteError(OSError):
    """A file could not be persisted atomically."""


class LockTimeout(TimeoutError):
    """Could not acquire the advisory file lock in time."""


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync (no-op where unsupported, e.g. Windows)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@contextlib.contextmanager
def atomic_binary_writer(path: str | Path) -> Iterator[BinaryIO]:
    """Stream a file to a temporary sibling and publish it on success."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        fd, tmp_name = tempfile.mkstemp(prefix=f'.{p.name}.', suffix='.tmp',
                                        dir=str(p.parent))
        tmp = Path(tmp_name)
    else:
        tmp = p.with_name(f'.{p.name}.{uuid4().hex}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, 'wb') as fh:
            if os.name != 'nt':
                # Let the kernel apply the umask. Keep the temporary file
                # private while it contains an incomplete write.
                default_mode = stat.S_IMODE(os.fstat(fh.fileno()).st_mode)
                os.fchmod(fh.fileno(), 0o600)
            yield fh
            fh.flush()
            if os.name != 'nt':
                try:
                    mode = stat.S_IMODE(p.stat().st_mode)
                except FileNotFoundError:
                    mode = default_mode
                os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        _replace_with_retry(tmp, p)
        _fsync_dir(p.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


@contextlib.contextmanager
def atomic_text_writer(path: str | Path, *, encoding: str = 'utf-8',
                       newline: str = '') -> Iterator[TextIO]:
    """Stream text with the same publication guarantees as atomic_write_text."""
    with atomic_binary_writer(path) as raw:
        writer = io.TextIOWrapper(raw, encoding=encoding, newline=newline)
        try:
            yield writer
        finally:
            writer.detach()


def atomic_write_bytes(path: str | Path, data: bytes) -> Path:
    with atomic_binary_writer(path) as fh:
        fh.write(data)
    return Path(path)


def _replace_with_retry(src: Path, dst: Path, *,
                        attempts: int = 6, delay_s: float = 0.05) -> None:
    """``os.replace`` with a small retry for Windows sharing violations.

    Antivirus/indexer scanners briefly open freshly written files; on Windows
    that makes ``MoveFileEx`` fail with ``PermissionError`` even though the
    writer is correct.  Retrying avoids a spurious job/annotation write failure.
    """
    last: OSError | None = None
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(delay_s * (attempt + 1))
    assert last is not None
    raise last


def atomic_write_text(path: str | Path, text: str, *,
                      encoding: str = 'utf-8') -> Path:
    return atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: str | Path, obj: Any, *, indent: int = 2,
                      ensure_ascii: bool = False, compact: bool = False) -> Path:
    if compact:
        text = _compact_json(obj, ensure_ascii)
    else:
        text = json.dumps(obj, ensure_ascii=ensure_ascii, indent=indent, allow_nan=False)
    return atomic_write_text(path, text + '\n')


def _compact_json(obj: Any, ensure_ascii: bool, depth: int = 0) -> str:
    def dump(value):
        return json.dumps(value, ensure_ascii=ensure_ascii, separators=(',', ':'), allow_nan=False)

    if not isinstance(obj, (list, tuple, dict)) or not obj:
        return dump(obj)
    if depth and len(obj) <= 12:
        line = dump(obj)
        if len(line) <= 160:
            return line
    if isinstance(obj, dict):
        parts = (dump(key if isinstance(key, str) else dump(key)) + ': ' + _compact_json(value, ensure_ascii, depth + 1)
                 for key, value in obj.items())
        left, right = '{', '}'
    else:
        parts = (_compact_json(value, ensure_ascii, depth + 1) for value in obj)
        left, right = '[', ']'
    pad = '  ' * depth
    return left + '\n' + pad + '  ' + (',\n' + pad + '  ').join(parts) + '\n' + pad + right


def file_fingerprint(path: str | Path) -> dict[str, int] | None:
    try:
        info = Path(path).stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return {'size': info.st_size, 'mtime_ns': info.st_mtime_ns}


def file_fingerprints(root: Path, paths: Iterable[Path]) -> dict[str, dict[str, int]]:
    return {path.relative_to(root).as_posix(): fingerprint for path in paths
            if (fingerprint := file_fingerprint(path)) is not None}


def read_json(path: str | Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        if default is not None:
            return default
        raise


def _jsonl_object(raw: bytes) -> dict[str, Any]:
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError('expected a JSON object')
    return record


def _jsonl_tail(handle: BinaryIO) -> tuple[int, bytes]:
    end = handle.seek(0, os.SEEK_END)
    if end == 0:
        return end, b''
    handle.seek(end - 1)
    if handle.read(1) == b'\n':
        return end, b''
    cursor = end
    while cursor > 0:
        start = max(0, cursor - 8192)
        handle.seek(start)
        index = handle.read(cursor - start).rfind(b'\n')
        if index >= 0:
            cursor = start + index + 1
            break
        cursor = start
    handle.seek(cursor)
    return cursor, handle.read()


def append_jsonl(path: str | Path, obj: Any) -> Path:
    """Append one JSON object, preserving evidence of an interrupted tail."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(obj, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    with file_lock(p), p.open('a+b') as handle:
        offset, tail = _jsonl_tail(handle)
        if tail:
            if tail.strip():
                try:
                    _jsonl_object(tail)
                except ValueError:
                    evidence = p.with_name(f'{p.name}.truncated-{uuid4().hex}')
                    atomic_write_bytes(evidence, tail)
                    handle.truncate(offset)
                    logger.warning('Recovered interrupted JSONL append in %s; preserved bytes in %s',
                                   p, evidence)
                else:
                    handle.write(b'\n')
            else:
                handle.write(b'\n')
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return p


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    with p.open('rb') as handle:
        for number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            try:
                out.append(_jsonl_object(raw))
            except ValueError as exc:
                if raw.endswith(b'\n'):
                    raise ValueError(f'{p}:{number}: invalid JSONL record: {exc}') from exc
                logger.warning('%s:%d: interrupted JSONL record at the end of the file', p, number)
    return out


@contextlib.contextmanager
def file_lock(path: str | Path, *, timeout_s: float = 10.0,
              stale_after_s: float = 300.0, poll_s: float = 0.05
              ) -> Iterator[Path]:
    """Exclusive OS lock on a persistent sidecar file.

    The OS releases the lock when its handle closes, including on process exit.
    Keep the sidecar in place so all contenders lock the same file. The
    ``stale_after_s`` argument is accepted for callers of the old lock API.
    """
    lock_path = Path(str(path) + '.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    with lock_path.open('a+b', buffering=0) as lock_file:
        lock_file.seek(0)
        while True:
            try:
                if os.name == 'nt':
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockTimeout(
                        f'timed out after {timeout_s}s waiting for {lock_path}') from exc
                time.sleep(min(poll_s, remaining))
        yield lock_path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path, *, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as fh:
        while chunk := fh.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()



def hash_manifest(root: str | Path, *, patterns: tuple[str, ...] = ('*',),
                  exclude_dirs: tuple[str, ...] = (),
                  follow_symlinks: bool = False) -> dict[str, Any]:
    """Hash every regular file under ``root`` (raw-data integrity baseline)."""
    base = Path(root)
    if not base.is_dir():
        raise FileNotFoundError(f'not a directory: {base}')
    files: dict[str, dict[str, Any]] = {}
    for pattern in patterns:
        for path in sorted(base.rglob(pattern)):
            if not path.is_file() or path.is_symlink() and not follow_symlinks:
                continue
            rel = path.relative_to(base).as_posix()
            if any(part in exclude_dirs for part in Path(rel).parts):
                continue
            stat = path.stat()
            files[rel] = {
                'size': stat.st_size,
                'mtime_ns': stat.st_mtime_ns,
                'sha256': sha256_file(path),
            }
    return {'root': str(base), 'algorithm': 'sha256', 'files': files,
            'scan': {'patterns': list(patterns), 'exclude_dirs': list(exclude_dirs),
                     'follow_symlinks': follow_symlinks}}


def verify_hash_manifest(root: str | Path, manifest: dict[str, Any],
                         *, check_mtime: bool = False) -> dict[str, Any]:
    """Compare current files against a hash manifest.

    Returns ``{ok, missing, changed, added}`` (relative paths).
    """
    base = Path(root)
    recorded: dict[str, dict[str, Any]] = manifest.get('files', {})
    scan = manifest.get('scan')
    if not isinstance(scan, dict):
        raise ValueError('hash manifest is missing scan settings')
    current = hash_manifest(base, patterns=tuple(scan['patterns']),
                            exclude_dirs=tuple(scan['exclude_dirs']),
                            follow_symlinks=scan['follow_symlinks'])
    now = current['files']
    missing = sorted(set(recorded) - set(now))
    added = sorted(set(now) - set(recorded))
    changed = []
    for rel in sorted(set(recorded) & set(now)):
        if recorded[rel]['sha256'] != now[rel]['sha256']:
            changed.append(rel)
        elif check_mtime and recorded[rel].get('mtime_ns') \
                != now[rel].get('mtime_ns'):
            changed.append(rel)
    return {'ok': not (missing or changed), 'missing': missing,
            'changed': changed, 'added': added,
            'recorded_files': len(recorded), 'current_files': len(now)}
