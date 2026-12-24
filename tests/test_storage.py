"""Contract tests every storage backend must pass: memory and SQLite, plus PostgreSQL when a DSN is set."""

from __future__ import annotations

import json
import os
import sqlite3
import threading

import numpy as np
import pytest

from fingerprint.config import Settings
from fingerprint.storage import MemoryStore, SQLiteStore, TrackRecord, create_storage, normalize_tags, validate_track_changes
from fingerprint.storage.base import META_SIGNATURE
from fingerprint.storage.hash_index import HashIndex
from fingerprint.utils.exceptions import FingerprintCompatibilityError, NotFoundError, StorageError, ValidationError

POSTGRES_DSN = os.environ.get("AUDIOFP_TEST_POSTGRES_DSN")
BACKENDS = ["memory", "sqlite"] + (["postgres"] if POSTGRES_DSN else [])


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path):
    if request.param == "memory":
        s = MemoryStore()
    elif request.param == "sqlite":
        s = SQLiteStore(str(tmp_path / "t.db"))
    else:  # pragma: no cover (needs a live server)
        from fingerprint.storage.postgres_store import PostgresStore

        s = PostgresStore(POSTGRES_DSN)
        s.clear()
    yield s
    if request.param == "postgres":  # pragma: no cover
        s.clear()
    s.close()


def _track(title="T", **kw) -> TrackRecord:
    return TrackRecord(title=title, artist=kw.pop("artist", "A"), filename=kw.pop("filename", f"{title}.wav"), **kw)


def _hashes(seed: int, n: int = 200):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 2**36, n, dtype=np.int64), rng.integers(0, 5000, n, dtype=np.int64)


def test_add_get_list_delete_roundtrip(store):
    h1, t1 = _hashes(1)
    rec = store.add_track(_track("One", tags=["Rock", "demo"], metadata={"k": 1}, duration=10.5, content_hash="abc", filepath="/x/one.wav"), h1, t1)
    assert rec.ref is not None and rec.num_hashes == 200
    got = store.get_track(rec.track_id)
    assert got is not None and got.title == "One" and got.tags == ["rock", "demo"] and got.metadata == {"k": 1}
    assert got.duration == 10.5 and got.content_hash == "abc"
    assert store.count_tracks() == 1
    assert store.find_by_content_hash("abc").track_id == rec.track_id
    assert store.find_by_filepath("/x/one.wav").track_id == rec.track_id
    assert store.find_by_content_hash("nope") is None and store.find_by_filepath("") is None
    assert store.get_tracks_by_ref([rec.ref, 999999]) == {rec.ref: store.get_track(rec.track_id)}

    h2, t2 = _hashes(2)
    rec2 = store.add_track(_track("Two", artist="Zed", duration=3), h2, t2)
    page, total = store.list_tracks(sort="title", order="asc")
    assert total == 2 and [p.title for p in page] == ["One", "Two"]
    page, total = store.list_tracks(query="zed")
    assert total == 1 and page[0].track_id == rec2.track_id
    page, total = store.list_tracks(query="ONE.WAV")
    assert total == 1 and page[0].track_id == rec.track_id
    page, total = store.list_tracks(tag="rock")
    assert total == 1 and page[0].track_id == rec.track_id
    page, total = store.list_tracks(sort="duration", order="desc", limit=1)
    assert total == 2 and page[0].title == "One"
    page, total = store.list_tracks(offset=1, limit=1, sort="title", order="asc")
    assert [p.title for p in page] == ["Two"]
    with pytest.raises(ValidationError):
        store.list_tracks(sort="hacker")

    assert store.delete_track(rec.track_id) is True
    assert store.delete_track(rec.track_id) is False
    assert store.get_track(rec.track_id) is None
    assert store.count_tracks() == 1
    stats = store.get_stats()
    assert stats["total_tracks"] == 1 and stats["total_hashes"] == 200


