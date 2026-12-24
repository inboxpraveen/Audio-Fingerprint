# Configuration

Settings are environment variables that start with `AUDIOFP_`. They can also be in a file called `.env` in the folder you start AudioFP from. Copy [`.env.example`](../.env.example) to begin with. Nothing has to be set to try AudioFP on your own computer.

```bash
AUDIOFP_PORT=8080 AUDIOFP_MIN_SCORE=14 audiofp serve
```

A few settings have command line options too (`--port`, `--data-dir`, `--storage`), and those win over the environment. The environment wins over `.env`, and that wins over the defaults below.

`audiofp config` shows the settings in effect, with secrets left out. AudioFP warns about variables it doesn't know, so a typing mistake doesn't go unnoticed.

Keys and passwords can come from a file, which is how Docker and Kubernetes pass secrets. Add `_FILE` to the name: `AUDIOFP_API_KEY_FILE=/run/secrets/audiofp-key`.

## Profiles

`AUDIOFP_PROFILE` changes a few defaults at once.

| Profile | |
|---|---|
| `development` | For your own computer. Listens on 127.0.0.1, no key needed, any folder can be indexed. |
| `production` | For servers. Listens on all addresses, insists on a key, writes a log file and only indexes folders in `AUDIOFP_INDEX_ROOTS`. |
| `testing` | For test suites. Keeps everything in memory. |

A setting marked with (*) changes the fingerprints themselves. A library remembers which values it was made with and refuses to open with others, because clips and recordings would no longer match. After a change, run `audiofp reindex`.

## General

| Variable | Default | |
|---|---|---|
| `AUDIOFP_PROFILE` | `development` | A set of defaults: development, production or testing. |
| `AUDIOFP_DATA_DIR` | `data` | Root folder for the database, uploads, logs and job history. |

## Audio

| Variable | Default | |
|---|---|---|
| `AUDIOFP_SAMPLE_RATE` | `11025` | Working sample rate in Hz. All audio is resampled to this before fingerprinting. (*) |
| `AUDIOFP_N_FFT` | `2048` | STFT window size in samples. Must be even. (*) |
| `AUDIOFP_HOP_LENGTH` | `512` | STFT hop size in samples. Time resolution of fingerprints is hop_length / sample_rate seconds. (*) |
| `AUDIOFP_FFMPEG_BINARY` | `ffmpeg` | Name or path of the ffmpeg executable. |
| `AUDIOFP_FFMPEG_TIMEOUT` | `3600.0` | Stop ffmpeg when one file takes longer than this many seconds. 0 means no limit. |
| `AUDIOFP_CHUNK_SECONDS` | `30.0` | Audio is decoded and fingerprinted in chunks of this many seconds, so memory use stays flat on hour-long files. |
| `AUDIOFP_MAX_QUERY_SECONDS` | `3600.0` | Query audio longer than this is cut off and the response sets query.truncated. The default fits an hour-long call recording. Raise it for longer material. |

## Fingerprints

| Variable | Default | |
|---|---|---|
| `AUDIOFP_PEAK_NEIGHBORHOOD_BINS` | `40` | A peak has to be the loudest cell in a window of this many frequency bins (a bin is about 5.4 Hz). Smaller gives more peaks. (*) |
| `AUDIOFP_PEAK_NEIGHBORHOOD_FRAMES` | `10` | The same window in time, in frames (a frame is about 46 ms). Smaller gives more peaks. (*) |
| `AUDIOFP_PEAK_THRESHOLD` | `0.1` | A peak has to reach this fraction of the loudness around it, measured over about two seconds. Lower keeps quieter detail and costs storage. (*) |
| `AUDIOFP_FAN_VALUE` | `10` | Number of following peaks each anchor peak is paired with. Higher values produce more hashes, which helps with noisy audio and costs more storage. (*) |
| `AUDIOFP_MIN_HASH_TIME_DELTA` | `0` | Minimum frame distance between paired peaks. At 0, simultaneous peaks such as the harmonics of a chord are paired too, and those pairs hold up well in noise. Set 1 to leave them out on very repetitive tonal material. (*) |
| `AUDIOFP_MAX_HASH_TIME_DELTA` | `200` | Maximum frame distance between paired peaks. 200 frames is about 9 s at the default rate. (*) |

