"""Background job manager.

Long-running work (indexing uploads and folders) runs on a small thread pool
with a fixed number of workers. Jobs are thread-safe and cancellable, keep a
capped error list, and can be written out as JSON files so the history survives
a restart. A job that hadn't finished when its process ended comes back as
``interrupted``, and the application can start it again (:meth:`JobManager.take_unfinished`).

Several server processes may share one folder. Each holds a lock on a file named after itself, and every job
says which process it belongs to. So a process can tell the jobs of a dead neighbour, which it takes over, from
those of a live one, which it only shows.

The manager knows nothing about storage and pulls in nothing beyond the standard
library and the package's own utils, so other job types (re-indexing, exports,
transcription) can use it later on.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..utils.exceptions import ConflictError, JobError, NotFoundError
from ..utils.files import ProcessLock, write_atomic
from ..utils.logging import job_id_var

logger = logging.getLogger(__name__)

PENDING = "pending"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
INTERRUPTED = "interrupted"
TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED, INTERRUPTED})
ALL_STATUSES = (PENDING, RUNNING, COMPLETED, FAILED, CANCELLED, INTERRUPTED)


class JobCancelled(Exception):
    """Raised inside a runner to abort cooperatively."""


@dataclass
class Job:
    type: str
    label: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = PENDING
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    total: int = 0
    completed: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    current_item: str | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    cancel_requested: bool = False
    resume: dict[str, Any] | None = None  # what the application needs to start this job again; not shown to clients
    worker: str = ""  # the process that runs it
    attempts: int = 0  # times it was started and then not finished because the process died
    _on_discard: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    _future: Future | None = field(default=None, repr=False, compare=False)

    # ------------------------------------------------------------------ runner-facing API
    def should_cancel(self) -> bool:
        return self._cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise JobCancelled()

    def update(self, **fields: Any) -> None:
        with self._lock:
            for key, value in fields.items():
                if not hasattr(self, key) or key.startswith("_"):
                    raise AttributeError(key)
                setattr(self, key, value)

    def add_error(self, item: str, message: str, code: str | None = None, limit: int = 500) -> None:
        with self._lock:
            if len(self.errors) < limit:
                self.errors.append({"file": item, "error": message, "error_code": code})

    # ------------------------------------------------------------------ presentation
    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL

    def to_dict(self, include_errors: bool = True) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            started = self.started_at or self.created_at
            end = self.finished_at or now
            elapsed = max(end - started, 0.0)
            rate = (self.completed / elapsed) if (elapsed > 0 and self.completed) else 0.0
            remaining = max(self.total - self.completed, 0)
            eta = (remaining / rate) if (rate > 0 and self.status == RUNNING) else None
            percent = (100.0 * self.completed / self.total) if self.total else (100.0 if self.status == COMPLETED else 0.0)
            data: dict[str, Any] = {
                "job_id": self.id,
                "type": self.type,
                "label": self.label,
                "status": self.status,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "total": self.total,
                "completed": self.completed,
                "succeeded": self.succeeded,
                "failed": self.failed,
                "skipped": self.skipped,
                "current_item": self.current_item,
                "percent": round(percent, 1),
                "elapsed_sec": round(elapsed, 2),
                "eta_sec": None if eta is None else round(eta, 1),
                "rate_per_sec": round(rate, 3),
                "error_count": len(self.errors),
                "cancel_requested": self.cancel_requested,
                "result": self.result,
                "error": self.error,
                "meta": self.meta,
            }
            if include_errors:
                data["errors"] = list(self.errors)
            return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Job:
        job = cls(type=data.get("type", "unknown"), label=data.get("label", ""), id=data.get("job_id") or uuid.uuid4().hex)
        for key in (
            "status",
            "created_at",
            "started_at",
            "finished_at",
            "total",
            "completed",
            "succeeded",
            "failed",
            "skipped",
            "current_item",
            "result",
            "error",
            "meta",
            "cancel_requested",
            "resume",
            "worker",
            "attempts",
        ):
            if key in data and data[key] is not None:
                setattr(job, key, data[key])
        job.errors = list(data.get("errors") or [])
        return job


Runner = Callable[[Job], dict[str, Any] | None]


class JobManager:
    def __init__(
        self,
        max_concurrent_jobs: int = 2,
        history_limit: int = 200,
        persist_dir: str | None = None,
        max_errors: int = 500,
        max_queued: int = 1000,
    ):
        self.max_queued = max(1, int(max_queued))
        self.max_concurrent_jobs = max(1, int(max_concurrent_jobs))
        self.history_limit = max(1, int(history_limit))
        self.persist_dir = persist_dir
        self.max_errors = max_errors
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=self.max_concurrent_jobs, thread_name_prefix="audiofp-job")
        self._last_persist: dict[str, float] = {}
        self._closed = False
        self.worker_id = uuid.uuid4().hex
        self._worker_lock: ProcessLock | None = None
        self._unfinished: list[Job] = []
        self._seen_files: dict[str, float] = {}  # job files of other processes and when they last changed
        self._last_scan = 0.0
        if persist_dir:
            os.makedirs(persist_dir, exist_ok=True)
            self._worker_lock = ProcessLock(self._lock_path(self.worker_id))
            self._worker_lock.acquire()
            self._load_history()

    # ------------------------------------------------------------------ submission
    def submit(
        self,
        job_type: str,
        label: str,
        runner: Runner,
        *,
        total: int = 0,
        meta: dict[str, Any] | None = None,
        resume: dict[str, Any] | None = None,
        on_discard: Callable[[], None] | None = None,
        again: Job | None = None,
    ) -> Job:
        """Queue *runner*.

        *resume* is stored with the job, for starting it again after a restart. Pass the unfinished job as *again*
        then, and it keeps its id. *on_discard* is called if the job is cancelled before it ever ran.
        """
        if self._closed:
            raise JobError("The server is shutting down", http_status=503)
        job = Job(type=job_type, label=label, total=total, meta=meta or {}, resume=resume, worker=self.worker_id)
        if again is not None:
            job.id, job.created_at, job.attempts = again.id, again.created_at, again.attempts
        job._on_discard = on_discard
        with self._lock:
            waiting = sum(1 for j in self._jobs.values() if j.status == PENDING and j.worker == self.worker_id)
            if again is None and waiting >= self.max_queued:
                raise JobError(f"{waiting} jobs are already waiting. Try again when some of them are done.", code="queue_full", http_status=429)
            self._jobs[job.id] = job
            self._trim_history()
        self._persist(job, force=True)
        job._future = self._executor.submit(self._run, job, runner)
        logger.info("Job %s queued: %s (%s)", job.id, label, job_type)
        return job

    def _run(self, job: Job, runner: Runner) -> None:
        token = job_id_var.set(job.id)
        try:
            if job.should_cancel():
                self._stopped(job)
                return
            job.update(status=RUNNING, started_at=time.time(), attempts=job.attempts + 1)
            self._persist(job, force=True)
            result = runner(job)
            if job.should_cancel():
                self._stopped(job, ran=True)
                job.update(result=result)
            else:
                job.update(status=COMPLETED, result=result, finished_at=time.time())
            logger.info("Job %s %s in %.1fs", job.id, job.status, (job.finished_at or 0) - (job.started_at or 0))
        except JobCancelled:
            self._stopped(job, ran=True)
            logger.info("Job %s %s", job.id, job.status)
        except Exception as exc:
            logger.exception("Job %s failed", job.id)
            message = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
            job.update(status=FAILED, error=message, finished_at=time.time())
        finally:
            self._persist(job, force=True)
            with self._lock:
                self._trim_history()
            job_id_var.reset(token)

    def _stopped(self, job: Job, ran: bool = False) -> None:
        """Somebody cancelled the job, or the server is going down and the job can continue after the restart."""
        if job.cancel_requested or not self._closed:
            job.update(status=CANCELLED, finished_at=time.time())
            if not ran and job._on_discard is not None:
                job._on_discard()
        else:
            job.update(status=INTERRUPTED, error="The server was stopped before this job finished.", finished_at=time.time(), attempts=0)

    # ------------------------------------------------------------------ queries
    def get(self, job_id: str) -> Job:
        self._read_other_processes()
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise NotFoundError(f"Job '{job_id}' not found", details={"job_id": job_id})
        return job

    def list(self, status: str | None = None, job_type: str | None = None, limit: int | None = None) -> list[Job]:
        self._read_other_processes()
        with self._lock:
            self._trim_history()
            jobs = list(self._jobs.values())
        if status:
            wanted = set(status.split(","))
            if wanted == {"active"}:
                wanted = {PENDING, RUNNING}
            jobs = [j for j in jobs if j.status in wanted]
        if job_type:
            jobs = [j for j in jobs if j.type == job_type]
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs[:limit] if limit else jobs

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status in (PENDING, RUNNING))

    # ------------------------------------------------------------------ control
    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.is_terminal:
            raise ConflictError(f"Job is already {job.status}", details={"status": job.status})
        if job.worker != self.worker_id:
            raise ConflictError("Another server process runs this job, and only that one can cancel it. Try again.")
        job.update(cancel_requested=True)
        job._cancel_event.set()
        if job.status == PENDING and job._future is not None and job._future.cancel():
            self._stopped(job)
        self._persist(job, force=True)
        logger.info("Cancellation requested for job %s", job.id)
        return job

    def remove(self, job_id: str) -> None:
        job = self.get(job_id)
        if not job.is_terminal:
            raise ConflictError("This job is still running. Cancel it first.")
        with self._lock:
            self._jobs.pop(job_id, None)
        self._delete_file(job_id)

    def touch(self, job: Job) -> None:
        """Persist progress (throttled). Runners call this after updating counters."""
        self._persist(job, force=False)

    def take_unfinished(self) -> list[Job]:  # type: ignore[valid-type]
        """The jobs a previous process didn't finish, oldest first. Returns them once."""
        with self._lock:
            jobs, self._unfinished = self._unfinished, []
        return sorted(jobs, key=lambda j: j.created_at)

    def shutdown(self, wait: bool = False) -> None:
        self._closed = True
        with self._lock:
            active = [j for j in self._jobs.values() if not j.is_terminal and j.worker == self.worker_id]
        for job in active:
            job._cancel_event.set()
        self._executor.shutdown(wait=wait, cancel_futures=True)
        for job in active:
            if job.status == PENDING:
                self._stopped(job)
                self._persist(job, force=True)
        if wait and self._worker_lock is not None:
            self._worker_lock.release()
            self._remove_file(self._worker_lock.path)

    # ------------------------------------------------------------------ history / persistence
    def _trim_history(self) -> None:
        finished = sorted((j for j in self._jobs.values() if j.is_terminal), key=lambda j: j.finished_at or j.created_at)
        excess = len(finished) - self.history_limit
        for job in finished[: max(excess, 0)]:
            self._jobs.pop(job.id, None)
            self._delete_file(job.id)

    def _lock_path(self, worker: str) -> str:
        assert self.persist_dir
        return os.path.join(self.persist_dir, f"{worker}.lock")

    def _file_for(self, job_id: str) -> str | None:
        return os.path.join(self.persist_dir, f"{job_id}.json") if self.persist_dir else None

    def _persist(self, job: Job, force: bool) -> None:
        path = self._file_for(job.id)
        if not path:
            return
        now = time.time()
        if not force and now - self._last_persist.get(job.id, 0.0) < 2.0:
            return
        with self._lock:
            if job.id not in self._jobs:
                return  # deleted in the meantime, and writing it would bring it back
            self._last_persist[job.id] = now
            record = {**job.to_dict(), "resume": job.resume, "worker": job.worker, "attempts": job.attempts}
            try:
                write_atomic(path, json.dumps(record, ensure_ascii=False, default=str))
            except OSError as exc:
                logger.warning("Could not persist job %s: %s", job.id, exc)

    def _delete_file(self, job_id: str) -> None:
        path = self._file_for(job_id)
        if path:
            self._remove_file(path)
        self._last_persist.pop(job_id, None)

    @staticmethod
    def _remove_file(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def _read_file(self, name: str) -> Job | None:
        assert self.persist_dir
        try:
            with open(os.path.join(self.persist_dir, name), encoding="utf-8") as fh:
                data = json.load(fh)
            return Job.from_dict(data) if isinstance(data, dict) else None
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring unreadable job file %s: %s", name, exc)
            return None

    def _load_history(self) -> None:
        assert self.persist_dir
        loaded = 0
        dead: dict[str, ProcessLock | None] = {"": None}  # processes that are gone; we hold their locks while we take over
        alive: set[str] = set()
        for name in os.listdir(self.persist_dir):
            if not name.endswith(".json"):
                continue
            job = self._read_file(name)
            if job is None:
                continue
            self._jobs[job.id] = job
            if job.status in (PENDING, RUNNING) or (job.status == INTERRUPTED and job.resume):
                if job.worker not in dead and job.worker not in alive:
                    lock = ProcessLock(self._lock_path(job.worker))
                    if not os.path.exists(lock.path):
                        dead[job.worker] = None
                    elif lock.acquire():
                        dead[job.worker] = lock
                    else:
                        alive.add(job.worker)
                if job.worker in dead:
                    if job.status != INTERRUPTED:
                        job.error = "The server stopped before this job finished. Files already indexed were kept."
                    job.status = INTERRUPTED
                    job.finished_at = job.finished_at or time.time()
                    job.worker = self.worker_id
                    self._unfinished.append(job)
                    self._persist(job, force=True)
            loaded += 1
        for held in dead.values():
            if held is not None:
                held.release()
                self._remove_file(held.path)
        with self._lock:
            self._trim_history()
        if loaded:
            logger.info("Loaded %d job records from %s", loaded, self.persist_dir)

    def _read_other_processes(self) -> None:
        """Pick up what other server processes wrote since the last look. At most once a second."""
        now = time.time()
        if not self.persist_dir or now - self._last_scan < 1.0:
            return
        self._last_scan = now
        try:
            files = {entry.name: entry.stat().st_mtime for entry in os.scandir(self.persist_dir) if entry.name.endswith(".json")}
        except OSError:
            return
        for name, changed in files.items():
            with self._lock:
                known = self._jobs.get(name[:-5])
            if (known is not None and known.worker == self.worker_id) or self._seen_files.get(name) == changed:
                continue
            job = self._read_file(name)
            if job is not None and job.worker != self.worker_id:
                with self._lock:
                    self._jobs[job.id] = job
            self._seen_files[name] = changed
        with self._lock:
            for job in list(self._jobs.values()):
                if job.worker != self.worker_id and f"{job.id}.json" not in files:
                    del self._jobs[job.id]
        self._seen_files = {name: changed for name, changed in self._seen_files.items() if name in files}
