"""A fingerprint library for use from Python code, without a server.

    from fingerprint import Library

    with Library("my-library") as library:
        library.index("prompts/")
        for match in library.search("call.wav", mode="occurrences")["matches"]:
            print(match["title"], [place["query_start_sec"] for place in match["occurrences"]])

It is the same engine and the same database that the server and the command line use.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any

from .api.responses import format_search
from .api.runtime import Runtime
from .config import Settings
from .indexing import IndexSummary, find_media_files
from .storage import TrackRecord


class Library:
    """Opens the library in *data_dir* and creates it if it isn't there.

    Keyword arguments are the settings from docs/CONFIGURATION.md, in lower case. The environment and ``.env``
    are not read, so the result only depends on the arguments. Safe to use from several threads.
    """

    def __init__(self, data_dir: str = "data", **settings: Any) -> None:
        self.runtime = Runtime(Settings.load(env={}, dotenv=False, data_dir=data_dir, **settings))
        self.storage = self.runtime.storage

    def index(self, *paths: str | os.PathLike[str], tags: Iterable[str] | str | None = None) -> IndexSummary:
        """Add files, and everything playable in folders. Files that are in the library already are skipped.

        A file that can't be read doesn't stop the others. It is listed in ``summary.errors``.
        """
        files: list[str] = []
        for path in map(os.fspath, paths):
            files += find_media_files(path) if os.path.isdir(path) else [path]
        return self.runtime.indexer.index_paths(files, tags=tags, source="python")

    def search(self, path: str | os.PathLike[str], **options: Any) -> dict[str, Any]:
        """Search with a file. The result has the form that docs/API.md describes for ``POST /search``.

        *options*: ``mode`` ("identify" or "occurrences"), ``tag``, ``top_k``, ``min_score``, ``min_confidence``.
        """
        path = os.fspath(path)
        return format_search(self.runtime.search_file(path, filename=os.path.basename(path), **options))

    def tracks(self, **filters: Any) -> list[TrackRecord]:
        """All tracks, or those that match *filters*: ``query``, ``tag``, ``source_type``, ``sort``, ``order``, ``limit``."""
        return self.storage.list_tracks(**{"limit": 0, **filters})[0]

    def delete(self, track_id: str) -> bool:
        """Take a track out of the library. The recording itself is left alone."""
        return self.storage.delete_track(track_id)

    def close(self) -> None:
        self.runtime.close()

    def __enter__(self) -> Library:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
