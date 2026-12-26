"""Common hashes for the scanner and offline exports."""
import hashlib
import json
from typing import Any


def _stable_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _output_digest(root):
    # Include paths as well as bytes so missing, moved or replaced assets invalidate a skip.
    files = [root / "document.md"]
    for folder in ("pages", "imgs", "overlap"):
        files.extend(sorted(p for p in (root / folder).rglob("*") if p.is_file()))
    return _stable_hash([(p.relative_to(root).as_posix(), _digest(p)) for p in files])
