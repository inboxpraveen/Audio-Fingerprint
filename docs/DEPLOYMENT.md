# Running AudioFP on a server

For your own computer, `audiofp serve` is all you need. This page is about a server that other people or programs use.

## Before you start

1. Make a key: `openssl rand -hex 32`. Without one the server refuses to start on a network address.
2. Decide which folders it may index, and list them in `AUDIOFP_INDEX_ROOTS`.
3. Put HTTPS in front if the traffic leaves the machine. The key and the recordings are sent as they are otherwise.
4. Back up the data folder.

## Docker

```bash
git clone https://github.com/inboxpraveen/Audio-Fingerprint.git
cd Audio-Fingerprint

cat > docker/.env <<END
AUDIOFP_API_KEY=$(openssl rand -hex 32)
AUDIOFP_RECORDINGS=/srv/recordings
END

docker compose -f docker/docker-compose.yml up --build -d
curl http://127.0.0.1:5000/api/v1/health
```

The image has ffmpeg and the PostgreSQL driver in it. It runs as an ordinary user, with a read-only file system and no special rights. Your recordings are mounted read-only at `/recordings`, the database lives in the volume `audiofp-data`.

Port 5000 is only open on the machine itself, ready for a reverse proxy. `AUDIOFP_BIND=0.0.0.0` opens it to the network.

## Without Docker

On Linux with systemd:

```bash
sudo useradd --system --create-home --home-dir /var/lib/audiofp audiofp
sudo python3 -m venv /opt/audiofp
sudo /opt/audiofp/bin/pip install git+https://github.com/inboxpraveen/Audio-Fingerprint.git
sudo apt install ffmpeg
```

`/etc/audiofp.env`, readable by root only (`chmod 600`):

```ini
AUDIOFP_PROFILE=production
AUDIOFP_HOST=127.0.0.1
AUDIOFP_API_KEY=the long random key
AUDIOFP_DATA_DIR=/var/lib/audiofp
AUDIOFP_INDEX_ROOTS=/srv/recordings
```

`/etc/systemd/system/audiofp.service`:

```ini
[Unit]
Description=AudioFP
After=network.target

[Service]
User=audiofp
EnvironmentFile=/etc/audiofp.env
WorkingDirectory=/var/lib/audiofp
ExecStart=/opt/audiofp/bin/audiofp serve
Restart=on-failure
TimeoutStopSec=60
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/audiofp
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

Then `sudo systemctl enable --now audiofp`. When it is stopped, the server finishes the files it is working on and writes everything to the database, so give it the 60 seconds.

`audiofp serve` is a proper web server (waitress). If you have to use another one, the application is `fingerprint.api.wsgi:app`. Start one process with several threads, for example `gunicorn --workers 1 --threads 8 --timeout 600 fingerprint.api.wsgi:app`. Several processes work, but each has its own jobs.

## HTTPS with nginx

```nginx
server {
    listen 443 ssl;
    server_name audiofp.example.com;
    ssl_certificate     /etc/letsencrypt/live/audiofp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/audiofp.example.com/privkey.pem;

    client_max_body_size 2g;          # as large as AUDIOFP_MAX_UPLOAD_MB
    proxy_request_buffering off;      # pass uploads on instead of storing them first
    proxy_read_timeout 600s;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;
    }
}
```

Add these two to the settings:

```ini
AUDIOFP_TRUST_PROXY=true
AUDIOFP_ALLOWED_HOSTS=audiofp.example.com
```

There are no user accounts and no limits per user. If you need those, add them at this point, for example with oauth2-proxy.

## Who can do what

| | |
|---|---|
| `AUDIOFP_API_KEY` | Everything, including deleting |
| `AUDIOFP_SEARCH_KEY` | Searching, listing and listening. Give this one to dashboards and other programs. |
| `AUDIOFP_INDEX_ROOTS` | The only folders that can be indexed through the server |
| `AUDIOFP_ALLOW_DIRECTORY_INDEXING=false` | No folders at all, uploads only |
| `AUDIOFP_CORS_ORIGINS` | Other websites that may use the API from a browser. None by default. |

To change a key, change the setting and restart. Links to recordings that were handed out stop working at the same time.

## Backups

Everything is in the data folder: the database, uploaded files, the job history and the settings made in the web page.

```bash
sqlite3 /var/lib/audiofp/fingerprints.db ".backup '/backup/fingerprints.db'"
rsync -a /var/lib/audiofp/uploads/ /backup/uploads/
```

The first command is safe while the server runs. Don't copy `fingerprints.db` with `cp` while it does, because the newest changes are in a second file next to it.

If you lose the database but have the recordings, index them again. That takes about 3 seconds per hour of audio.

## PostgreSQL

SQLite is fast enough for one server, see [Performance](PERFORMANCE.md). PostgreSQL makes sense if your backups and monitoring are built around it, or if several servers should search the same library.

```bash
pip install "psycopg[binary,pool]"
export AUDIOFP_STORAGE_TYPE=postgres
export AUDIOFP_POSTGRES_DSN=postgresql://audiofp:password@db.internal/audiofp
audiofp doctor
```

The tables are created on the first start. With Docker: `AUDIOFP_STORAGE_TYPE=postgres docker compose -f docker/docker-compose.yml --profile postgres up -d`.

There is no tool for moving a library from SQLite to PostgreSQL. Index the recordings again.

## Watching it

`GET /api/v1/health` answers 200 as long as the server and the database work, and 503 when they don't. It needs no key.

The log goes to `logs/audiofp.log` in the data folder and to the console. `AUDIOFP_LOG_FORMAT=json` makes every line a JSON object. Each request has an id, which is also in the answer, so an error someone reports can be found in the log.

## Upgrading

Make a backup, install the new version and start it. The [changelog](../CHANGELOG.md) says when more is needed.

### From version 2 to 3

Version 3 computes different fingerprints, so the library has to be indexed again. Stop the server, then:

```bash
audiofp reindex
```

This goes through the original recordings and keeps ids, titles, tags and metadata. Tracks whose recording is gone can't be converted. They are listed, and `audiofp reindex --drop-missing` removes them. You can stop it at any time and start it again.

Then look at these:

| Before | Now |
|---|---|
| A server without a key could listen on the network | It needs `AUDIOFP_API_KEY`. If that is really what you want, set `AUDIOFP_ALLOW_UNAUTHENTICATED=true`. |
| `min_aligned_hashes`, `min_peak_ratio` | `min_score` |
| `peak_ratio` in results | `score` |
| `AUDIOFP_PEAK_NEIGHBORHOOD_SIZE`, `AUDIOFP_MIN_AMPLITUDE` | `AUDIOFP_PEAK_NEIGHBORHOOD_BINS`, `AUDIOFP_PEAK_NEIGHBORHOOD_FRAMES`, `AUDIOFP_PEAK_THRESHOLD` |
| `AUDIOFP_DEBUG`, `AUDIOFP_SQLITE_TRACK_INDEX`, `audiofp serve --server` | Gone |
| `audiofp search --min-aligned`, `--min-peak-ratio` | `audiofp search --min-score` |

### From version 1

Databases of version 1 can't be read. Move the old one away and index the recordings again.
