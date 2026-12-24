# Roadmap

AudioFP started as a way to identify music and is becoming a tool for checking call recordings: was the disclaimer played, how long was the caller on hold, which calls contain this advert.

## Next

- Named sets of patterns with rules, such as "the disclaimer has to come in the first 30 seconds", and a report for each call. Today you can do this with `audiofp scan --expect` and [a few lines of Python](PYTHON.md#recipes).
- Scanning a folder of calls from the web page
- A call to your own server when a job is done
- Moving a library from one database to another

## Later

- Searching for spoken words. That needs speech recognition, which would run next to the fingerprints and share the library, tags, jobs and web page with them.
- Finding silence in calls
- Fingerprints that survive a change of speed or pitch

If you need something that isn't here, [open an issue](https://github.com/inboxpraveen/Audio-Fingerprint/issues) and describe what you want to do with it.
