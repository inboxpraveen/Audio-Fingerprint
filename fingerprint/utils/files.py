"""Filesystem helpers shared by the API, indexer and CLI."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import time
import unicodedata
from pathlib import Path
from typing import IO

_UNSAFE = re.compile(r"[^A-Za-z0-9._ \-()\[\]]+")


def sha256_file(path: str | os.PathLike, chunk_size: int = 1024 * 1024) -> str:
    """Stream a file through SHA-256 without loading it into memory."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk_size), b""):
            h.update(block)
    return h.hexdigest()


def safe_filename(name: str, fallback: str = "upload") -> str:
    """Return a filesystem-safe version of *name* that keeps its extension.

    Unlike :func:`werkzeug.utils.secure_filename`, non-ASCII names are
    transliterated where possible and never collapse to an empty string. So an
    upload named in Hindi or Chinese keeps a usable name and, more to the point,
    its extension, which the decoder relies on to pick a backend.
    """
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    stem = _UNSAFE.sub("_", stem).strip(" ._")
    if not stem:
        stem = fallback
    ext = _UNSAFE.sub("", ext)
    return (stem[:150] + ext[:16]) if ext else stem[:150]


def is_within(path: str | os.PathLike, root: str | os.PathLike) -> bool:
    """True if *path* resolves to a location inside *root* (or equals it)."""
    try:
        p = Path(path).resolve()
        r = Path(root).resolve()
    except (OSError, ValueError):  # ValueError: the path contains a NUL character
        return False
    return p == r or r in p.parents


def human_size(num_bytes: float) -> str:
    """Format a byte count for humans (``1.5 MB``)."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size) < 1024:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def ensure_dir(path: str | os.PathLike) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_atomic(path: str | os.PathLike, text: str) -> None:
    """Write a text file so that readers see the old content or the new, never half of it."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # on Windows this fails for as long as somebody else is reading the file
            if attempt == 19:
                raise
            time.sleep(0.01)


class ProcessLock:
    """An advisory lock on a file that only one process can hold.

    The operating system releases it when the process ends, however it ends. On a file system without locking
    (some network shares) :meth:`acquire` returns False, the same as when somebody else has it.
    """

    def __init__(self, path: str | os.PathLike):
        self.path = str(path)
        self._handle: IO[bytes] | None = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        try:
            handle = open(self.path, "ab")  # noqa: SIM115 (kept open for as long as the lock is held)
        except OSError:
            return False
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            handle.close()  # closing gives up the lock


def free_space_bytes(path: str | os.PathLike) -> int | None:
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return None
