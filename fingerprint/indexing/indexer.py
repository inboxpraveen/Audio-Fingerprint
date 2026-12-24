"""Index one file or a whole batch: decode, fingerprint, store, skip duplicates.

:class:`Indexer` is used by the REST API (through background jobs), by the
CLI (``audiofp index``) and by the tests. Indexing a bad file never raises. Every
file gets an :class:`IndexOutcome` saying what happened to it, so one corrupt MP3
can't abort a 10 000-file run. Configuration and storage failures do raise,
because retrying wouldn't help there.
"""

from __future__ import annotations

import collections
import dataclasses
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Executor, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from .. import formats
from ..config import Settings
from ..core.fingerprinter import Fingerprinter
from ..storage.base import StorageBackend, TrackRecord, normalize_tags
from ..utils.exceptions import AudioFPError, StorageError
from ..utils.files import sha256_file
from .progress import ProgressTracker
from .scanner import find_media_files, metadata_from_filename

logger = logging.getLogger(__name__)

OUTCOME_INDEXED = "indexed"
OUTCOME_DUPLICATE = "duplicate"
OUTCOME_FAILED = "failed"


@dataclass
class IndexOutcome:
    path: str
    status: str  # indexed | duplicate | failed
    track: TrackRecord | None = None
    duplicate_of: str | None = None  # track_id of the existing copy
    error: str | None = None
    error_code: str | None = None
    elapsed_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "file": self.path,
            "filename": os.path.basename(self.path),
            "status": self.status,
            "elapsed_sec": round(self.elapsed_sec, 3),
        }
        if self.track is not None:
            out["track_id"] = self.track.track_id
        if self.duplicate_of:
            out["duplicate_of"] = self.duplicate_of
        if self.error:
            out["error"] = self.error
            out["error_code"] = self.error_code
        return out


@dataclass
class IndexSummary:
    total: int = 0
    indexed: int = 0
    duplicates: int = 0
    failed: int = 0
    cancelled: bool = False
    elapsed_sec: float = 0.0
    track_ids: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    duplicates_of: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self, limit: int | None = None) -> dict[str, Any]:
        """*limit* caps the lists. A job over 100 000 files would otherwise send megabytes to everyone who asks for its progress."""
        data = {
            "total": self.total,
            "indexed": self.indexed,
            "duplicates": self.duplicates,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "elapsed_sec": round(self.elapsed_sec, 2),
            "track_ids": self.track_ids[:limit],
            "errors": self.errors[:limit],
            "duplicates_of": self.duplicates_of[:limit],
        }
        if limit is not None and max(len(self.track_ids), len(self.errors), len(self.duplicates_of)) > limit:
            data["lists_truncated_at"] = limit
        return data


ProgressCallback = Callable[[str, IndexOutcome | None, ProgressTracker], None]


