"""SQLite storage backend, the default. One machine, no server to run.

Design notes
------------
* One connection per thread (``threading.local``; connections of threads that
  have exited are closed lazily) and WAL journal mode. A process-wide write
  lock makes concurrent indexing workers queue and keeps them from fighting
  over ``SQLITE_BUSY``.
* ``fingerprints`` is a ``WITHOUT ROWID`` table whose primary key is
  ``(hash_value, track_ref, time_offset)``: a single clustered B-tree that is
  both the storage and the lookup index. There is no secondary index to keep,
  and it takes half the disk of the v1 layout.
* Writes are batched. Inserting one track's hashes touches a random leaf page
  per hash, so on a large library every track would rewrite hundreds of MB of
  B-tree. Fingerprints are therefore buffered in memory (``write_batch_rows``)
  and written in one sorted transaction, which visits each leaf once per
  batch. The buffer is searched too, so a track is matchable the moment it is
  added, and it stays searchable while it is being written. ``flush()`` runs
  when the buffer fills, at the end of an indexing run and on ``close()``. A
  track row carries ``flushed=0`` until its hashes are on disk. After an
  unclean shutdown ``recover()`` returns those tracks, and the server or the
  next ``audiofp index`` run indexes them again from their files.
* Only one process at a time may buffer. It holds a lock on ``<database>.lock``
  for as long as it runs. The operating system lets go of the lock when the
  process dies, so a leftover file means nothing. A second process, say
  ``audiofp stats`` next to a running server, sees that the lock is taken. It
  leaves unflushed tracks alone, because they are in the other one's buffer,
  and writes its own tracks straight to disk.
* Track refs are never reused, so rows that outlive their track can't end up
  belonging to a new one. Matches on a ref without a track are dropped.
* A lookup sends all query hashes in one statement and gets one packed string
  per hash back, which numpy parses in one go. A Python tuple for every row
  would take most of the search time. Hashes that occur more than
  ``max_rows_per_hash`` times in the library ("stop words": hold-music loops,
  test tones) are skipped after reading that many rows. They carry almost no
  information but would multiply the vote count.
* Deleting a track removes its row at once and leaves its fingerprints for
  later. They are found by hash, not by track, so removing them means reading
  the whole table. That happens when enough of them have piled up, or with
  ``audiofp db vacuum``. Until then searches ignore them.
* ``get_stats`` only touches the small ``tracks`` table and never scans the
  fingerprint table, so the UI can poll it freely.
* The schema is versioned with ``PRAGMA user_version``. A v1 database (from
  AudioFP 1.x) is detected and rejected with a clear message because the hash
  layout changed.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from typing import Any

import numpy as np

from ..utils.exceptions import FingerprintCompatibilityError, StorageError
from ..utils.files import ProcessLock
from .base import StorageBackend, TrackRecord, normalize_tags, validate_track_changes

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 4
INSERT_SLICE = 200_000  # rows converted to Python tuples at a time (bounds transient memory)

# Fingerprints of deleted tracks are removed once there are this many of them and they make up this share of the
# table. A scan of the first million rows takes well under a second.
PURGE_MIN_ROWS = 1_000_000
PURGE_SHARE = 0.1

_TRACK_COLUMNS = (
    "ref",
    "track_id",
    "title",
    "artist",
    "filename",
    "filepath",
    "content_hash",
    "duration",
    "num_peaks",
    "num_hashes",
    "source_type",
    "file_size",
    "indexed_at",
    "tags",
    "metadata",
    "signature",
)
_SELECT_TRACK = f"SELECT {', '.join(_TRACK_COLUMNS)} FROM tracks"


class SQLiteStore(StorageBackend):
    backend_name = "sqlite"

    _SCHEMA_V2 = (
        """
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tracks (
            ref          INTEGER PRIMARY KEY,
            track_id     TEXT NOT NULL UNIQUE,
            title        TEXT NOT NULL DEFAULT '',
            artist       TEXT NOT NULL DEFAULT '',
            filename     TEXT NOT NULL DEFAULT '',
            filepath     TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL DEFAULT '',
            duration     REAL NOT NULL DEFAULT 0,
            num_peaks    INTEGER NOT NULL DEFAULT 0,
            num_hashes   INTEGER NOT NULL DEFAULT 0,
            source_type  TEXT NOT NULL DEFAULT 'audio',
            file_size    INTEGER NOT NULL DEFAULT 0,
            indexed_at   REAL NOT NULL,
            tags         TEXT NOT NULL DEFAULT '[]',
            metadata     TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_tracks_content_hash ON tracks (content_hash)",
        "CREATE INDEX IF NOT EXISTS idx_tracks_filepath ON tracks (filepath)",
        "CREATE INDEX IF NOT EXISTS idx_tracks_indexed_at ON tracks (indexed_at)",
        """
        CREATE TABLE IF NOT EXISTS fingerprints (
            hash_value  INTEGER NOT NULL,
            track_ref   INTEGER NOT NULL,
            time_offset INTEGER NOT NULL,
            PRIMARY KEY (hash_value, track_ref, time_offset)
        ) WITHOUT ROWID
        """,
    )
    # v3: a per-track flag telling whether its fingerprints have reached the disk (batched writes).
    _SCHEMA_V3 = ("ALTER TABLE tracks ADD COLUMN flushed INTEGER NOT NULL DEFAULT 1",)
    # v4: which fingerprint parameters a track was made with (for re-indexing), refs that are never reused, and
    # deleted tracks whose fingerprints are still in the table.
    _SCHEMA_V4 = (
        "ALTER TABLE tracks ADD COLUMN signature TEXT NOT NULL DEFAULT ''",
        "INSERT OR REPLACE INTO meta (key, value) SELECT 'next_ref', COALESCE(MAX(ref), 0) + 1 FROM tracks",
        "CREATE TABLE IF NOT EXISTS deleted_tracks (ref INTEGER PRIMARY KEY, num_hashes INTEGER NOT NULL)",
    )

    def __init__(
        self,
        db_path: str,
        cache_mb: int = 64,
        mmap_mb: int = 256,
        timeout: float = 60.0,
        write_batch_rows: int = 2_000_000,
    ):
        if db_path == ":memory:":
            raise StorageError("SQLite ':memory:' databases are per-connection and cannot be shared between threads; use AUDIOFP_STORAGE_TYPE=memory instead.")
        self.db_path = db_path
        self.cache_mb = int(cache_mb)
        self.mmap_mb = int(mmap_mb)
        self.timeout = float(timeout)
        self.write_batch_rows = max(0, int(write_batch_rows))
        self._local = threading.local()
        self._write_lock = threading.RLock()
        # (owning thread, connection) pairs; connections of threads that have exited are closed lazily
        self._connections: list[tuple[threading.Thread, sqlite3.Connection]] = []
        self._connections_lock = threading.Lock()
        # Write buffer: (track ref, hashes, times) per track not yet on disk. Changed only with both locks held.
        self._pending: list[tuple[int, np.ndarray, np.ndarray]] = []
        self._pending_rows = 0
        self._pending_lock = threading.Lock()
        self._lost: list[TrackRecord] = []
        directory = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(directory, exist_ok=True)
        self._process_lock = ProcessLock(db_path + ".lock")
        try:
            self._init_schema()
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------------ connections
    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=self.timeout, isolation_level=None)
        except sqlite3.Error as exc:
            raise StorageError(f"Could not open SQLite database '{self.db_path}': {exc}") from exc
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(f"PRAGMA cache_size=-{max(self.cache_mb, 1) * 1024}")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute(f"PRAGMA mmap_size={max(self.mmap_mb, 0) * 1024 * 1024}")
        conn.execute(f"PRAGMA busy_timeout={int(self.timeout * 1000)}")
        conn.execute("PRAGMA journal_size_limit=67108864")  # give the disk space back after a large flush
        with self._connections_lock:
            self._prune_dead_connections()
            self._connections.append((threading.current_thread(), conn))
        return conn

    def _prune_dead_connections(self) -> None:
        """Close connections whose owning thread has exited (call with _connections_lock held)."""
        alive: list[tuple[threading.Thread, sqlite3.Connection]] = []
        for thread, conn in self._connections:
            if thread.is_alive():
                alive.append((thread, conn))
            else:
                try:
                    conn.close()
                except sqlite3.Error:  # pragma: no cover (defensive)
                    pass
        self._connections = alive

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def close(self) -> None:
        try:
            self.flush()
        except StorageError as exc:  # pragma: no cover (disk problems at shutdown)
            logger.error("Could not flush pending fingerprints on close: %s", exc)
        with self._connections_lock:
            conns, self._connections = self._connections, []
        for _thread, conn in conns:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover (defensive)
                pass
        self._local = threading.local()
        self._process_lock.release()

    @property
    def open_connections(self) -> int:
        with self._connections_lock:
            self._prune_dead_connections()
            return len(self._connections)

    @property
    def pending_rows(self) -> int:
        with self._pending_lock:
            return self._pending_rows

    # ------------------------------------------------------------------ schema
    def _init_schema(self) -> None:
        conn = self._conn()
        with self._write_lock:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version == 0 and "songs" in tables and "meta" not in tables:
                raise FingerprintCompatibilityError(
                    f"'{self.db_path}' was created by AudioFP 1.x and can't be upgraded. Point AUDIOFP_SQLITE_PATH at a new file (or delete "
                    "the old one) and index your library again.",
                    details={"db_path": self.db_path, "schema_version": int(version)},
                )
            if version > SCHEMA_VERSION:
                raise StorageError(f"'{self.db_path}' uses schema version {version}, newer than this AudioFP supports ({SCHEMA_VERSION}). Upgrade AudioFP.")
            if version < SCHEMA_VERSION:
                self._migrate(conn)

    def _take_ownership(self, conn: sqlite3.Connection) -> bool:
        """Become the process that may buffer writes, if no other one is. Call with the write lock held."""
        if self._process_lock.held:
            return True
        if not self._process_lock.acquire():
            return False
        self._collect_lost(conn)  # nobody else is alive, so whatever is unflushed is lost
        return True

    def recover(self) -> list[TrackRecord]:
        with self._write_lock:
            self._take_ownership(self._conn())
            lost, self._lost = self._lost, []
        return lost

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Apply the missing schema steps in one transaction."""
        try:
            conn.execute("BEGIN IMMEDIATE")
            from_version = int(conn.execute("PRAGMA user_version").fetchone()[0])  # another process may have been faster
            if from_version < 2:
                for statement in self._SCHEMA_V2:
                    conn.execute(statement)
            if from_version < 3:  # also runs for fresh databases: v2 created `tracks` without the column
                for statement in self._SCHEMA_V3:
                    conn.execute(statement)
            if from_version < 4:
                for statement in self._SCHEMA_V4:
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover (already rolled back)
                pass
            raise StorageError(f"Schema migration failed: {exc}") from exc
        logger.info("SQLite schema initialised (version %d) at %s", SCHEMA_VERSION, self.db_path)

    def _collect_lost(self, conn: sqlite3.Connection) -> None:
        """Set aside the tracks whose fingerprints never reached the disk because the process died before a flush."""
        try:
            # A flush writes the rows and sets the flag in one transaction, so these tracks have no rows to remove.
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(f"{_SELECT_TRACK} WHERE flushed=0").fetchall()
            conn.execute("DELETE FROM tracks WHERE flushed=0")
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            self._rollback(conn)
            raise StorageError(f"Could not check for lost tracks: {exc}") from exc
        self._lost += [self._row_to_record(row) for row in rows]
        if rows:
            logger.warning("%d track(s) were lost from memory when AudioFP was killed and have to be indexed again", len(rows))

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str) -> str | None:
        row = self._conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._write_lock:
            self._conn().execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # ------------------------------------------------------------------ tracks
    @staticmethod
    def _row_to_record(row: sqlite3.Row | tuple) -> TrackRecord:
        data = dict(zip(_TRACK_COLUMNS, row))
        data["tags"] = json.loads(data.get("tags") or "[]")
        data["metadata"] = json.loads(data.get("metadata") or "{}")
        return TrackRecord(**data)

    def add_track(self, record: TrackRecord, hashes: np.ndarray, times: np.ndarray) -> TrackRecord:
        hashes = np.ascontiguousarray(hashes, dtype=np.int64)
        times = np.ascontiguousarray(times, dtype=np.int64)
        if hashes.shape != times.shape:
            raise StorageError("hashes and times must have the same length")
        record.tags = normalize_tags(record.tags)

        conn = self._conn()
        with self._write_lock:
            buffered = bool(self.write_batch_rows and hashes.size and self._take_ownership(conn))
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT ref FROM tracks WHERE track_id=?", (record.track_id,)).fetchone()
                if existing:
                    self._delete_refs(conn, [int(existing[0])])
                ref = int(conn.execute("SELECT value FROM meta WHERE key='next_ref'").fetchone()[0])
                conn.execute("UPDATE meta SET value=? WHERE key='next_ref'", (str(ref + 1),))
                conn.execute(
                    """
                    INSERT INTO tracks (ref, track_id, title, artist, filename, filepath, content_hash, duration, num_peaks,
                                        num_hashes, source_type, file_size, indexed_at, tags, metadata, signature, flushed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ref,
                        record.track_id,
                        record.title,
                        record.artist,
                        record.filename,
                        record.filepath,
                        record.content_hash,
                        float(record.duration),
                        int(record.num_peaks),
                        int(hashes.size),
                        record.source_type,
                        int(record.file_size),
                        float(record.indexed_at),
                        json.dumps(record.tags),
                        json.dumps(record.metadata, default=str),
                        record.signature,
                        0 if buffered else 1,
                    ),
                )
                if hashes.size and not buffered:
                    self._insert_rows(conn, hashes, np.full(hashes.size, ref, dtype=np.int64), times)
                conn.execute("COMMIT")
            except (sqlite3.Error, UnicodeError) as exc:
                self._rollback(conn)
                raise StorageError(f"Failed to store track '{record.filename}': {exc}") from exc

            record.ref = ref
            record.num_hashes = int(hashes.size)
            if existing:
                self._drop_pending([int(existing[0])])
            if buffered:
                with self._pending_lock:
                    self._pending.append((ref, hashes, times))
                    self._pending_rows += int(hashes.size)
                    full = self._pending_rows >= self.write_batch_rows
                if full:
                    self.flush()
        return record

    @staticmethod
    def _rollback(conn: sqlite3.Connection) -> None:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:  # nothing to roll back, BEGIN itself failed
            pass

    # ------------------------------------------------------------------ batched writes
    def _drop_pending(self, refs: Iterable[int]) -> None:
        gone = set(refs)
        with self._pending_lock:
            kept = [item for item in self._pending if item[0] not in gone]
            if len(kept) != len(self._pending):
                self._pending = kept
                self._pending_rows = int(sum(h.size for _r, h, _t in kept))

    @staticmethod
    def _insert_rows(conn: sqlite3.Connection, hashes: np.ndarray, refs: np.ndarray, times: np.ndarray) -> None:
        """Insert rows in key order, converting to Python objects one slice at a time."""
        order = np.lexsort((times, refs, hashes))
        hashes, refs, times = hashes[order], refs[order], times[order]
        for start in range(0, hashes.size, INSERT_SLICE):
            stop = start + INSERT_SLICE
            conn.executemany(
                "INSERT OR IGNORE INTO fingerprints (hash_value, track_ref, time_offset) VALUES (?, ?, ?)",
                zip(hashes[start:stop].tolist(), refs[start:stop].tolist(), times[start:stop].tolist()),
            )

    def flush(self) -> int:
        """Write buffered fingerprints to disk in one sorted transaction. Returns rows written."""
        with self._write_lock:
            # The batch stays in the buffer until it is committed, so searches find these tracks the whole time.
            # Nothing can be added or dropped meanwhile, that takes the write lock.
            with self._pending_lock:
                pending = list(self._pending)
            if not pending:
                return 0
            hashes = np.concatenate([h for _r, h, _t in pending])
            refs = np.concatenate([np.full(h.size, r, dtype=np.int64) for r, h, _t in pending])
            times = np.concatenate([t for _r, _h, t in pending])
            conn = self._conn()
            started = time.time()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._insert_rows(conn, hashes, refs, times)
                for start in range(0, len(pending), 500):
                    chunk = [r for r, _h, _t in pending[start : start + 500]]
                    conn.execute(f"UPDATE tracks SET flushed=1 WHERE ref IN ({','.join('?' * len(chunk))})", chunk)
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback(conn)  # the rows are still in the buffer, the next flush tries again
                raise StorageError(f"Failed to write {hashes.size} fingerprints: {exc}") from exc
            with self._pending_lock:
                self._pending, self._pending_rows = [], 0
            logger.info("Flushed %d fingerprints for %d track(s) in %.1fs", hashes.size, len(pending), time.time() - started)
            return int(hashes.size)

    def get_track(self, track_id: str) -> TrackRecord | None:
        row = self._conn().execute(f"{_SELECT_TRACK} WHERE track_id=?", (track_id,)).fetchone()
        return self._row_to_record(row) if row else None

    def get_tracks_by_ref(self, refs: Iterable[int]) -> dict[int, TrackRecord]:
        refs = [int(r) for r in refs]
        if not refs:
            return {}
        out: dict[int, TrackRecord] = {}
        conn = self._conn()
        for i in range(0, len(refs), 500):
            chunk = refs[i : i + 500]
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(f"{_SELECT_TRACK} WHERE ref IN ({placeholders})", chunk):
                rec = self._row_to_record(row)
                out[int(rec.ref)] = rec
        return out

    def find_by_content_hash(self, content_hash: str) -> TrackRecord | None:
        if not content_hash:
            return None
        row = self._conn().execute(f"{_SELECT_TRACK} WHERE content_hash=? ORDER BY indexed_at LIMIT 1", (content_hash,)).fetchone()
        return self._row_to_record(row) if row else None

    def find_by_filepath(self, filepath: str) -> TrackRecord | None:
        if not filepath:
            return None
        row = self._conn().execute(f"{_SELECT_TRACK} WHERE filepath=? ORDER BY indexed_at LIMIT 1", (filepath,)).fetchone()
        return self._row_to_record(row) if row else None

    @staticmethod
    def _like(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def list_tracks(self, *, query=None, sort="indexed_at", order="desc", offset=0, limit=50, source_type=None, tag=None):
        sort_field, desc = self._sort_key(sort, order)
        where: list[str] = []
        params: list[Any] = []
        if query:
            like = self._like(query.strip())
            where.append("(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\' OR filename LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')")
            params += [like, like, like, like]
        if source_type:
            where.append("source_type=?")
            params.append(source_type)
        if tag:
            where.append("tags LIKE ? ESCAPE '\\'")
            params.append(self._like(json.dumps(tag.strip().lower())))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        collate = " COLLATE NOCASE" if sort_field in ("title", "artist", "filename") else ""
        direction = "DESC" if desc else "ASC"
        conn = self._conn()
        total = conn.execute(f"SELECT COUNT(*) FROM tracks{clause}", params).fetchone()[0]
        sql = f"{_SELECT_TRACK}{clause} ORDER BY {sort_field}{collate} {direction}, ref {direction}"
        if limit:
            sql += " LIMIT ? OFFSET ?"
            params = params + [int(limit), int(offset)]
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params = params + [int(offset)]
        rows = conn.execute(sql, params).fetchall()
        return [self._row_to_record(r) for r in rows], int(total)

    def update_track(self, track_id: str, changes: dict[str, Any]) -> TrackRecord:
        clean = validate_track_changes(changes)
        with self._write_lock:
            self.require_track(track_id)
            if clean:
                sets, params = [], []
                for key, value in clean.items():
                    sets.append(f"{key}=?")
                    params.append(json.dumps(value) if key in ("tags", "metadata") else value)
                params.append(track_id)
                self._conn().execute(f"UPDATE tracks SET {', '.join(sets)} WHERE track_id=?", params)
        return self.require_track(track_id)

    def delete_track(self, track_id: str) -> bool:
        return self.delete_tracks([track_id]) == 1

    def delete_tracks(self, track_ids: Iterable[str]) -> int:
        ids = list(track_ids)
        if not ids:
            return 0
        conn = self._conn()
        with self._write_lock:
            refs: list[int] = []
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                refs += [int(r[0]) for r in conn.execute(f"SELECT ref FROM tracks WHERE track_id IN ({','.join('?' * len(chunk))})", chunk)]
            if not refs:
                return 0
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._delete_refs(conn, refs)
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback(conn)
                raise StorageError(f"Delete failed: {exc}") from exc
            self._drop_pending(refs)
            self._purge_if_worthwhile(conn)
        return len(refs)

    @staticmethod
    def _delete_refs(conn: sqlite3.Connection, refs: list[int]) -> None:
        for i in range(0, len(refs), 500):
            chunk = refs[i : i + 500]
            placeholders = ",".join("?" * len(chunk))
            conn.execute(f"INSERT OR IGNORE INTO deleted_tracks SELECT ref, num_hashes FROM tracks WHERE ref IN ({placeholders}) AND flushed=1", chunk)
            conn.execute(f"DELETE FROM tracks WHERE ref IN ({placeholders})", chunk)

    def _purge_if_worthwhile(self, conn: sqlite3.Connection) -> None:
        dead = int(conn.execute("SELECT COALESCE(SUM(num_hashes), 0) FROM deleted_tracks").fetchone()[0])
        live = int(conn.execute("SELECT COALESCE(SUM(num_hashes), 0) FROM tracks").fetchone()[0])
        if dead + live <= PURGE_MIN_ROWS or dead >= PURGE_SHARE * (dead + live):
            self.purge_deleted()

    def purge_deleted(self) -> int:
        """Remove the fingerprints of deleted tracks. Reads the whole table once. Returns the rows removed."""
        conn = self._conn()
        with self._write_lock:
            if conn.execute("SELECT 1 FROM deleted_tracks LIMIT 1").fetchone() is None:
                return 0
            try:
                conn.execute("BEGIN IMMEDIATE")
                removed = conn.execute("DELETE FROM fingerprints WHERE track_ref IN (SELECT ref FROM deleted_tracks)").rowcount
                conn.execute("DELETE FROM deleted_tracks")
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback(conn)
                raise StorageError(f"Could not remove old fingerprints: {exc}") from exc
        return int(removed)

    def count_tracks(self) -> int:
        return int(self._conn().execute("SELECT COUNT(*) FROM tracks").fetchone()[0])

    # ------------------------------------------------------------------ hashes
    def query_hashes(self, hash_values: np.ndarray, max_rows_per_hash: int | None = None, stats: dict | None = None):
        wanted = np.unique(np.asarray(hash_values, dtype=np.int64))
        if stats is not None:
            stats["skipped_hashes"] = 0
        if wanted.size == 0:
            return self._empty_hash_result()
        # The buffer first, then the disk. The other way round, a flush in between would hide its tracks from both.
        with self._pending_lock:
            pending = list(self._pending)
        cap = int(max_rows_per_hash or 0)
        try:
            index, refs, times, too_common = self._read_rows(wanted, cap)
            dead = [row[0] for row in self._conn().execute("SELECT ref FROM deleted_tracks")]
        except sqlite3.Error as exc:
            raise StorageError(f"Hash lookup failed: {exc}") from exc

        on_disk = set(np.unique(refs).tolist()) if pending else set()
        parts = [(index, refs, times)]
        for ref, hashes, frames in pending:
            if ref in on_disk:
                continue  # flushed since we looked at the buffer
            at = np.searchsorted(wanted, hashes)
            hit = np.flatnonzero(wanted[np.minimum(at, wanted.size - 1)] == hashes)
            if hit.size:
                parts.append((at[hit], np.full(hit.size, ref, dtype=np.int64), frames[hit]))
        if len(parts) > 1:
            index, refs, times = (np.concatenate(column) for column in zip(*parts))
        if cap and index.size:
            too_common |= np.bincount(index, minlength=wanted.size) > cap
        drop = too_common[index]
        if dead:
            drop |= np.isin(refs, np.array(dead, dtype=np.int64))
        if drop.any():
            index, refs, times = index[~drop], refs[~drop], times[~drop]
        if stats is not None:
            stats["skipped_hashes"] = int(np.count_nonzero(too_common))
        return wanted[index], refs, times

    def _read_rows(self, wanted: np.ndarray, cap: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """``(position in wanted, ref, time)`` of every stored row, and which hashes have more than *cap* rows."""
        too_common = np.zeros(wanted.size, dtype=bool)
        cursor = self._conn().execute(
            """
            SELECT q.key, (SELECT group_concat(v) FROM
                              (SELECT (track_ref << 32) | time_offset AS v FROM fingerprints WHERE hash_value = q.value LIMIT ?))
            FROM json_each(?) AS q
            """,
            (cap + 1 if cap else -1, json.dumps(wanted.tolist())),
        )
        positions: list[int] = []
        counts: list[int] = []
        packed: list[str] = []
        for position, rows in cursor:
            if rows is None:
                continue
            count = rows.count(",") + 1
            if cap and count > cap:
                too_common[position] = True
                continue
            positions.append(position)
            counts.append(count)
            packed.append(rows)
        if not packed:
            empty = np.zeros(0, dtype=np.int64)
            return empty, empty, empty, too_common
        values = np.fromstring(",".join(packed), dtype=np.int64, sep=",")
        return np.repeat(np.array(positions, dtype=np.int64), counts), values >> 32, values & 0xFFFFFFFF, too_common

    def tag_counts(self) -> dict[str, int]:
        return dict(self._conn().execute("SELECT t.value, COUNT(*) FROM tracks, json_each(tracks.tags) AS t GROUP BY t.value"))

    # ------------------------------------------------------------------ stats
    def get_stats(self) -> dict[str, Any]:
        row = self._conn().execute("SELECT COUNT(*), COALESCE(SUM(num_hashes), 0), COALESCE(SUM(duration), 0) FROM tracks").fetchone()
        size = 0
        for suffix in ("", "-wal"):
            try:
                size += os.path.getsize(self.db_path + suffix)
            except OSError:
                pass
        return {
            "storage_type": self.backend_name,
            "total_tracks": int(row[0]),
            "total_hashes": int(row[1]),
            "total_duration_sec": round(float(row[2]), 2),
            "db_path": self.db_path,
            "db_size_bytes": size,
            "pending_rows": self.pending_rows,
            "persistent": True,
        }

    def unique_hash_count(self) -> int:
        """Expensive (full index scan). Only ``audiofp stats --full`` uses it."""
        self.flush()
        return int(self._conn().execute("SELECT COUNT(DISTINCT hash_value) FROM fingerprints").fetchone()[0])

    def clear(self) -> None:
        conn = self._conn()
        with self._write_lock:
            with self._pending_lock:
                self._pending, self._pending_rows = [], 0
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM fingerprints")
                conn.execute("DELETE FROM tracks")
                conn.execute("DELETE FROM deleted_tracks")
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback(conn)
                raise StorageError(f"Clear failed: {exc}") from exc

    def vacuum(self) -> None:
        self.flush()
        self.purge_deleted()
        with self._write_lock:
            self._conn().execute("VACUUM")

    def checkpoint(self) -> None:
        """Fold the WAL back into the main database file."""
        self.flush()
        with self._write_lock:
            self._conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def __repr__(self) -> str:  # pragma: no cover
        return f"SQLiteStore({self.db_path!r})"


def sqlite_runtime_info() -> dict[str, Any]:
    return {"sqlite_version": sqlite3.sqlite_version, "threadsafety": sqlite3.threadsafety, "time": time.time()}
