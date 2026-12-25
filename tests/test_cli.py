"""The ``audiofp`` command line interface."""

from __future__ import annotations

import csv
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

from fingerprint.cli import EXIT_ERROR, EXIT_OK, EXIT_USAGE, _csv_safe, _install_shutdown_signals, main


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """Isolated data dir + SQLite database for CLI runs."""
    monkeypatch.chdir(tmp_path)
    for var in list(os.environ):
        if var.startswith("AUDIOFP_"):
            monkeypatch.delenv(var)
    return ["--profile", "testing", "--storage", "sqlite", "--sqlite-path", str(tmp_path / "cli.db"), "--data-dir", str(tmp_path / "data"), "--quiet"]


def test_help_and_usage(capsys):
    assert main([]) == EXIT_USAGE
    assert main(["tracks"]) == EXIT_USAGE
    assert main(["db"]) == EXIT_USAGE
    with pytest.raises(SystemExit):
        main(["--version"])
    assert "audiofp" in capsys.readouterr().out


def test_config_and_doctor(cli_env, capsys):
    assert main(["config", "--json", *cli_env]) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["storage_type"] == "sqlite" and data["_fingerprint_signature"] and data["api_key"] == ""
    assert main(["config", "--describe"]) == EXIT_OK
    table = capsys.readouterr().out
    assert "AUDIOFP_SAMPLE_RATE" in table and "## Database" in table
    assert main(["doctor", *cli_env]) == EXIT_OK
    out = capsys.readouterr().out
    assert "[ok]" in out and "Storage" in out and "fingerprint signature" in out


