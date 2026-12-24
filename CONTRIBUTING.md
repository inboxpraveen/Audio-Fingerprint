# Contributing

## Setting up

```bash
git clone https://github.com/inboxpraveen/Audio-Fingerprint.git
cd Audio-Fingerprint
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
audiofp doctor
```

## Checking your change

```bash
ruff check . && ruff format --check .
pytest                     # half a minute, all audio is generated
pytest -m slow             # a 30 minute file
python benchmarks/accuracy.py    # if you touched decoding, peaks, hashes or matching
```

To run the storage tests on PostgreSQL as well, set `AUDIOFP_TEST_POSTGRES_DSN` to an empty database. CI does that, and runs everything on Linux, Windows and macOS.

[Architecture](docs/ARCHITECTURE.md) explains how the code is organised and what to do when you add a setting, an endpoint, a job or a database.

## What makes a good pull request

- For more than a bug fix, open an issue first, so nobody works on something that won't be merged.
- New behaviour has a test. A bug fix has a test that fails without it. Don't add recordings to the repository, generate the audio like `tests/conftest.py` does.
- If the change affects what is found, include the benchmark before and after.
- If it changes peaks or hashes, raise `FINGERPRINT_ALGORITHM_VERSION`. Everybody has to index their library again after that, so it needs a good reason.
- Error messages say what to do next.
- The documentation is up to date, and `CHANGELOG.md` has a line about it.
- The web page stays free of frameworks and build steps.

## Reporting a bug

Use the template, and include the output of `audiofp doctor`. If the problem is a match that is wrong or missing, add the output of `audiofp search clip.wav --min-score 6 --json`.

Please follow the [code of conduct](CODE_OF_CONDUCT.md).
