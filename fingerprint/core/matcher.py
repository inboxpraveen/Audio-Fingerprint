"""Finding a query in the library by voting on time offsets (Wang 2003), with a local alignment score.

Every hash the query shares with a track votes for a time offset: track frame minus query frame. Audio that
really is the same lines up at one offset, unrelated audio scatters its votes. So far that is the textbook
method. The hard part is deciding when a pile of votes is big enough, and simply counting them is not good
enough. One chord that two songs happen to share produces dozens of hashes that all agree, in a single
instant, and an hour-long call collects a few stray votes at every offset there is.

What tells a real match apart is that its evidence keeps coming for as long as the audio lasts. The score
is built on that:

1. The votes for one offset are laid out along the query and cut into slots of about half a second.
2. A slot earns one point per distinct hash, up to ``SLOT_CAP``. No single instant can win on its own. A hash
   counts once per offset, so a held note doesn't earn points again and again.
3. Hashes that any other offset would have got as well don't count. Two songs in the same key and tempo agree a
   little at every beat, and the best of those offsets looks like a match until you see the thirty others that
   are nearly as good. So each slot is compared with a rival: the 30th best offset of the same track at that
   moment. Only the hashes beyond ``RIVAL_FACTOR`` times the rival's earn points. A prompt that is played ten
   times in one recording has nine good rivals and then nothing, so it isn't affected. Very dense agreement
   (``DENSE`` hashes per point) counts either way, because a loop really does match in many places.
4. Every slot costs ``SLOT_COST``, whether it has votes or not.
5. The score is the best total over any stretch of consecutive slots.

Step 5 is a local alignment. It finds where the shared audio starts and ends, it ignores strays far away from
it, and it works the same for a 3 second clip, for a jingle inside a one hour call and for two calls that only
share their hold music.

A full slot is worth ``SLOT_CAP - SLOT_COST`` = 5 points. One word spoken by the same voice, or one chord, can
straddle two slots and score 10, so ``min_score`` is 12 by default: a match needs a third slot. Real matches of
three seconds or more usually get past 15.

Each match reports

``score``
    The total from step 5. Grows with the length and the quality of the match.
``confidence``
    0 to 1. The share of the matched stretch in which hashes agree, scaled down when the score is too low
    to be sure (below ``SURE_SCORE``).
``aligned_hashes``
    How many distinct hashes agree within the matched stretch.

There are two modes. ``identify`` returns the best alignment per track. ``occurrences`` returns every alignment
that scores high enough, for finding all the places a jingle, a disclaimer or hold music turns up. Offsets are
signed. A negative one means that the track starts after the query does, so the track's audio was found inside
the query at ``-offset``. That is the usual case when short patterns are indexed and whole calls are searched.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from ..config import Settings
from ..utils.exceptions import MatchingError

if TYPE_CHECKING:  # pragma: no cover
    from ..storage.base import StorageBackend, TrackRecord
    from .fingerprinter import Fingerprint

logger = logging.getLogger(__name__)

MODES = ("identify", "occurrences")

SLOT_SECONDS = 0.5
SLOT_CAP = 6
SLOT_COST = 1.0
RIVAL_RANK = 30  # in long recordings one per RIVAL_SPACING seconds, because there a prompt can turn up more often
RIVAL_SPACING = 15
RIVAL_FACTOR = 3
RIVAL_WIDTH = 4  # frames; offsets closer than this are the same alignment
DENSE = 6

# A score from which a match is beyond doubt. Used to scale confidence and for the "strong" label.
SURE_SCORE = 25.0
LIKELY_SCORE = 14.0

# Upper bound on the alignments examined in detail per track. Very repetitive material (hold music, test tones)
# lines up with itself at thousands of offsets. The best ones are examined first.
MAX_ALIGNMENTS_PER_TRACK = 300

# Votes scored at a time. Bounds the memory of the scoring step.
SCORE_BLOCK = 2_000_000


@dataclass
class Occurrence:
    offset_frames: int  # track frame minus query frame at this alignment
    score: float
    confidence: float
    aligned_hashes: int
    query_start_frames: int  # first and last query frame of the matched stretch
    query_end_frames: int

    @property
    def track_start_frames(self) -> int:
        return self.query_start_frames + self.offset_frames

    @property
    def track_end_frames(self) -> int:
        return self.query_end_frames + self.offset_frames


@dataclass
class TrackMatch:
    track_ref: int
    occurrences: list[Occurrence]  # best first, the others in order of time
    track: TrackRecord | None = None

    @property
    def best(self) -> Occurrence:
        return self.occurrences[0]

    @property
    def score(self) -> float:
        return self.best.score

    @property
    def confidence(self) -> float:
        return self.best.confidence

    @property
    def aligned_hashes(self) -> int:
        return self.best.aligned_hashes

    @property
    def offset_frames(self) -> int:
        return self.best.offset_frames


@dataclass
class MatchOptions:
    mode: str = "identify"
    top_k: int = 5
    min_score: float = 12.0
    min_confidence: float = 0.0
    offset_tolerance_frames: int = 1
    max_occurrences_per_track: int = 100
    max_rows_per_hash: int = 2000
    max_search_votes: int = 5_000_000
    tag: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings, **overrides: Any) -> MatchOptions:
        opts = cls(
            top_k=settings.top_k,
            min_score=settings.min_score,
            min_confidence=settings.min_confidence,
            offset_tolerance_frames=settings.offset_tolerance_frames,
            max_occurrences_per_track=settings.max_occurrences_per_track,
            max_rows_per_hash=settings.max_rows_per_hash,
            max_search_votes=settings.max_search_votes,
        )
        for key, value in overrides.items():
            if value is not None:
                setattr(opts, key, value)
        if opts.mode not in MODES:
            raise MatchingError(f"mode must be one of {MODES}", code="validation_error", http_status=400)
        if not (math.isfinite(float(opts.min_score)) and math.isfinite(float(opts.min_confidence))):
            raise MatchingError("thresholds must be finite numbers", code="validation_error", http_status=400)
        if opts.tag is not None:
            opts.tag = opts.tag.strip().lower() or None  # the way tags are stored
        opts.top_k = max(1, min(int(opts.top_k), settings.max_top_k))
        opts.min_score = max(1.0, float(opts.min_score))
        opts.min_confidence = min(1.0, max(0.0, float(opts.min_confidence)))
        opts.offset_tolerance_frames = max(0, int(opts.offset_tolerance_frames))
        opts.max_occurrences_per_track = max(1, int(opts.max_occurrences_per_track))
        return opts


@dataclass
class MatchDiagnostics:
    """What the matcher did for one query (exposed as ``diagnostics`` in API responses)."""

    query_hashes: int = 0
    db_rows: int = 0
    votes: int = 0
    candidate_tracks: int = 0
    scored_tracks: int = 0
    skipped_common_hashes: int = 0
    dropped_for_vote_cap: int = 0

    def to_dict(self) -> dict[str, int]:
        return self.__dict__.copy()


@dataclass
class _Votes:
    """Every vote of a search, sorted by track and then by offset."""

    bins: np.ndarray  # distinct (track, offset) keys, ascending
    starts: np.ndarray  # first vote of each bin
    counts: np.ndarray
    qtimes: np.ndarray  # query frame per vote
    qhashes: np.ndarray  # index of the query hash per vote
    span: int  # key = track_ref * span + offset + base
    base: int
    frames: int  # one more than the last query frame that has a vote
    hash_ids: int

    def ref(self, i: int | np.ndarray) -> Any:
        return self.bins[i] // self.span

    def offset(self, i: int) -> int:
        return int(self.bins[i] % self.span) - self.base


@dataclass
class _Rivals:
    """The level a match has to rise above, per track and slot. Only levels above zero are stored."""

    refs: np.ndarray  # ascending
    slots: int
    keys: np.ndarray  # position in refs * slots + slot, ascending
    levels: np.ndarray

    def at(self, refs: np.ndarray, slot: np.ndarray) -> np.ndarray:
        if self.keys.size == 0:
            return np.zeros(slot.size, dtype=np.int64)
        wanted = np.searchsorted(self.refs, refs) * self.slots + slot
        i = np.minimum(np.searchsorted(self.keys, wanted), self.keys.size - 1)
        return np.where(self.keys[i] == wanted, self.levels[i], 0)

    def of_track(self, ref: int) -> np.ndarray:
        """Levels of one track, for every slot of the query."""
        out = np.zeros(self.slots, dtype=np.int64)
        start = int(np.searchsorted(self.refs, ref)) * self.slots
        a, b = np.searchsorted(self.keys, [start, start + self.slots])
        out[self.keys[a:b] - start] = self.levels[a:b]
        return out


def _points(heard: np.ndarray, level: np.ndarray | int) -> np.ndarray:
    """What a slot earns for *heard* distinct hashes when it has to beat *level*."""
    return np.minimum(np.maximum(heard - level, heard / DENSE), SLOT_CAP)


class Matcher:
    """Match a query :class:`Fingerprint` against a storage backend. Holds no state, so threads can share one."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.frame_rate = settings.sample_rate / settings.hop_length
        self.slot_frames = max(1, round(SLOT_SECONDS * self.frame_rate))

    def match(self, query: Fingerprint, store: StorageBackend, options: MatchOptions | None = None) -> list[TrackMatch]:
        return self.search(query, store, options)[0]

    def search(self, query: Fingerprint, store: StorageBackend, options: MatchOptions | None = None) -> tuple[list[TrackMatch], MatchDiagnostics]:
        """Like :meth:`match`, and also returns what it took."""
        opts = options or MatchOptions.from_settings(self.settings)
        diag = MatchDiagnostics(query_hashes=query.num_hashes)
        hashes, times = query.lookup
        if hashes.size == 0:
            return [], diag
        votes = self._collect_votes(hashes, times, store, opts, diag)
        if votes is None:
            return [], diag

        results = self._score(votes, opts, diag)
        results.sort(key=lambda m: (m.score, m.aligned_hashes), reverse=True)
        if opts.tag:
            results = self._only_tagged(results, store, opts)
        else:
            results = results[: opts.top_k]
            records = store.get_tracks_by_ref([m.track_ref for m in results])
            for match in results:
                match.track = records.get(match.track_ref)
        # a track deleted while this search was running has no record any more
        return [m for m in results if m.track is not None], diag

    @staticmethod
    def _only_tagged(results: list[TrackMatch], store: StorageBackend, opts: MatchOptions) -> list[TrackMatch]:
        kept: list[TrackMatch] = []
        for start in range(0, len(results), 200):
            page = results[start : start + 200]
            records = store.get_tracks_by_ref([m.track_ref for m in page])
            for match in page:
                match.track = records.get(match.track_ref)
                if match.track is not None and opts.tag in match.track.tags:
                    kept.append(match)
                    if len(kept) == opts.top_k:
                        return kept
        return kept

    # ------------------------------------------------------------------ votes
    def _collect_votes(self, hashes: np.ndarray, times: np.ndarray, store: StorageBackend, opts: MatchOptions, diag: MatchDiagnostics) -> _Votes | None:
        """Look the query up and turn every shared hash into a vote for (track, offset)."""
        # The same hash at the same frame can come from two probes. It is one observation.
        width = int(times.max()) + 1
        packed = np.unique(hashes.astype(np.int64) * width + times) if hashes.max() < (1 << 62) // width else None
        if packed is not None:
            q_hashes, q_times = packed // width, (packed % width).astype(np.int32)
        else:  # pragma: no cover (needs a query of several days)
            order = np.argsort(hashes, kind="stable")
            q_hashes, q_times = hashes[order], times[order].astype(np.int32)
        first = np.flatnonzero(np.concatenate(([True], q_hashes[1:] != q_hashes[:-1])))
        unique = q_hashes[first]
        per_hash = np.diff(np.concatenate((first, [q_hashes.size])))

        stats: dict = {}
        db_hashes, db_refs, db_times = store.query_hashes(unique, max_rows_per_hash=opts.max_rows_per_hash or None, stats=stats)
        diag.db_rows = int(db_hashes.size)
        diag.skipped_common_hashes = int(stats.get("skipped_hashes", 0))
        if db_hashes.size == 0:
            return None

        which = np.searchsorted(unique, db_hashes)  # query hash of every row
        repeat = per_hash[which]
        if opts.max_search_votes and int(repeat.sum()) > opts.max_search_votes:
            keep = self._cap_votes(which, repeat, unique.size, opts.max_search_votes)
            diag.dropped_for_vote_cap = int(np.count_nonzero(~keep))
            db_refs, db_times, which, repeat = db_refs[keep], db_times[keep], which[keep], repeat[keep]
            logger.warning(
                "Search vote cap hit: dropped %d rows of very common hashes (raise AUDIOFP_MAX_SEARCH_VOTES to keep them)", diag.dropped_for_vote_cap
            )
        total = int(repeat.sum())
        diag.votes = total
        if total == 0:
            return None

        # Join: every stored row with every query frame that has its hash.
        row = np.repeat(np.arange(which.size, dtype=np.int32), repeat)
        within = np.arange(total) - np.repeat(np.cumsum(repeat) - repeat, repeat)
        votes_hash = which[row].astype(np.int32)
        votes_time = q_times[first[votes_hash] + within]
        offsets = db_times[row].astype(np.int64) - votes_time

        tolerance = opts.offset_tolerance_frames
        base = tolerance - int(offsets.min())
        span = int(offsets.max()) + base + tolerance + 1  # the padding keeps neighbouring tracks out of reach
        keys = db_refs[row].astype(np.int64) * span + offsets + base
        del row, within, offsets
        order = np.argsort(keys, kind="stable")
        keys = keys[order]
        starts = np.flatnonzero(np.concatenate(([True], keys[1:] != keys[:-1])))
        counts = np.diff(np.concatenate((starts, [total])))
        votes = _Votes(keys[starts], starts, counts, votes_time[order], votes_hash[order], span, base, int(q_times.max()) + 1, unique.size)
        refs = votes.ref(slice(None))
        diag.candidate_tracks = int(np.count_nonzero(np.diff(refs))) + 1
        return votes

    @staticmethod
    def _cap_votes(which: np.ndarray, repeat: np.ndarray, n_hashes: int, budget: int) -> np.ndarray:
        """Mask of the rows to keep so that the join stays within *budget*. The hashes with the most votes go first, they say the least."""
        per_hash = np.bincount(which, weights=repeat, minlength=n_hashes).astype(np.int64)
        order = np.argsort(per_hash, kind="stable")
        allowed = np.zeros(n_hashes, dtype=bool)
        allowed[order[np.cumsum(per_hash[order]) <= budget]] = True
        return allowed[which]

    # ------------------------------------------------------------------ scoring
    def _score(self, votes: _Votes, opts: MatchOptions, diag: MatchDiagnostics) -> list[TrackMatch]:
        tolerance = opts.offset_tolerance_frames
        # The votes of a bin and its neighbours are one contiguous run, because the bins are sorted.
        first = np.searchsorted(votes.bins, votes.bins - tolerance, side="left")
        last = np.searchsorted(votes.bins, votes.bins + tolerance, side="right") - 1
        lo = votes.starts[first]
        hi = votes.starts[last] + votes.counts[last]
        # A slot costs at least SLOT_COST, so fewer votes than this can't reach the threshold. This one line
        # rules out almost the whole library.
        candidates = np.flatnonzero(hi - lo >= opts.min_score + SLOT_COST)
        if candidates.size == 0:
            return []
        lo, hi = lo[candidates], hi[candidates]
        diag.scored_tracks = int(np.unique(votes.ref(candidates)).size)

        # Once without looking at rivals, which is quick and an upper bound, and then properly for what is left.
        good = np.flatnonzero(self._score_runs(votes, lo, hi) >= opts.min_score)
        if good.size == 0:
            return []
        candidates, lo, hi = candidates[good], lo[good], hi[good]
        rivals = self._rivals(votes, np.unique(votes.ref(candidates)))
        scores = self._score_runs(votes, lo, hi, rivals, votes.ref(candidates))
        good = np.flatnonzero(scores >= opts.min_score)
        if good.size == 0:
            return []
        refs = votes.ref(candidates[good])
        good = good[np.lexsort((-scores[good], refs))]  # by track, best first
        refs = np.sort(refs)
        edges = np.concatenate(([0], np.flatnonzero(np.diff(refs)) + 1, [refs.size]))
        results = []
        for a, b in zip(edges[:-1].tolist(), edges[1:].tolist()):
            picked = good[a : min(b, a + MAX_ALIGNMENTS_PER_TRACK)]
            ref = int(refs[a])
            occurrences = self._occurrences(votes, [(int(candidates[i]), int(lo[i]), int(hi[i])) for i in picked], rivals.of_track(ref), opts)
            if occurrences:
                results.append(TrackMatch(ref, occurrences))
        return results

    def _rivals(self, votes: _Votes, refs: np.ndarray) -> _Rivals:
        """The number of votes a match has to beat, for every track in *refs* and every slot."""
        slots = votes.frames // self.slot_frames + 1
        lo = votes.starts[np.searchsorted(votes.bins, refs * votes.span)]
        last = np.searchsorted(votes.bins, (refs + 1) * votes.span) - 1
        sizes = votes.starts[last] + votes.counts[last] - lo
        index = np.repeat(lo - (np.cumsum(sizes) - sizes), sizes) + np.arange(int(sizes.sum()))
        track = np.repeat(np.arange(refs.size, dtype=np.int64), sizes)
        offset = np.repeat(votes.bins % votes.span, votes.counts)[index]
        length = np.maximum.reduceat(offset + votes.qtimes[index], np.cumsum(sizes) - sizes) - votes.base  # last track frame with a vote
        ranks = np.maximum(RIVAL_RANK, length // int(RIVAL_SPACING * self.frame_rate))
        bin_of = offset // RIVAL_WIDTH
        offsets = votes.span // RIVAL_WIDTH + 1
        cell, count = np.unique((track * slots + votes.qtimes[index] // self.slot_frames) * offsets + bin_of, return_counts=True)
        where = cell // offsets
        order = np.lexsort((-count, where))
        where, count = where[order], count[order]
        first = np.flatnonzero(np.concatenate(([True], where[1:] != where[:-1])))
        rank = first + ranks[where[first] // slots] - 1
        enough = rank < where.size
        enough[enough] = where[rank[enough]] == where[first[enough]]
        # One vote is what any offset gets by chance and says nothing about the material.
        level = count[rank[enough]] - 1
        keep = level > 0
        return _Rivals(refs, slots, where[first[enough]][keep], RIVAL_FACTOR * level[keep])

    def _score_runs(self, votes: _Votes, lo: np.ndarray, hi: np.ndarray, rivals: _Rivals | None = None, refs: np.ndarray | None = None) -> np.ndarray:
        """:meth:`_score_block` in pieces of bounded size."""
        scores = np.empty(lo.size)
        total = np.cumsum(hi - lo)
        start = 0
        while start < lo.size:
            done = int(total[start - 1]) if start else 0
            stop = max(start + 1, int(np.searchsorted(total, done + SCORE_BLOCK, side="right")))
            scores[start:stop] = self._score_block(votes, lo[start:stop], hi[start:stop], rivals, None if refs is None else refs[start:stop])
            start = stop
        return scores

    def _score_block(self, votes: _Votes, lo: np.ndarray, hi: np.ndarray, rivals: _Rivals | None, refs: np.ndarray | None) -> np.ndarray:
        """Best local alignment score of every candidate ``[lo, hi)`` run of votes."""
        sizes = hi - lo
        candidate = np.repeat(np.arange(lo.size, dtype=np.int64), sizes)
        index = np.repeat(lo - (np.cumsum(sizes) - sizes), sizes) + np.arange(int(sizes.sum()))
        # Each hash counts once per candidate, at the first place it is heard. Sorting (candidate, hash, time)
        # packed into one integer is much faster than a lexsort.
        frames, hash_ids = votes.frames, votes.hash_ids
        packed = (candidate * hash_ids + votes.qhashes[index]) * frames + votes.qtimes[index]
        packed.sort()
        identity = packed // frames
        packed = packed[np.concatenate(([True], identity[1:] != identity[:-1]))]
        slots_total = frames // self.slot_frames + 1
        where = (packed // frames // hash_ids) * slots_total + (packed % frames) // self.slot_frames
        where, heard = np.unique(where, return_counts=True)
        candidate, slot = where // slots_total, where % slots_total
        points = _points(heard, rivals.at(refs[candidate], slot) if rivals is not None and refs is not None else 0)
        # Best run of slots: gain so far minus the lowest gain at any earlier start, all candidates at once.
        gain = np.cumsum(points)
        ends = gain - SLOT_COST * slot
        begins = gain - points - SLOT_COST * slot
        separation = float(begins.max() - begins.min()) + 1.0  # shifts each candidate below the one before, which resets the running minimum
        lowest = np.minimum.accumulate(begins - separation * candidate) + separation * candidate
        first = np.flatnonzero(np.concatenate(([True], candidate[1:] != candidate[:-1])))
        return np.maximum.reduceat(ends - lowest - SLOT_COST, first)

    def _occurrences(self, votes: _Votes, candidates: list[tuple[int, int, int]], rivals: np.ndarray, opts: MatchOptions) -> list[Occurrence]:
        """Turn the best alignments of one track into occurrences, leaving out repeats of the same event."""
        limit = opts.max_occurrences_per_track if opts.mode == "occurrences" else 1
        slack = 2 * opts.offset_tolerance_frames + 1
        kept: list[Occurrence] = []
        for bin_index, lo, hi in candidates:
            offset = votes.offset(bin_index)
            for found, evidence in self._describe(offset, votes.qtimes[lo:hi], votes.qhashes[lo:hi], rivals, opts):
                if found.confidence < opts.min_confidence or _already_explained(found, evidence, kept, slack):
                    continue
                kept.append(found)
            if len(kept) >= limit:
                break
        kept.sort(key=lambda o: o.score, reverse=True)
        kept = kept[:limit]
        return kept[:1] + sorted(kept[1:], key=lambda o: o.query_start_frames)

    def _describe(self, offset: int, times: np.ndarray, hashes: np.ndarray, rivals: np.ndarray, opts: MatchOptions) -> list[tuple[Occurrence, np.ndarray]]:
        """The matched stretches at one offset, each with the query frames of its votes.

        There is more than one when the audio in between differs.
        """
        order = np.argsort(times, kind="stable")
        times, hashes = times[order], hashes[order]
        _, first = np.unique(hashes, return_index=True)
        fresh = np.zeros(times.size, dtype=bool)
        fresh[first] = True
        slot = times // self.slot_frames
        origin = int(slot[0])
        slot = slot - origin
        level = rivals[origin : origin + int(slot[-1]) + 1]
        points = _points(np.bincount(slot[fresh], minlength=level.size), level) - SLOT_COST
        # Where the stretch ends is decided on every vote, repeats included: a loop that plays three times
        # in both recordings is one long match, even though the second round brings no new hashes.
        pairs = np.unique(slot.astype(np.int64) * (int(hashes.max()) + 1) + hashes) // (int(hashes.max()) + 1)
        heard = np.bincount(pairs, minlength=points.size)
        extent = _points(heard, level) - SLOT_COST

        found: list[tuple[Occurrence, np.ndarray]] = []
        stack = [(0, points.size)]
        while stack:
            a, b = stack.pop()
            if b - a < 1:
                continue
            s, e = _best_run(extent[a:b])
            s, e = s + a, e + a
            score = _best_total(points[s:e])
            if extent[s:e].sum() < opts.min_score:
                continue
            stack += [(a, s), (e, b)]
            if score < opts.min_score:
                continue
            i, j = np.searchsorted(slot, [s, e])
            coverage = float(np.count_nonzero(heard[s:e])) / (e - s)
            occurrence = Occurrence(
                offset_frames=offset,
                score=round(float(score), 1),
                confidence=round(coverage * min(1.0, float(score) / SURE_SCORE), 3),
                aligned_hashes=int(np.unique(hashes[i:j]).size),
                query_start_frames=int(times[i]),
                query_end_frames=int(times[j - 1]),
            )
            found.append((occurrence, times[i:j]))
        return found


def _best_run(values: np.ndarray) -> tuple[int, int]:
    """``(start, end)`` of the consecutive values with the largest sum."""
    total = np.concatenate(([0.0], np.cumsum(values)))
    lowest = np.minimum.accumulate(total)
    end = int(np.argmax(total[1:] - lowest[:-1])) + 1
    start = int(np.argmin(total[:end]))
    return start, end


def _best_total(values: np.ndarray) -> float:
    start, end = _best_run(values)
    return float(values[start:end].sum())


def _overlaps(a0: int, a1: int, b0: int, b1: int) -> bool:
    """True when the shorter span is more than half covered by the other."""
    inter = min(a1, b1) - max(a0, b0)
    if inter < 0:
        return False
    return inter / max(1, min(a1 - a0, b1 - b0)) > 0.5


def _already_explained(new: Occurrence, evidence: np.ndarray, kept: list[Occurrence], slack: int) -> bool:
    """True when better occurrences already account for most of the votes behind *new*.

    Music resembles itself a bar later, so next to every real occurrence there are weaker ones that match the same
    query audio to nearly the same track audio. One of those can also lie across two real occurrences.
    """
    explained = np.zeros(evidence.size, dtype=bool)
    for k in kept:
        if abs(new.offset_frames - k.offset_frames) <= slack or _overlaps(
            new.track_start_frames, new.track_end_frames, k.track_start_frames, k.track_end_frames
        ):
            explained |= (evidence >= k.query_start_frames) & (evidence <= k.query_end_frames)
    return bool(explained.mean() > 0.5)


def quality_label(score: float) -> str:
    """The label shown in the UI and the CLI."""
    if score >= SURE_SCORE:
        return "strong"
    if score >= LIKELY_SCORE:
        return "likely"
    return "weak"
