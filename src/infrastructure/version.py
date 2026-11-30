"""Stamp derived artifacts with the Git revision and actual source content."""
from __future__ import annotations

from functools import lru_cache
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from infrastructure.runtime_paths import source_dir


def repo_root(start: Path | None = None) -> Path | None:
    here = (start or Path(__file__)).resolve()
    for parent in (here, *here.parents):
        if (parent / '.git').exists():
            return parent
    return None


def _git_version(start: Path | None) -> str:
    root = repo_root(start)
    if root is None:
        return 'unknown'
    git = root / '.git'
    try:
        head = (git / 'HEAD').read_text(encoding='utf-8').strip()
    except OSError:
        return 'unknown'
    if head.startswith('ref:'):
        ref = head.split(':', 1)[1].strip()
        ref_path = git / ref
        if ref_path.is_file():
            sha = ref_path.read_text(encoding='utf-8').strip()
            return f'{Path(ref).name}@{sha[:12]}'
        packed = git / 'packed-refs'
        if packed.is_file():
            for line in packed.read_text(encoding='utf-8').splitlines():
                if line.endswith(f' {ref}'):
                    return f'{Path(ref).name}@{line.split()[0][:12]}'
        return 'unknown'
    return head[:12] or 'unknown'


@lru_cache(maxsize=1)
def _source_fingerprint() -> str:
    source = source_dir()
    digest = sha256()
    if source is not None:
        entries = ((p.relative_to(source), p) for p in source.rglob('*'))
    else:
        try:
            installed = distribution('datacollection')
        except PackageNotFoundError:
            return 'unknown'
        entries = ((p, installed.locate_file(p)) for p in installed.files or ())
    for relative, path in sorted(entries, key=lambda entry: entry[0].as_posix()):
        if path.is_file() and relative.suffix in ('.py', '.js', '.html', '.css') \
                and not relative.as_posix().startswith('../'):
            digest.update(relative.as_posix().encode() + b'\0')
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


def detect_code_version(start: Path | None = None) -> str:
    return f'{_git_version(start)}+source.{_source_fingerprint()}'
