"""Typed configuration, read from the environment.

Settings come from three layers. Each layer overrides the one before it:

1. The field defaults on :class:`Settings`.
2. The selected profile: ``development``, ``production`` or ``testing``.
3. Environment variables with the ``AUDIOFP_`` prefix. These can also come
   from a ``.env`` file in the working directory.

Example::

    AUDIOFP_PROFILE=production AUDIOFP_PORT=8080 AUDIOFP_API_KEY=secret audiofp serve

Every option is documented in ``docs/CONFIGURATION.md``. That file is generated
from the field metadata below, so the two can't drift apart.
"""

from __future__ import annotations

import difflib
import hashlib
import ipaddress
import json
import math
import os
import secrets
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from typing import Any, ClassVar

from .utils.exceptions import ConfigurationError

ENV_PREFIX = "AUDIOFP_"
PROFILES = ("development", "production", "testing")

# bump this when an algorithm change (hash layout, STFT framing, peak picking
# rules) makes stored fingerprints incompatible with freshly computed ones.
# Parameter changes are already covered by the signature.
FINGERPRINT_ALGORITHM_VERSION = 3

# Settings of earlier versions. Setting one of these gets a hint at start-up; it would otherwise be ignored in silence.
REMOVED_SETTINGS = {
    "DEBUG": "it is gone, AUDIOFP_LOG_LEVEL=DEBUG gives the detailed logs",
    "MIN_ALIGNED_HASHES": "use AUDIOFP_MIN_SCORE",
    "MIN_PEAK_RATIO": "use AUDIOFP_MIN_SCORE",
    "MIN_AMPLITUDE": "use AUDIOFP_PEAK_THRESHOLD",
    "PEAK_NEIGHBORHOOD_SIZE": "use AUDIOFP_PEAK_NEIGHBORHOOD_BINS and AUDIOFP_PEAK_NEIGHBORHOOD_FRAMES",
    "SQLITE_TRACK_INDEX": "deleting tracks is fast without it now",
}
# Read somewhere else: the .env path here, the others by docker-compose.yml and the tests.
_OTHER_VARIABLES = frozenset({"ENV_FILE", "BIND", "RECORDINGS", "TEST_POSTGRES_DSN"})


_NOT_NEGATIVE = (
    "ffmpeg_timeout",
    "max_concurrent_searches",
    "sqlite_mmap_mb",
    "sqlite_write_batch_rows",
    "min_free_disk_mb",
    "index_workers",
    "offset_tolerance_frames",
    "job_max_errors",
    "log_backup_count",
)
_AT_LEAST_ONE = (
    "query_fan_value",
    "max_occurrences_per_track",
    "max_query_seconds",
    "sqlite_cache_mb",
    "postgres_pool_size",
    "max_upload_mb",
    "max_concurrent_jobs",
    "max_queued_jobs",
    "job_history_limit",
    "server_threads",
    "log_max_mb",
)


def _doc(help_text: str, **extra: Any) -> dict[str, Any]:
    meta = {"help": help_text}
    meta.update(extra)
    return meta


