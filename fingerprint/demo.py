"""Made-up calls, prompts and music for trying AudioFP without any recordings of your own.

``audiofp demo FOLDER`` writes a handful of short patterns (a disclaimer, a jingle, hold music) and a
set of phone calls that contain them at known times, plus ``expected.csv`` with those times. The
benchmarks in ``benchmarks/`` use the same generators.

The "speech" is a small formant synthesiser: a buzzing source pushed through moving vowel resonances,
with bursts of noise for consonants and pauses between phrases. It says nothing, but it has the pitch,
rhythm and spectrum of a voice, which is what a fingerprint sees.
"""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass

import numpy as np
from scipy.signal import butter, lfilter, sosfilt

SAMPLE_RATE = 16000

# first three formants of eight vowels, in Hz
_VOWELS = (
    (730, 1090, 2440),
    (270, 2290, 3010),
    (300, 870, 2240),
    (530, 1840, 2480),
    (570, 840, 2410),
    (440, 1020, 2240),
    (660, 1720, 2410),
    (490, 1350, 1690),
)


def _mix(out: np.ndarray, at: int, x: np.ndarray) -> None:
    """Add *x* to *out* starting at sample *at*, dropping whatever runs past the end."""
    room = out.size - at
    if room > 0:
        out[at : at + x.size] += x[:room]


def _resonate(source: np.ndarray, formants: tuple[int, ...], tract: float, sr: int) -> np.ndarray:
    out = np.zeros(source.size)
    for i, f in enumerate(formants):
        f = f * tract
        r = np.exp(-np.pi * (60 + 40 * i) / sr)
        a = [1.0, -2 * r * np.cos(2 * np.pi * f / sr), r * r]
        out += lfilter([(1 - r) * (1.0, 0.6, 0.35)[i]], a, source)
    return out


def speech(seed: int, seconds: float, speaker: int = 0, sr: int = SAMPLE_RATE) -> np.ndarray:
    """Speech-like audio. *seed* decides what is "said" and *speaker* whose voice it is."""
    who = np.random.default_rng(90_000 + speaker)
    pitch, tract = who.uniform(95, 215), who.uniform(0.88, 1.16)
    rng = np.random.default_rng(seed)
    n = int(seconds * sr)
    out = np.zeros(n)
    t = int(rng.uniform(0.0, 0.15) * sr)
    vowel = _VOWELS[rng.integers(len(_VOWELS))]
    while t < n:
        phrase = pitch * rng.uniform(0.9, 1.15)
        for _ in range(int(rng.integers(3, 11))):
            if rng.random() < 0.55:  # consonant
                m = int(rng.uniform(0.03, 0.09) * sr)
                b, a = butter(2, [rng.uniform(1500, 3500) / (sr / 2), 0.95], "band")
                _mix(out, t, lfilter(b, a, rng.normal(0, 0.16, m)) * np.hanning(m))
                t += m
            m = int(rng.uniform(0.09, 0.27) * sr)
            nxt = _VOWELS[rng.integers(len(_VOWELS))]
            f0 = phrase * np.linspace(rng.uniform(0.94, 1.1), rng.uniform(0.88, 1.06), m)
            phase = np.cumsum(f0) / sr
            source = 2 * (phase % 1.0) - 1 + rng.normal(0, 0.02, m)
            glide = np.linspace(0, 1, m) ** rng.uniform(0.6, 1.8)
            voiced = _resonate(source, vowel, tract, sr) * (1 - glide) + _resonate(source, nxt, tract, sr) * glide
            envelope = np.minimum(1, np.arange(m) / (0.015 * sr)) * np.minimum(1, np.arange(m)[::-1] / (0.03 * sr))
            _mix(out, t, voiced * envelope * rng.uniform(0.6, 1.0))
            t += m
            vowel = nxt
            phrase *= 0.985
            if t >= n:
                break
        t += int(rng.uniform(0.15, 0.6) * sr)
    return _peak(out)