def test_index_search_stats_tracks_db(cli_env, audio_dir, capsys):
    assert main(["index", str(audio_dir), *cli_env]) == EXIT_ERROR  # broken.wav fails, so the exit is non-zero, but the rest still get indexed
    out = capsys.readouterr().out
    assert "6 indexed" in out and "1 failed" in out

    assert main(["index", str(audio_dir), "--json", *cli_env]) == EXIT_ERROR
    summary = json.loads(capsys.readouterr().out)
    assert summary["duplicates"] == 6 and summary["indexed"] == 0

    assert main(["stats", "--full", *cli_env]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Tracks:         6" in out and "Unique hashes" in out

    # The clip itself was indexed too (it is in the folder), so it matches itself first and the song second.
    assert main(["search", str(audio_dir / "clip_second_song_at_12s.wav"), *cli_env]) == EXIT_OK
    out = capsys.readouterr().out
    assert "Second Song" in out and "at 0:12-0:1" in out

    assert main(["search", str(audio_dir / "clip_second_song_at_12s.wav"), "--json", "--top-k", "3", *cli_env]) == EXIT_OK
    result = json.loads(capsys.readouterr().out)
    titles = [m["title"] for m in result["matches"]]
    assert result["found"] and titles[0] == "clip_second_song_at_12s" and "Second Song" in titles  # noisy copy ranks in between

    from .conftest import synth_signal, write_wav

    unrelated = write_wav(audio_dir.parent / "unrelated_not_indexed.wav", synth_signal(seed=4321, seconds=4))
    assert main(["search", unrelated, *cli_env]) == EXIT_ERROR
    assert "No match" in capsys.readouterr().out
    assert main(["search", str(audio_dir / "missing.wav"), *cli_env]) == EXIT_USAGE

    assert main(["tracks", "list", "--q", "call", "--json", *cli_env]) == EXIT_OK
    listing = json.loads(capsys.readouterr().out)
    assert listing["total"] == 1
    track_id = listing["items"][0]["track_id"]
    assert main(["tracks", "show", track_id, *cli_env]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["track_id"] == track_id
    assert main(["tracks", "delete", track_id, "--yes", *cli_env]) == EXIT_OK
    assert main(["tracks", "list", *cli_env]) == EXIT_OK
    assert "5 track(s)" in capsys.readouterr().out
    assert main(["tracks", "show", "nope", *cli_env]) == EXIT_ERROR
    assert "not_found" in capsys.readouterr().err

    assert main(["db", "check", *cli_env]) == EXIT_OK
    assert main(["db", "vacuum", *cli_env]) == EXIT_OK
    assert main(["db", "reset", "--yes", *cli_env]) == EXIT_OK
    capsys.readouterr()
    assert main(["stats", "--json", *cli_env]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["total_tracks"] == 0


def test_index_nonexistent_path(cli_env, capsys, tmp_path):
    assert main(["index", str(tmp_path / "nowhere"), *cli_env]) == EXIT_USAGE
    (tmp_path / "empty").mkdir()
    assert main(["index", str(tmp_path / "empty"), *cli_env]) == EXIT_ERROR


def test_demo_scan_and_reindex(cli_env, capsys, tmp_path, monkeypatch):
    """The first minutes with the tool, as the README describes them."""
    demo = tmp_path / "demo"
    assert main(["demo", str(demo)]) == EXIT_OK
    assert "audiofp scan" in capsys.readouterr().out
    assert main(["demo", str(demo)]) == EXIT_USAGE  # never writes into a folder that has something in it

    calls = str(demo / "calls")
    assert main(["scan", calls, *cli_env]) == EXIT_ERROR  # nothing to look for yet
    assert "library is empty" in capsys.readouterr().err

    assert main(["index", str(demo / "patterns"), "--tags", "demo", *cli_env]) == EXIT_OK
    capsys.readouterr()
    assert main(["search", str(demo / "clip.wav"), "--json", *cli_env]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["matches"][0]["title"] == "Hold music"

    with open(demo / "expected.csv", encoding="utf-8", newline="") as fh:
        expected = [(row["recording"], row["pattern"], float(row["start_sec"])) for row in csv.DictReader(fh)]
    out_file = tmp_path / "found.csv"
    code = main(["scan", calls, "--expect", "Compliance disclaimer", "--out", str(out_file), *cli_env])
    out = capsys.readouterr().out
    assert code == EXIT_ERROR and "Call 1043 (no disclaimer).wav" in out  # two calls never say it
    with open(out_file, encoding="utf-8", newline="") as fh:
        found = [(os.path.basename(row["file"]), row["pattern"], float(row["start"])) for row in csv.DictReader(fh)]
    assert len(found) == len(expected) == 16
    for name, pattern, start in expected:
        assert any(f == name and p == pattern and abs(s - start) < 0.6 for f, p, s in found), (name, pattern, start)

    assert main(["scan", calls, "--expect", "compliance disclaimer", "--tag", "Demo", "--json", *cli_env]) == EXIT_ERROR
    absent = [os.path.basename(a["file"]) for a in json.loads(capsys.readouterr().out)["absent"]]
    assert absent == ["Call 1043 (no disclaimer).wav", "Call 1045 (outbound).wav"]

    # A typing mistake must not look like a report in which every call is missing something.
    assert main(["scan", calls, "--tag", "other", *cli_env]) == EXIT_USAGE
    assert "no track in the library has the tag 'other'" in capsys.readouterr().err
    assert main(["scan", calls, "--expect", "Complience disclaimer", *cli_env]) == EXIT_USAGE
    assert "'Complience disclaimer'" in capsys.readouterr().err
    assert main(["scan", calls, "--expect", "demo", "--tag", "demo", "--json", *cli_env]) == EXIT_ERROR  # one call has none of them
    assert [os.path.basename(a["file"]) for a in json.loads(capsys.readouterr().out)["absent"]] == ["Call 1045 (outbound).wav"]

    # Other fingerprint settings: the library refuses to open until it has been indexed again.
    monkeypatch.setenv("AUDIOFP_FAN_VALUE", "8")
    assert main(["tracks", "list", *cli_env]) == EXIT_ERROR
    assert "audiofp reindex" in capsys.readouterr().err
    (demo / "patterns" / "Brand jingle.wav").unlink()
    assert main(["reindex", *cli_env]) == EXIT_ERROR
    assert "3 to index again, 1 without their original file" in capsys.readouterr().out
    assert main(["reindex", "--drop-missing", *cli_env]) == EXIT_OK
    capsys.readouterr()
    assert main(["tracks", "list", "--json", *cli_env]) == EXIT_OK
    listing = json.loads(capsys.readouterr().out)
    assert listing["total"] == 3 and all(t["tags"] == ["demo"] for t in listing["items"])
    assert main(["search", str(demo / "clip.wav"), *cli_env]) == EXIT_OK


def test_spreadsheet_formulas_are_defused():
    assert _csv_safe("=HYPERLINK(1)") == "'=HYPERLINK(1)" and _csv_safe("@x") == "'@x"
    assert _csv_safe("Hold music") == "Hold music" and _csv_safe(-3.5) == -3.5


def test_serve_refuses_an_open_server(cli_env, capsys):
    assert main(["serve", "--host", "0.0.0.0", *cli_env]) == EXIT_ERROR
    assert "AUDIOFP_API_KEY" in capsys.readouterr().err


def test_run_py_translates_legacy_flags():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("run_compat", Path(__file__).resolve().parents[1] / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    assert module._translate(["--env", "production", "--port", "8080"]) == ["serve", "--profile", "production", "--port", "8080"]
    assert module._translate(["--env=development"]) == ["serve", "--profile", "development"]


def test_sigterm_becomes_clean_shutdown():
    """`audiofp serve` turns SIGTERM into SystemExit so the storage buffer is flushed on `systemctl stop` / `docker stop`."""
    previous = signal.getsignal(signal.SIGTERM)
    try:
        _install_shutdown_signals()
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler) and handler is not previous
        with pytest.raises(SystemExit) as exc:
            handler(signal.SIGTERM, None)
        assert exc.value.code == 128 + int(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM cannot be delivered to a child process on Windows")
def test_serve_stops_cleanly_on_sigterm(tmp_path):
    """End to end: `audiofp serve` under waitress exits promptly and without a traceback on SIGTERM."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "AUDIOFP_PROFILE": "testing", "AUDIOFP_STORAGE_TYPE": "sqlite", "AUDIOFP_LOG_LEVEL": "INFO"}
    cmd = [sys.executable, "-m", "fingerprint", "serve", "--port", str(port), "--data-dir", str(tmp_path)]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                if proc.poll() is not None:
                    raise AssertionError("server exited early: " + proc.stdout.read()) from None
                time.sleep(0.1)
        else:
            raise AssertionError("server did not come up")
        proc.send_signal(signal.SIGTERM)
        output = proc.communicate(timeout=20)[0]
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode in (0, 128 + int(signal.SIGTERM)), output
    assert "Traceback" not in output, output
