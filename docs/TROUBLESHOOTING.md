# Troubleshooting

Run `audiofp doctor` first. It checks Python, the packages, ffmpeg, the settings, the folders and the database, and says what is wrong in plain words.

## Installing

### `audiofp` is not recognised as a command

The virtual environment isn't active, or Python's script folder isn't on the PATH. `python -m fingerprint` does the same and always works.

### Windows blocks a DLL from numpy or scipy

That is Smart App Control or a company policy that stops files without a known signature. Use a Python distribution that is allowed on your computer, such as Anaconda, or ask your administrator.

## Files that can't be read

### `ffmpeg_not_found`

M4A, AAC, WMA and video need ffmpeg. Install it with `winget install Gyan.FFmpeg`, `brew install ffmpeg` or `apt install ffmpeg` and open a new terminal. If it is somewhere unusual, set `AUDIOFP_FFMPEG_BINARY` to its path.

### `audio_decode_error`

The file is damaged or is not what its extension says. Try to play it with `ffplay file.mp3`. A recording that was cut off can often be repaired with `ffmpeg -i broken.mp3 fixed.wav`.

### `empty_audio` or `empty_fingerprint`

There is nothing in the file, or only silence or one steady tone.

### `unsupported_format`

The extension isn't one that AudioFP reads. `GET /api/v1/info` lists them. Playlists such as M3U are refused on purpose, because they could point to other files on the server.

## No match found

Go through these in order.

1. Is the recording in the library? Look for it with `audiofp tracks list --q name`.
2. Is it the same recording? AudioFP doesn't recognise another take, the same words said again, or audio that was sped up. See [what it can't find](ACCURACY.md#what-it-cant-find).
3. Is the clip long enough? Below 3 seconds it gets hard. Try 5 to 10 seconds from the clearest part.
4. Did you pick the right mode? To find prompts in a call, use `--mode occurrences` or *Find a pattern*.
5. Is a tag selected that the track doesn't have?
6. Look at the near misses with `audiofp search clip.wav --min-score 6`. If the right track is there with a score of 8 or more, the clip is probably too noisy or too short.

## Wrong matches

Look at the score. Below 14 it was a close call, and in a big library a few of those are wrong. Raise `min_score` to 14 or 18, for one search or on the Settings page. [Accuracy](ACCURACY.md#false-alarms) has numbers.

A high score for a track you didn't expect usually is right: both recordings contain the same jingle or hold music. Listen to it from the place that is shown.

## The server doesn't start

### It says that a key is missing

On an address that others can reach, AudioFP wants `AUDIOFP_API_KEY`. To use it only on your own computer, leave out `--host`.

### `fingerprint_incompatible`

The library was made by an older version or with other settings. Run `audiofp reindex`, see [upgrading](DEPLOYMENT.md#upgrading). Or undo the change to the settings.

### The port is taken

Use another one: `audiofp serve --port 5001`. On a Mac, AirPlay uses port 5000.

## Requests are refused

### 401

The key is missing or wrong. The web page asks for it and remembers it. In programs, send `X-API-Key`.

### 403 `host_not_allowed`

You opened the server under a name it doesn't expect. Add the name to `AUDIOFP_ALLOWED_HOSTS`.

### 403 `cross_site_request`

Another website called the API. If it is yours, add it to `AUDIOFP_CORS_ORIGINS`. If it happens on AudioFP's own page behind a proxy, set `AUDIOFP_TRUST_PROXY=true`.

### 403 for a folder

The folder is not inside one of the `AUDIOFP_INDEX_ROOTS`. In Docker, use the path inside the container, which is `/recordings`.

### 413

The file is larger than `AUDIOFP_MAX_UPLOAD_MB`, or than what the proxy in front allows (`client_max_body_size` in nginx).

### 429 or 503 with `Retry-After`

Too much at once. Wait that many seconds and try again.

## Jobs

### Everything was skipped

The files are in the library already. Copies count as the same file, whatever they are called. Set `AUDIOFP_DEDUPE=path` if you want both.

### A job says `interrupted`

The server died twice while it was running, so it was not started a third time. One of the files probably takes more memory than there is. The log names the last ones.

## The web page

### A match doesn't play

The recording was moved or deleted, or the browser can't play its format. Searching works without the file.

### The microphone button does nothing

Browsers only allow recording on HTTPS pages and on `localhost`.

## Asking for help

[Open an issue](https://github.com/inboxpraveen/Audio-Fingerprint/issues) with the output of `audiofp doctor` and the lines from the log. Errors have a request id that leads to the right place in the log: `grep c24b17ff2927 data/logs/audiofp.log`. Read the lines before you post them, they contain file names.
