"""AudioFP: self-hosted audio fingerprinting and audio pattern search.

The package is organised as a pipeline::

    decoder  ->  fingerprinter  ->  hash_generator  ->  storage  <-  matcher

* :mod:`fingerprint.library`: the class to use from your own Python code
* :mod:`fingerprint.core`: signal processing (decode, peaks, hashes, matching)
* :mod:`fingerprint.storage`: pluggable persistence (memory, SQLite, PostgreSQL)
* :mod:`fingerprint.indexing`: scanning folders and indexing files
* :mod:`fingerprint.jobs`: background job manager
* :mod:`fingerprint.api`: Flask REST API and the bundled web UI
* :mod:`fingerprint.cli`: the ``audiofp`` command line interface
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .library import Library

__version__ = "3.0.0"
__all__ = ["Library", "__version__"]


def __getattr__(name: str) -> Any:
    if name == "Library":  # loaded on first use, so that `audiofp --version` doesn't have to import scipy
        from .library import Library

        return Library
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
