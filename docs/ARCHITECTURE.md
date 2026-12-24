# Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/Architecture-dark.png">
    <img src="../assets/Architecture.png" alt="Indexing decodes a file, finds the peaks in its spectrogram and stores pairs of peaks as hashes. Searching does the same with the clip, looks the hashes up and scores the time offsets on which they agree." width="90%">
  </picture>
</p>

Indexing and searching begin with the same steps, so a clip and the recording it was cut from produce the same fingerprints. This page follows the audio through the code, then says where to add things.

## From audio to fingerprints

### Decoding

`core/decoder.py` turns a file into samples. libsndfile reads WAV, FLAC, MP3, OGG and AIFF. ffmpeg reads the rest. It is limited to the formats on our list, so that a playlist dressed up as a video can't make it open other files. Everything becomes mono at 11,025 Hz and arrives in pieces of 30 seconds. Memory use doesn't depend on the length of a file.

### Peaks

`core/fingerprinter.py` computes a spectrogram with windows of 2048 samples, one every 512 samples. That makes a frame 46 milliseconds long. A cell is a peak if it is the loudest one within 40 frequency bins and 10 frames, and reaches a tenth of the loudness around it. That loudness is measured over two seconds, so a loud click in one place has no effect on the rest of the recording. The pieces overlap in such a way that the result is the same as for the whole file at once.

### Hashes

`core/hash_generator.py` pairs every peak with the 10 that follow it. A pair is packed into 36 bits: both frequencies and the time between them, 12 bits each. It is stored with the time of the first peak.

A clip hardly ever starts exactly on a frame of the original. That is why a clip is analysed twice, half a frame apart, and with 20 pairs per peak instead of 10. It costs time in the search and nothing in the library.

## Finding matches

`core/matcher.py` looks up all hashes of the clip at once. Every hit is a vote: this track, shifted by this much time. If the clip comes from the track, its votes agree on one shift. Votes that are there by chance are scattered.

Counting votes isn't enough to tell the two apart. A chord that two songs share gives dozens of votes for one shift in a single moment, and an hour-long call collects a few at every possible shift. So the votes for a shift are laid out along the clip and scored in steps of half a second:

1. A step earns a point per hash, up to 6. No single moment can win on its own.
2. Hashes that many other shifts of the same track would get as well don't count. That deals with music that has a steady beat.
3. Every step costs one point, whether it has votes or not.
4. The score is the best sum over consecutive steps. Where that stretch starts and ends is where the shared audio starts and ends.

The last step is a local alignment, the method that is used to compare DNA sequences. It works the same for a three second clip, a jingle in an hour-long call, and two calls that share only their hold music.

`identify` keeps the best shift for each track. `occurrences` keeps all that score high enough, best first, and leaves out those that only repeat what a better one has explained already.

Two limits keep strange input from using up memory. Hashes that occur more than 2,000 times in the library are ignored, and one search looks at no more than 5 million votes.

## Storage

`storage/base.py` defines what a database has to do. There are three.

A library remembers the settings its fingerprints were made with, in the form of a signature. Opening it with others is refused, because nothing would match any more.

### SQLite

`sqlite_store.py` is the default. The table of fingerprints is sorted by hash and has no other index, which makes it small and lookups quick. Rows written one track at a time would touch the whole file every time. So they are collected in memory, sorted, and written together. Until then, searches look in both places. If the process is killed, the tracks that weren't written yet are found on the next start and indexed again. A lock file sees to it that only one process at a time collects rows. Others write theirs directly.

### PostgreSQL

`postgres_store.py` has the same tables and is filled with `COPY`.

### Memory

`memory_store.py` is for tests and experiments.

## Server

`api/runtime.py` puts the parts together: settings, storage, matcher, indexer and jobs. The command line and the `Library` class use it without starting a server. The routes in `api/routes/` check the input, call it and format the answer.

Indexing runs as a job in the background (`jobs/manager.py`). Jobs are saved as files in the data folder, so they go on after a restart. If the server dies twice during the same job, that job is not started a third time, because one of its files is probably the reason.

At most 4 searches run at the same time. A few more wait, and the others get a 503 with `Retry-After`.

`api/auth.py` checks every request. With a key, the key decides. Without one the server is for one person on one computer, and the risk is another website open in the same browser. So it checks that the request was made to a local name, and that a change wasn't sent by a page from somewhere else.

The web page (`static/`) is plain HTML, CSS and JavaScript, without a build step and without anything loaded from other servers.

## Where things are

```text
fingerprint/
  library.py            the class for Python programs
  cli.py                the audiofp command
  config.py             all settings
  formats.py            file extensions and how they are read
  demo.py               the recordings that audiofp demo writes
  core/                 decoding, peaks, hashes, matching
  storage/              SQLite, PostgreSQL, memory
  indexing/             finding files, indexing them, progress
  jobs/                 background jobs
  api/                  server, keys, routes, OpenAPI document
  static/               the web page
benchmarks/accuracy.py  measures what is found and what isn't
tests/
```

## Adding something

### A setting

Add a field to `Settings` in `config.py` with a description. If it changes the fingerprints, mark it with `fingerprint=True`. Then paste the output of `audiofp config --describe` into [CONFIGURATION.md](CONFIGURATION.md). A test compares the two.

### An endpoint

Put the work into `Runtime` and a short function into `api/routes/`. Describe it in `api/openapi.py` and [API.md](API.md). A test fails if a route isn't in the OpenAPI document. Raise the errors in `utils/exceptions.py`, they become the right answer by themselves.

### A job

Hand a function to `JobManager.submit()`:

```python
def run(job):
    for number, path in enumerate(paths, 1):
        job.check_cancelled()
        ...
        job.update(completed=number, current_item=path)
    return {"files": len(paths)}


runtime.jobs.submit("my-job", "What the web page calls it", run, total=len(paths))
```

### A database

Implement `StorageBackend` and add it to `create_storage()` in `storage/__init__.py` and to the fixture in `tests/test_storage.py`. All backends have to pass the same tests.

### A different way of fingerprinting

Anything that changes peaks or hashes makes existing libraries useless. Raise `FINGERPRINT_ALGORITHM_VERSION` in `config.py`, say in the changelog that `audiofp reindex` is needed, and run the benchmark before and after.
