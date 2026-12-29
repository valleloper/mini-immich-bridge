# mini-immich-bridge

A small, read-only, Immich-compatible API bridge that serves a plain local photo folder to clients expecting an Immich server, without running PostgreSQL, Redis, or machine-learning containers.

## Why this exists

`mini-immich-bridge` was built for **[Yuvomi](https://github.com/ulsklyc/yuvomi)** running on a **1 GB Raspberry Pi 3B**. On low-RAM hardware, deploying the full Immich stack just for a wall-tablet photo screensaver makes little sense. This single-file Python adapter keeps resource usage low:

- **~12-20 MB RAM** for the Python process (plus ~6-8 MB containerd-shim overhead in Docker, measured on a Raspberry Pi 3B).
- **Event-driven background pre-warming** (`PREWARM_INTERVAL_SEC=0`) so sleeping USB HDDs stay spun down while idle.
- **Fast DCT JPEG decoding** (`draft()`), serialized encoding (`Semaphore(1)`), and atomic disk caching to spare SD cards and handle 50 MP phone photos smoothly.
- **Read-only and subnet-restricted**, with constant-time `x-api-key` checks and symlink-escape rejection.

While created for Yuvomi's wall-tablet screensaver, it implements the common read-only subset of the Immich REST API (`ping`, `albums`, `search/random`, `assets`, `thumbnail`, `original`), so other dashboards and photo frames work as well.

---

## Choose your setup: Docker or Slim (`systemd`)

### Option 1: Docker / Docker Compose (recommended for most users)

Pre-built multi-arch images (`linux/amd64` and `linux/arm64`) are published to GHCR on tagged releases:

```yaml
services:
  mini-immich-bridge:
    image: ghcr.io/valleloper/mini-immich-bridge:latest
    container_name: mini-immich-bridge
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /tmp
    mem_limit: 128m
    security_opt:
      - no-new-privileges:true
    environment:
      - API_KEY=replace-with-a-random-key
      - PHOTO_DIR=/photos
      - CACHE_DIR=/cache
      - ALLOWED_SUBNETS=127.0.0.0/8,::1/128,172.16.0.0/12
    volumes:
      - ./photos:/photos:ro
      - ./cache:/cache
```

For a **ready-to-run Yuvomi + bridge stack** (with optional Filebrowser Quantum upload UI via `--profile filebrowser`), see [`examples/yuvomi-minimal/`](examples/yuvomi-minimal/):

```bash
cd examples/yuvomi-minimal
cp .env.example .env
# Edit .env with generated random secrets
mkdir -p photos cache yuvomi-data
docker compose up -d
```

To also launch Filebrowser Quantum for uploading photos from your browser:

```bash
docker compose --profile filebrowser up -d
```

### Option 2: Slim (native Python + `systemd`, lowest RAM overhead)

Ideal for Raspberry Pi OS or minimal Linux hosts where you want zero extra container overhead.

```bash
git clone https://github.com/valleloper/mini-immich-bridge.git /opt/mini-immich-bridge
cd /opt/mini-immich-bridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

sudo mkdir -p /etc/mini-immich-bridge /var/cache/mini-immich-bridge
sudo cp config.env.example /etc/mini-immich-bridge/config.env
sudo chmod 600 /etc/mini-immich-bridge/config.env
# Edit /etc/mini-immich-bridge/config.env (set API_KEY, PHOTO_DIR, CACHE_DIR)
```

Install the hardened systemd unit from [`examples/systemd/mini-immich-bridge.service`](examples/systemd/mini-immich-bridge.service) (`MemoryMax=128M`, `ProtectSystem=strict`, `NoNewPrivileges=yes`), adjust `User`/`Group` and paths if needed, then enable it:

```bash
sudo cp examples/systemd/mini-immich-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mini-immich-bridge
curl -s http://127.0.0.1:8095/health
```

> **Optional pure-stdlib fallback:** `Pillow` is strongly recommended for EXIF orientation fixes, EXIF capture dates, and resized cached thumbnails. Without it, the bridge still runs and serves untouched original images.

---

## Using with Yuvomi

### Via environment variables (zero-config)

In your Yuvomi container configuration:

```env
IMMICH_URL=http://mini-immich-bridge:8095   # or http://host.docker.internal:8095 for host systemd
IMMICH_API_KEY=<same value as API_KEY>
IMMICH_SCREENSAVER_ALBUM_ID=                # optional: limit to one subfolder album UUID
```

Then enable the screensaver per device under **Settings → Household → Wall tablets → Show the photo screensaver**.

### Via Yuvomi UI

Open **Settings → Household → Photos and weather → Immich**, enter the bridge URL and `API_KEY`, and run the connection test.

### Restricting to a single subfolder (album UUID)

Subfolders inside `PHOTO_DIR` are automatically exposed as virtual Immich albums with deterministic UUIDv5 IDs. List them anytime (no `API_KEY` required):

```bash
# Docker
docker compose exec mini-immich-bridge python /app/immich_bridge.py --list-albums

# Native Python
PHOTO_DIR=/path/to/photos /opt/mini-immich-bridge/.venv/bin/python /opt/mini-immich-bridge/immich_bridge.py --list-albums
```

Pass `--json` for machine-readable output. Copy the printed UUID into `IMMICH_SCREENSAVER_ALBUM_ID` (or the Yuvomi UI).

---

## Supported Endpoints

| Method | Path | Auth (`x-api-key`) | Description |
| :--- | :--- | :---: | :--- |
| `GET` | `/health` | No (subnet-only) | Health & in-memory counters (`version`, `photoCount`, `albumCount`, `cachedThumbnails`, `prewarmMode`) |
| `GET` | `/api/server/ping` | No (subnet-only) | Immich ping check returning `{"res": "pong"}` |
| `POST` | `/api/search/random` | Yes | Random images matching `size` (or `count`), `type` (`IMAGE`), and optional `albumIds` |
| `GET` | `/api/albums` | Yes | Lists subfolders as Immich-compatible albums (supports exact `?name=` filter) |
| `GET` | `/api/albums/<uuid>` | Yes | Single album with `assets` (omit via `?withoutAssets=true`) |
| `GET` | `/api/assets/<uuid>` | Yes | Asset metadata (`localDateTime` from EXIF, `exifInfo.city` from folder label) |
| `GET` | `/api/assets/<uuid>/thumbnail` | Yes | EXIF-rotated, resized, disk-cached preview (accepts `?size=`) |
| `GET` | `/api/assets/<uuid>/original` | Yes | Original unmodified image with sanitized `Content-Disposition` |

Supported image extensions: `.jpg`, `.jpeg`, `.png`, `.webp`. Hidden files/folders (`.` prefix), `@eaDir`, `#recycle`, `__pycache__`, empty files, and symlinks are skipped automatically.

---

## Configuration Reference

| Variable | Default | Description |
| :--- | :--- | :--- |
| `API_KEY` | *(required)* | Shared secret verified against the `x-api-key` header |
| `PHOTO_DIR` | `/photos` | Read-only root folder scanned for images |
| `CACHE_DIR` | `/cache` | Writable folder for resized/EXIF-rotated preview cache |
| `BIND_HOST` | `0.0.0.0` | Listen address |
| `PORT` | `8095` | Listen port (`1024-65535`) |
| `ALLOWED_SUBNETS` | `127.0.0.0/8,::1/128,172.16.0.0/12` | Comma-separated CIDR allowlist |
| `CAPTION_SHOW_DATE` | `true` | Include EXIF capture date in `localDateTime` |
| `CAPTION_DATE_FALLBACK_MTIME` | `false` | Fall back to file mtime when EXIF date is absent |
| `CAPTION_SHOW_FOLDER` | `true` | Expose folder label as `exifInfo.city` |
| `CAPTION_FOLDER_MODE` | `leaf` | `leaf` (parent folder name) or `full` (`Parent / Child`) |
| `MAX_DIMENSION` | `1920` | Max width/height in pixels for cached thumbnails |
| `JPEG_QUALITY` | `85` | Quality (`50-95`) for generated JPEG/WebP thumbnails |
| `OUTPUT_FORMAT` | `jpeg` | `jpeg` or `webp` |
| `SCAN_MIN_INTERVAL_SEC` | `5` | Minimum seconds between directory rescans |
| `CACHE_PRUNE_INTERVAL_SEC` | `3600` | Minimum seconds between orphan cache cleanups |
| `PREWARM_INTERVAL_SEC` | `0` | `0` = event-driven only; `>0` = periodic background scan interval |
| `LOG_LEVEL` | `INFO` | Python logging level |

---

## Security Notes

- **API key protection:** All asset, album, and search endpoints enforce `x-api-key` via `hmac.compare_digest`.
- **Network restriction:** Every endpoint (including `/health` and `/api/server/ping`) checks the client IP against `ALLOWED_SUBNETS`. In Docker Compose, keep port `8095` on the internal container network instead of publishing it to your LAN or the internet.
- **Filesystem containment:** Symlinks are ignored and every resolved path is verified to remain inside `PHOTO_DIR`.
- **No modifications:** `PHOTO_DIR` is never written to (mount it `:ro` in Docker).

---

## Development & Pre-Commit

This repository ships with `.pre-commit-config.yaml` and `pyproject.toml` covering formatting, linting, typing, secret scanning, and dependency CVE audits (`ruff`, `mypy`, `gitleaks`, `pip-audit`, and standard `pre-commit-hooks`).

```bash
pip install -e ".[dev]"
pre-commit install
pre-commit run --all-files
```

Run the unit tests:

```bash
# Pure stdlib fallback
python3 -m unittest discover -s tests -v

# Full suite with Pillow
pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```

CI runs the same checks on every push, pull request, and weekly on Mondays for CVE updates.

## License

[MIT](LICENSE) © 2026 valleloper
