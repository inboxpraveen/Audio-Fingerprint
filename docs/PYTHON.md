# Using AudioFP from Python

The server is optional. The `Library` class opens the same database that the server and the command line use.

```python
from fingerprint import Library

with Library("my-library") as library:
    summary = library.index("prompts/", "more/jingle.mp3", tags=["prompt"])
    print(summary.indexed, "added,", summary.duplicates, "were there already")
    for problem in summary.errors:
        print(problem["file"], problem["error"])

    result = library.search("call.wav", mode="occurrences", tag="prompt")
    for match in result["matches"]:
        for place in match["occurrences"]:
            print(match["title"], place["query_start_sec"], place["query_end_sec"], place["quality"])
```

| | |
|---|---|
| `Library(data_dir, **settings)` | Opens or creates a library. `settings` are those in [CONFIGURATION.md](CONFIGURATION.md) in lower case, such as `min_score=14` or `storage_type="postgres"`. Environment variables and `.env` are ignored. |
| `index(*paths, tags=None)` | Adds files and folders. A broken file doesn't stop the others. |
| `search(path, **options)` | `mode`, `tag`, `top_k`, `min_score`, `min_confidence`. Returns what [`POST /search`](API.md#search) returns. |
| `tracks(**filters)` | `query`, `tag`, `source_type`, `sort`, `order`, `limit` |
| `delete(track_id)` | Forgets a track and leaves the file alone |
| `close()` | Writes what is still in memory. `with` does it for you. |

A library can be used from several threads. Problems raise subclasses of `fingerprint.utils.exceptions.AudioFPError`, each with a `code` from the [API error list](API.md#errors).

## Recipes

### Which calls are missing the disclaimer

Without any code:

```bash
audiofp index prompts/ --tags prompt
audiofp scan calls/ --tag prompt --expect "Compliance disclaimer" --out report.csv
```

`report.csv` has one row for every place a prompt was found. The calls without the disclaimer are listed at the end, and the exit code is 1 if there are any. A tag or a name that isn't in the library is an error with exit code 2.

The disclaimer has to come in the first 30 seconds:

```python
from pathlib import Path
from fingerprint import Library

with Library("my-library") as library:
    for call in sorted(Path("calls").glob("*.wav")):
        matches = library.search(call, mode="occurrences", tag="prompt", top_k=50)["matches"]
        starts = [p["query_start_sec"] for m in matches if m["title"] == "Compliance disclaimer" for p in m["occurrences"]]
        if not starts or min(starts) > 30:
            print(call.name, "too late" if starts else "missing")
```

### How long callers were on hold

```python
with Library("my-library") as library:
    matches = library.search("call.wav", mode="occurrences", tag="hold-music")["matches"]
    seconds = sum(p["query_end_sec"] - p["query_start_sec"] for m in matches for p in m["occurrences"])
    print(f"{seconds:.0f} seconds of hold music")
```

A loop that plays three times is three places. If you index several cuts of the same music, the same stretch is reported for each of them, so merge overlapping times first.

### The other way round

If the calls are in the library, search with the prompt to get every call that contains it. The times are then in `track_start_sec` and `track_end_sec`. Choose the side that changes less for the library: usually that is the prompts, and searching with calls means the calls don't have to be stored at all.

## The pieces

`library.runtime` has the parts that `Library` is made of, in case you need to go deeper.

```python
from fingerprint.config import Settings
from fingerprint.core import Fingerprinter, Matcher, MatchOptions
from fingerprint.storage import create_storage

settings = Settings.load(env={}, dotenv=False, storage_type="memory")
fingerprint = Fingerprinter(settings).fingerprint_file("clip.wav", query=True)
print(fingerprint.num_hashes, "hashes in", fingerprint.duration_sec, "seconds")

matches, diagnostics = Matcher(settings).search(fingerprint, create_storage(settings), MatchOptions(mode="identify"))
```

These follow the version number less strictly than `Library` does. [ARCHITECTURE.md](ARCHITECTURE.md) says how they work together.
