"""Where uploaded documents live. A small interface so S3 can replace the local folder later.

Keys are content-addressed (`documents/ab/abcdef….jpg`, from the sha256 of the bytes), so the same file uploaded
twice is stored once, and a stored file cannot be swapped for another under the same key.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

EXT = {"image/jpeg": "jpg", "image/png": "png", "application/pdf": "pdf"}
KEY_RE = re.compile(r"documents/[0-9a-f]{2}/[0-9a-f]{64}\.(jpg|png|pdf)")


def key_for(sha256: str, mime: str) -> str:
    return f"documents/{sha256[:2]}/{sha256}.{EXT.get(mime, 'bin')}"


class Storage(Protocol):
    name: str

    def put(self, key: str, data: bytes) -> str: ...

    def get(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...


class LocalStorage:
    """Files under one folder (STORAGE_DIR). Keys are checked, so a key can never point outside it."""

    name = "local"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        if not KEY_RE.fullmatch(key):
            raise ValueError(f"bad storage key {key!r}")
        return self.root / key

    def put(self, key: str, data: bytes) -> str:
        p = self._path(key)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(p)
        return key

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)
