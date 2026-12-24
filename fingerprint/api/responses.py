"""Response formatting: turn domain objects into the documented JSON shapes."""

from __future__ import annotations

from typing import Any

from ..core import TrackMatch, quality_label
from ..core.fingerprinter import Fingerprint
from ..jobs import Job
from ..storage import TrackRecord
from .runtime import SearchResult


def format_track(record: TrackRecord, include_path: bool = False) -> dict[str, Any]:
    data = record.to_dict(include_path=include_path)
    data["display_name"] = record.title or record.filename or record.track_id
    return data


def _occurrence(o, fp: Fingerprint) -> dict[str, Any]:
    offset_sec = fp.frames_to_seconds(o.offset_frames)
    return {
        "offset_sec": round(offset_sec, 3),
        "track_offset_sec": round(max(0.0, offset_sec), 3),
        "query_offset_sec": round(max(0.0, -offset_sec), 3),
        "query_start_sec": round(fp.frames_to_seconds(o.query_start_frames), 3),
        "query_end_sec": round(fp.frames_to_seconds(o.query_end_frames), 3),
        "track_start_sec": round(max(0.0, fp.frames_to_seconds(o.track_start_frames)), 3),
        "track_end_sec": round(max(0.0, fp.frames_to_seconds(o.track_end_frames)), 3),
        "score": o.score,
        "confidence": o.confidence,
        "aligned_hashes": o.aligned_hashes,
        "quality": quality_label(o.score),
    }


def format_match(match: TrackMatch, fp: Fingerprint) -> dict[str, Any]:
    best = _occurrence(match.best, fp)
    item: dict[str, Any] = {
        "track_id": match.track.track_id if match.track else None,
        "title": match.track.title if match.track else "",
        "artist": match.track.artist if match.track else "",
        "filename": match.track.filename if match.track else "",
        "duration": match.track.duration if match.track else None,
        "source_type": match.track.source_type if match.track else None,
        "tags": match.track.tags if match.track else [],
        "num_hashes": match.track.num_hashes if match.track else None,
        "score": match.score,
        "confidence": match.confidence,
        "aligned_hashes": match.aligned_hashes,
        "quality": best["quality"],
        **{k: best[k] for k in ("offset_sec", "track_offset_sec", "query_offset_sec", "query_start_sec", "query_end_sec", "track_start_sec", "track_end_sec")},
        # Backwards-compatible alias (1.x clients).
        "match_offset_sec": best["track_offset_sec"],
        "occurrences": [_occurrence(o, fp) for o in match.occurrences],
    }
    if match.track:
        item["display_name"] = match.track.title or match.track.filename
    return item


def format_search(result: SearchResult) -> dict[str, Any]:
    fp = result.query
    return {
        "found": bool(result.matches),
        "mode": result.options.mode,
        "matches": [format_match(m, fp) for m in result.matches],
        "query": {
            "filename": result.filename,
            "duration_sec": round(fp.duration_sec, 3),
            "num_peaks": fp.num_peaks,
            "num_hashes": fp.num_hashes,
            "truncated": result.truncated,
        },
        "thresholds": {
            "min_score": result.options.min_score,
            "min_confidence": result.options.min_confidence,
            "top_k": result.options.top_k,
        },
        "processing_time_ms": round(result.processing_ms, 1),
        "diagnostics": result.diagnostics.to_dict(),
        # Backwards-compatible alias (1.x clients).
        "query_duration_sec": round(fp.duration_sec, 2),
    }


def format_job(job: Job, include_errors: bool = True, include_paths: bool = True) -> dict[str, Any]:
    """Without errors, as in a list of jobs, the per-file lists in the result are left out as well.

    Without paths only the progress is left. File names, results and error messages all say where things are on
    the server, and a search-only key has no business knowing that.
    """
    data = job.to_dict(include_errors=include_errors and include_paths)
    if not include_paths:
        label = data["label"].replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        return data | {"label": label, "current_item": None, "result": None, "meta": {}, "error": None}
    if not include_errors and data["result"]:
        data["result"] = {k: v for k, v in data["result"].items() if k not in ("track_ids", "errors", "duplicates_of")}
    return data


def format_page(items: list[dict[str, Any]], total: int, page: int, per_page: int) -> dict[str, Any]:
    pages = max(1, (total + per_page - 1) // per_page) if per_page else 1
    return {"items": items, "total": total, "page": page, "per_page": per_page, "pages": pages}
