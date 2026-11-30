"""Canonical JSON fingerprints for versioned data contracts."""
from __future__ import annotations

import json
from hashlib import sha256
from typing import Any


def sha256_json(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(',', ':'),
                           ensure_ascii=False, allow_nan=False)
    return sha256(canonical.encode('utf-8')).hexdigest()
