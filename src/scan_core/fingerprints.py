"""Stable content identities shared by scanning, staging and prechecks."""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable


class InputChangedError(RuntimeError):
    """The source changed while a snapshot was being read or processed."""


def _stat_identity(stat: os.stat_result) -> tuple[int, ...]:
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def file_fingerprint(path: str | Path) -> str:
    """Hash file bytes, raising InputChangedError if reading races a change.

    No mtime cache is kept: same-size replacements with restored mtimes must
    still invalidate persisted results. Callers reuse the returned digest only
    within the operation for which they obtained the snapshot.
    """
    path = Path(path)
    before = _stat_identity(path.stat())
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened = _stat_identity(os.fstat(stream.fileno()))
        # Windows path stat and fstat disagree on ctime semantics (birth vs
        # change time). Compare ctime within each source, never across them.
        if opened[:4] != before[:4]:
            raise InputChangedError(f"Source changed before reading: {path}")
        while block := stream.read(1024 * 1024):
            digest.update(block)
        after = _stat_identity(os.fstat(stream.fileno()))
    try:
        current = _stat_identity(path.stat())
    except FileNotFoundError as exc:
        raise InputChangedError(f"Source disappeared while reading: {path}") from exc
    if opened != after or before != current or after[:4] != current[:4]:
        raise InputChangedError(f"Source changed while reading: {path}")
    return digest.hexdigest()


def _normalize(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _normalize(asdict(value))
    if isinstance(value, Enum):
        return _normalize(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("Fingerprint mapping keys must be strings")
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_normalize(item) for item in value]
    return value


def config_fingerprint(value: Any) -> str:
    """SHA-256 of UTF-8 canonical JSON; reject nonfinite/unsupported values."""
    encoded = json.dumps(_normalize(value), sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_fingerprint(plans: Iterable[Any]) -> str:
    """Identify an ordered plan, including every supplied plan field."""
    return config_fingerprint(list(plans))