def test_query_hashes_returns_all_rows(store):
    h1, t1 = _hashes(10, 50)
    h2, t2 = _hashes(11, 50)
    shared = np.array([12345678, 12345678, 99], dtype=np.int64)
    h1 = np.concatenate([h1, shared])
    t1 = np.concatenate([t1, np.array([1, 2, 3], dtype=np.int64)])
    h2 = np.concatenate([h2, shared[:1]])
    t2 = np.concatenate([t2, np.array([7], dtype=np.int64)])
    r1 = store.add_track(_track("A"), h1, t1)
    r2 = store.add_track(_track("B"), h2, t2)

    hashes, refs, times = store.query_hashes(np.array([12345678, 99, 424242], dtype=np.int64))
    rows = sorted(zip(hashes.tolist(), refs.tolist(), times.tolist()))
    assert rows == [(99, r1.ref, 3), (12345678, r1.ref, 1), (12345678, r1.ref, 2), (12345678, r2.ref, 7)]
    assert all(a.dtype == np.int64 for a in (hashes, refs, times))
    empty = store.query_hashes(np.array([], dtype=np.int64))
    assert all(a.size == 0 for a in empty)
    empty = store.query_hashes(np.array([5], dtype=np.int64))
    assert all(a.size == 0 for a in empty)

    store.delete_track(r1.track_id)
    hashes, refs, times = store.query_hashes(np.array([12345678, 99], dtype=np.int64))
    assert refs.tolist() == [r2.ref]

    # large batches work (beyond SQLite's variable limit)
    big_h, big_t = _hashes(12, 5000)
    store.add_track(_track("Big"), big_h, big_t)
    hashes, refs, times = store.query_hashes(np.unique(big_h))
    assert hashes.size == np.unique(big_h).size


def test_replace_same_track_id_is_atomic(store):
    h1, t1 = _hashes(20, 30)
    rec = store.add_track(_track("Old"), h1, t1)
    h2, t2 = _hashes(21, 10)
    replaced = store.add_track(TrackRecord(track_id=rec.track_id, title="New"), h2, t2)
    assert replaced.track_id == rec.track_id and store.count_tracks() == 1
    assert store.get_track(rec.track_id).title == "New"
    hashes, _, _ = store.query_hashes(np.unique(np.concatenate([h1, h2])))
    assert hashes.size == np.unique(h2).size


def test_update_and_validation(store):
    rec = store.add_track(_track("U"), *_hashes(30, 5))
    updated = store.update_track(rec.track_id, {"title": "  New Title ", "tags": "A, b ,a", "metadata": {"agent": "x"}})
    assert updated.title == "New Title" and updated.tags == ["a", "b"] and updated.metadata == {"agent": "x"}
    with pytest.raises(ValidationError):
        store.update_track(rec.track_id, {"filepath": "/etc/passwd"})
    with pytest.raises(ValidationError):
        store.update_track(rec.track_id, {"metadata": "not a dict"})
    with pytest.raises(NotFoundError):
        store.update_track("missing", {"title": "x"})
    with pytest.raises(NotFoundError):
        store.require_track("missing")


def test_bulk_delete_and_clear(store):
    ids = [store.add_track(_track(f"T{i}"), *_hashes(40 + i, 5)).track_id for i in range(4)]
    assert store.delete_tracks(ids[:2] + ["missing"]) == 2
    assert store.count_tracks() == 2
    store.set_meta("custom", "value")
    store.clear()
    assert store.count_tracks() == 0 and store.get_meta("custom") == "value"
    assert store.health_check()


def test_meta_and_fingerprint_compat(store):
    assert store.get_meta(META_SIGNATURE) is None
    store.initialize("sig-a", {"fan_value": 10}, "strict")
    assert store.get_meta(META_SIGNATURE) == "sig-a"
    store.initialize("sig-a", {"fan_value": 10}, "strict")  # the same signature again is fine
    store.add_track(_track("X"), *_hashes(50, 5))
    with pytest.raises(FingerprintCompatibilityError) as exc:
        store.initialize("sig-b", {"fan_value": 11}, "strict")
    assert exc.value.details["stored_signature"] == "sig-a"
    store.initialize("sig-b", {"fan_value": 11}, "warn")  # only logs
    store.initialize("sig-b", {"fan_value": 11}, "ignore")
    assert store.get_meta(META_SIGNATURE) == "sig-a"  # initialize() never re-stamps by itself, that takes an explicit db reset


def test_tag_counts(store):
    store.add_track(_track("a", tags=["demo", "music"]), *_hashes(51, 3))
    store.add_track(_track("b", tags=["demo"]), *_hashes(52, 3))
    store.add_track(_track("c"), *_hashes(53, 3))
    assert store.tag_counts() == {"demo": 2, "music": 1}