def music(seed: int, seconds: float, sr: int = SAMPLE_RATE, bpm: float | None = None) -> np.ndarray:
    """A plucked melody over chords. Good enough for hold music and jingles."""
    rng = np.random.default_rng(seed)
    beat = 60.0 / (bpm or rng.uniform(84, 132))
    root = 220 * 2 ** (rng.uniform(-5, 7) / 12)  # any tuning, not just the twelve keys of one piano
    timbre = rng.uniform(0.3, 1.6, 8)  # every seed is a different instrument
    decay = rng.uniform(1.4, 3.2)
    scale = np.array([0, 2, 4, 7, 9, 12, 14, 16])
    chords = [(0, 4, 7), (-3, 0, 4), (5, 9, 12), (7, 11, 14)]
    order = rng.permutation(4)
    n = int(seconds * sr)
    out = np.zeros(n + sr * 2)

    def pluck(freq: float, start: float, length: float, level: float, harmonics: int) -> None:
        x = np.arange(int(length * sr)) / sr
        tone = sum(timbre[h] * np.sin(2 * np.pi * freq * h * x) * np.exp(-x * (decay + 1.3 * h)) / h for h in range(1, harmonics + 1))
        _mix(out, int(start * sr), level * tone * np.minimum(1, x * 400))

    step = 0
    while step * beat / 2 < seconds:
        now = step * beat / 2
        chord = chords[order[(step // 8) % 4]]
        if step % 8 == 0:
            for s in chord:
                pluck(root * 2 ** (s / 12), now, 1.6, 0.22, 5)
        if step % 4 == 0:
            pluck(root / 2 * 2 ** (chord[0] / 12), now, 0.9, 0.5, 4)
        if rng.random() < 0.75:
            pluck(root * 2 * 2 ** (scale[rng.integers(scale.size)] / 12), now, 0.7, rng.uniform(0.3, 0.5), 6)
        step += 1
    return _peak(out[:n])


def ringing(rings: int = 2, sr: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(1.0 * sr)) / sr
    tone = 0.25 * (np.sin(2 * np.pi * 440 * t) + np.sin(2 * np.pi * 480 * t))
    return np.concatenate([np.concatenate([tone, np.zeros(int(0.8 * sr))]) for _ in range(rings)])


def phone_line(audio: np.ndarray, sr: int = SAMPLE_RATE, noise: float = 0.002, seed: int = 0) -> np.ndarray:
    """300 to 3400 Hz, 8-bit mu-law steps and a little hiss: what a phone call does to audio."""
    x = sosfilt(butter(4, [300, 3400], "band", fs=sr, output="sos"), audio)
    x = x + np.random.default_rng(seed).normal(0, noise, x.size)
    x = np.clip(x, -1, 1)
    coded = np.round(np.sign(x) * np.log1p(255 * np.abs(x)) / np.log(256) * 127) / 127
    return np.sign(coded) * (np.power(256.0, np.abs(coded)) - 1) / 255


def _peak(x: np.ndarray, level: float = 0.8) -> np.ndarray:
    top = float(np.abs(x).max()) if x.size else 0.0
    return (x / top * level).astype(np.float32) if top > 0 else x.astype(np.float32)


@dataclass
class Placed:
    pattern: str
    start: float
    end: float


def demo_patterns() -> dict[str, np.ndarray]:
    return {
        "Compliance disclaimer": speech(501, 6.0, speaker=1),
        "Brand jingle": music(502, 4.0, bpm=126),
        "Hold music": music(503, 12.0, bpm=92),
        "Survey invitation": speech(504, 5.0, speaker=2),
    }


# What each call contains, in order. A number is that many seconds of conversation.
_CALLS: tuple[tuple[str, tuple[str | int, ...]], ...] = (
    ("Call 1041 (billing question)", ("Brand jingle", 14, "Compliance disclaimer", 32, "Survey invitation")),
    ("Call 1042 (long hold)", ("Brand jingle", 9, "Hold music", 5, "Hold music", 6, "Hold music", 21, "Compliance disclaimer", 12)),
    ("Call 1043 (no disclaimer)", ("Brand jingle", 48, "Survey invitation")),
    ("Call 1044 (disclaimer twice)", (11, "Compliance disclaimer", 24, "Compliance disclaimer", 17)),
    ("Call 1045 (outbound)", (52,)),
    ("Call 1046 (transferred)", ("Brand jingle", 12, "Hold music", 18, "Brand jingle", 7, "Compliance disclaimer", 20)),
)


def build_call(plan: tuple[str | int, ...], patterns: dict[str, np.ndarray], seed: int, sr: int = SAMPLE_RATE) -> tuple[np.ndarray, list[Placed]]:
    parts: list[np.ndarray] = [ringing(1, sr)]
    placed: list[Placed] = []
    at = parts[0].size
    for i, item in enumerate(plan):
        if isinstance(item, str):
            audio = patterns[item] * 0.7
            placed.append(Placed(item, at / sr, (at + audio.size) / sr))
        else:
            audio = np.zeros(int(item * sr), dtype=np.float32)
            t, turn = 0, 0
            while t < audio.size:
                m = min(int((3 + (seed + i + turn) % 4) * sr), audio.size - t)
                audio[t : t + m] = speech(seed * 1000 + i * 50 + turn, m / sr, speaker=10 + seed if turn % 2 else 3 + seed % 3) * (0.55 if turn % 2 else 0.75)
                t, turn = t + m, turn + 1
        parts.append(audio)
        at += audio.size
    return phone_line(np.concatenate(parts), sr, seed=seed).astype(np.float32), placed


def write_demo(folder: str) -> dict[str, list[str]]:
    """Write the demo set below *folder*. Returns the files, grouped as patterns, calls and clips."""
    import soundfile as sf

    pattern_dir, call_dir = os.path.join(folder, "patterns"), os.path.join(folder, "calls")
    os.makedirs(pattern_dir, exist_ok=True)
    os.makedirs(call_dir, exist_ok=True)
    patterns = demo_patterns()
    written: dict[str, list[str]] = {"patterns": [], "calls": [], "clips": []}
    for name, audio in patterns.items():
        path = os.path.join(pattern_dir, f"{name}.wav")
        sf.write(path, audio, SAMPLE_RATE, subtype="PCM_16")
        written["patterns"].append(path)

    rows = []
    for i, (name, plan) in enumerate(_CALLS):
        audio, placed = build_call(plan, patterns, seed=20 + i)
        path = os.path.join(call_dir, f"{name}.wav")
        sf.write(path, audio, SAMPLE_RATE, subtype="PCM_16")
        written["calls"].append(path)
        rows += [(os.path.basename(path), p.pattern, f"{p.start:.2f}", f"{p.end:.2f}") for p in placed]
        if i == 1:  # a few seconds of the hold music as the caller heard it, for trying "identify"
            start = int((placed[1].start + 3.4) * SAMPLE_RATE)
            clip = os.path.join(folder, "clip.wav")
            sf.write(clip, audio[start : start + 5 * SAMPLE_RATE], SAMPLE_RATE, subtype="PCM_16")
            written["clips"].append(clip)

    with open(os.path.join(folder, "expected.csv"), "w", newline="", encoding="utf-8") as fh:
        out = csv.writer(fh)
        out.writerow(("recording", "pattern", "start_sec", "end_sec"))
        out.writerows(rows)
    return written
