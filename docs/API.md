# API

Everything the web page does goes through this API. The base address is `http://<server>:5000/api/v1`. Open `/docs` on a running server to browse the endpoints and try them. `/api/v1/openapi.json` is the same as an OpenAPI 3 document, for generating a client.

```bash
curl -F file=@prompt.wav -F tags=prompt http://127.0.0.1:5000/api/v1/tracks       # add a file
curl -F file=@call.wav -F mode=occurrences http://127.0.0.1:5000/api/v1/search    # search with a file
```

## Keys

A server that other machines can reach needs a key. Send it with every request, either way:

```bash
curl -H "X-API-Key: $KEY" http://server:5000/api/v1/tracks
curl -H "Authorization: Bearer $KEY" http://server:5000/api/v1/tracks
```

| Key | May |
|---|---|
| `AUDIOFP_API_KEY` | do everything |
| `AUDIOFP_SEARCH_KEY` | search, list tracks and play them. It can't change anything and isn't shown where files are on the server. |

`/health` and `/openapi.json` work without a key. If no key is set, the server only listens on its own machine and refuses requests that come from other websites.

An `<audio>` element can't send a key. Ask for `GET /tracks/{id}/stream-token` and use the `url` in the answer. It works for that one track for an hour.

## Search

`POST /search` as `multipart/form-data`:

