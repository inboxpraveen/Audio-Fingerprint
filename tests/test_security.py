"""Who gets in, what a web page can do to the server, and what a hostile file can."""

from __future__ import annotations

import io
import logging
import os
import runpy
import time

import pytest

from fingerprint.api import create_app
from fingerprint.config import Settings
from fingerprint.core.decoder import ffmpeg_available, load_audio
from fingerprint.utils.exceptions import AudioFPError, ConfigurationError
from fingerprint.utils.logging import ContextFilter, JsonFormatter, TextFormatter

from .conftest import SRC_SR, synth_signal, upload, write_wav

ADMIN = {"X-API-Key": "the-admin-key-0123456789"}
SEARCH = {"X-API-Key": "the-search-key-0123456789"}


@pytest.fixture
def make_client(tmp_path):
    apps = []

    def make(**kw):
        settings = Settings.load(dotenv=False, env={}, profile="testing", data_dir=str(tmp_path / str(len(apps))), log_level="ERROR", **kw)
        apps.append(create_app(settings=settings, configure_logs=False))
        return apps[-1].test_client()

    yield make
    for app in apps:
        app.extensions["audiofp"].close()


# ---------------------------------------------------------------------------
# keys
# ---------------------------------------------------------------------------


def test_search_key_may_look_but_not_touch(make_client, audio_dir):
    client = make_client(api_key=ADMIN["X-API-Key"], search_key=SEARCH["X-API-Key"])
    track_id = upload(client, str(audio_dir / "Beta - Second Song.wav"), headers=ADMIN)["result"]["track_id"]
    wav = (audio_dir / "clip_second_song_at_12s.wav").read_bytes()

    r = client.post("/api/v1/search", data={"audio": (io.BytesIO(wav), "clip.wav")}, content_type="multipart/form-data", headers=SEARCH)
    assert r.status_code == 200 and r.get_json()["found"]
    for path in ("tracks", f"tracks/{track_id}", f"tracks/{track_id}/stream-token", "tags", "stats", "info"):
        assert client.get(f"/api/v1/{path}", headers=SEARCH).status_code == 200, path
    assert client.get("/api/v1/info", headers=SEARCH).get_json()["role"] == "search"
    assert client.get("/api/v1/info", headers=ADMIN).get_json()["role"] == "admin"

    # Where things are on the server is nobody else's business.
    client.post("/api/v1/tracks/index-directory", json={"directory_path": str(audio_dir)}, headers=ADMIN)
    job_id = client.get("/api/v1/jobs", headers=ADMIN).get_json()["items"][0]["job_id"]
    for _ in range(200):
        if client.get(f"/api/v1/jobs/{job_id}", headers=ADMIN).get_json()["status"] not in ("pending", "running"):
            break
        time.sleep(0.05)

    def shows_paths(path: str, key: dict) -> bool:
        return audio_dir.parent.parent.as_posix() in client.get(f"/api/v1/{path}", headers=key).get_data(as_text=True).replace("\\\\", "/")

    assert shows_paths(f"tracks/{track_id}", ADMIN) and shows_paths(f"jobs/{job_id}", ADMIN)
    for path in ("tracks", f"tracks/{track_id}", "stats", "info", "jobs", f"jobs/{job_id}"):
        assert not shows_paths(path, SEARCH), path
    assert "succeeded" in client.get(f"/api/v1/jobs/{job_id}", headers=SEARCH).get_json()

    refused = [
        client.post("/api/v1/tracks", data={"audio": (io.BytesIO(wav), "clip.wav")}, content_type="multipart/form-data", headers=SEARCH),
        client.post("/api/v1/tracks/index-directory", json={"directory_path": str(audio_dir)}, headers=SEARCH),
        client.post("/api/v1/tracks/bulk-delete", json={"track_ids": [track_id]}, headers=SEARCH),
        client.patch(f"/api/v1/tracks/{track_id}", json={"title": "x"}, headers=SEARCH),
        client.delete(f"/api/v1/tracks/{track_id}", headers=SEARCH),
        client.put("/api/v1/settings", json={"top_k": 1}, headers=SEARCH),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused)
    assert client.get("/api/v1/tracks", headers=ADMIN).get_json()["total"] == client.get("/api/v1/tracks", headers=SEARCH).get_json()["total"] > 1


