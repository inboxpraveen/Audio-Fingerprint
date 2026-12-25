"""An inverted index in memory: hash to (track, time).

The in-memory backend consists of one, and the SQLite backend keeps the fingerprints it hasn't written yet in
another. It is a list of sorted segments. Every new track is a segment of its own, and a segment is merged into
the one before it as soon as that isn't at least twice as large. So there are never more than a few dozen, adding
a track never sorts the whole index again, and a lookup is one binary search per segment.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

# Removed tracks are only marked. When there are more than this many, their rows are taken out.
MAX_REMOVED = 64

Segment = tuple[np.ndarray, np.ndarray, np.ndarray]  # hashes in ascending order, track refs, times


def _sorted(hashes: np.ndarray, refs: np.ndarray, times: np.ndarray) -> Segment:
    order = np.argsort(hashes, kind="stable")  # on two sorted runs this is just a merge
    return hashes[order], refs[order], times[order]


class HashIndex:
    """Not thread-safe. Take a :meth:`snapshot` under a lock, then search that without one."""

    def __init__(self) -> None:
        self._segments: list[Segment] = []
        self._sizes: dict[int, int] = {}  # rows per track
        self._removed: set[int] = set()

    @property
    def rows(self) -> int:
        return sum(self._sizes.values())

    @property
    def refs(self) -> list[int]:
        return list(self._sizes)

    def add(self, ref: int, hashes: np.ndarray, times: np.ndarray) -> None:
        self._sizes[ref] = int(hashes.size)
        if hashes.size == 0:
            return
        self._segments.append(_sorted(hashes, np.full(hashes.size, ref, dtype=np.int64), times))
        while len(self._segments) > 1 and self._segments[-2][0].size < 2 * self._segments[-1][0].size:
            last, before = self._segments.pop(), self._segments.pop()
            self._segments.append(_sorted(*(np.concatenate(pair) for pair in zip(before, last))))

    def remove(self, refs: Iterable[int]) -> None:
        for ref in refs:
            if self._sizes.pop(ref, 0):
                self._removed.add(ref)
        if len(self._removed) > MAX_REMOVED:
            merged = self.rows_by_hash()
            self._segments, self._removed = [merged] if merged[0].size else [], set()

    def snapshot(self) -> HashIndex:
        """A copy that later changes don't affect. The arrays are shared, because they are never modified."""
        copy = HashIndex()
        copy._segments, copy._sizes, copy._removed = list(self._segments), dict(self._sizes), set(self._removed)
        return copy

    def rows_by_hash(self) -> Segment:
        """Everything in the index as one segment."""
        if not self._segments:
            empty = np.zeros(0, dtype=np.int64)
            return empty, empty, empty
        hashes, refs, times = (np.concatenate(column) for column in zip(*self._segments))
        keep = self._live(refs)
        return _sorted(hashes, refs, times) if keep is None else _sorted(hashes[keep], refs[keep], times[keep])

    def lookup(self, wanted: np.ndarray) -> Segment:
        """``(position in wanted, ref, time)`` of every row whose hash is in *wanted*, which must be sorted."""
        parts: list[Segment] = []
        for hashes, refs, times in self._segments:
            first = np.searchsorted(hashes, wanted, side="left")
            counts = np.searchsorted(hashes, wanted, side="right") - first
            total = int(counts.sum())
            if total:
                rows = np.repeat(first - np.cumsum(counts) + counts, counts) + np.arange(total)
                parts.append((np.repeat(np.arange(wanted.size), counts), refs[rows], times[rows]))
        if not parts:
            empty = np.zeros(0, dtype=np.int64)
            return empty, empty, empty
        index, refs, times = (np.concatenate(column) for column in zip(*parts))
        keep = self._live(refs)
        return (index, refs, times) if keep is None else (index[keep], refs[keep], times[keep])

    def _live(self, refs: np.ndarray) -> np.ndarray | None:
        return ~np.isin(refs, np.fromiter(self._removed, dtype=np.int64)) if self._removed else None
