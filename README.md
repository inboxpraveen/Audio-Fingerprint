<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/Header-dark.gif">
    <img src="assets/Header.gif" alt="AudioFP. Identify a clip from three seconds of audio, or find a recurring sound across thousands of calls." width="100%">
  </picture>
</p>

# AudioFP

[![CI](https://github.com/inboxpraveen/Audio-Fingerprint/actions/workflows/ci.yml/badge.svg)](https://github.com/inboxpraveen/Audio-Fingerprint/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-green.svg)](LICENSE)

AudioFP finds recordings inside other recordings. You index your audio once. After that you can

- give it a few seconds of sound and learn which recording it comes from, and at what time in it
- give it a jingle, a disclaimer or a piece of hold music and get every place it was played, in every file you have

It works on noisy phone audio, it runs on an ordinary computer without a GPU, and your audio never leaves that computer. You can use it from a web page, from the command line, over HTTP or as a Python package.

## What people use it for

| You have | You want to know |
|---|---|
| Call centre recordings | Which calls are missing the compliance disclaimer, and how long callers listened to hold music |
| Radio, TV or podcast archives | When an advert or a theme was played, and how often |
| A music or sound effects collection | Which track a clip is from |
| Years of recordings on a shared drive | Which files contain the same material |

It compares recordings, not words. A prompt that is played from a file is found every time. The same sentence spoken by two people is two different sounds, and so is a cover version of a song or a track that was sped up. Searching for spoken words is on the [roadmap](docs/ROADMAP.md).

## Install

You need Python 3.10 or newer.

```bash
git clone https://github.com/inboxpraveen/Audio-Fingerprint.git
cd Audio-Fingerprint
pip install .
audiofp doctor
```

`doctor` checks the installation and tells you what is missing. WAV, FLAC, MP3, OGG and AIFF work right away. For M4A, AAC, WMA and video files, install ffmpeg as well (`winget install Gyan.FFmpeg`, `brew install ffmpeg` or `apt install ffmpeg`).

If you prefer Docker, go to [Run it on a server](#run-it-on-a-server).

## Try it in a minute

`audiofp demo` writes a set of made-up phone calls to play with, along with the prompts that were played in some of them.

```console
$ audiofp demo demo
$ audiofp index demo/patterns
Indexing 4 file(s) with 4 worker(s) into sqlite storage ...
Done in 0.1s: 4 indexed, 0 duplicate(s) skipped, 0 failed.
```

Find out what a clip is:

```console
$ audiofp search demo/clip.wav
Query: clip.wav  5.0s, 58 peaks, 525 hashes  (36.1 ms)

1. Hold music  [strong]  score 47, confidence 100%
   the clip is at 0:03-0:08 in the track (strong, score 47)
```

Check a whole folder of calls for the prompts, and list the calls that lack the disclaimer:

```console
$ audiofp scan demo/calls --expect "Compliance disclaimer"
Call 1041 (billing question).wav  0:01-0:05  Brand jingle  (strong, score 40)
Call 1041 (billing question).wav  0:20-0:25  Compliance disclaimer  (strong, score 45)
Call 1041 (billing question).wav  0:57-1:01  Survey invitation  (strong, score 36)
Call 1042 (long hold).wav  0:01-0:05  Brand jingle  (strong, score 40)
Call 1042 (long hold).wav  0:14-0:26  Hold music  (strong, score 104)
...
6 file(s), 16 occurrence(s)
  Brand jingle: in 4 of 6
  Compliance disclaimer: in 4 of 6
  Hold music: in 2 of 6
  Survey invitation: in 2 of 6
  missing in Call 1043 (no disclaimer).wav: Compliance disclaimer
  missing in Call 1045 (outbound).wav: Compliance disclaimer
```

`--out report.csv` writes the list to a table instead. The exit code is 1 when a prompt is missing and 2 when the command itself was wrong, so this fits into a nightly job. For your own files, replace the two folders.

## The web page

```bash
audiofp serve
```

Open <http://127.0.0.1:5000>. Drop a file on the page or record with the microphone, listen to a match from the second it starts, and manage the library.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/Demo-dark.gif">
    <img src="assets/Demo.gif" alt="Searching a phone call for every known prompt. The result is a timeline with three stretches of hold music, the disclaimer and the jingle." width="90%">
  </picture>
</p>

## From your own programs

Over HTTP:

```bash
# add a recording to the library, which takes a moment in the background
curl -F file=@prompt.wav -F tags=prompt http://127.0.0.1:5000/api/v1/tracks

# find every known prompt in a call
curl -F file=@call.wav -F mode=occurrences -F tag=prompt http://127.0.0.1:5000/api/v1/search
```

<http://127.0.0.1:5000/docs> lists every endpoint, and you can try them there. The [API guide](docs/API.md) explains the responses.

In Python, without a server:

```python
from fingerprint import Library

with Library("my-library") as library:
    library.index("prompts/")
    for match in library.search("call.wav", mode="occurrences")["matches"]:
        for place in match["occurrences"]:
            print(match["title"], "at", place["query_start_sec"], "seconds")
```

[Using AudioFP from Python](docs/PYTHON.md) has more, including recipes for checking calls.

## How well it works

This is how often a short clip was found at the right place in a library of less than an hour, after it had been damaged in different ways:

| The clip | 3 seconds | 5 seconds |
|---|---|---|
| Clean | >99% | 100% |
| Noise, 10 dB below the speech | 99% | 100% |
| Noise, 5 dB below | 99% | 100% |
| Noise as loud as the speech | 84% | 99% |
| Phone line | 99% | 100% |
| Phone line with noise | 94% | 100% |
| One loud click | 100% | 100% |
| MP3 at 32 kbit/s | 100% | 100% |
| Opus at 12 kbit/s | 99% | 100% |

Each number stands for 240 searches with generated speech and music and with synthetic voices. Your recordings will differ, and `python benchmarks/accuracy.py --corpus my-recordings` tells you by how much. About one search in a hundred for something that isn't in the library reports a weak match anyway. That gets more likely in big libraries, and there is [a setting for it](docs/ACCURACY.md#false-alarms).

The speed on a laptop (Intel i7-14650HX, SQLite):

| | |
|---|---|
| Index 8 hours of audio | 22 seconds, with 310 MB of memory |
| Search with a 5 second clip in those 8 hours | 32 ms |
| The same in 400 hours | 83 ms |
| Find every prompt in a 100 second call | 380 ms |
| Database size | 5 MB per hour of audio |

[Accuracy](docs/ACCURACY.md) and [Performance](docs/PERFORMANCE.md) explain how this was measured, what goes wrong and which settings to change.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/Architecture-dark.png">
    <img src="assets/Architecture.png" alt="Indexing decodes a file, finds the peaks in its spectrogram and stores pairs of peaks as hashes. Searching does the same with the clip, looks the hashes up and scores the time offsets on which they agree." width="85%">
  </picture>
</p>

AudioFP looks for the loudest points in the spectrogram of a recording and stores pairs of them as hashes, each with its time. A clip from that recording produces many of the same hashes, all shifted by the same amount of time. Noise adds and removes some points but doesn't move the others, which is why this survives a bad phone line. The method is the one that Avery Wang described for Shazam in 2003. [Architecture](docs/ARCHITECTURE.md) goes through it step by step.

## Run it on a server

```bash
export AUDIOFP_API_KEY=$(openssl rand -hex 32)
export AUDIOFP_RECORDINGS=/srv/recordings        # the server can index this folder, read-only
docker compose -f docker/docker-compose.yml up --build -d
```

The server doesn't start on a network address without a key. A second key, `AUDIOFP_SEARCH_KEY`, can search but not change anything. [Deployment](docs/DEPLOYMENT.md) covers HTTPS, systemd, backups, PostgreSQL and upgrades.

## Documentation

| | |
|---|---|
| [API](docs/API.md) | Endpoints, responses and errors |
| [Python](docs/PYTHON.md) | Using the package directly, recipes |
| [Configuration](docs/CONFIGURATION.md) | Every setting |
| [Deployment](docs/DEPLOYMENT.md) | Servers, Docker, security, backups, upgrading |
| [Accuracy](docs/ACCURACY.md) | Measurements, what a score means, tuning |
| [Performance](docs/PERFORMANCE.md) | Measurements, sizing, limits |
| [Architecture](docs/ARCHITECTURE.md) | How the pieces fit together, extending them |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | When something doesn't work |

Changes are listed in the [changelog](CHANGELOG.md). If you come from version 2, read the notes on [upgrading](docs/DEPLOYMENT.md#upgrading) first, because the library has to be indexed again.

## Contributing

Bug reports and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) tells you how to set up and test. Please report security problems as described in [SECURITY.md](SECURITY.md).

## License

[Apache 2.0](LICENSE)
