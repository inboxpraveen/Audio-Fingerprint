"""Receiving files.

Werkzeug would put an upload into the system's temp folder first and copy it from there. For a 2 GB recording
that is 2 GB written twice, and in a container ``/tmp`` may well be in memory. Here the parser writes straight into
``<upload_dir>/.incoming``, and keeping an upload is a rename. Whatever a request leaves behind is deleted when
it ends.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from typing import IO, Any

from flask import Request, current_app, g
from werkzeug.datastructures import FileStorage

from ..config import Settings
from ..utils.exceptions import AudioFPError
from ..utils.files import ensure_dir, free_space_bytes

INCOMING = ".incoming"


def incoming_dir(settings: Settings) -> str:
    folder = os.path.abspath(os.path.join(settings.upload_dir_resolved, INCOMING))
    ensure_dir(folder)
    return folder


def clear_incoming(settings: Settings) -> None:
    """Delete what a crash left behind. Files from today may belong to another server process."""
    for entry in os.scandir(incoming_dir(settings)):
        if entry.stat().st_mtime < time.time() - 86400:
            _remove(entry.path)


class UploadRequest(Request):
    max_form_parts = 100
    max_form_memory_size = 1024 * 1024  # form fields other than files

    def _get_file_stream(
        self, total_content_length: int | None, content_type: str | None, filename: str | None = None, content_length: int | None = None
    ) -> IO[bytes]:
        path = os.path.join(current_app.config["UPLOAD_INCOMING"], uuid.uuid4().hex)
        handle = open(path, "wb+")  # noqa: SIM115 (closed by keep_upload or discard_incoming)
        if "incoming" not in g:
            g.incoming = []
        g.incoming.append((path, handle))
        return handle


def keep_upload(upload: FileStorage, destination: str) -> None:
    """Move an uploaded file to *destination*."""
    for entry in g.get("incoming", []):
        path, handle = entry
        if handle is upload.stream:
            handle.close()
            try:
                os.replace(path, destination)
            except OSError:  # another volume
                shutil.move(path, destination)
            g.incoming.remove(entry)
            return
    upload.save(destination)


def discard_incoming() -> None:
    for path, handle in g.pop("incoming", []):
        handle.close()
        _remove(path)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def check_free_space(request: Any, settings: Settings) -> None:
    """Turn a large body away while there is still room for the database to grow."""
    length = request.content_length or 0
    if length < 1024 * 1024 or not settings.min_free_disk_mb:
        return
    free = free_space_bytes(settings.upload_dir_resolved)
    if free is not None and free - length < settings.min_free_disk_mb * 1024 * 1024:
        raise AudioFPError("The server doesn't have enough free disk space for this upload.", code="insufficient_storage", http_status=507)