## Searching

| Variable | Default | |
|---|---|---|
| `AUDIOFP_TOP_K` | `5` | Default number of matches returned by a search. |
| `AUDIOFP_MAX_TOP_K` | `50` | Upper bound a client may request for top_k. |
| `AUDIOFP_MIN_SCORE` | `12.0` | How much evidence a match needs. Every half second that agrees earns up to 5 points. A single word or chord that two recordings share can fill two of them, so the default asks for a little more than that. Raise it to be stricter, lower it for clips under two seconds. |
| `AUDIOFP_MIN_CONFIDENCE` | `0.0` | Leave out matches below this confidence, between 0 and 1. The score already decides what counts as a match, so 0 is fine. |
| `AUDIOFP_QUERY_FAN_VALUE` | `20` | Like fan_value, but for the clip being searched. Higher finds more in noise and makes searches slower. Doesn't affect stored fingerprints. |
| `AUDIOFP_QUERY_SHIFTS` | `2` | Analyse the clip on this many frame grids. 2 finds clearly more in noisy clips, 1 halves the search time. Doesn't affect stored fingerprints. |
| `AUDIOFP_OFFSET_TOLERANCE_FRAMES` | `1` | Adjacent offset bins within +/- this many frames are merged when scoring. This absorbs jitter in where a clip starts. |
| `AUDIOFP_MAX_OCCURRENCES_PER_TRACK` | `100` | Cap on the occurrences reported per track in 'occurrences' mode. |
| `AUDIOFP_MAX_ROWS_PER_HASH` | `2000` | Query hashes that occur more than this many times in the library are ignored as 'stop words', typically hold-music loops and test tones. 0 disables the cap. |
| `AUDIOFP_MAX_SEARCH_VOTES` | `5000000` | Upper bound on the offset votes examined per search. When a query would exceed it, the most common hashes are dropped first. This keeps memory bounded on very repetitive material. |
| `AUDIOFP_MAX_CONCURRENT_SEARCHES` | `0` | Searches that run at the same time. A few more wait their turn and the rest get a 503 with Retry-After, so a burst can't exhaust memory. 0 means min(4, CPU count). |

## Database

| Variable | Default | |
|---|---|---|
| `AUDIOFP_STORAGE_TYPE` | `sqlite` | Storage backend: memory, sqlite or postgres. |
| `AUDIOFP_SQLITE_PATH` |  | SQLite database file. Defaults to <data_dir>/fingerprints.db. |
| `AUDIOFP_SQLITE_CACHE_MB` | `16` | SQLite page cache in MB. Every server thread has its own, so this multiplies. It matters little as long as sqlite_mmap_mb covers the database. |
| `AUDIOFP_SQLITE_MMAP_MB` | `2048` | How much of the SQLite database is read through memory mapping, in MB. All threads share it and the operating system takes the memory back when something else needs it. 0 turns it off. SQLite itself allows about 2 GB. |
| `AUDIOFP_SQLITE_WRITE_BATCH_ROWS` | `2000000` | Fingerprints collected in memory before they are written to SQLite together. Each takes 24 bytes. They can be searched while they wait, and they are written at the end of every indexing run and on shutdown. Raise it for a big import, 0 writes every track at once. |
| `AUDIOFP_POSTGRES_DSN` |  | PostgreSQL connection string, e.g. postgresql://user:pass@host:5432/audiofp. |
| `AUDIOFP_POSTGRES_POOL_SIZE` | `4` | Maximum pooled PostgreSQL connections. |
| `AUDIOFP_FINGERPRINT_COMPAT` | `strict` | What to do when the database was built with different fingerprint parameters. strict refuses to start, warn logs it and carries on, ignore does nothing. |

## Files

