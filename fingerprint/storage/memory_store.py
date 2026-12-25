"""In-memory storage backend.

Meant for tests, demos and throw-away experiments. Nothing survives a restart.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Iterable
from typing import Any

import numpy as np

from .base import StorageBackend, TrackRecord, normalize_tags, validate_track_changes
from .hash_index import HashIndex


class MemoryStore(StorageBackend):
    backend_name = "memory"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._meta: dict[str, str] = {}
        self._tracks: dict[str, TrackRecord] = {}  # keyed by track_id
        self._by_ref: dict[int, TrackRecord] = {}
        self._next_ref = 1
        self._index = HashIndex()

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str) -> str | None:
        return self._meta.get(key)

    def set_meta(self, key: str, value: str) -> None:
        self._meta[key] = value

    # ------------------------------------------------------------------ tracks
    def add_track(self, record: TrackRecord, hashes: np.ndarray, times: np.ndarray) -> TrackRecord:
        with self._lock:
            existing = self._tracks.get(record.track_id)
            if existing is not None:
                self._remove_ref(existing.ref)
            record = copy.deepcopy(record)
            record.tags = normalize_tags(record.tags)
            record.ref = self._next_ref
            record.num_hashes = int(np.asarray(hashes).size)
            self._next_ref += 1
            self._tracks[record.track_id] = record
            self._by_ref[record.ref] = record
            self._index.add(record.ref, np.asarray(hashes, dtype=np.int64), np.asarray(times, dtype=np.int64))
            return copy.deepcopy(record)

    def _remove_ref(self, ref: int | None) -> None:
        if ref is None:
            return
        rec = self._by_ref.pop(ref, None)
        if rec is not None:
            self._tracks.pop(rec.track_id, None)
        self._index.remove([ref])

    def get_track(self, track_id: str) -> TrackRecord | None:
        with self._lock:
            rec = self._tracks.get(track_id)
            return copy.deepcopy(rec) if rec else None

    def get_tracks_by_ref(self, refs: Iterable[int]) -> dict[int, TrackRecord]:
        with self._lock:
            return {int(r): copy.deepcopy(self._by_ref[int(r)]) for r in refs if int(r) in self._by_ref}

    def find_by_content_hash(self, content_hash: str) -> TrackRecord | None:
        if not content_hash:
            return None
        with self._lock:
            for rec in self._tracks.values():
                if rec.content_hash == content_hash:
                    return copy.deepcopy(rec)
        return None

    def find_by_filepath(self, filepath: str) -> TrackRecord | None:
        if not filepath:
            return None
        with self._lock:
            for rec in self._tracks.values():
                if rec.filepath == filepath:
                    return copy.deepcopy(rec)
        return None

    def list_tracks(self, *, query=None, sort="indexed_at", order="desc", offset=0, limit=50, source_type=None, tag=None):
        sort_field, desc = self._sort_key(sort, order)
        with self._lock:
            items = list(self._tracks.values())
        if query:
            q = query.lower()
            items = [r for r in items if q in r.title.lower() or q in r.artist.lower() or q in r.filename.lower() or q in " ".join(r.tags)]
        if source_type:
            items = [r for r in items if r.source_type == source_type]
        if tag:
            t = tag.strip().lower()
            items = [r for r in items if t in r.tags]
        items.sort(
            key=lambda r: (getattr(r, sort_field) or 0) if sort_field in ("indexed_at", "duration", "num_hashes") else str(getattr(r, sort_field)).lower(),
            reverse=desc,
        )
        total = len(items)
        page = items[offset : offset + limit] if limit else items[offset:]
        return [copy.deepcopy(r) for r in page], total

    def update_track(self, track_id: str, changes: dict[str, Any]) -> TrackRecord:
        clean = validate_track_changes(changes)
        with self._lock:
            rec = self.require_track(track_id)
            live = self._tracks[track_id]
            for key, value in clean.items():
                setattr(live, key, value)
            return copy.deepcopy(live) if live else rec

    def delete_track(self, track_id: str) -> bool:
        with self._lock:
            rec = self._tracks.get(track_id)
            if rec is None:
                return False
            self._remove_ref(rec.ref)
            return True

    def count_tracks(self) -> int:
        with self._lock:
            return len(self._tracks)

    # ------------------------------------------------------------------ hashes
    def query_hashes(self, hash_values: np.ndarray, max_rows_per_hash: int | None = None, stats: dict | None = None):
        wanted = np.unique(np.asarray(hash_values, dtype=np.int64))
        with self._lock:
            snapshot = self._index.snapshot()
        index, refs, times = snapshot.lookup(wanted)
        skipped = 0
        if max_rows_per_hash and index.size:
            too_common = np.bincount(index, minlength=wanted.size) > max_rows_per_hash
            skipped = int(np.count_nonzero(too_common))
            if skipped:
                keep = ~too_common[index]
                index, refs, times = index[keep], refs[keep], times[keep]
        if stats is not None:
            stats["skipped_hashes"] = skipped
        return wanted[index], refs, times

    # ------------------------------------------------------------------ stats
    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            tracks = list(self._tracks.values())
        return {
            "storage_type": self.backend_name,
            "total_tracks": len(tracks),
            "total_hashes": int(sum(r.num_hashes for r in tracks)),
            "total_duration_sec": round(float(sum(r.duration for r in tracks)), 2),
            "persistent": False,
        }

    def clear(self) -> None:
        with self._lock:
            self._tracks.clear()
            self._by_ref.clear()
            self._index = HashIndex()