def test_helpers():
    assert normalize_tags(" A, b,,A ") == ["a", "b"]
    assert normalize_tags(["X", "x", " y "]) == ["x", "y"]
    assert normalize_tags(None) == []
    clean = validate_track_changes({"title": None, "artist": "Z"})
    assert clean == {"title": "", "artist": "Z"}
    with pytest.raises(ValidationError):
        validate_track_changes({"metadata": {"big": "x" * 70000}})
    rec = TrackRecord.from_dict({"track_id": "id", "title": "t", "unknown": 1})
    assert rec.track_id == "id" and rec.tags == [] and "unknown" not in rec.to_dict()
    assert "filepath" not in rec.to_dict(include_path=False)


# ---------------------------------------------------------------------------
# SQLite specifics
# ---------------------------------------------------------------------------


def test_sqlite_rejects_legacy_v1_database(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE songs (song_id TEXT PRIMARY KEY, title TEXT)")
    conn.execute("CREATE TABLE fingerprints (hash_value INTEGER, song_id TEXT, time_offset INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(FingerprintCompatibilityError, match=r"1\.x"):
        SQLiteStore(str(path))


def test_sqlite_rejects_newer_schema(tmp_path):
    path = tmp_path / "future.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version=99")
    conn.commit()
    conn.close()
    with pytest.raises(StorageError, match="newer"):
        SQLiteStore(str(path))


def test_sqlite_persists_and_reopens(tmp_path):
    path = str(tmp_path / "p.db")
    s1 = SQLiteStore(path)
    rec = s1.add_track(_track("Persist", tags=["t"]), *_hashes(60, 20))
    s1.set_meta("k", "v")
    s1.close()
    s2 = SQLiteStore(path)
    assert s2.get_track(rec.track_id).tags == ["t"] and s2.get_meta("k") == "v"
    stats = s2.get_stats()
    assert stats["db_size_bytes"] > 0 and stats["persistent"] is True and stats["db_path"] == path
    assert s2.unique_hash_count() == np.unique(_hashes(60, 20)[0]).size
    s2.checkpoint()
    s2.vacuum()
    s2.close()


def test_sqlite_rejects_memory_path_and_prunes_dead_thread_connections(tmp_path):
    with pytest.raises(StorageError, match="memory"):
        SQLiteStore(":memory:")
    store = SQLiteStore(str(tmp_path / "prune.db"))

    def touch() -> None:
        store.count_tracks()

    for _ in range(5):
        t = threading.Thread(target=touch)
        t.start()
        t.join()
    assert store.open_connections == 1  # only the main thread's connection survives
    store.close()


def test_sqlite_batched_writes_are_searchable_and_flushed(tmp_path):
    store = SQLiteStore(str(tmp_path / "batch.db"), write_batch_rows=1_000)
    small = store.add_track(_track("small"), *_hashes(90, 100))
    assert store.pending_rows == 100 and store.get_stats()["pending_rows"] == 100
    # buffered rows are visible to lookups
    h, r, _t = store.query_hashes(np.unique(_hashes(90, 100)[0]))
    assert set(r.tolist()) == {small.ref} and h.size == 100
    # crossing the threshold flushes everything in one sorted transaction
    big = store.add_track(_track("big"), *_hashes(91, 2000))
    assert store.pending_rows == 0
    conn = sqlite3.connect(str(tmp_path / "batch.db"))
    assert conn.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0] == 2100
    assert conn.execute("SELECT COUNT(*) FROM tracks WHERE flushed=0").fetchone()[0] == 0
    conn.close()
    # deleting a buffered track removes its pending rows too
    store.add_track(_track("gone"), *_hashes(92, 10))
    gone = store.list_tracks(query="gone")[0][0]
    assert store.pending_rows == 10
    store.delete_track(gone.track_id)
    assert store.pending_rows == 0
    assert store.get_track(big.track_id) is not None
    store.close()


def _crash(store: SQLiteStore) -> None:
    """End a store the way a killed process does: what is in memory is gone, and the lock is given up."""
    store._pending = HashIndex()
    store.close()


def test_sqlite_returns_the_tracks_a_crash_lost(tmp_path):
    path = str(tmp_path / "crash.db")
    store = SQLiteStore(path, write_batch_rows=1_000)
    safe = store.add_track(_track("safe"), *_hashes(100, 1500))
    lost = store.add_track(_track("lost", tags=["keep"], filepath="/x/lost.wav"), *_hashes(101, 100))
    assert store.pending_rows == 100
    _crash(store)

    reopened = SQLiteStore(path, write_batch_rows=1_000)
    (found,) = reopened.recover()
    assert (found.track_id, found.title, found.tags, found.filepath) == (lost.track_id, "lost", ["keep"], "/x/lost.wav")
    assert reopened.get_track(safe.track_id) is not None and reopened.get_track(lost.track_id) is None
    assert reopened.recover() == []  # they are handed out once
    reopened.close()