| Variable | Default | |
|---|---|---|
| `AUDIOFP_UPLOAD_DIR` |  | Where uploaded files are stored. Defaults to <data_dir>/uploads. |
| `AUDIOFP_MAX_UPLOAD_MB` | `2048` | Maximum request body size for uploads in MB. |
| `AUDIOFP_KEEP_FAILED_UPLOADS` | `false` | Keep uploaded files on disk when indexing fails. Useful when debugging. |
| `AUDIOFP_DEDUPE` | `content` | How duplicates are detected when indexing. content compares a SHA-256 of the file bytes, path compares the file path, none turns it off. |
| `AUDIOFP_MIN_FREE_DISK_MB` | `500` | Refuse uploads that would leave less than this much free space in the upload folder. 0 turns the check off. |
| `AUDIOFP_INDEX_ROOTS` |  | Comma-separated list of directories the server may index through the API. When empty, development allows any path and production allows none. |
| `AUDIOFP_ALLOW_DIRECTORY_INDEXING` | `true` | Expose POST /tracks/index-directory. Turn it off to allow uploads only. |

## Jobs

| Variable | Default | |
|---|---|---|
| `AUDIOFP_INDEX_WORKERS` | `0` | Threads that fingerprint files concurrently. 0 means min(4, CPU count). |
| `AUDIOFP_MAX_CONCURRENT_JOBS` | `2` | How many indexing jobs may run at the same time. They all share the index worker pool. |
| `AUDIOFP_MAX_QUEUED_JOBS` | `1000` | Jobs that may wait to run. Further uploads get a 429 until the queue has room. |
| `AUDIOFP_JOB_HISTORY_LIMIT` | `200` | Finished jobs kept in memory and on disk. |
| `AUDIOFP_JOB_MAX_ERRORS` | `500` | Per-file errors kept for each job. |
| `AUDIOFP_PERSIST_JOBS` | `true` | Write job records to <data_dir>/jobs so history survives restarts. |

## Server and access

| Variable | Default | |
|---|---|---|
| `AUDIOFP_HOST` | `127.0.0.1` | Bind address for `audiofp serve`. Use 0.0.0.0 to expose on the network. |
| `AUDIOFP_PORT` | `5000` | Port for `audiofp serve`. |
| `AUDIOFP_API_KEY` |  | The key that may do everything. Sent as X-API-Key or Authorization: Bearer. Without one the API is open, which is only allowed on this machine (see allow_unauthenticated). |
| `AUDIOFP_SEARCH_KEY` |  | An optional second key that may search and read the library but not change anything. For integrations and dashboards. |
| `AUDIOFP_ALLOW_UNAUTHENTICATED` | `false` | Let the server run without an API key in the production profile or on an address other machines can reach. Only for networks where everyone may read and delete everything, or behind a proxy that does the authentication. |
| `AUDIOFP_ALLOWED_HOSTS` |  | Comma-separated host names this server answers to, e.g. audiofp.example.com. When empty, a server with a key accepts any name, and one without a key accepts localhost, IP addresses and local names. That stops a web page from reaching it by pointing its own domain at your machine. '*' accepts everything. |
| `AUDIOFP_CORS_ORIGINS` |  | Comma-separated list of origins allowed to call the API from a browser. '*' allows any origin. Empty means same-origin only, which is all the bundled UI needs. Never use '*' on a server without an API key, because any website could then drive the API. |
| `AUDIOFP_SERVER_THREADS` | `8` | Requests handled at the same time. |
| `AUDIOFP_TRUST_PROXY` | `false` | Believe the X-Forwarded headers of the reverse proxy in front. Only turn it on when there is one. |

## Logging

| Variable | Default | |
|---|---|---|
| `AUDIOFP_LOG_LEVEL` | `INFO` | Log level: DEBUG, INFO, WARNING, ERROR. |
| `AUDIOFP_LOG_FORMAT` | `text` | Log output format: text or json. |
| `AUDIOFP_LOG_FILE` | `auto` | Path of the rotating log file. 'auto' means <data_dir>/logs/audiofp.log in the production profile and console only in the others. 'none' or an empty value means console only. |
| `AUDIOFP_LOG_MAX_MB` | `20` | Rotate the log file after this many MB. |
| `AUDIOFP_LOG_BACKUP_COUNT` | `5` | Rotated log files to keep. |
| `AUDIOFP_ACCESS_LOG` | `true` | Log one line per HTTP request. |