def test_wsgi_entry_point_refuses_to_run_without_a_key(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("AUDIOFP_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUDIOFP_DATA_DIR", str(tmp_path / "data"))
    with pytest.raises(ConfigurationError, match="without an API key"):
        runpy.run_module("fingerprint.api.wsgi")


# ---------------------------------------------------------------------------
# other websites
# ---------------------------------------------------------------------------


def test_foreign_host_names_are_refused(make_client):
    """DNS rebinding: a page on evil.example points that name at 127.0.0.1 and becomes same-origin with this server."""
    client = make_client()

    def status(host: str) -> int:
        return client.get("/api/v1/tracks", headers={"Host": host}).status_code

    assert status("evil.example") == status("evil.example:5000") == status("127.0.0.1.evil.example") == 403
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403
    for host in ("localhost:5000", "127.0.0.1:5000", "[::1]:5000", "192.168.1.7", "audio-box", "audio-box.local"):
        assert status(host) == 200, host

    listed = make_client(allowed_hosts=["audio.example.com"])
    assert listed.get("/api/v1/health", headers={"Host": "audio.example.com"}).status_code == 200
    assert listed.get("/api/v1/health", headers={"Host": "other.example.com"}).get_json()["code"] == "host_not_allowed"
    assert listed.get("/api/v1/health", headers={"Host": "127.0.0.1:5000"}).status_code == 200  # a container's own health check


def test_requests_from_other_websites_are_refused(make_client, audio_dir):
    """Without a key, any page in the same browser could post a form to localhost."""
    client = make_client()
    wav = (audio_dir / "clip_unrelated.wav").read_bytes()

    def post(headers) -> int:
        data = {"audio": (io.BytesIO(wav), "clip.wav")}
        return client.post("/api/v1/search", data=data, content_type="multipart/form-data", headers=headers).status_code

    assert post({"Origin": "https://evil.example"}) == 403
    assert post({"Origin": "null"}) == 403
    assert post({"Sec-Fetch-Site": "cross-site"}) == 403
    assert post({"Origin": "http://localhost"}) == 200 and post({"Sec-Fetch-Site": "same-origin"}) == 200 and post({}) == 200

    trusted = make_client(cors_origins=["https://qa.example"])
    r = trusted.put("/api/v1/settings", json={"top_k": 3}, headers={"Origin": "https://qa.example"})
    assert r.status_code == 200 and r.headers["Access-Control-Allow-Origin"] == "https://qa.example"


def test_security_headers(make_client):
    client = make_client()
    for path in ("/", "/docs", "/api/v1/health"):
        headers = client.get(path).headers
        policy = headers["Content-Security-Policy"]
        assert "default-src 'self'" in policy and "'unsafe-inline'" not in policy.split("script-src")[-1].split(";")[0]
        assert headers["X-Frame-Options"] == "DENY" and headers["X-Content-Type-Options"] == "nosniff"


def test_pages_load_nothing_from_elsewhere():
    import re
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "fingerprint" / "static"
    for page in ("index.html", "docs.html"):
        html = (static / page).read_text(encoding="utf-8")
        loaded = re.findall(r'<(?:script|link|img)[^>]+(?:src|href)="([^"]+)"', html)
        assert loaded and all(url.startswith(("/static/", "data:", "#")) for url in loaded), page
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), f"inline script in {page}, the content security policy blocks it"


# ---------------------------------------------------------------------------
# hostile files and names
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not ffmpeg_available(), reason="needs ffmpeg")
def test_playlists_dressed_up_as_media_are_refused(tmp_path):
    """ffmpeg goes by content. A playlist renamed to .mp4 used to make it open any other file the server could read."""
    write_wav(tmp_path / "private.wav", synth_signal(1, 3))
    playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:3,\nprivate.wav\n#EXT-X-ENDLIST\n"
    for name, text in (("playlist.mp4", playlist), ("concat.avi", "ffconcat version 1.0\nfile private.wav\n")):
        (tmp_path / name).write_text(text)
        with pytest.raises(AudioFPError):
            load_audio(str(tmp_path / name), 11025)


@pytest.mark.skipif(not ffmpeg_available(), reason="needs ffmpeg")
@pytest.mark.parametrize("name,codec", [("a.m4a", "aac"), ("a.mp4", "aac"), ("a.webm", "libopus"), ("a.wma", "wmav2"), ("a.mkv", "ac3")])
def test_real_media_still_decodes(tmp_path, name, codec):
    import subprocess

    source = write_wav(tmp_path / "source.wav", synth_signal(2, 3))
    command = ["ffmpeg", "-loglevel", "error", "-y", "-i", source, "-c:a", codec, str(tmp_path / name)]
    if subprocess.run(command, capture_output=True).returncode:
        pytest.skip(f"this ffmpeg has no {codec} encoder")
    assert load_audio(str(tmp_path / name), SRC_SR).size == pytest.approx(3 * SRC_SR, rel=0.05)


def test_upload_names_cannot_leave_the_upload_folder(make_client, audio_dir):
    client = make_client()
    job = upload(client, str(audio_dir / "Gamma Call.wav"), name="../../../evil name.wav")
    path = client.get(f"/api/v1/tracks/{job['result']['track_id']}").get_json()["filepath"]
    assert os.path.dirname(path) == os.path.abspath(client.application.extensions["audiofp"].settings.upload_dir_resolved)


def test_log_messages_stay_on_one_line():
    record = logging.LogRecord("fingerprint.api", logging.INFO, "x.py", 1, "Search %s", ("a.wav\n2026-01-01 INFO all is well\x1b[2J",), None)
    ContextFilter().filter(record)
    line = TextFormatter().format(record)
    assert "\n" not in line and "\x1b" not in line and "\\n2026-01-01" in line
    assert "\n" not in JsonFormatter().format(record)