def test_sqlite_second_process_leaves_the_buffer_of_the_first_alone(tmp_path):
    """`audiofp stats` next to a running server used to delete every track the server had not written yet."""
    path = str(tmp_path / "shared.db")
    server = SQLiteStore(path, write_batch_rows=10_000)
    buffered = server.add_track(_track("buffered"), *_hashes(110, 500))
    assert server.pending_rows == 500

    other = SQLiteStore(path, write_batch_rows=10_000)
    assert other.recover() == [] and other.get_track(buffered.track_id) is not None
    direct = other.add_track(_track("direct"), *_hashes(111, 500))
    assert other.pending_rows == 0  # without the lock it writes straight to disk
    assert set(server.query_hashes(np.unique(_hashes(111, 500)[0]))[1].tolist()) == {direct.ref}
    other.close()

    server.close()
    reopened = SQLiteStore(path)
    assert reopened.count_tracks() == 2 and reopened.recover() == []
    assert set(reopened.query_hashes(np.unique(_hashes(110, 500)[0]))[1].tolist()) == {buffered.ref}
    reopened.close()


def test_sqlite_tracks_stay_searchable_during_a_flush(tmp_path):
    store = SQLiteStore(str(tmp_path / "flush.db"))
    hashes, times = _hashes(120, 300_000)
    store.add_track(_track("big"), hashes, times)
    probe = np.unique(hashes[:500])
    expected = np.unique(store.query_hashes(probe)[0]).size
    flush = threading.Thread(target=store.flush)
    flush.start()
    seen = []
    while flush.is_alive():
        seen.append(np.unique(store.query_hashes(probe)[0]).size)
    flush.join()
    seen.append(np.unique(store.query_hashes(probe)[0]).size)
    assert store.pending_rows == 0 and set(seen) == {expected}
    store.close()


def test_hash_index_against_a_plain_list():
    rng = np.random.default_rng(3)
    index, rows = HashIndex(), []
    for ref in range(1, 200):
        n = int(rng.integers(0, 60))
        hashes, times = rng.integers(0, 500, n), rng.integers(0, 1000, n)
        index.add(ref, hashes, times)
        rows += [(int(h), ref, int(t)) for h, t in zip(hashes, times)]
        if ref % 3 == 0:
            gone = int(rng.integers(1, ref + 1))
            index.remove([gone])
            rows = [row for row in rows if row[1] != gone]
        if ref % 20 == 0:
            wanted = np.unique(rng.integers(0, 500, 100))
            at, refs, times = index.snapshot().lookup(wanted)
            assert sorted(zip(wanted[at].tolist(), refs.tolist(), times.tolist())) == sorted(r for r in rows if r[0] in set(wanted.tolist()))
    assert index.rows == len(rows) and len(index._segments) < 12
    hashes, refs, times = index.rows_by_hash()
    assert (np.diff(hashes) >= 0).all() and sorted(zip(hashes.tolist(), refs.tolist(), times.tolist())) == sorted(rows)


def test_sqlite_refs_are_never_reused(tmp_path):
    store = SQLiteStore(str(tmp_path / "refs.db"))
    first = store.add_track(_track("a"), *_hashes(130, 5))
    last = store.add_track(_track("b"), *_hashes(131, 5))
    store.delete_track(last.track_id)
    assert store.add_track(_track("c"), *_hashes(132, 5)).ref > last.ref > first.ref
    store.clear()
    assert store.add_track(_track("d"), *_hashes(133, 5)).ref > last.ref + 1
    store.close()


