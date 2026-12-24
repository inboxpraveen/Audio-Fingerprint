# AudioFP image
#
#   docker build -t audiofp -f docker/Dockerfile .
#   docker run -p 127.0.0.1:5000:5000 -v audiofp-data:/data -e AUDIOFP_API_KEY=<a long random key> audiofp
#
# ffmpeg and the PostgreSQL driver are included. The server doesn't start without a key.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AUDIOFP_PROFILE=production \
    AUDIOFP_HOST=0.0.0.0 \
    AUDIOFP_PORT=5000 \
    AUDIOFP_DATA_DIR=/data \
    AUDIOFP_LOG_FILE=none

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 audiofp \
    && mkdir -p /data && chown audiofp:audiofp /data

WORKDIR /app

# The dependencies change less often than the code, so they get a layer of their own.
COPY requirements.txt ./
RUN pip install -r requirements.txt "psycopg[binary,pool]>=3.1"

COPY pyproject.toml README.md LICENSE ./
COPY fingerprint ./fingerprint
RUN pip install --no-deps .

USER audiofp
VOLUME ["/data"]
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['AUDIOFP_PORT'] + '/api/v1/health', timeout=4)"]

CMD ["audiofp", "serve"]