@dataclass
class Settings:
    """All runtime configuration for AudioFP.

    Field metadata keys: ``help`` is the text shown in the docs and ``secret``
    marks a value that is never printed. ``fingerprint`` marks a parameter that
    goes into the fingerprint signature. ``env=False`` stops a field being set
    from the environment.
    """

    # ------------------------------------------------------------------ general
    profile: str = field(default="development", metadata=_doc("A set of defaults: development, production or testing."))
    data_dir: str = field(default="data", metadata=_doc("Root folder for the database, uploads, logs and job history."))

    # ------------------------------------------------------------------ audio
    sample_rate: int = field(default=11025, metadata=_doc("Working sample rate in Hz. All audio is resampled to this before fingerprinting.", fingerprint=True))
    n_fft: int = field(default=2048, metadata=_doc("STFT window size in samples. Must be even.", fingerprint=True))
    hop_length: int = field(
        default=512, metadata=_doc("STFT hop size in samples. Time resolution of fingerprints is hop_length / sample_rate seconds.", fingerprint=True)
    )
    ffmpeg_binary: str = field(default="ffmpeg", metadata=_doc("Name or path of the ffmpeg executable."))
    ffmpeg_timeout: float = field(default=3600.0, metadata=_doc("Stop ffmpeg when one file takes longer than this many seconds. 0 means no limit."))
    chunk_seconds: float = field(
        default=30.0, metadata=_doc("Audio is decoded and fingerprinted in chunks of this many seconds, so memory use stays flat on hour-long files.")
    )
    max_query_seconds: float = field(
        default=3600.0,
        metadata=_doc(
            "Query audio longer than this is cut off and the response sets query.truncated. The default fits an hour-long call recording. Raise it for longer material."
        ),
    )

    # ------------------------------------------------------------------ fingerprint
    peak_neighborhood_bins: int = field(
        default=40,
        metadata=_doc(
            "A peak has to be the loudest cell in a window of this many frequency bins (a bin is about 5.4 Hz). Smaller gives more peaks.",
            fingerprint=True,
        ),
    )
    peak_neighborhood_frames: int = field(
        default=10,
        metadata=_doc("The same window in time, in frames (a frame is about 46 ms). Smaller gives more peaks.", fingerprint=True),
    )
    peak_threshold: float = field(
        default=0.1,
        metadata=_doc(
            "A peak has to reach this fraction of the loudness around it, measured over about two seconds. Lower keeps quieter detail and costs storage.",
            fingerprint=True,
        ),
    )
    fan_value: int = field(
        default=10,
        metadata=_doc(
            "Number of following peaks each anchor peak is paired with. Higher values produce more hashes, which helps with noisy audio and costs more storage.",
            fingerprint=True,
        ),
    )
    min_hash_time_delta: int = field(
        default=0,
        metadata=_doc(
            "Minimum frame distance between paired peaks. At 0, simultaneous peaks such as the harmonics of a chord are paired too, and those pairs hold up well in noise. Set 1 to leave them out on very repetitive tonal material.",
            fingerprint=True,
        ),
    )
    max_hash_time_delta: int = field(
        default=200, metadata=_doc("Maximum frame distance between paired peaks. 200 frames is about 9 s at the default rate.", fingerprint=True)
    )

    # ------------------------------------------------------------------ matching
    top_k: int = field(default=5, metadata=_doc("Default number of matches returned by a search."))
    max_top_k: int = field(default=50, metadata=_doc("Upper bound a client may request for top_k."))
    min_score: float = field(
        default=12.0,
        metadata=_doc(
            "How much evidence a match needs. Every half second that agrees earns up to 5 points. A single word or chord that two recordings share can fill two of them, so the default asks for a little more than that. Raise it to be stricter, lower it for clips under two seconds."
        ),
    )
    min_confidence: float = field(
        default=0.0, metadata=_doc("Leave out matches below this confidence, between 0 and 1. The score already decides what counts as a match, so 0 is fine.")
    )
    query_fan_value: int = field(
        default=20,
        metadata=_doc(
            "Like fan_value, but for the clip being searched. Higher finds more in noise and makes searches slower. Doesn't affect stored fingerprints."
        ),
    )
    query_shifts: int = field(
        default=2,
        metadata=_doc(
            "Analyse the clip on this many frame grids. 2 finds clearly more in noisy clips, 1 halves the search time. Doesn't affect stored fingerprints."
        ),
    )
    offset_tolerance_frames: int = field(
        default=1, metadata=_doc("Adjacent offset bins within +/- this many frames are merged when scoring. This absorbs jitter in where a clip starts.")
    )
    max_occurrences_per_track: int = field(default=100, metadata=_doc("Cap on the occurrences reported per track in 'occurrences' mode."))
    max_rows_per_hash: int = field(
        default=2000,
        metadata=_doc(
            "Query hashes that occur more than this many times in the library are ignored as 'stop words', typically hold-music loops and test tones. 0 disables the cap."
        ),
    )
    max_search_votes: int = field(
        default=5_000_000,
        metadata=_doc(
            "Upper bound on the offset votes examined per search. When a query would exceed it, the most common hashes are dropped first. This keeps memory bounded on very repetitive material."
        ),
    )
    max_concurrent_searches: int = field(
        default=0,
        metadata=_doc(
            "Searches that run at the same time. A few more wait their turn and the rest get a 503 with Retry-After, so a burst can't exhaust memory. 0 means min(4, CPU count)."
        ),
    )

    # ------------------------------------------------------------------ storage
    storage_type: str = field(default="sqlite", metadata=_doc("Storage backend: memory, sqlite or postgres."))
    sqlite_path: str = field(default="", metadata=_doc("SQLite database file. Defaults to <data_dir>/fingerprints.db."))
    sqlite_cache_mb: int = field(
        default=16,
        metadata=_doc(
            "SQLite page cache in MB. Every server thread has its own, so this multiplies. It matters little as long as sqlite_mmap_mb covers the database."
        ),
    )
    sqlite_mmap_mb: int = field(
        default=2048,
        metadata=_doc(
            "How much of the SQLite database is read through memory mapping, in MB. All threads share it and the operating system takes the memory back when something else needs it. 0 turns it off. SQLite itself allows about 2 GB."
        ),
    )
    sqlite_write_batch_rows: int = field(
        default=2_000_000,
        metadata=_doc(
            "Fingerprints collected in memory before they are written to SQLite together. Each takes 24 bytes. They can be searched while they wait, and they are written at the end of every indexing run and on shutdown. Raise it for a big import, 0 writes every track at once."
        ),
    )
    postgres_dsn: str = field(default="", metadata=_doc("PostgreSQL connection string, e.g. postgresql://user:pass@host:5432/audiofp.", secret=True))
    postgres_pool_size: int = field(default=4, metadata=_doc("Maximum pooled PostgreSQL connections."))
    fingerprint_compat: str = field(
        default="strict",
        metadata=_doc(
            "What to do when the database was built with different fingerprint parameters. strict refuses to start, warn logs it and carries on, ignore does nothing."
        ),
    )

    # ------------------------------------------------------------------ files / uploads
    upload_dir: str = field(default="", metadata=_doc("Where uploaded files are stored. Defaults to <data_dir>/uploads."))
    max_upload_mb: int = field(default=2048, metadata=_doc("Maximum request body size for uploads in MB."))
    keep_failed_uploads: bool = field(default=False, metadata=_doc("Keep uploaded files on disk when indexing fails. Useful when debugging."))
    dedupe: str = field(
        default="content",
        metadata=_doc(
            "How duplicates are detected when indexing. content compares a SHA-256 of the file bytes, path compares the file path, none turns it off."
        ),
    )
    min_free_disk_mb: int = field(
        default=500, metadata=_doc("Refuse uploads that would leave less than this much free space in the upload folder. 0 turns the check off.")
    )
    index_roots: list[str] = field(
        default_factory=list,
        metadata=_doc(
            "Comma-separated list of directories the server may index through the API. When empty, development allows any path and production allows none."
        ),
    )
    allow_directory_indexing: bool = field(default=True, metadata=_doc("Expose POST /tracks/index-directory. Turn it off to allow uploads only."))

    # ------------------------------------------------------------------ jobs
    index_workers: int = field(default=0, metadata=_doc("Threads that fingerprint files concurrently. 0 means min(4, CPU count)."))
    max_concurrent_jobs: int = field(default=2, metadata=_doc("How many indexing jobs may run at the same time. They all share the index worker pool."))
    max_queued_jobs: int = field(default=1000, metadata=_doc("Jobs that may wait to run. Further uploads get a 429 until the queue has room."))
    job_history_limit: int = field(default=200, metadata=_doc("Finished jobs kept in memory and on disk."))
    job_max_errors: int = field(default=500, metadata=_doc("Per-file errors kept for each job."))
    persist_jobs: bool = field(default=True, metadata=_doc("Write job records to <data_dir>/jobs so history survives restarts."))

    # ------------------------------------------------------------------ API / server
    host: str = field(default="127.0.0.1", metadata=_doc("Bind address for `audiofp serve`. Use 0.0.0.0 to expose on the network."))
    port: int = field(default=5000, metadata=_doc("Port for `audiofp serve`."))
    api_key: str = field(
        default="",
        metadata=_doc(
            "The key that may do everything. Sent as X-API-Key or Authorization: Bearer. Without one the API is open, which is only allowed on this machine (see allow_unauthenticated).",
            secret=True,
        ),
    )
    search_key: str = field(
        default="",
        metadata=_doc("An optional second key that may search and read the library but not change anything. For integrations and dashboards.", secret=True),
    )
    allow_unauthenticated: bool = field(
        default=False,
        metadata=_doc(
            "Let the server run without an API key in the production profile or on an address other machines can reach. Only for networks where everyone may read and delete everything, or behind a proxy that does the authentication."
        ),
    )
    allowed_hosts: list[str] = field(
        default_factory=list,
        metadata=_doc(
            "Comma-separated host names this server answers to, e.g. audiofp.example.com. When empty, a server with a key accepts any name, and one without a key accepts localhost, IP addresses and local names. That stops a web page from reaching it by pointing its own domain at your machine. '*' accepts everything."
        ),
    )
    cors_origins: list[str] = field(
        default_factory=list,
        metadata=_doc(
            "Comma-separated list of origins allowed to call the API from a browser. '*' allows any origin. Empty means same-origin only, which is all the bundled UI needs. Never use '*' on a server without an API key, because any website could then drive the API."
        ),
    )
    server_threads: int = field(default=8, metadata=_doc("Requests handled at the same time."))
    trust_proxy: bool = field(default=False, metadata=_doc("Believe the X-Forwarded headers of the reverse proxy in front. Only turn it on when there is one."))

    # ------------------------------------------------------------------ logging
    log_level: str = field(default="INFO", metadata=_doc("Log level: DEBUG, INFO, WARNING, ERROR."))
    log_format: str = field(default="text", metadata=_doc("Log output format: text or json."))
    log_file: str = field(
        default="auto",
        metadata=_doc(
            "Path of the rotating log file. 'auto' means <data_dir>/logs/audiofp.log in the production profile and console only in the others. 'none' or an empty value means console only."
        ),
    )
    log_max_mb: int = field(default=20, metadata=_doc("Rotate the log file after this many MB."))
    log_backup_count: int = field(default=5, metadata=_doc("Rotated log files to keep."))
    access_log: bool = field(default=True, metadata=_doc("Log one line per HTTP request."))

    # ------------------------------------------------------------------ derived helpers
    @property
    def sqlite_path_resolved(self) -> str:
        return os.path.normpath(self.sqlite_path or os.path.join(self.data_dir, "fingerprints.db"))

    @property
    def upload_dir_resolved(self) -> str:
        return self.upload_dir or os.path.join(self.data_dir, "uploads")

    @property
    def jobs_dir(self) -> str:
        return os.path.join(self.data_dir, "jobs")

    @property
    def runtime_settings_path(self) -> str:
        return os.path.join(self.data_dir, "runtime-settings.json")

    @property
    def log_file_resolved(self) -> str:
        """Concrete log file path, or '' for console-only logging."""
        value = (self.log_file or "").strip()
        if value.lower() in ("", "none", "off", "false"):
            return ""
        if value.lower() == "auto":
            return os.path.join(self.data_dir, "logs", "audiofp.log") if self.is_production else ""
        return value

    @property
    def max_content_length(self) -> int:
        return int(self.max_upload_mb) * 1024 * 1024

    @property
    def effective_index_workers(self) -> int:
        if self.index_workers and self.index_workers > 0:
            return int(self.index_workers)
        return max(1, min(4, os.cpu_count() or 1))

    @property
    def effective_concurrent_searches(self) -> int:
        return self.max_concurrent_searches if self.max_concurrent_searches > 0 else max(1, min(4, os.cpu_count() or 1))

    @property
    def is_production(self) -> bool:
        return self.profile == "production"

    @property
    def is_loopback(self) -> bool:
        """True when only this machine can connect to ``host``."""
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    def check_exposure(self, any_address: bool = False) -> None:
        """Refuse to serve an open API to other people. *any_address* is for when ``host`` isn't the address in use."""
        if self.api_key or self.allow_unauthenticated:
            return
        if any_address or self.is_production or not self.is_loopback:
            where = "in the production profile" if self.is_production else "through a WSGI server" if any_address else f"on {self.host}"
            raise ConfigurationError(
                f"Refusing to serve {where} without an API key: anyone who can reach the port could read, add and delete recordings. "
                "Set AUDIOFP_API_KEY (or AUDIOFP_API_KEY_FILE), or set AUDIOFP_ALLOW_UNAUTHENTICATED=true if that is what you want. "
                f"A good key: {secrets.token_urlsafe(24)}"
            )

    # ------------------------------------------------------------------ fingerprint signature
    def fingerprint_params(self) -> dict[str, Any]:
        """Parameters that change the produced fingerprints. Stored in the DB."""
        params = {f.name: getattr(self, f.name) for f in fields(self) if f.metadata.get("fingerprint")}
        params["algorithm_version"] = FINGERPRINT_ALGORITHM_VERSION
        return params

    def fingerprint_signature(self) -> str:
        """Short stable hash of :meth:`fingerprint_params`."""
        blob = json.dumps(self.fingerprint_params(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    # ------------------------------------------------------------------ validation
    def validate(self) -> None:
        errors: list[str] = []
        if self.profile not in PROFILES:
            errors.append(f"profile must be one of {PROFILES}, got {self.profile!r}")
        if self.storage_type not in ("memory", "sqlite", "postgres"):
            errors.append(f"storage_type must be memory, sqlite or postgres, got {self.storage_type!r}")
        if self.storage_type == "postgres" and not self.postgres_dsn:
            errors.append("postgres_dsn is required when storage_type=postgres")
        if self.n_fft <= 0 or self.n_fft % 2:
            errors.append("n_fft must be a positive even number")
        if not (0 < self.hop_length <= self.n_fft):
            errors.append("hop_length must be between 1 and n_fft")
        if self.sample_rate < 4000:
            errors.append("sample_rate must be >= 4000 Hz")
        if self.n_fft // 2 > 4095:
            errors.append("n_fft too large: frequency bins must fit in 12 bits (n_fft <= 8190)")
        if not (0 <= self.min_hash_time_delta <= self.max_hash_time_delta <= 4095):
            errors.append("require 0 <= min_hash_time_delta <= max_hash_time_delta <= 4095")
        if self.fan_value < 1:
            errors.append("fan_value must be >= 1")
        if self.peak_neighborhood_bins < 3 or self.peak_neighborhood_frames < 3:
            errors.append("peak_neighborhood_bins and peak_neighborhood_frames must be >= 3")
        if not (0 < self.peak_threshold < 1):
            errors.append("peak_threshold must be between 0 and 1")
        if not (1 <= self.query_shifts <= 8):
            errors.append("query_shifts must be between 1 and 8")
        if self.min_score < 1:
            errors.append("min_score must be >= 1")
        if not (0 <= self.port <= 65535):
            errors.append("port must be between 0 and 65535")
        for name in _NOT_NEGATIVE:
            if getattr(self, name) < 0:
                errors.append(f"{name} must be >= 0")
        for name in _AT_LEAST_ONE:
            if getattr(self, name) < 1:
                errors.append(f"{name} must be >= 1")
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, float) and not math.isfinite(value):
                errors.append(f"{f.name} must be a finite number")
        if self.search_key and not self.api_key:
            errors.append("search_key needs an api_key as well, otherwise the API is open to everyone")
        if self.search_key and self.search_key == self.api_key:
            errors.append("search_key and api_key must be different")
        if self.chunk_seconds * self.sample_rate < 4 * self.n_fft:
            errors.append("chunk_seconds is too small for the STFT window")
        if not (0 <= self.min_confidence <= 1):
            errors.append("min_confidence must be between 0 and 1")
        if self.top_k < 1 or self.max_top_k < self.top_k:
            errors.append("require 1 <= top_k <= max_top_k")
        if self.max_rows_per_hash < 0 or self.max_search_votes < 10_000:
            errors.append("max_rows_per_hash must be >= 0 and max_search_votes >= 10000")
        if self.log_format not in ("text", "json"):
            errors.append("log_format must be text or json")
        if self.fingerprint_compat not in ("strict", "warn", "ignore"):
            errors.append("fingerprint_compat must be strict, warn or ignore")
        if self.dedupe not in ("content", "path", "none"):
            errors.append("dedupe must be content, path or none")
        if self.log_level.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            errors.append(f"unknown log_level {self.log_level!r}")
        if errors:
            raise ConfigurationError("Invalid configuration: " + "; ".join(errors), details={"errors": errors})

    # ------------------------------------------------------------------ presentation
    def public_dict(self) -> dict[str, Any]:
        """Settings safe to expose, with secrets redacted."""
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if f.metadata.get("secret"):
                value = "***" if value else ""
            out[f.name] = value
        return out

    # ------------------------------------------------------------------ construction
    #: Remarks about the environment, for example variables that no longer exist. Logged at start-up.
    notes: ClassVar[list[str]] = []

    @classmethod
    def load(cls, profile: str | None = None, env: dict[str, str] | None = None, dotenv: bool = True, **overrides: Any) -> Settings:
        """Build settings from defaults, profile, environment and explicit overrides, in that order."""
        env = dict(os.environ if env is None else env)
        if dotenv:
            env = {**_read_dotenv(env.get(ENV_PREFIX + "ENV_FILE", ".env")), **env}

        profile = profile or env.get(ENV_PREFIX + "PROFILE") or "development"
        values: dict[str, Any] = {"profile": profile}
        values.update(_profile_defaults(profile))

        for f in fields(cls):
            if f.metadata.get("env") is False:
                continue
            raw = env.get(ENV_PREFIX + f.name.upper())
            if raw is None and f.metadata.get("secret"):
                raw = _read_secret_file(env, f.name)
            if raw is None:
                continue
            if raw == "" and str(f.type) not in ("str", "<class 'str'>") and not str(f.type).startswith("list"):
                continue  # an empty value only means something for text and list settings, e.g. AUDIOFP_LOG_FILE= turns the file off
            values[f.name] = _coerce(f.name, f.type, raw)

        for key, value in overrides.items():
            if value is None:
                continue
            if key not in {f.name for f in fields(cls)}:
                raise ConfigurationError(f"Unknown setting {key!r}")
            values[key] = value

        settings = cls(**values)
        settings.validate()
        settings.notes = _check_variable_names(env, {f.name.upper() for f in fields(cls)})
        if settings.api_key and len(settings.api_key) < 16:
            settings.notes.append("AUDIOFP_API_KEY is shorter than 16 characters. Use a long random one if others can reach this server.")
        return settings


def _profile_defaults(profile: str) -> dict[str, Any]:
    if profile == "development":
        return {}
    if profile == "production":
        return {"host": "0.0.0.0"}
    if profile == "testing":
        return {"storage_type": "memory", "persist_jobs": False, "log_level": "WARNING", "data_dir": os.path.join("data", "test")}
    return {}


def _read_secret_file(env: dict[str, str], name: str) -> str | None:
    """``AUDIOFP_API_KEY_FILE=/run/secrets/key``: a secret from a file, the way Docker and Kubernetes hand them out."""
    variable = f"{ENV_PREFIX}{name.upper()}_FILE"
    path = env.get(variable)
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigurationError(f"Could not read {variable}={path}: {exc.strerror or exc}") from exc


def _check_variable_names(env: dict[str, str], known: set[str]) -> list[str]:
    """A misspelt or outdated AUDIOFP_ variable would otherwise do nothing without anyone noticing."""
    notes = []
    for variable in sorted(env):
        name = variable[len(ENV_PREFIX) :]
        if not variable.startswith(ENV_PREFIX) or name in known or name in _OTHER_VARIABLES or name.removesuffix("_FILE") in known:
            continue
        hint = REMOVED_SETTINGS.get(name)
        if hint is None:
            close = difflib.get_close_matches(name, known, n=1)
            hint = f"did you mean {ENV_PREFIX}{close[0]}?" if close else "there is no such setting"
        notes.append(f"{variable} has no effect: {hint}")
    return notes


def _coerce(name: str, type_hint: Any, raw: str) -> Any:
    """Convert an environment string to the field's type."""
    hint = str(type_hint)
    try:
        if hint in ("bool", "<class 'bool'>"):
            lowered = raw.strip().lower()
            if lowered in ("1", "true", "yes", "on"):
                return True
            if lowered in ("0", "false", "no", "off"):
                return False
            raise ValueError("expected a boolean")
        if hint in ("int", "<class 'int'>"):
            return int(raw.strip())
        if hint in ("float", "<class 'float'>"):
            return float(raw.strip())
        if hint.startswith("list"):
            return [part.strip() for part in raw.split(",") if part.strip()]
        return raw
    except ValueError as exc:
        raise ConfigurationError(f"Invalid value for {ENV_PREFIX}{name.upper()}={raw!r}: {exc}") from exc


def _read_dotenv(path: str) -> dict[str, str]:
    """Minimal ``.env`` reader: KEY=VALUE lines, optional quotes and ``#`` comments."""
    result: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return result
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key.startswith(ENV_PREFIX):
            result[key] = value
    return result


# The first setting of each section of the reference.
_SECTIONS = {
    "profile": "General",
    "sample_rate": "Audio",
    "peak_neighborhood_bins": "Fingerprints",
    "top_k": "Searching",
    "storage_type": "Database",
    "upload_dir": "Files",
    "index_workers": "Jobs",
    "host": "Server and access",
    "log_level": "Logging",
}


def describe_settings() -> list[dict[str, Any]]:
    """Field metadata as rows, for the docs tables and ``audiofp config --describe``."""
    rows = []
    section = ""
    for f in fields(Settings):
        section = _SECTIONS.get(f.name, section)
        default = f.default if f.default is not MISSING else (f.default_factory() if f.default_factory is not MISSING else None)  # type: ignore[misc]
        rows.append(
            {
                "name": f.name,
                "section": section,
                "env": ENV_PREFIX + f.name.upper(),
                "type": str(f.type).replace("<class '", "").replace("'>", ""),
                "default": default,
                "help": f.metadata.get("help", ""),
                "fingerprint": bool(f.metadata.get("fingerprint")),
                "secret": bool(f.metadata.get("secret")),
            }
        )
    return rows
