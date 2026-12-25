"""The Python interface."""

from __future__ import annotations

import pytest

from fingerprint import Library
from fingerprint.utils.exceptions import ConfigurationError


def test_index_search_and_reopen(tmp_path, audio_dir, monkeypatch):
    monkeypatch.setenv("AUDIOFP_STORAGE_TYPE", "memory")  # the environment has no say here
    song = audio_dir / "Beta - Second Song.wav"
    with Library(tmp_path / "library") as library:
        summary = library.index(song, audio_dir / "missing.wav", tags="music")
        assert (summary.indexed, summary.failed) == (1, 1)
        assert library.index(audio_dir).duplicates >= 1

    with Library(tmp_path / "library") as library:
        result = library.search(audio_dir / "clip_second_song_at_12s.wav", tag=" Music")  # tags have no case
        best = result["matches"][0]
        assert best["title"] == "Second Song" and best["track_offset_sec"] == pytest.approx(12.0, abs=0.1)
        assert [t.title for t in library.tracks(tag="music")] == ["Second Song"]
        assert len(library.tracks()) > 1
        assert library.delete(best["track_id"]) and song.exists()
        assert library.tracks(tag="music") == []


def test_unknown_settings_are_refused(tmp_path):
    with pytest.raises(ConfigurationError):
        Library(tmp_path, min_scroe=3)
