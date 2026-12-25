"""WSGI entry point for production servers.

    gunicorn "fingerprint.api.wsgi:app" --workers 1 --threads 8 --timeout 600
    waitress-serve --port 5000 fingerprint.api.wsgi:app

Configuration comes from ``AUDIOFP_*`` environment variables / ``.env``. An API key is required here, because
AudioFP can't see which address the server in front of it listens on.
"""

from ..config import Settings
from .app import create_app

settings = Settings.load()
settings.check_exposure(any_address=True)
app = create_app(settings=settings)
