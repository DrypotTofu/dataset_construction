"""Infrastructure helpers shared by CLI, web and workers."""
from domain.fingerprints import sha256_json
from infrastructure.persistence.atomic_io import (
    AtomicWriteError,
    LockTimeout,
    append_jsonl,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    hash_manifest,
    read_json,
    read_jsonl,
    sha256_file,
    verify_hash_manifest,
)

__all__ = [
    'AtomicWriteError', 'LockTimeout', 'append_jsonl', 'atomic_write_bytes',
    'atomic_write_json', 'atomic_write_text', 'file_lock', 'hash_manifest',
    'read_json', 'read_jsonl', 'sha256_file', 'sha256_json',
    'verify_hash_manifest',
]
