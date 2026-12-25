# Performance

Everything here was measured on one laptop: Intel i7-14650HX, 16 GB of memory, NVMe disk, Windows 11, Python 3.13, SQLite, version 3.0 with default settings. The recordings are generated speech and music.

## Measurements

8 hours of audio in 96 files of 5 minutes, indexed with 4 threads:

| | Version 3.0 | Version 2.0 |
|---|---|---|
| Index everything | 22 s (1,300 times faster than playing it) | 21 s |
| Most memory used while indexing | 310 MB | 306 MB |
| Database | 41 MB, 2.5 million fingerprints | 34 MB, 2.0 million |
| Search with a noisy 5 s clip, median | 32 ms | 21 ms |
| The slowest 5% of those take more than | 68 ms | 51 ms |
| Noisy clips found | 96 of 96 | 95 of 96 |
| Find every prompt in a 100 s call | 380 ms | 230 ms |
| Search with a 5 minute recording | 1.3 s | 0.7 s |
| Search with a 60 minute recording | 16 s | |
| Searches per second, 6 at a time | 42 | 58 |

A search takes longer than in 2.0. It analyses the clip twice, half a frame apart, and looks up twice as many fingerprints. That is where the better results in noise come from. If your clips are clean, `AUDIOFP_QUERY_SHIFTS=1` takes most of it back.

400 hours, 122 million fingerprints. The library was made from the fingerprints of 40 hours of recordings, copied ten times with the frequencies moved, so that all of it is different.

| | |
|---|---|
| Database | 2.2 GB |
| Search with a 5 s clip, median | 83 ms |
| The slowest 5% take more than | 126 ms |
| Searches per second, 4 at a time | 31 |
| The same search while an import is running | 120 ms |
| Delete a track | 0.13 s |
| Writing the fingerprints | 250,000 per second at the start, 80,000 at the end |

One 30 minute file takes 2.2 seconds to index and 14 MB more memory than a short one, because audio is processed in pieces of 30 seconds.

## Planning

- Disk: 5 to 6 MB per hour of audio, on top of the recordings if you upload them. An indexed folder is not copied.
- Memory: about 300 MB for the server. While something is being indexed, up to 2 million fingerprints wait in memory to be written together, which takes about 50 MB. Every search running at the same time needs some tens of MB, and about 320 MB if it is for an hour-long recording.
- Processor: indexing the 8 hours took 31 s with 2 threads, 22 s with 4 and 17 s with 8. `AUDIOFP_INDEX_WORKERS` sets the number, 4 by default so that searches stay quick.

Memory use of the process looks higher than that with a large library, because the operating system counts the parts of the database file it keeps in memory. It gives them back when something else needs the space.

## Settings that matter

| Setting | When |
|---|---|
| `AUDIOFP_SQLITE_WRITE_BATCH_ROWS` | A big first import. Writing gets slower as the database grows, because every batch touches most of the file. 10,000,000 instead of 2,000,000 writes five times less often and needs 200 MB more memory. |
| `AUDIOFP_SQLITE_MMAP_MB` | The database is bigger than 2 GB. SQLite maps up to 2 GB and reads the rest in the ordinary way, so more doesn't help. On a computer with little memory, less doesn't hurt much. |
| `AUDIOFP_QUERY_SHIFTS` | 1 takes a search from 44 to 25 ms and finds fewer clips in loud noise. |
| `AUDIOFP_MAX_CONCURRENT_SEARCHES` | How many searches run at once, 4 by default. More wait for their turn, and beyond that the server answers 503 with `Retry-After`. That protects its memory. |
| `AUDIOFP_SERVER_THREADS` | Many clients at once. A few more threads let more searches wait instead of being turned away. |
| `AUDIOFP_MAX_ROWS_PER_HASH` | A fingerprint that occurs more often than this, 2,000 times by default, is ignored in searches. That keeps hold music and test tones from slowing everything down. In very large libraries of similar material a higher value finds more and takes longer. |

## Limits

One process on one computer. SQLite was measured up to 400 hours and shows no cliff there, but nothing larger was tested. Several servers can share a PostgreSQL database for searching. It passes the same tests as SQLite, but it was never measured, and lookups that go over a network will be slower.

Uploads, jobs and the runtime settings live in the data folder of one server. If you need more than one, let a single one do the indexing.