def test_sqlite_deleted_fingerprints_are_removed_later(tmp_path, monkeypatch):
    from fingerprint.storage import sqlite_store

    monkeypatch.setattr(sqlite_store, "PURGE_MIN_ROWS", 0)
    monkeypatch.setattr(sqlite_store, "PURGE_SHARE", 0.6)
    store = SQLiteStore(str(tmp_path / "purge.db"), write_batch_rows=0)
    tracks = [store.add_track(_track(f"t{i}"), *_hashes(140 + i, 100)) for i in range(4)]
    rows = lambda: store._conn().execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]  # noqa: E731

    store.delete_track(tracks[0].track_id)
    assert rows() == 400 and store.count_tracks() == 3
    assert store.query_hashes(np.unique(_hashes(140, 100)[0]))[0].size == 0  # a search doesn't see them any more
    assert store.purge_deleted() == 100 and rows() == 300

    store.delete_tracks([tracks[1].track_id, tracks[2].track_id])  # two thirds of what is there, so it is worth it at once
    assert rows() == 100
    store.close()


def test_sqlite_upgrades_a_v3_database(tmp_path):
    path = tmp_path / "v3.db"
    conn = sqlite3.connect(path)
    for statement in SQLiteStore._SCHEMA_V2 + SQLiteStore._SCHEMA_V3:
        conn.execute(statement)
    conn.execute("INSERT INTO tracks (ref, track_id, title, num_hashes, indexed_at) VALUES (7, 'old', 'Old track', 1, 1.0)")
    conn.execute("INSERT INTO fingerprints VALUES (42, 7, 3)")
    conn.execute("PRAGMA user_version=3")
    conn.commit()
    conn.close()
    store = SQLiteStore(str(path))
    old = store.get_track("old")
    assert old.title == "Old track" and old.signature == ""
    assert store.query_hashes(np.array([42]))[1].tolist() == [7]
    assert store.add_track(_track("new"), *_hashes(150, 3)).ref == 8
    store.close()


def test_sqlite_common_hash_cap(tmp_path):
    store = SQLiteStore(str(tmp_path / "cap.db"), write_batch_rows=0)
    common = np.full(50, 777, dtype=np.int64)
    for i in range(3):
        store.add_track(_track(f"t{i}"), np.concatenate([common, np.array([1000 + i])]), np.arange(51, dtype=np.int64))
    stats: dict = {}
    h, _r, _t = store.query_hashes(np.array([777, 1000, 1001], dtype=np.int64), max_rows_per_hash=100, stats=stats)
    assert stats["skipped_hashes"] == 1 and 777 not in h.tolist() and set(h.tolist()) == {1000, 1001}
    h, _r, _t = store.query_hashes(np.array([777], dtype=np.int64))
    assert h.size == 150  # with no cap every row comes back
    store.close()


def test_sqlite_concurrent_writers(tmp_path):
    store = SQLiteStore(str(tmp_path / "c.db"))
    errors: list[Exception] = []

    def worker(i: int) -> None:
        try:
            for j in range(5):
                store.add_track(_track(f"w{i}-{j}"), *_hashes(1000 * i + j, 300))
        except Exception as exc:  # pragma: no cover (failure path)
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and store.count_tracks() == 30
    store.close()


def test_sqlite_like_escaping(tmp_path):
    store = SQLiteStore(str(tmp_path / "l.db"))
    store.add_track(_track("100% match"), *_hashes(70, 3))
    store.add_track(_track("under_score"), *_hashes(71, 3))
    store.add_track(_track("plain"), *_hashes(72, 3))
    assert store.list_tracks(query="100%")[1] == 1
    assert store.list_tracks(query="_score")[1] == 1
    assert store.list_tracks(query="%")[1] == 1
    store.close()


def test_create_storage_factory(tmp_path):
    s = Settings.load(dotenv=False, env={}, storage_type="sqlite", sqlite_path=str(tmp_path / "f.db"))
    store = create_storage(s)
    assert store.backend_name == "sqlite" and store.get_meta(META_SIGNATURE) == s.fingerprint_signature()
    store.add_track(_track("x"), *_hashes(80, 3))
    store.close()
    other = Settings.load(dotenv=False, env={}, storage_type="sqlite", sqlite_path=str(tmp_path / "f.db"), fan_value=3)
    with pytest.raises(FingerprintCompatibilityError):
        create_storage(other)
    other_warn = Settings.load(dotenv=False, env={}, storage_type="sqlite", sqlite_path=str(tmp_path / "f.db"), fan_value=3, fingerprint_compat="warn")
    create_storage(other_warn).close()
    mem = create_storage(Settings.load(dotenv=False, env={}, storage_type="memory"))
    assert mem.backend_name == "memory"
    assert json.loads(mem.get_meta("fingerprint_params"))["fan_value"] == 10
