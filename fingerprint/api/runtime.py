"""The application runtime: one object that wires settings, storage, engine and jobs together.

The Flask app keeps a single :class:`Runtime` in ``app.extensions["audiofp"]``.
Route handlers stay thin: they parse the request, call a runtime method and
format the result. The CLI uses the same object without Flask.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .. import __version__, formats
from ..config import FINGERPRINT_ALGORITHM_VERSION, Settings
from ..core import MODES, Fingerprinter, Matcher, MatchOptions, TrackMatch, ffmpeg_info
from ..core.fingerprinter import Fingerprint
from ..core.matcher import MatchDiagnostics
from ..indexing import Indexer, find_media_files
from ..indexing.indexer import IndexOutcome, ProgressCallback
from ..indexing.progress import ProgressTracker
from ..jobs import Job, JobManager
from ..storage import StorageBackend, TrackRecord, create_storage
from ..utils.exceptions import AudioFPError, BusyError, ForbiddenError, ValidationError
from ..utils.files import ensure_dir, is_within, write_atomic
from .uploads import clear_incoming
from .validators import parse_choice, parse_float, parse_int

logger = logging.getLogger(__name__)

RESULT_LIST_LIMIT = 200  # entries kept per list in a job result
UPLOAD_FLUSH_SECONDS = 10.0
MAX_JOB_ATTEMPTS = 2  # a file that crashes the process would otherwise do it again at every start

RUNTIME_SETTING_KEYS = ("top_k", "min_score", "min_confidence", "mode")


@dataclass
class SearchResult:
    query: Fingerprint
    matches: list[TrackMatch]
    options: MatchOptions
    processing_ms: float
    truncated: bool = False
    filename: str = ""
    diagnostics: MatchDiagnostics = field(default_factory=MatchDiagnostics)


class Runtime:
    """*server* is False for the command line, which has no jobs and must not touch those of a running server."""

    def __init__(self, settings: Settings, storage: StorageBackend | None = None, server: bool = False):
        self.settings = settings
        self.started_at = time.time()
        ensure_dir(settings.data_dir)
        ensure_dir(settings.upload_dir_resolved)
        self.storage = storage or create_storage(settings)
        self.fingerprinter = Fingerprinter(settings)
        self.matcher = Matcher(settings)
        self.indexer = Indexer(settings, self.storage, self.fingerprinter)
        self.jobs = JobManager(
            max_concurrent_jobs=settings.max_concurrent_jobs,
            history_limit=settings.job_history_limit,
            persist_dir=settings.jobs_dir if settings.persist_jobs and server else None,
            max_errors=settings.job_max_errors,
            max_queued=settings.max_queued_jobs,
        )
        # Searches beyond the limit wait, but only so many that some server threads stay free for everything else.
        self._search_slots = threading.BoundedSemaphore(settings.effective_concurrent_searches)
        self._search_queue = threading.BoundedSemaphore(
            settings.effective_concurrent_searches + max(1, settings.server_threads - settings.effective_concurrent_searches - 2)
        )
        self._last_flush = time.monotonic()
        self._runtime_lock = threading.Lock()
        self._runtime_settings: dict[str, Any] = self._load_runtime_settings()
        self._closed = False
        logger.info(
            "AudioFP %s ready: storage=%s, workers=%d, ffmpeg=%s, fingerprint signature=%s",
            __version__,
            self.storage.backend_name,
            settings.effective_index_workers,
            "yes" if ffmpeg_info(settings.ffmpeg_binary).available else "no",
            settings.fingerprint_signature(),
        )

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Pick up where the last server process left off: jobs it didn't finish, tracks it lost when it was killed."""
        clear_incoming(self.settings)
        lost = self.storage.recover()
        if lost:
            self._start_recovery_job(lost)
        for job in self.jobs.take_unfinished():
            details = job.resume or {}
            if job.attempts >= MAX_JOB_ATTEMPTS:
                logger.error("Job %s (%s) was running %d times when the server died, so it is not started again", job.id, job.label, job.attempts)
                continue
            try:
                if job.type == "upload" and os.path.isfile(details.get("path", "")):
                    self._submit_upload(details, again=job)
                elif job.type == "directory" and os.path.isdir(details.get("directory", "")):
                    self._submit_directory(details, again=job)
            except AudioFPError as exc:
                logger.warning("Could not continue job %s: %s", job.id, exc)

    def _start_recovery_job(self, lost: list[TrackRecord]) -> None:
        def run(job: Job) -> dict[str, Any]:
            return self.indexer.reindex_tracks(lost, progress=self._progress_into(job), should_cancel=job.should_cancel).to_dict(limit=RESULT_LIST_LIMIT)

        self.jobs.submit("recovery", f"{len(lost)} track(s) lost when the server was killed", run, total=len(lost))

    def close(self) -> None:
        """Stop background jobs at the next file boundary, flush buffered fingerprints and release storage.

        Safe to call more than once: ``audiofp serve`` calls it on shutdown (SIGINT/SIGTERM) and ``atexit`` calls it again.
        """
        if self._closed:
            return
        self._closed = True
        logger.info("Shutting down: stopping jobs and flushing storage")
        try:
            # running jobs see their cancel flag, finish the files already in flight (a bounded amount of
            # work) and write a 'cancelled' record. Wait for that before closing the storage under them.
            self.jobs.shutdown(wait=True)
        finally:
            self.indexer.close()
            self.storage.close()

    # ------------------------------------------------------------------ runtime-adjustable search defaults
    def _load_runtime_settings(self) -> dict[str, Any]:
        defaults = {
            "top_k": self.settings.top_k,
            "min_score": self.settings.min_score,
            "min_confidence": self.settings.min_confidence,
            "mode": "identify",
        }
        path = self.settings.runtime_settings_path
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    stored = json.load(fh)
                if not isinstance(stored, dict):
                    raise ValueError("expected a JSON object")
                # Older versions wrote settings that no longer exist. Those are skipped, the rest has to be valid.
                defaults.update(self._clean_runtime_settings({k: v for k, v in stored.items() if k in RUNTIME_SETTING_KEYS}))
            except (OSError, ValueError, ValidationError) as exc:
                logger.warning("Ignoring the runtime settings file %s: %s", path, exc)
        return defaults

    def _clean_runtime_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Validate and convert. Raises :class:`ValidationError` for anything a search couldn't use."""
        clean: dict[str, Any] = {}
        if "top_k" in changes:
            clean["top_k"] = parse_int(changes, "top_k", minimum=1, maximum=self.settings.max_top_k)
        if "min_score" in changes:
            clean["min_score"] = parse_float(changes, "min_score", minimum=1.0, maximum=1e6)
        if "min_confidence" in changes:
            clean["min_confidence"] = parse_float(changes, "min_confidence", minimum=0.0, maximum=1.0)
        if "mode" in changes:
            clean["mode"] = parse_choice(changes, "mode", MODES)
        empty = [key for key, value in clean.items() if value is None]
        if empty:
            raise ValidationError(f"No value given for: {', '.join(empty)}")
        return clean

    def get_runtime_settings(self) -> dict[str, Any]:
        with self._runtime_lock:
            return dict(self._runtime_settings)

    def update_runtime_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        unknown = set(changes) - set(RUNTIME_SETTING_KEYS)
        if unknown:
            raise ValidationError(f"Unknown setting(s): {', '.join(sorted(unknown))}", details={"allowed": list(RUNTIME_SETTING_KEYS)})
        clean = self._clean_runtime_settings(changes)
        with self._runtime_lock:
            self._runtime_settings.update(clean)
            snapshot = dict(self._runtime_settings)
        try:
            write_atomic(self.settings.runtime_settings_path, json.dumps(snapshot, indent=2))
        except OSError as exc:
            logger.warning("Could not persist runtime settings: %s", exc)
        return snapshot

    def match_options(self, **overrides: Any) -> MatchOptions:
        base = self.get_runtime_settings()
        merged = {**base, **{k: v for k, v in overrides.items() if v is not None}}
        return MatchOptions.from_settings(self.settings, **merged)

    # ------------------------------------------------------------------ search
    def search_file(self, path: str, filename: str = "", **overrides: Any) -> SearchResult:
        options = self.match_options(**overrides)
        if not self._search_queue.acquire(blocking=False):
            raise BusyError("Too many searches are running. Try again in a few seconds.")
        try:
            with self._search_slots:
                return self._search_file(path, filename, options)
        finally:
            self._search_queue.release()

    def _search_file(self, path: str, filename: str, options: MatchOptions) -> SearchResult:
        started = time.perf_counter()
        query = self.fingerprinter.fingerprint_file(path, query=True, max_seconds=self.settings.max_query_seconds, display_name=filename or None)
        truncated = query.duration_sec >= self.settings.max_query_seconds - 0.5
        matches, diagnostics = self.matcher.search(query, self.storage, options)
        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "Search %s: %.1fs audio, %d hashes, %d match(es) in %.0f ms [mode=%s]",
            filename or os.path.basename(path),
            query.duration_sec,
            query.num_hashes,
            len(matches),
            elapsed_ms,
            options.mode,
        )
        return SearchResult(
            query=query, matches=matches, options=options, processing_ms=elapsed_ms, truncated=truncated, filename=filename, diagnostics=diagnostics
        )

    # ------------------------------------------------------------------ indexing jobs
    def start_upload_job(self, saved_path: str, original_name: str, *, title: str | None, artist: str | None, tags: Any, metadata: dict | None) -> Job:
        return self._submit_upload({"path": saved_path, "name": original_name, "title": title, "artist": artist, "tags": tags, "metadata": metadata})

    def _submit_upload(self, details: dict[str, Any], again: Job | None = None) -> Job:
        """*details* is all it takes to run the job, so it can be stored and used again after a restart."""
        path, name = details["path"], details["name"]

        def run(job: Job) -> dict[str, Any]:
            job.update(current_item=name, total=1)
            outcome = self.indexer.index_file(
                path,
                title=details["title"],
                artist=details["artist"],
                tags=details["tags"],
                metadata=details["metadata"],
                source="upload",
                original_filename=name,
            )
            if outcome.status == "duplicate" and outcome.track is not None and outcome.track.filepath == os.path.abspath(path):
                outcome.status, outcome.duplicate_of = "indexed", None  # this very upload, from before a restart
            job.update(completed=1, current_item=None)
            if outcome.status == "indexed":
                job.update(succeeded=1)
            elif outcome.status == "duplicate":
                job.update(skipped=1)
                self._discard_upload(path, "duplicate")
            else:
                job.update(failed=1)
                job.add_error(name, outcome.error or "unknown error", outcome.error_code, self.settings.job_max_errors)
                if not self.settings.keep_failed_uploads:
                    self._discard_upload(path, "failed")
            self._flush_uploads()
            result = outcome.to_dict()
            if outcome.track is not None:
                result["track"] = outcome.track.to_dict()
            return result

        return self.jobs.submit(
            "upload", name, run, total=1, meta={"filename": name}, resume=details, on_discard=lambda: self._discard_upload(path, "cancelled"), again=again
        )

    def _flush_uploads(self) -> None:
        """Write to disk after the last upload in the queue, and every few seconds while more are coming.

        Every flush touches as many pages of the database as it has hashes. One per file would be most of the work.
        """
        if self.jobs.active_count() <= 1 or time.monotonic() - self._last_flush > UPLOAD_FLUSH_SECONDS:
            self.storage.flush()
            self._last_flush = time.monotonic()

    def _discard_upload(self, path: str, reason: str) -> None:
        if is_within(path, self.settings.upload_dir_resolved):
            try:
                os.remove(path)
                logger.debug("Removed %s upload %s", reason, path)
            except OSError:  # pragma: no cover
                pass

    def check_directory_allowed(self, directory: str) -> None:
        settings = self.settings
        if not settings.allow_directory_indexing:
            raise ForbiddenError("Directory indexing is disabled on this server (AUDIOFP_ALLOW_DIRECTORY_INDEXING=false).")
        roots = settings.index_roots
        if roots:
            if not any(is_within(directory, root) for root in roots):
                raise ForbiddenError(
                    "That directory is outside the folders this server may index.",
                    details={"allowed_roots": roots},
                )
        elif settings.is_production:
            raise ForbiddenError(
                "In production, directory indexing requires AUDIOFP_INDEX_ROOTS to list the folders the server may read.",
            )

    def _find_allowed_files(self, directory: str, recursive: bool) -> list[str]:
        """Media files below *directory*, without links that lead out of the folders this server may read."""
        roots = self.settings.index_roots or [directory]
        return [p for p in find_media_files(directory, recursive=recursive) if not os.path.islink(p) or any(is_within(p, root) for root in roots)]

    def start_directory_job(self, directory: str, *, recursive: bool = True, tags: Any = None) -> tuple[Job, int]:
        return self._submit_directory({"directory": directory, "recursive": recursive, "tags": tags})

    def _submit_directory(self, details: dict[str, Any], again: Job | None = None) -> tuple[Job, int]:
        directory, recursive = details["directory"], details["recursive"]
        self.check_directory_allowed(directory)
        paths = self._find_allowed_files(directory, recursive)
        if not paths:
            raise ValidationError(
                "No supported audio or video files were found in that directory.",
                details={"directory": directory, "supported": formats.describe_formats()},
            )

        def run(job: Job) -> dict[str, Any]:
            job.update(total=len(paths))
            summary = self.indexer.index_paths(
                paths, tags=details["tags"], source="directory", progress=self._progress_into(job), should_cancel=job.should_cancel
            )
            job.update(current_item=None)
            return {**summary.to_dict(limit=RESULT_LIST_LIMIT), "directory": directory}

        meta = {"directory": directory, "recursive": recursive}
        job = self.jobs.submit("directory", directory, run, total=len(paths), meta=meta, resume=details, again=again)
        return job, len(paths)

    def _progress_into(self, job: Job) -> ProgressCallback:
        def on_progress(path: str, outcome: IndexOutcome | None, tracker: ProgressTracker) -> None:
            snap = tracker.snapshot()
            job.update(completed=snap.completed, succeeded=snap.succeeded, failed=snap.failed, skipped=snap.skipped, current_item=snap.current_item)
            if outcome is not None and outcome.status == "failed":
                job.add_error(path, outcome.error or "unknown error", outcome.error_code, self.settings.job_max_errors)
            self.jobs.touch(job)

        return on_progress

    # ------------------------------------------------------------------ info / health
    def health(self) -> dict[str, Any]:
        storage_ok = self.storage.health_check()
        ff = ffmpeg_info(self.settings.ffmpeg_binary)
        return {
            "status": "ok" if storage_ok else "degraded",
            "version": __version__,
            "uptime_sec": round(time.time() - self.started_at, 1),
            "storage": {"type": self.storage.backend_name, "ok": storage_ok},
            "ffmpeg": {"available": ff.available, "version": ff.version},
            "jobs": {"active": self.jobs.active_count()},
            "fingerprint": {"algorithm_version": FINGERPRINT_ALGORITHM_VERSION, "signature": self.settings.fingerprint_signature()},
            "timestamp": time.time(),
        }

    def info(self) -> dict[str, Any]:
        s = self.settings
        ff = ffmpeg_info(self.settings.ffmpeg_binary)
        return {
            "version": __version__,
            "profile": s.profile,
            "storage_type": self.storage.backend_name,
            "ffmpeg": {"available": ff.available, "version": ff.version, "path": ff.path},
            "formats": formats.describe_formats(),
            "limits": {
                "max_upload_mb": s.max_upload_mb,
                "max_query_seconds": s.max_query_seconds,
                "max_top_k": s.max_top_k,
                "max_occurrences_per_track": s.max_occurrences_per_track,
            },
            "features": {
                "directory_indexing": s.allow_directory_indexing and (bool(s.index_roots) or not s.is_production),
                "index_roots": s.index_roots,
                "auth_required": bool(s.api_key),
                "search_key": bool(s.search_key),
                "dedupe": s.dedupe,
            },
            "fingerprint": s.fingerprint_params() | {"signature": s.fingerprint_signature()},
            "defaults": self.get_runtime_settings(),
            "frame_seconds": s.hop_length / s.sample_rate,
        }