class Indexer:
    """Fingerprint files and persist them."""

    def __init__(
        self,
        settings: Settings,
        storage: StorageBackend,
        fingerprinter: Fingerprinter | None = None,
        executor: Executor | None = None,
    ):
        self.settings = settings
        self.storage = storage
        self.fingerprinter = fingerprinter or Fingerprinter(settings)
        self._executor = executor
        self._owns_executor = executor is None
        # lock around the duplicate check plus the store, so two identical files in the
        # same batch (different workers) can't both get past the check
        self._store_lock = threading.Lock()

    # ------------------------------------------------------------------ executor
    @property
    def executor(self) -> Executor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self.settings.effective_index_workers, thread_name_prefix="audiofp-index")
        return self._executor

    def close(self) -> None:
        if self._owns_executor and self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    # ------------------------------------------------------------------ single file
    def index_file(
        self,
        path: str,
        *,
        title: str | None = None,
        artist: str | None = None,
        tags: Iterable[str] | str | None = None,
        metadata: dict[str, Any] | None = None,
        source: str = "file",
        original_filename: str | None = None,
    ) -> IndexOutcome:
        """Index a single file. Never raises for problems with the file itself."""
        started = time.time()
        path = os.path.abspath(path)
        display_name = original_filename or os.path.basename(path)
        try:
            if not os.path.isfile(path):
                return IndexOutcome(path, OUTCOME_FAILED, error="File not found", error_code="file_not_found")
            if not formats.is_supported(display_name) and not formats.is_supported(path):
                return IndexOutcome(
                    path,
                    OUTCOME_FAILED,
                    error=f"Unsupported file type '{formats.extension_of(display_name) or 'none'}'",
                    error_code="unsupported_format",
                )

            file_size = os.path.getsize(path)
            content_hash = ""
            if self.settings.dedupe == "content":
                content_hash = sha256_file(path)
                existing = self.storage.find_by_content_hash(content_hash)
                if existing is not None:
                    logger.info("Skipping %s: identical content already indexed as %s", display_name, existing.track_id)
                    return self._already_there(path, existing, tags, started)
            elif self.settings.dedupe == "path":
                existing = self.storage.find_by_filepath(path)
                if existing is not None:
                    return self._already_there(path, existing, tags, started)

            fp = self.fingerprinter.fingerprint_file(path, display_name=display_name)

            parsed = metadata_from_filename(display_name)
            record = TrackRecord(
                title=(title or "").strip() or parsed["title"],
                artist=(artist or "").strip() or parsed["artist"],
                filename=display_name,
                filepath=path,
                content_hash=content_hash,
                duration=round(fp.duration_sec, 3),
                num_peaks=fp.num_peaks,
                num_hashes=fp.num_hashes,
                source_type=formats.source_type_of(display_name),
                file_size=file_size,
                tags=normalize_tags(tags),
                metadata={"source": source, **(metadata or {})},
                signature=self.settings.fingerprint_signature(),
            )
            if fp.num_hashes == 0:
                return self._nothing_to_index(path, started)

            with self._store_lock:
                if self.settings.dedupe == "content":
                    existing = self.storage.find_by_content_hash(content_hash)
                    if existing is not None:
                        return self._already_there(path, existing, tags, started)
                elif self.settings.dedupe == "path":
                    existing = self.storage.find_by_filepath(path)
                    if existing is not None:
                        return self._already_there(path, existing, tags, started)
                stored = self.storage.add_track(record, fp.hashes, fp.hash_times)
            elapsed = time.time() - started
            logger.info(
                "Indexed %s: %.1fs audio, %d peaks, %d hashes in %.2fs (%s)",
                display_name,
                fp.duration_sec,
                fp.num_peaks,
                fp.num_hashes,
                elapsed,
                stored.track_id,
            )
            return IndexOutcome(path, OUTCOME_INDEXED, track=stored, elapsed_sec=elapsed)

        except StorageError:
            raise
        except Exception as exc:
            return self._failure(path, display_name, exc, started)

    def _already_there(self, path: str, existing: TrackRecord, tags: Iterable[str] | str | None, started: float) -> IndexOutcome:
        """The file is skipped, but its new tags are not. Otherwise a search for that tag would never find it."""
        new = [tag for tag in normalize_tags(tags) if tag not in existing.tags]
        if new:
            existing = self.storage.update_track(existing.track_id, {"tags": [*existing.tags, *new]})
        return IndexOutcome(path, OUTCOME_DUPLICATE, track=existing, duplicate_of=existing.track_id, elapsed_sec=time.time() - started)

    @staticmethod
    def _nothing_to_index(path: str, started: float) -> IndexOutcome:
        return IndexOutcome(
            path,
            OUTCOME_FAILED,
            error="No fingerprint could be extracted. The audio is silent or far too short.",
            error_code="empty_fingerprint",
            elapsed_sec=time.time() - started,
        )

    @staticmethod
    def _failure(path: str, display_name: str, exc: Exception, started: float) -> IndexOutcome:
        elapsed = time.time() - started
        if isinstance(exc, AudioFPError):
            logger.warning("Failed to index %s: %s", display_name, exc.message)
            return IndexOutcome(path, OUTCOME_FAILED, error=exc.message, error_code=exc.code, elapsed_sec=elapsed)
        if isinstance(exc, MemoryError):
            logger.error("Out of memory while indexing %s", display_name)
            return IndexOutcome(path, OUTCOME_FAILED, error="Out of memory while processing this file", error_code="out_of_memory", elapsed_sec=elapsed)
        logger.error("Unexpected error while indexing %s", display_name, exc_info=exc)
        return IndexOutcome(path, OUTCOME_FAILED, error=f"{type(exc).__name__}: {exc}", error_code="internal_error", elapsed_sec=elapsed)

    # ------------------------------------------------------------------ existing tracks
    def reindex_track(self, record: TrackRecord) -> IndexOutcome:
        """Fingerprint the file of a known track again. Id, title, tags, metadata and date stay as they are."""
        started = time.time()
        name = record.filename or os.path.basename(record.filepath)
        try:
            if not record.filepath or not os.path.isfile(record.filepath):
                return IndexOutcome(record.filepath or name, OUTCOME_FAILED, track=record, error="The original file is gone", error_code="file_missing")
            fp = self.fingerprinter.fingerprint_file(record.filepath, display_name=name)
            if fp.num_hashes == 0:
                return self._nothing_to_index(record.filepath, started)
            fresh = dataclasses.replace(
                record,
                ref=None,
                content_hash=sha256_file(record.filepath) if self.settings.dedupe == "content" else record.content_hash,
                duration=round(fp.duration_sec, 3),
                num_peaks=fp.num_peaks,
                num_hashes=fp.num_hashes,
                file_size=os.path.getsize(record.filepath),
                signature=self.settings.fingerprint_signature(),
            )
            stored = self.storage.add_track(fresh, fp.hashes, fp.hash_times)
            return IndexOutcome(record.filepath, OUTCOME_INDEXED, track=stored, elapsed_sec=time.time() - started)
        except StorageError:
            raise
        except Exception as exc:
            return self._failure(record.filepath, name, exc, started)

    def reindex_tracks(self, records: list[TrackRecord], **kwargs: Any) -> IndexSummary:
        """:meth:`reindex_track` for many tracks, with the same options as :meth:`index_paths`."""
        return self._run_all(records, lambda r: r.filepath or r.filename, self.reindex_track, **kwargs)

    # ------------------------------------------------------------------ many files
    def index_paths(
        self,
        paths: list[str],
        *,
        tags: Iterable[str] | str | None = None,
        source: str = "directory",
        **kwargs: Any,
    ) -> IndexSummary:
        """Index many files concurrently on the shared executor. Takes the options of :meth:`_run_all`."""
        return self._run_all(paths, str, lambda path: self.index_file(path, tags=tags, source=source), **kwargs)

    def _run_all(
        self,
        items: list[Any],
        path_of: Callable[[Any], str],
        work: Callable[[Any], IndexOutcome],
        *,
        progress: ProgressCallback | None = None,
        should_cancel: Callable[[], bool] | None = None,
        max_errors: int | None = None,
        tracker: ProgressTracker | None = None,
    ) -> IndexSummary:
        """Run *work* on every item. Items go in through a sliding window of 2 x workers, so a cancel takes
        effect quickly and memory stays bounded even on a 100 000-file run.
        """
        started = time.time()
        summary = IndexSummary(total=len(items))
        tracker = tracker or ProgressTracker(total=len(items))
        tracker.total = len(items)
        max_errors = self.settings.job_max_errors if max_errors is None else max_errors
        if not items:
            summary.elapsed_sec = time.time() - started
            return summary

        window = max(2, self.settings.effective_index_workers * 2)
        pending: dict[Future, str] = {}
        queue = collections.deque(items)
        storage_failure: StorageError | None = None

        def _submit_next() -> None:
            while queue and len(pending) < window:
                if should_cancel and should_cancel():
                    queue.clear()
                    return
                item = queue.popleft()
                path = path_of(item)
                tracker.start_item(os.path.basename(path))
                pending[self.executor.submit(work, item)] = path

        _submit_next()
        while pending:
            done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            for fut in done:
                path = pending.pop(fut)
                try:
                    outcome = fut.result()
                except StorageError as exc:
                    # storage is gone, no point failing every remaining file one at a time
                    logger.error("Storage failure during indexing: %s", exc)
                    storage_failure = storage_failure or exc
                    summary.errors.append({"file": path, "error": exc.message, "error_code": exc.code})
                    queue.clear()
                    outcome = None
                except Exception as exc:
                    logger.exception("Worker crashed on %s", path)
                    outcome = IndexOutcome(path, OUTCOME_FAILED, error=str(exc), error_code="internal_error")
                if outcome is not None:
                    self._record(summary, outcome, max_errors)
                    tracker.finish_item(outcome.status, os.path.basename(path))
                if progress:
                    try:
                        progress(path, outcome, tracker)
                    except Exception:
                        logger.exception("progress callback failed")
            _submit_next()
            if should_cancel and should_cancel() and queue:
                queue.clear()

        if should_cancel and should_cancel():
            summary.cancelled = True
        try:
            self.storage.flush()  # batched backends: write out whatever this run left in the buffer
        except StorageError as exc:
            storage_failure = storage_failure or exc
        summary.elapsed_sec = time.time() - started
        if storage_failure is not None:
            # raise so the caller sees the real cause: the job ends up failed and the CLI exits with an error
            raise StorageError(
                f"Indexing stopped after {summary.indexed} file(s): {storage_failure.message}",
                code=storage_failure.code,
                details={"indexed": summary.indexed, "failed": summary.failed, "duplicates": summary.duplicates},
            ) from storage_failure
        logger.info(
            "Indexing run finished: %d indexed, %d duplicates, %d failed of %d in %.1fs%s",
            summary.indexed,
            summary.duplicates,
            summary.failed,
            summary.total,
            summary.elapsed_sec,
            " (cancelled)" if summary.cancelled else "",
        )
        return summary

    @staticmethod
    def _record(summary: IndexSummary, outcome: IndexOutcome, max_errors: int) -> None:
        if outcome.status == OUTCOME_INDEXED:
            summary.indexed += 1
            if outcome.track is not None:
                summary.track_ids.append(outcome.track.track_id)
        elif outcome.status == OUTCOME_DUPLICATE:
            summary.duplicates += 1
            if len(summary.duplicates_of) < max_errors:
                summary.duplicates_of.append({"file": outcome.path, "duplicate_of": outcome.duplicate_of})
        else:
            summary.failed += 1
            if len(summary.errors) < max_errors:
                summary.errors.append({"file": outcome.path, "error": outcome.error, "error_code": outcome.error_code})

    def index_directory(self, directory: str, *, recursive: bool = True, **kwargs) -> IndexSummary:
        paths = find_media_files(directory, recursive=recursive)
        return self.index_paths(paths, **kwargs)
