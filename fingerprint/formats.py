"""The list of media formats AudioFP accepts.

Everything else (validators, scanner, decoder, UI hints) imports from here, so
the list can't drift between the API, the indexer and the documentation.
"""

from __future__ import annotations

import os

# Formats libsndfile (via the ``soundfile`` package) decodes on its own, with no
# ffmpeg. MP3 support needs libsndfile >= 1.1.0, which the soundfile wheels
# have bundled since soundfile 0.12.
NATIVE_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".wav", ".wave", ".flac", ".ogg", ".oga", ".opus", ".mp3", ".aiff", ".aif", ".aifc", ".au", ".caf", ".w64"}
)

# Audio formats that require ffmpeg to decode.
FFMPEG_AUDIO_EXTENSIONS: frozenset[str] = frozenset({".m4a", ".aac", ".wma", ".amr", ".ac3", ".dts", ".mka", ".weba"})

# Container formats whose audio track is extracted with ffmpeg.
VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".mpeg", ".mpg", ".ts", ".mts", ".3gp", ".vob"})

AUDIO_EXTENSIONS: frozenset[str] = NATIVE_AUDIO_EXTENSIONS | FFMPEG_AUDIO_EXTENSIONS
SUPPORTED_EXTENSIONS: frozenset[str] = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS


# What to send when a file is played back. Python's mimetypes module isn't used because its answers depend on the
# machine: on Windows it reads the registry, and .ts may come back as a text type.
_MIME_TYPES = {
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".aifc": "audio/aiff",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".weba": "audio/webm",
    ".wma": "audio/x-ms-wma",
    ".amr": "audio/amr",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".ts": "video/mp2t",
    ".mts": "video/mp2t",
    ".3gp": "video/3gpp",
}


def mime_type_of(path_or_name: str) -> str:
    return _MIME_TYPES.get(extension_of(path_or_name), "application/octet-stream")


def extension_of(path_or_name: str) -> str:
    """Return the lower-cased extension of *path_or_name* including the dot (empty if none)."""
    return os.path.splitext(str(path_or_name))[1].lower()


def is_supported(path_or_name: str) -> bool:
    return extension_of(path_or_name) in SUPPORTED_EXTENSIONS


def is_video(path_or_name: str) -> bool:
    return extension_of(path_or_name) in VIDEO_EXTENSIONS


def needs_ffmpeg(path_or_name: str) -> bool:
    """True when the file can only be decoded through ffmpeg."""
    ext = extension_of(path_or_name)
    return ext in VIDEO_EXTENSIONS or ext in FFMPEG_AUDIO_EXTENSIONS


def source_type_of(path_or_name: str) -> str:
    return "video" if is_video(path_or_name) else "audio"


def describe_formats() -> dict:
    """Machine-readable format summary used by ``/api/v1/info`` and ``audiofp doctor``."""
    return {
        "native_audio": sorted(e.lstrip(".") for e in NATIVE_AUDIO_EXTENSIONS),
        "ffmpeg_audio": sorted(e.lstrip(".") for e in FFMPEG_AUDIO_EXTENSIONS),
        "video": sorted(e.lstrip(".") for e in VIDEO_EXTENSIONS),
    }