| Field | Default | |
|---|---|---|
| `file` | required | The clip, in any supported audio or video format. `audio` works as a name too. |
| `mode` | `identify` | `identify` gives the best place in each track. `occurrences` gives every place. |
| `tag` | | Only look in tracks with this tag |
| `top_k` | 5 | How many tracks to return, at most 50 |
| `min_score` | 12 | Leave out matches with a lower score. [What it means](ACCURACY.md#what-the-score-means). |
| `min_confidence` | 0 | Leave out matches with a lower confidence, 0 to 1 |
| `max_occurrences` | 100 | Places per track, at most 500 |

The answer to a search with a call, shortened to one track and one place:

```json
{
  "found": true,
  "mode": "occurrences",
  "matches": [
    {
      "track_id": "b596d544-ac9a-4119-8665-30b0e16d9ed7",
      "title": "Hold music",
      "artist": "",
      "filename": "Hold music.wav",
      "duration": 12.0,
      "tags": ["pattern", "music"],
      "score": 104.0,
      "confidence": 0.917,
      "quality": "strong",
      "occurrences": [
        {
          "query_start_sec": 14.814,
          "query_end_sec": 26.61,
          "track_start_sec": 0.0,
          "track_end_sec": 11.796,
          "offset_sec": -14.814,
          "score": 104.0,
          "confidence": 0.917,
          "aligned_hashes": 642,
          "quality": "strong"
        }
      ]
    }
  ],
  "query": {"filename": "call.wav", "duration_sec": 100.8, "num_peaks": 827, "num_hashes": 8215, "truncated": false},
  "thresholds": {"min_score": 12.0, "min_confidence": 0.0, "top_k": 5},
  "processing_time_ms": 380.0
}
```

`query_start_sec` and `query_end_sec` are times in the file you sent, `track_start_sec` and `track_end_sec` are times in the track. `offset_sec` is the difference between them: a positive offset means the clip starts that many seconds into the track, a negative one means the track starts that many seconds into the clip. The fields of the best place are repeated on the match itself.

When nothing is found the status is still 200, with `"found": false` and an empty list. `diagnostics` says how much the search had to look at.

## Tracks

| Request | |
|---|---|
| `POST /tracks` | Add a file. Form fields: `file`, and if you like `title`, `artist`, `tags` (comma-separated) and `metadata` (a JSON object). |
| `POST /tracks/index-directory` | Add a folder on the server. JSON: `{"directory_path": "/recordings", "recursive": true, "tags": ["call"]}`. The folder has to be inside `AUDIOFP_INDEX_ROOTS`. |
| `GET /tracks` | List. `q` searches titles, artists, file names and tags. Also `tag`, `source_type` (`audio` or `video`), `sort`, `order`, `page` and `per_page`. |
| `GET /tracks/{id}` | One track |
| `PATCH /tracks/{id}` | Change `title`, `artist`, `tags` or `metadata` |
| `DELETE /tracks/{id}` | Remove it. With `?delete_file=true` an uploaded file is deleted as well. Files in indexed folders are never touched. |
| `POST /tracks/bulk-delete` | JSON: `{"track_ids": ["..."], "delete_files": false}`, up to 1000 |
| `GET /tracks/{id}/audio` | The original recording. Range requests work, `?download=true` saves it. |
| `GET /tags` | All tags with their counts |

Adding files happens in the background. The answer comes at once, with status 202 and a job:

```json
{"job_id": "eb5632517d59476b922cebe8ebe85ef1", "job": {"status": "pending"}, "filename": "prompt.wav", "message": "Indexing started"}
```

A file that is in the library already is skipped, whatever its name. If the request has tags that the track doesn't have yet, it gets them.

A list has `items`, `total`, `page`, `per_page` and `pages`.

## Jobs

| Request | |
|---|---|
| `GET /jobs` | Newest first. `status=active` for those that wait or run, `limit` for how many. |
| `GET /jobs/{id}` | One job, with its errors |
| `POST /jobs/{id}/cancel` | Stop after the files being worked on. What is indexed stays. |
| `DELETE /jobs/{id}` | Take a finished job off the list |

A job has a `status` (`pending`, `running`, `completed`, `failed`, `cancelled` or `interrupted`), the counters `total`, `completed`, `succeeded`, `skipped` and `failed`, and `percent` and `eta_sec`. An upload has the new track under `result.track_id`.

`completed` doesn't mean that every file worked. Look at `failed` and `errors`. If the server stops in the middle of a job, it goes on with it when it starts again.

Waiting for a job in Python:

```python
import time
import requests

api = "http://127.0.0.1:5000/api/v1"
with open("prompt.wav", "rb") as audio:
    job = requests.post(f"{api}/tracks", files={"file": audio}, data={"tags": "prompt"}).json()["job"]
while job["status"] in ("pending", "running"):
    time.sleep(0.5)
    job = requests.get(f"{api}/jobs/{job['job_id']}").json()
print(job["status"], job["errors"])
```

## Server

| Request | |
|---|---|
| `GET /health` | 200 when the server and its database work, 503 when not. No key needed. |
| `GET /info` | Version, supported formats, limits and what the key may do |
| `GET /stats` | Number of tracks, fingerprints and seconds of audio |
| `GET /settings`, `PUT /settings` | The defaults for `mode`, `top_k`, `min_score` and `min_confidence`. They are kept when the server restarts. |

## Errors

Every error has the same form. `code` doesn't change between versions, so use that in programs and show `error` to people.

```json
{"error": "Track 'nope' not found", "code": "not_found", "status": 404, "details": {"track_id": "nope"}, "request_id": "c24b17ff2927"}
```

`request_id` is also in the server log and in the `X-Request-ID` header.

| Status | Code | Reason |
|---|---|---|
| 400 | `validation_error` | Something in the request is missing or out of range. `details` says what. |
| 401 | `unauthorized` | The key is missing or wrong |
| 403 | `search_key_only` | The search key was used for something else |
| 403 | `forbidden` | The folder is outside `AUDIOFP_INDEX_ROOTS`, or indexing folders is turned off |
| 403 | `host_not_allowed` | The server doesn't go by that name. See `AUDIOFP_ALLOWED_HOSTS`. |
| 403 | `cross_site_request` | The request comes from another website. See `AUDIOFP_CORS_ORIGINS`. |
| 404 | `not_found` | No such track, job or endpoint |
| 404 | `file_missing` | The track is in the library, but its recording was moved or deleted |
| 409 | `conflict` | Not possible right now, for example deleting a job that is running |
| 411, 413 | `length_required`, `payload_too_large` | The file is over `AUDIOFP_MAX_UPLOAD_MB`, or the size wasn't sent |
| 415 | `unsupported_format` | Not a format AudioFP reads |
| 422 | `audio_decode_error`, `empty_audio`, `empty_fingerprint` | The file is broken, empty or silent |
| 422 | `ffmpeg_not_found` | This format needs ffmpeg on the server |
| 429 | `queue_full` | Too many jobs are waiting. Try again after `Retry-After` seconds. |
| 503 | `server_busy` | Too many searches at once. Try again after `Retry-After` seconds. |
| 503 | `storage_error`, `fingerprint_incompatible` | The database can't be used. The log says why. |
| 507 | `insufficient_storage` | The disk is nearly full |

## Older clients

The paths of version 1 (`/songs`, `/upload`, `/index`) and its field names (`songs`, `total_songs`, `match_offset_sec`) still work. They will go in version 4. Version 3 replaced `peak_ratio`, `min_peak_ratio` and `min_aligned_hashes` by `score` and `min_score`, and ignores the old fields in requests.
