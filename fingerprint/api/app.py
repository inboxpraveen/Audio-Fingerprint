"""Flask application factory.

    from fingerprint.api import create_app
    app = create_app()                       # settings from env / .env
    app = create_app(profile="production")
    app = create_app(settings=Settings.load(storage_type="memory"))

WSGI servers: ``fingerprint.api.wsgi:app`` (see ``docs/DEPLOYMENT.md``).
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import time
import uuid

from flask import Flask, Response, g, jsonify, request
from flask_cors import CORS

from .. import __version__
from ..config import Settings
from ..storage import StorageBackend
from ..utils.logging import configure_logging, request_id_var
from .auth import check_host, check_request
from .errors import register_error_handlers
from .runtime import Runtime
from .uploads import UploadRequest, check_free_space, discard_incoming, incoming_dir

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static")

_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_SECRET_QUERY_KEYS = ("api_key", "token")

# Everything the UI needs comes from this server: no CDN, no inline scripts. Inline style attributes are used for
# bar widths. blob: is for listening to a clip that was picked or recorded but not uploaded yet.
_CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "img-src 'self' data:",
        "media-src 'self' blob:",
        "style-src 'self' 'unsafe-inline'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)


def _loggable_path(req) -> str:
    """Path + query string for the access log, with secrets redacted."""
    if not req.query_string:
        return req.path
    pairs = []
    for key, value in req.args.items(multi=True):
        pairs.append(f"{key}=***" if key in _SECRET_QUERY_KEYS else f"{key}={value}")
    return f"{req.path}?{'&'.join(pairs)}"


def create_app(
    settings: Settings | None = None,
    *,
    profile: str | None = None,
    storage: StorageBackend | None = None,
    configure_logs: bool = True,
) -> Flask:
    """Create the Flask app.

    Args:
        settings:       Pre-built settings (tests). Otherwise loaded from env/.env.
        profile:        Shortcut for ``Settings.load(profile=...)``.
        storage:        Inject a storage backend (tests).
        configure_logs: Set up the ``fingerprint`` logger hierarchy.
    """
    settings = settings or Settings.load(profile=profile)
    if configure_logs:
        configure_logging(
            settings.log_level,
            settings.log_format,
            settings.log_file_resolved or None,
            max_bytes=settings.log_max_mb * 1024 * 1024,
            backup_count=settings.log_backup_count,
        )

    for note in settings.notes:
        logger.warning(note)

    app = Flask("audiofp", static_folder=STATIC_DIR, static_url_path="/static")
    app.request_class = UploadRequest
    app.config.update(
        MAX_CONTENT_LENGTH=settings.max_content_length,
        PROPAGATE_EXCEPTIONS=False,
        SEND_FILE_MAX_AGE_DEFAULT=86400,  # the links to scripts and styles carry the version
        UPLOAD_INCOMING=incoming_dir(settings),
    )
    app.json.sort_keys = False  # type: ignore[attr-defined]

    if settings.cors_origins:
        CORS(app, origins="*" if "*" in settings.cors_origins else settings.cors_origins, expose_headers=["X-Request-ID"])

    if settings.trust_proxy:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # type: ignore[method-assign]

    runtime = Runtime(settings, storage=storage, server=True)
    app.extensions["audiofp"] = runtime
    atexit.register(runtime.close)

    # ------------------------------------------------------------------ request lifecycle
    @app.before_request
    def _begin_request():
        supplied = request.headers.get("X-Request-ID", "").strip()
        rid = supplied[:64] if supplied and _SAFE_REQUEST_ID.fullmatch(supplied[:64]) else uuid.uuid4().hex[:12]
        g.request_id = rid
        g.request_started = time.perf_counter()
        g._rid_token = request_id_var.set(rid)
        check_host(request, settings)
        if request.path.startswith("/api/"):
            g.role = check_request(request, settings)
            check_free_space(request, settings)

    @app.after_request
    def _end_request(response):
        rid = getattr(g, "request_id", None)
        if rid:
            response.headers["X-Request-ID"] = rid
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), microphone=(self)")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if not settings.cors_origins:
            response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        if request.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
            if settings.access_log:
                elapsed = (time.perf_counter() - getattr(g, "request_started", time.perf_counter())) * 1000
                logger.info("%s %s -> %d (%.0f ms)", request.method, _loggable_path(request), response.status_code, elapsed)
        return response

    @app.teardown_request
    def _teardown(_exc):
        discard_incoming()
        token = getattr(g, "_rid_token", None)
        if token is not None:
            try:
                request_id_var.reset(token)
            except ValueError:  # pragma: no cover, the token was set in another context
                pass

    # ------------------------------------------------------------------ blueprints & pages
    from .routes import api_bp

    app.register_blueprint(api_bp, url_prefix="/api/v1")
    register_error_handlers(app)

    def _page(name: str) -> Response:
        """An HTML file. The version in the links to scripts and styles makes browsers fetch new ones after an update."""
        with open(os.path.join(STATIC_DIR, name), encoding="utf-8") as fh:
            html = fh.read().replace("{{version}}", __version__)
        return Response(html, mimetype="text/html", headers={"Cache-Control": "no-cache"})

    @app.route("/")
    def index():
        return _page("index.html")

    @app.route("/docs")
    def docs_page():
        return _page("docs.html")

    @app.route("/api")
    @app.route("/api/v1")
    def api_root():
        return jsonify({"name": "AudioFP", "version": __version__, "openapi": "/api/v1/openapi.json", "docs": "/docs", "health": "/api/v1/health"})

    runtime.start()
    return app
