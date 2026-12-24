"""How often does AudioFP find the right thing, and how often does it report something that isn't there?

    python benchmarks/accuracy.py                              # generated speech and music
    python benchmarks/accuracy.py --corpus ./my-recordings     # your own audio (20+ files of a minute or more)
    python benchmarks/accuracy.py --seed 2 --json out.json

There are two parts.

identify     cut a short clip out of a random track, damage it, search for it. A hit is the right track at
             the right position (within 0.25 s). Clips from recordings that are not in the library, by the
             same speakers, must return nothing.
patterns     index short prompts, then search with whole calls that contain some of them at known times,
             quieter or louder than the conversation around them. Every report is checked against the truth.

Codecs need ffmpeg on PATH. Without it those rows are skipped.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import soxr

sys.path.append(str(Path(__file__).resolve().parents[1]))

from fingerprint.api.runtime import Runtime
from fingerprint.config import Settings
from fingerprint.demo import music, phone_line, speech

SR = 16000


# ---------------------------------------------------------------------------- damage
def add_noise(x: np.ndarray, rng: np.random.Generator, snr_db: float) -> np.ndarray:
    noise = rng.normal(0, 1, x.size)
    noise = np.convolve(noise, [0.5, 0.3, 0.2], "same")  # a little darker than white, like a room
    return x + noise * (x.std() / noise.std()) * 10 ** (-snr_db / 20)


def add_click(x: np.ndarray, rng: np.random.Generator, factor: float) -> np.ndarray:
    """A pop much louder than everything else, as when a handset is dropped or a line connects."""
    y = x.copy()
    at = int(rng.uniform(0.02, 0.1) * x.size)
    m = min(160, x.size - at)
    y[at : at + m] += np.hanning(m) * rng.choice([-1, 1], m) * np.abs(x).max() * factor
    return y


def codec(x: np.ndarray, name: str, tmp: Path) -> np.ndarray:
    args = {
        "mp3": ["-c:a", "libmp3lame", "-b:a", "32k", "-f", "mp3"],
        "opus": ["-c:a", "libopus", "-b:a", "12k", "-f", "ogg"],
    }[name]
    src, enc, dec = tmp / "codec-in.wav", tmp / "codec.bin", tmp / "codec-out.wav"
    sf.write(src, scaled(x), SR)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), *args, str(enc)], check=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(enc), "-ar", str(SR), str(dec)], check=True)
    return sf.read(dec)[0]


def scaled(x: np.ndarray) -> np.ndarray:
    top = np.abs(x).max()
    return (x / top * 0.9 if top > 0 else x).astype(np.float32)


CONDITIONS = {
    "clean": lambda x, rng, tmp: x,
    "noise, 10 dB SNR": lambda x, rng, tmp: add_noise(x, rng, 10),
    "noise, 5 dB SNR": lambda x, rng, tmp: add_noise(x, rng, 5),
    "noise, 0 dB SNR": lambda x, rng, tmp: add_noise(x, rng, 0),
    "phone line, 8 kHz mu-law": lambda x, rng, tmp: phone_line(x, SR, seed=int(rng.integers(1 << 30))),
    "phone line + 10 dB noise": lambda x, rng, tmp: phone_line(scaled(add_noise(x, rng, 10)), SR),
    "loud click": lambda x, rng, tmp: add_click(x, rng, 12),
    "MP3, 32 kbit/s": lambda x, rng, tmp: codec(x, "mp3", tmp),
    "Opus, 12 kbit/s": lambda x, rng, tmp: codec(x, "opus", tmp),
}
NEEDS_FFMPEG = {"MP3, 32 kbit/s", "Opus, 12 kbit/s"}


# ---------------------------------------------------------------------------- corpus
def load_corpus(folder: str | None, seed: int, count: int, seconds: int) -> list[np.ndarray]:
    """Mono recordings at SR. The last quarter is held out and never indexed."""
    if folder:
        out = []
        for path in sorted(p for p in Path(folder).rglob("*") if p.suffix.lower() in (".wav", ".flac", ".mp3", ".ogg")):
            audio, rate = sf.read(path, dtype="float32", always_2d=True)
            mono = audio.mean(axis=1)
            if rate != SR:
                mono = soxr.resample(mono, rate, SR)
            if mono.size >= 30 * SR:
                out.append(mono)
        if len(out) < 8:
            sys.exit(f"{folder}: need at least 8 recordings of 30 s or more, found {len(out)}")
        return out
    # two thirds speech from only six speakers, one third music
    made = (music(seed * 7919 + i, seconds) if i % 3 == 2 else speech(seed * 7919 + i, seconds, speaker=i % 6) for i in range(count))
    return [audio.astype(np.float32) for audio in made]


# ---------------------------------------------------------------------------- the two tests
def runtime(tmp: Path, **overrides) -> Runtime:
    settings = Settings.load(dotenv=False, env={}, profile="testing", data_dir=str(tmp / "data"), storage_type="memory", log_level="ERROR", **overrides)
    return Runtime(settings)


def index(rt: Runtime, tmp: Path, name: str, audio: np.ndarray) -> None:
    path = tmp / f"{name}.wav"
    sf.write(path, audio, SR)
    outcome = rt.indexer.index_file(str(path))
    path.unlink()
    if outcome.status != "indexed":
        sys.exit(f"could not index {name}: {outcome.error}")


def run_identify(corpus: list[np.ndarray], rng: np.random.Generator, tmp: Path, lengths: list[float], queries: int, overrides: dict) -> list[dict]:
    held_out = max(2, len(corpus) // 4)
    library, strangers = corpus[:-held_out], corpus[-held_out:]
    rt = runtime(tmp, **overrides)
    for i, audio in enumerate(library):
        index(rt, tmp, f"track{i:04d}", audio)
    rows = []
    have_ffmpeg = shutil.which("ffmpeg") is not None
    clip_path = tmp / "clip.wav"
    for label, damage in CONDITIONS.items():
        if label in NEEDS_FFMPEG and not have_ffmpeg:
            continue
        for length in lengths:
            hits = wrong = false_alarms = 0
            errors, latencies = [], []
            for q in range(queries):
                known = q % 2 == 0
                pool = library if known else strangers
                which = int(rng.integers(len(pool)))
                start = int(rng.integers(0, pool[which].size - int(length * SR)))
                clip = scaled(damage(pool[which][start : start + int(length * SR)], rng, tmp))
                sf.write(clip_path, clip, SR)
                began = time.perf_counter()
                matches = rt.search_file(str(clip_path), top_k=1).matches
                latencies.append(1000 * (time.perf_counter() - began))
                if not known:
                    false_alarms += bool(matches)
                elif matches:
                    found = matches[0]
                    seconds = found.offset_frames * rt.settings.hop_length / rt.settings.sample_rate
                    error = abs(seconds - start / SR)
                    if found.track.filename == f"track{which:04d}.wav" and error < 0.25:
                        hits += 1
                        errors.append(error)
                    else:
                        wrong += 1
            n_known, n_unknown = (queries + 1) // 2, queries // 2
            rows.append(
                {
                    "condition": label,
                    "clip_sec": length,
                    "found": hits / n_known,
                    "wrong": wrong / n_known,
                    "false_alarms": false_alarms / n_unknown,
                    "offset_error_ms": float(1000 * np.median(errors)) if errors else None,
                    "search_ms": float(np.median(latencies)),
                }
            )
    rt.close()
    return rows


def run_patterns(corpus: list[np.ndarray], rng: np.random.Generator, tmp: Path, calls: int, overrides: dict) -> list[dict]:
    """Prompts are cut from held-out recordings, so other material by the same voices is all around them."""
    held_out = max(2, len(corpus) // 4)
    talk, source = corpus[:-held_out], corpus[-held_out:]
    prompts = {}
    for i in range(min(12, 2 * len(source))):
        audio = source[i % len(source)]
        length = int(rng.uniform(3, 7) * SR)
        start = int(rng.integers(0, audio.size - length))
        prompts[f"prompt{i:02d}"] = scaled(audio[start : start + length])
    rt = runtime(tmp, **overrides)
    for name, audio in prompts.items():
        index(rt, tmp, name, audio)
    rows = []
    path = tmp / "call.wav"
    settings = {
        "same level": (0.0, 0.0),
        "prompt 6 dB quieter": (-6.0, 0.0),
        "prompt 12 dB quieter": (-12.0, 0.0),
        "same level, call has a loud click": (0.0, 8.0),
        "prompt 6 dB quieter, loud click": (-6.0, 8.0),
    }
    for label, (gain_db, click) in settings.items():
        expected = found = reported = correct = 0
        errors = []
        for _ in range(calls):
            parts, truth, at = [], [], 0
            for _ in range(int(rng.integers(3, 6))):
                base = talk[int(rng.integers(len(talk)))]
                m = int(rng.uniform(10, 25) * SR)
                s = int(rng.integers(0, max(1, base.size - m)))
                parts.append(scaled(base[s : s + m]))
                at += parts[-1].size
                if rng.random() < 0.7:
                    name = f"prompt{int(rng.integers(len(prompts))):02d}"
                    parts.append(prompts[name] * 10 ** (gain_db / 20))
                    truth.append((name, at / SR))
                    at += parts[-1].size
            call = np.concatenate(parts)
            if click:
                call = add_click(call, rng, click)
            sf.write(path, scaled(phone_line(scaled(call), SR, seed=int(rng.integers(1 << 30)))), SR)
            result = rt.search_file(str(path), mode="occurrences", top_k=50)
            hop = rt.settings.hop_length / rt.settings.sample_rate
            reports = [(m.track.filename[:-4], -o.offset_frames * hop) for m in result.matches for o in m.occurrences]
            left = list(truth)
            for name, when in reports:
                hit = next((t for t in left if t[0] == name and abs(t[1] - when) < 0.3), None)
                if hit:
                    left.remove(hit)
                    correct += 1
                    errors.append(abs(hit[1] - when))
            expected += len(truth)
            found += len(truth) - len(left)
            reported += len(reports)
        rows.append(
            {
                "condition": label,
                "expected": expected,
                "recall": found / max(expected, 1),
                "precision": correct / max(reported, 1),
                "false_reports": reported - correct,
                "offset_error_ms": float(1000 * np.median(errors)) if errors else None,
            }
        )
    rt.close()
    return rows


def pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", help="folder with your own recordings (default: generated audio)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--tracks", type=int, default=48, help="recordings to generate")
    parser.add_argument("--track-seconds", type=int, default=60)
    parser.add_argument("--queries", type=int, default=120, help="searches per row, half of them for audio that is not in the library")
    parser.add_argument("--calls", type=int, default=25, help="calls per row in the pattern test")
    parser.add_argument("--clip-lengths", type=float, nargs="+", default=[3, 5])
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="override a setting, e.g. --set min_score=12")
    parser.add_argument("--json", help="write the numbers to this file")
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    overrides = {}
    for item in args.set:
        key, _, value = item.partition("=")
        overrides[key] = json.loads(value) if value[:1].isdigit() or value in ("true", "false") else value

    corpus = load_corpus(args.corpus, args.seed, args.tracks, args.track_seconds)
    rng = np.random.default_rng(args.seed)
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        identify = run_identify(corpus, rng, tmp, args.clip_lengths, args.queries, overrides)
        patterns = run_patterns(corpus, rng, tmp, args.calls, overrides)

    print("\nIdentify a clip")
    print(f"{'condition':<28}{'clip':>6}{'found':>8}{'wrong':>8}{'false alarms':>14}{'offset error':>14}{'search':>9}")
    for r in identify:
        err = "-" if r["offset_error_ms"] is None else f"{r['offset_error_ms']:.0f} ms"
        print(f"{r['condition']:<28}{r['clip_sec']:>5g}s{pct(r['found']):>8}{pct(r['wrong']):>8}{pct(r['false_alarms']):>14}{err:>14}{r['search_ms']:>6.0f} ms")
    print("\nFind prompts inside calls (phone line quality)")
    print(f"{'condition':<36}{'present':>8}{'found':>8}{'precision':>11}{'false':>7}{'offset error':>14}")
    for r in patterns:
        err = "-" if r["offset_error_ms"] is None else f"{r['offset_error_ms']:.0f} ms"
        print(f"{r['condition']:<36}{r['expected']:>8}{pct(r['recall']):>8}{pct(r['precision']):>11}{r['false_reports']:>7}{err:>14}")
    if args.json:
        Path(args.json).write_text(json.dumps({"identify": identify, "patterns": patterns, "args": vars(args)}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
