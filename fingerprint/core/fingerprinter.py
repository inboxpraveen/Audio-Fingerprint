"""Spectral peak extraction (the "constellation map") with flat memory use.

The STFT is computed over a stream of audio chunks, with a periodic Hann window and half a window of zero
padding at both ends (the same framing as ``librosa.stft`` with its defaults). A peak is a cell of the
magnitude spectrogram that is the largest within ``peak_neighborhood_bins`` x ``peak_neighborhood_frames``
and not too far below the loudness *around it*.

That last part matters more than anything else here. The obvious rule, a threshold relative to the loudest
sample of the file, breaks on real recordings: one click when a handset is picked up raises the threshold
for the whole call and nearly every peak disappears. So the threshold follows the local level instead,
which is the 80th percentile of the frame maxima over about two seconds. A click is far shorter than that
and can't move it, and a quiet passage is judged against itself.

Peaks are the only thing kept per frame, and one float for its level, so an hour of audio needs a few MB.
:class:`PeakExtractor` carries just enough spectrogram columns between chunks to give every frame its full
neighbourhood. Chunked processing therefore yields the same peaks as processing the whole signal at once,
and a test asserts that.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

import numpy as np
import scipy.fft
from numpy.lib.stride_tricks import sliding_window_view
from scipy.ndimage import maximum_filter, percentile_filter
from scipy.signal import get_window

from ..config import Settings
from ..utils.exceptions import AudioProcessingError
from . import decoder
from .hash_generator import generate_hashes

logger = logging.getLogger(__name__)

# How the local level is measured. These are part of the algorithm: changing one changes the fingerprints,
# so it needs a new FINGERPRINT_ALGORITHM_VERSION.
LEVEL_WINDOW_SECONDS = 2.0
LEVEL_PERCENTILE = 80
# Never go below this fraction of the recording's overall level, or the hiss between words gets fingerprinted.
QUIET_FLOOR = 0.005
# Magnitude of a full-scale sine is n_fft / 4 with a Hann window. Anything 75 dB below that is silence.
SILENCE = 10 ** (-75 / 20) / 4


@dataclass
class Fingerprint:
    """Everything the fingerprinting pipeline produces for one piece of audio."""

    peak_times: np.ndarray  # int32 frame indices
    peak_freqs: np.ndarray  # int32 frequency bins
    hashes: np.ndarray  # int64
    hash_times: np.ndarray  # int32 anchor frame per hash
    num_samples: int
    sample_rate: int
    hop_length: int
    # Only set for queries: extra hashes to look up besides the plain ones (see Fingerprinter.fingerprint_query_file).
    probe_hashes: np.ndarray | None = None
    probe_times: np.ndarray | None = None
    extra: dict = field(default_factory=dict)

    @property
    def num_peaks(self) -> int:
        return int(self.peak_times.size)

    @property
    def num_hashes(self) -> int:
        return int(self.hashes.size)

    @property
    def duration_sec(self) -> float:
        return self.num_samples / float(self.sample_rate)

    @property
    def lookup(self) -> tuple[np.ndarray, np.ndarray]:
        """The ``(hashes, frames)`` a search should look up."""
        if self.probe_hashes is not None and self.probe_times is not None:
            return self.probe_hashes, self.probe_times
        return self.hashes, self.hash_times

    def frames_to_seconds(self, frames: float) -> float:
        return float(frames) * self.hop_length / self.sample_rate


class PeakExtractor:
    """Incremental STFT and local-maximum peak picking over a chunk stream.

    *skip* drops that many samples from the start. Searches use it to look at a clip on a second frame grid.
    """

    def __init__(
        self,
        n_fft: int,
        hop_length: int,
        neighborhood_bins: int,
        neighborhood_frames: int,
        threshold: float,
        sample_rate: int = 11025,
        skip: int = 0,
    ):
        if n_fft <= 0 or n_fft % 2:
            raise ValueError("n_fft must be a positive even number")
        if not (0 < hop_length <= n_fft):
            raise ValueError("hop_length must be in (0, n_fft]")
        self.n_fft = int(n_fft)
        self.hop = int(hop_length)
        self.size = (int(neighborhood_bins), int(neighborhood_frames))
        self.threshold = float(threshold)
        self.level_window = max(3, round(LEVEL_WINDOW_SECONDS * sample_rate / hop_length))
        self.silence = SILENCE * n_fft
        self.pad = self.n_fft // 2
        # scipy's max filter looks size//2 back and (size-1)//2 ahead; keep a full window as margin.
        self.margin = max(self.size[1], 1)
        self.window = get_window("hann", self.n_fft, fftbins=True).astype(np.float32)

        self._skip = int(skip)
        self._buf = np.zeros(self.pad, dtype=np.float32)  # left zero padding
        self._ctx = np.zeros((self.n_fft // 2 + 1, 0), dtype=np.float32)  # finalised columns kept as context
        self._pending = np.zeros((self.n_fft // 2 + 1, 0), dtype=np.float32)  # not yet finalised
        self._pending_start = 0  # absolute frame index of self._pending[:, 0]
        self._num_samples = 0
        self._levels: list[np.ndarray] = []  # loudest bin of every frame
        self._peaks_t: list[np.ndarray] = []
        self._peaks_f: list[np.ndarray] = []
        self._peaks_mag: list[np.ndarray] = []
        self._result: tuple[np.ndarray, np.ndarray] | None = None

    # ------------------------------------------------------------------ STFT
    def _consume_buffer(self) -> np.ndarray:
        """Frame as much of the buffer as possible; return the new spectrogram columns (bins x frames)."""
        n_frames = 0 if self._buf.size < self.n_fft else (self._buf.size - self.n_fft) // self.hop + 1
        if n_frames == 0:
            return np.zeros((self.n_fft // 2 + 1, 0), dtype=np.float32)
        usable = (n_frames - 1) * self.hop + self.n_fft
        frames = sliding_window_view(self._buf[:usable], self.n_fft)[:: self.hop]
        cols = np.abs(scipy.fft.rfft(frames * self.window, axis=1)).T
        self._buf = self._buf[n_frames * self.hop :]
        self._levels.append(cols.max(axis=0))
        return cols

    # ------------------------------------------------------------------ peaks
    def _pick(self, block: np.ndarray, first: int, last: int, block_start: int) -> None:
        """Collect the local maxima in columns [first, last) of *block*, whose context is complete."""
        if last <= first:
            return
        largest = maximum_filter(block, size=self.size, mode="reflect")[:, first:last]
        window = block[:, first:last]
        f_idx, t_idx = np.nonzero((largest == window) & (window > self.silence))
        if f_idx.size:
            self._peaks_t.append((t_idx + block_start + first).astype(np.int32))
            self._peaks_f.append(f_idx.astype(np.int32))
            self._peaks_mag.append(window[f_idx, t_idx])

    def push(self, chunk: np.ndarray) -> None:
        """Feed the next chunk of float32 mono samples."""
        if self._result is not None:
            raise RuntimeError("PeakExtractor already finished")
        chunk = decoder.to_mono_float32(chunk)
        self._num_samples += int(chunk.size)
        if self._skip:
            dropped = min(self._skip, chunk.size)
            chunk, self._skip = chunk[dropped:], self._skip - dropped
        self._buf = np.concatenate([self._buf, chunk]) if self._buf.size else chunk
        self._process(final=False)

    def _process(self, final: bool) -> None:
        new_cols = self._consume_buffer()
        block = np.concatenate([self._ctx, self._pending, new_cols], axis=1)
        n_ctx = self._ctx.shape[1]
        block_start = self._pending_start - n_ctx
        total = block.shape[1]

        if final:
            self._pick(block, n_ctx, total, block_start)
            self._pending = self._ctx = block[:, :0]
            return

        last = total - self.margin
        if last <= n_ctx:
            # Not enough look-ahead yet: keep everything pending.
            self._pending = block[:, n_ctx:]
            self._pending_start = block_start + n_ctx
            return

        self._pick(block, n_ctx, last, block_start)
        ctx_from = max(0, last - self.margin)
        self._ctx = np.ascontiguousarray(block[:, ctx_from:last])
        self._pending = np.ascontiguousarray(block[:, last:])
        self._pending_start = block_start + last

    def _frame_thresholds(self) -> np.ndarray:
        """The smallest magnitude that counts as a peak, for every frame."""
        levels = np.concatenate(self._levels) if self._levels else np.zeros(1, dtype=np.float32)
        local = percentile_filter(levels, LEVEL_PERCENTILE, size=min(self.level_window, levels.size), mode="nearest")
        overall = np.percentile(levels, 90)
        return np.maximum(np.maximum(local * self.threshold, overall * QUIET_FLOOR), self.silence)

    def finish(self) -> tuple[np.ndarray, np.ndarray, int]:
        """Flush remaining frames. Returns ``(peak_times, peak_freqs, num_samples)``, ordered by time, then frequency."""
        if self._result is None:
            self._buf = np.concatenate([self._buf, np.zeros(self.pad, dtype=np.float32)])
            self._process(final=True)
            if self._peaks_t:
                t, f, mag = np.concatenate(self._peaks_t), np.concatenate(self._peaks_f), np.concatenate(self._peaks_mag)
                keep = mag > self._frame_thresholds()[t]
                t, f = t[keep], f[keep]
                order = np.lexsort((f, t))
                self._result = t[order], f[order]
            else:
                self._result = np.zeros(0, dtype=np.int32), np.zeros(0, dtype=np.int32)
            self._peaks_t, self._peaks_f, self._peaks_mag, self._levels = [], [], [], []
        return (*self._result, self._num_samples)


class Fingerprinter:
    """Turns a file, an in-memory array or a chunk stream into a :class:`Fingerprint`."""

    def __init__(self, settings: Settings | None = None, **overrides):
        self.settings = settings or Settings.load(dotenv=False, **overrides)
        s = self.settings
        self.sample_rate = s.sample_rate
        self.n_fft = s.n_fft
        self.hop_length = s.hop_length

    # ------------------------------------------------------------------ helpers
    def _extractor(self, skip: int = 0) -> PeakExtractor:
        s = self.settings
        return PeakExtractor(
            s.n_fft, s.hop_length, s.peak_neighborhood_bins, s.peak_neighborhood_frames, s.peak_threshold, sample_rate=s.sample_rate, skip=skip
        )

    def _hashes(self, t: np.ndarray, f: np.ndarray, fan_value: int) -> tuple[np.ndarray, np.ndarray]:
        s = self.settings
        return generate_hashes(t, f, fan_value, s.min_hash_time_delta, s.max_hash_time_delta)

    def frames_to_seconds(self, frames: float) -> float:
        return float(frames) * self.hop_length / self.sample_rate

    def seconds_to_frames(self, seconds: float) -> int:
        return round(float(seconds) * self.sample_rate / self.hop_length)

    # ------------------------------------------------------------------ entry points
    def fingerprint_chunks(self, chunks: Iterable[np.ndarray], *, query: bool = False, extra: dict | None = None) -> Fingerprint:
        """Fingerprint a stream of float32 mono chunks already at the working sample rate.

        With ``query=True`` the result also carries *probes*, extra hashes that make a search more forgiving
        without storing anything more in the library:

        * the clip is analysed on ``query_shifts`` frame grids. A clip never starts on the frame grid of the
          recording it was cut from, and at half a hop off, the spectrum differs enough to lose peaks.
        * each peak is paired with ``query_fan_value`` others instead of ``fan_value``. Noise adds peaks, and
          those push real partners out of the first ten.
        """
        s = self.settings
        shifts = max(1, s.query_shifts) if query else 1
        extractors = [self._extractor(skip=i * self.hop_length // shifts) for i in range(shifts)]
        for chunk in chunks:
            for extractor in extractors:
                extractor.push(chunk)
        t, f, num_samples = extractors[0].finish()
        hashes, hash_times = self._hashes(t, f, s.fan_value)
        fp = Fingerprint(
            peak_times=t, peak_freqs=f, hashes=hashes, hash_times=hash_times, num_samples=num_samples, sample_rate=s.sample_rate, hop_length=s.hop_length
        )
        fp.extra = extra or {}
        if query:
            fan = max(s.fan_value, s.query_fan_value)
            parts = [self._hashes(*extractor.finish()[:2], fan) for extractor in extractors]
            fp.probe_hashes = np.concatenate([h for h, _t in parts])
            fp.probe_times = np.concatenate([t for _h, t in parts])
        return fp

    def fingerprint_array(self, audio: np.ndarray, *, query: bool = False) -> Fingerprint:
        """Fingerprint an in-memory signal (assumed to be at ``settings.sample_rate``)."""
        audio = decoder.to_mono_float32(audio)
        chunk = max(int(self.settings.chunk_seconds * self.sample_rate), self.n_fft)
        return self.fingerprint_chunks(self._slices(audio, chunk), query=query)

    @staticmethod
    def _slices(audio: np.ndarray, size: int) -> Iterator[np.ndarray]:
        for start in range(0, audio.size, size):
            yield audio[start : start + size]

    def fingerprint_file(
        self,
        path: str,
        *,
        query: bool = False,
        max_seconds: float | None = None,
        backend: str = "auto",
        display_name: str | None = None,
    ) -> Fingerprint:
        """Decode and fingerprint *path* in one streaming pass."""
        s = self.settings
        name = display_name or os.path.basename(path)
        chunks = decoder.iter_audio_chunks(
            path,
            s.sample_rate,
            s.chunk_seconds,
            max_seconds=max_seconds,
            backend=backend,
            display_name=name,
            ffmpeg_binary=s.ffmpeg_binary,
            ffmpeg_timeout=s.ffmpeg_timeout or None,
        )
        try:
            fp = self.fingerprint_chunks(chunks, query=query, extra={"path": path, "name": name})
        except MemoryError as exc:  # pragma: no cover (environment specific)
            raise AudioProcessingError(f"Out of memory while fingerprinting '{name}'") from exc
        if fp.num_samples == 0:
            raise AudioProcessingError(f"'{name}' decoded to zero samples. The file may be empty or truncated.", code="empty_audio")
        return fp
