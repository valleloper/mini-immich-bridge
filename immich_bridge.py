#!/usr/bin/env python3
"""Lightweight read-only Immich-compatible API bridge for local photo folders.

Originally built for Yuvomi (https://github.com/ulsklyc/yuvomi) on a 1 GB
Raspberry Pi 3B so wall-tablet photo screensavers can run from a plain local
directory without hosting a full Immich stack (PostgreSQL + Redis + ML).

Supported Immich-compatible endpoints:
  - GET  /health                         (local health check, subnet-restricted)
  - GET  /api/server/ping                (Immich ping -> {"res": "pong"})
  - POST /api/search/random              (random image assets, optional albumIds)
  - GET  /api/albums                     (subfolders exposed as virtual albums)
  - GET  /api/albums/<uuid>              (single album, optional ?withoutAssets=true)
  - GET  /api/assets/<uuid>              (asset metadata)
  - GET  /api/assets/<uuid>/thumbnail    (EXIF-rotated, resized & disk-cached preview)
  - GET  /api/assets/<uuid>/original     (untouched original file)
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import random
import re
import signal
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

__version__ = "0.1.0"

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("mini-immich-bridge")

ASSET_NAMESPACE = uuid.UUID("c4b9e6c4-2d73-5c9b-8f4d-9a4e7c63d2a1")
ALBUM_NAMESPACE = uuid.UUID("7a1d82e3-9b4f-51c2-a3e8-4f6c2b819e50")

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
THUMB_PATH_RE = re.compile(r"^/api/assets/([^/]+)/thumbnail/?$")
ORIGINAL_PATH_RE = re.compile(r"^/api/assets/([^/]+)/original/?$")
ASSET_PATH_RE = re.compile(r"^/api/assets/([^/]+)/?$")
ALBUM_PATH_RE = re.compile(r"^/api/albums/([^/]+)/?$")

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
EXTENSION_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
IGNORED_DIRS = {"@eaDir", "#recycle", "__pycache__"}

# EXIF tag IDs: DateTimeOriginal, DateTimeDigitized, DateTime
EXIF_DATE_TAGS = (36867, 36868, 306)
EXIF_SUBIFD_TAG = 34665


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        log.warning("Invalid integer for %s=%r; using default %d", name, raw, default)
        return default
    return max(minimum, min(maximum, val))


def parse_subnets(raw: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.warning("Ignoring invalid subnet in ALLOWED_SUBNETS: %r", item)
    return nets


def mime_for_filename(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    return EXTENSION_MIME_MAP.get(ext, "application/octet-stream")


def sanitize_header_filename(filename: str) -> str:
    """Sanitize a filename for safe use in a quoted Content-Disposition header."""
    base = os.path.basename(filename.replace("\\", "/"))
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/;]', "_", base).strip()
    if not cleaned:
        ext = os.path.splitext(base)[1].lower()
        return f"image{ext if ext in SUPPORTED_EXTENSIONS else ''}"
    return cleaned


def build_content_disposition(filename: str) -> str:
    """Build an RFC 6266 Content-Disposition header safe for Latin-1 HTTP headers."""
    safe_name = sanitize_header_filename(filename)
    ascii_name = re.sub(r"[^\x20-\x7e]", "_", safe_name)
    stem, _ = os.path.splitext(ascii_name)
    if not re.sub(r"[_.\s]+", "", stem):
        safe_ext = os.path.splitext(safe_name)[1].lower()
        ascii_name = f"image{safe_ext if safe_ext in SUPPORTED_EXTENSIONS else ''}"
    if safe_name == ascii_name:
        return f'inline; filename="{ascii_name}"'
    encoded = urllib.parse.quote(safe_name, safe="")
    return f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


def _format_utc_iso(mtime_ns: int) -> str:
    dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class Config:
    def __init__(self) -> None:
        self.bind_host = os.environ.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
        self.port = env_int("PORT", 8095, 1024, 65535)
        self.api_key = os.environ.get("API_KEY", "").strip()
        self.photo_dir = Path(os.environ.get("PHOTO_DIR", "/photos"))
        self.cache_dir = Path(os.environ.get("CACHE_DIR", "/cache"))
        self.caption_show_date = env_bool("CAPTION_SHOW_DATE", True)
        self.caption_date_fallback_mtime = env_bool("CAPTION_DATE_FALLBACK_MTIME", False)
        self.caption_show_folder = env_bool("CAPTION_SHOW_FOLDER", True)
        self.caption_folder_mode = os.environ.get("CAPTION_FOLDER_MODE", "leaf").strip().lower()
        self.max_dimension = env_int("MAX_DIMENSION", 1920, 320, 4096)
        self.jpeg_quality = env_int("JPEG_QUALITY", 85, 50, 95)
        self.output_format = os.environ.get("OUTPUT_FORMAT", "jpeg").strip().lower()
        if self.output_format not in {"jpeg", "webp"}:
            self.output_format = "jpeg"
        self.allowed_subnets = parse_subnets(
            os.environ.get("ALLOWED_SUBNETS", "127.0.0.0/8,::1/128,172.16.0.0/12")
        )
        self.scan_min_interval_sec = env_int("SCAN_MIN_INTERVAL_SEC", 5, 0, 300)
        self.cache_prune_interval_sec = env_int("CACHE_PRUNE_INTERVAL_SEC", 3600, 60, 86400)
        # 0 disables periodic idle scans so sleeping USB HDDs stay spun down
        self.prewarm_interval_sec = env_int("PREWARM_INTERVAL_SEC", 0, 0, 86400)


def parse_exif_datetime(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip().replace("\x00", "")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d"):
        try:
            dt = datetime.strptime(text[:19], fmt)
            if dt.year < 1970 or dt.year > 2100:
                return None
            return dt.strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return None


def extract_exif_date(path: Path) -> str | None:
    if Image is None:
        return None
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return None
            # Exif SubIFD holds DateTimeOriginal on most cameras and phones
            sub_ifd = exif.get_ifd(EXIF_SUBIFD_TAG)
            if sub_ifd:
                for tag in EXIF_DATE_TAGS:
                    parsed = parse_exif_datetime(sub_ifd.get(tag))
                    if parsed:
                        return parsed
            for tag in EXIF_DATE_TAGS:
                parsed = parse_exif_datetime(exif.get(tag))
                if parsed:
                    return parsed
    except Exception as exc:
        log.debug("Could not read EXIF date from %s: %s", path, exc)
    return None


class PhotoLibrary:
    """Scans PHOTO_DIR, maps files/folders to stable UUIDv5s, and caches resized previews."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._encode_sem = threading.Semaphore(1)
        self._assets: dict[str, dict[str, Any]] = {}
        self._cached_ids: set[str] = set()
        self._exif_cache: dict[tuple[str, int, int], str | None] = {}
        self._last_scan = 0.0
        self._last_prune = 0.0

        self._prewarm_queue: collections.deque[str] = collections.deque()
        self._prewarm_event = threading.Event()
        self._stop_event = threading.Event()
        self._urgent_cond = threading.Condition()
        self._urgent_count = 0
        self._worker: threading.Thread | None = None

    def start_prewarmer(self) -> None:
        if Image is None or ImageOps is None:
            return
        self._worker = threading.Thread(
            target=self._prewarm_loop,
            name="thumb-prewarmer",
            daemon=True,
        )
        self._worker.start()

    def stop_prewarmer(self) -> None:
        self._stop_event.set()
        self._prewarm_event.set()
        with self._urgent_cond:
            self._urgent_cond.notify_all()

    def is_photo_dir_ready(self) -> bool:
        return self.cfg.photo_dir.is_dir()

    def scan(self, force: bool = False) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._assets
                and (now - self._last_scan) < self.cfg.scan_min_interval_sec
            ):
                return dict(self._assets)

        if not self.cfg.photo_dir.is_dir():
            log.warning("PHOTO_DIR does not exist or is not mounted: %s", self.cfg.photo_dir)
            with self._lock:
                self._assets = {}
                self._last_scan = now
                return {}

        root_real = os.path.realpath(self.cfg.photo_dir)
        new_assets: dict[str, dict[str, Any]] = {}
        seen_exif_keys: set[tuple[str, int, int]] = set()

        for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in IGNORED_DIRS
            )
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    continue
                full_path = os.path.join(dirpath, fname)
                if os.path.islink(full_path):
                    continue
                real_path = os.path.realpath(full_path)
                if not (real_path == root_real or real_path.startswith(root_real + os.sep)):
                    continue
                try:
                    st = os.stat(real_path)
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue

                rel_path = os.path.relpath(real_path, root_real).replace(os.sep, "/")
                asset_id = str(uuid.uuid5(ASSET_NAMESPACE, rel_path))

                rel_parent = os.path.dirname(rel_path)
                album_id = str(uuid.uuid5(ALBUM_NAMESPACE, rel_parent)) if rel_parent else None
                folder_label: str | None = None
                if rel_parent:
                    if self.cfg.caption_folder_mode == "full":
                        folder_label = rel_parent.replace("/", " / ")
                    else:
                        folder_label = os.path.basename(rel_parent)

                exif_key = (rel_path, st.st_size, st.st_mtime_ns)
                seen_exif_keys.add(exif_key)

                new_assets[asset_id] = {
                    "id": asset_id,
                    "path": Path(real_path),
                    "rel_path": rel_path,
                    "rel_parent": rel_parent,
                    "filename": fname,
                    "mime_type": mime_for_filename(fname),
                    "size": st.st_size,
                    "mtime_ns": st.st_mtime_ns,
                    "album_id": album_id,
                    "folder_label": folder_label,
                    "exif_key": exif_key,
                }

        cached_ids = {aid for aid, item in new_assets.items() if self._cache_path(item).is_file()}

        with self._lock:
            self._assets = new_assets
            self._cached_ids = cached_ids
            self._last_scan = now
            self._exif_cache = {k: v for k, v in self._exif_cache.items() if k in seen_exif_keys}
            should_prune = (now - self._last_prune) >= self.cfg.cache_prune_interval_sec
            if should_prune:
                self._last_prune = now

        if should_prune:
            self._prune_disk_cache(set(new_assets.keys()))

        return new_assets

    def health_snapshot(self) -> dict[str, Any]:
        """Return health metrics from memory without walking the photo directory."""
        with self._lock:
            photo_count = len(self._assets)
            cached_count = len(self._cached_ids)
            album_count = len(
                {item["album_id"] for item in self._assets.values() if item["album_id"]}
            )
        return {
            "status": "ok",
            "version": __version__,
            "photoDirMounted": self.is_photo_dir_ready(),
            "photoCount": photo_count,
            "albumCount": album_count,
            "cachedThumbnails": cached_count,
            "pillowAvailable": Image is not None,
            "prewarmMode": (
                "event-driven"
                if self.cfg.prewarm_interval_sec <= 0
                else f"interval:{self.cfg.prewarm_interval_sec}s"
            ),
        }

    def _get_taken_at(self, asset: dict[str, Any]) -> str | None:
        if not self.cfg.caption_show_date:
            return None
        key = asset["exif_key"]
        with self._lock:
            cached_hit = key in self._exif_cache
            exif_date = self._exif_cache.get(key)
        if not cached_hit:
            exif_date = extract_exif_date(asset["path"])
            with self._lock:
                self._exif_cache[key] = exif_date
        if exif_date:
            return exif_date
        if self.cfg.caption_date_fallback_mtime:
            dt = datetime.fromtimestamp(asset["mtime_ns"] / 1_000_000_000)
            return dt.strftime("%Y-%m-%dT%H:%M:%S")
        return None

    def _serialize_asset(self, item: dict[str, Any]) -> dict[str, Any]:
        taken_at = self._get_taken_at(item)
        city = item["folder_label"] if self.cfg.caption_show_folder else None
        # Keep fileCreatedAt as None so clients like Yuvomi do not fall back to filesystem mtime
        return {
            "id": item["id"],
            "type": "IMAGE",
            "originalFileName": item["filename"],
            "originalMimeType": item["mime_type"],
            "localDateTime": taken_at,
            "fileCreatedAt": None,
            "exifInfo": {
                "city": city,
                "country": None,
            },
        }

    def _group_albums(
        self, assets: dict[str, dict[str, Any]]
    ) -> list[tuple[str, str, list[dict[str, Any]]]]:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
        for item in assets.values():
            album_id = item.get("album_id")
            album_name = item.get("rel_parent")
            if album_id and album_name:
                grouped[(album_id, album_name)].append(item)
        result: list[tuple[str, str, list[dict[str, Any]]]] = []
        for (album_id, album_name), items in sorted(
            grouped.items(), key=lambda pair: pair[0][1].lower()
        ):
            items_sorted = sorted(items, key=lambda a: a["rel_path"].lower())
            result.append((album_id, album_name, items_sorted))
        return result

    @staticmethod
    def _serialize_album(
        album_id: str,
        album_name: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        mtimes = [item["mtime_ns"] for item in items]
        return {
            "id": album_id,
            "albumName": album_name,
            "description": "",
            "createdAt": _format_utc_iso(min(mtimes)),
            "updatedAt": _format_utc_iso(max(mtimes)),
            "albumThumbnailAssetId": items[0]["id"] if items else None,
            "assetCount": len(items),
            "shared": False,
            "hasSharedLink": False,
        }

    def list_albums(
        self, name_filter: str | None = None, *, force: bool = False
    ) -> list[dict[str, Any]]:
        assets = self.scan(force=force)
        albums: list[dict[str, Any]] = []
        for album_id, album_name, items in self._group_albums(assets):
            if name_filter is not None and album_name != name_filter:
                continue
            albums.append(self._serialize_album(album_id, album_name, items))
        return albums

    def get_album(self, album_id: str, *, without_assets: bool = False) -> dict[str, Any] | None:
        wanted = album_id.lower()
        for attempt_force in (False, True):
            assets = self.scan(force=attempt_force)
            for aid, album_name, items in self._group_albums(assets):
                if aid.lower() == wanted:
                    data = self._serialize_album(aid, album_name, items)
                    if not without_assets:
                        data["assets"] = [self._serialize_asset(item) for item in items]
                    return data
            if attempt_force:
                break
        return None

    def enqueue_prewarm(self, asset_ids: list[str], front: bool = False) -> None:
        if not asset_ids:
            return
        with self._lock:
            if front:
                for aid in reversed(asset_ids):
                    self._prewarm_queue.appendleft(aid)
            else:
                for aid in asset_ids:
                    self._prewarm_queue.append(aid)
        self._prewarm_event.set()

    def random_assets(self, size: int, album_ids: list[str] | None = None) -> list[dict[str, Any]]:
        assets = self.scan()
        pool = list(assets.values())
        if album_ids:
            wanted = {a.lower() for a in album_ids if isinstance(a, str)}
            pool = [a for a in pool if a["album_id"] and a["album_id"].lower() in wanted]
        if not pool:
            return []
        chosen = random.sample(pool, min(size, len(pool)))
        uncached_ids = [item["id"] for item in chosen if not self._cache_path(item).is_file()]
        if uncached_ids:
            self.enqueue_prewarm(uncached_ids, front=True)
        return [self._serialize_asset(item) for item in chosen]

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        key = asset_id.lower()
        with self._lock:
            item = self._assets.get(key)
        if item is not None:
            return item
        refreshed = self.scan(force=True)
        return refreshed.get(key)

    def get_asset_metadata(self, asset_id: str) -> dict[str, Any] | None:
        item = self.get_asset(asset_id)
        if item is None:
            return None
        return self._serialize_asset(item)

    def get_original(self, asset_id: str) -> tuple[bytes, str, str] | None:
        asset = self.get_asset(asset_id)
        if asset is None:
            return None
        src_path: Path = asset["path"]
        if not src_path.is_file():
            return None
        try:
            data = src_path.read_bytes()
        except OSError as exc:
            log.warning("Could not read original asset %s: %s", src_path, exc)
            return None
        return data, asset["mime_type"], sanitize_header_filename(asset["filename"])

    def _cache_ext_and_mime(self) -> tuple[str, str]:
        if self.cfg.output_format == "webp":
            return "webp", "image/webp"
        return "jpg", "image/jpeg"

    def _cache_path(self, asset: dict[str, Any]) -> Path:
        ext, _ = self._cache_ext_and_mime()
        cache_name = (
            f"{asset['id']}_{asset['mtime_ns']}_{asset['size']}_"
            f"{self.cfg.max_dimension}_{self.cfg.jpeg_quality}.{ext}"
        )
        return self.cfg.cache_dir / cache_name

    def cached_count(self, assets: dict[str, dict[str, Any]]) -> int:
        return sum(1 for item in assets.values() if self._cache_path(item).is_file())

    def _ensure_cached(self, asset: dict[str, Any], urgent: bool) -> tuple[Path, str] | None:
        src_path: Path = asset["path"]
        if not src_path.is_file():
            return None

        _, mime = self._cache_ext_and_mime()
        cache_file = self._cache_path(asset)
        if cache_file.is_file():
            return cache_file, mime

        if Image is None or ImageOps is None:
            return None

        if urgent:
            with self._urgent_cond:
                self._urgent_count += 1
        try:
            with self._encode_sem:
                if cache_file.is_file():
                    return cache_file, mime

                t0 = time.monotonic()
                self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
                for old in self.cfg.cache_dir.glob(f"{asset['id']}_*"):
                    with contextlib.suppress(OSError):
                        old.unlink()

                tmp_file = self.cfg.cache_dir / f".tmp_{cache_file.name}_{threading.get_ident()}"
                try:
                    with Image.open(src_path) as raw_img:
                        # Downscale during JPEG decode to cut RAM usage on high-MP photos
                        if raw_img.format == "JPEG":
                            raw_img.draft("RGB", (self.cfg.max_dimension, self.cfg.max_dimension))
                        img = ImageOps.exif_transpose(raw_img) or raw_img
                        if img.mode in ("RGBA", "LA") or (
                            img.mode == "P" and "transparency" in img.info
                        ):
                            rgba = img.convert("RGBA")
                            bg = Image.new("RGB", rgba.size, (0, 0, 0))
                            bg.paste(rgba, mask=rgba.getchannel("A"))
                            img = bg
                        elif img.mode != "RGB":
                            img = img.convert("RGB")

                        img.thumbnail(
                            (self.cfg.max_dimension, self.cfg.max_dimension),
                            Image.Resampling.BILINEAR,
                            reducing_gap=2.0,
                        )
                        if self.cfg.output_format == "webp":
                            img.save(
                                tmp_file,
                                format="WEBP",
                                quality=self.cfg.jpeg_quality,
                                method=2,
                            )
                        else:
                            img.save(
                                tmp_file,
                                format="JPEG",
                                quality=self.cfg.jpeg_quality,
                            )
                    os.replace(tmp_file, cache_file)
                    with self._lock:
                        self._cached_ids.add(asset["id"])
                    elapsed = time.monotonic() - t0
                    log.info(
                        "Cached %s (%s) in %.2fs",
                        asset["rel_path"],
                        "on-demand" if urgent else "prewarm",
                        elapsed,
                    )
                    return cache_file, mime
                except Exception as exc:
                    log.warning("Failed to generate thumbnail for %s: %s", src_path, exc)
                    with contextlib.suppress(OSError):
                        tmp_file.unlink(missing_ok=True)
                    return None
        finally:
            if urgent:
                with self._urgent_cond:
                    self._urgent_count -= 1
                    if self._urgent_count <= 0:
                        self._urgent_cond.notify_all()

    def get_thumbnail(self, asset_id: str) -> tuple[bytes, str] | None:
        asset = self.get_asset(asset_id)
        if asset is None:
            return None
        src_path: Path = asset["path"]
        if not src_path.is_file():
            return None

        if Image is None or ImageOps is None:
            try:
                return src_path.read_bytes(), asset["mime_type"]
            except OSError as exc:
                log.warning("Could not read image %s: %s", src_path, exc)
                return None

        cached = self._ensure_cached(asset, urgent=True)
        if cached is None:
            return None
        cache_file, mime = cached
        try:
            return cache_file.read_bytes(), mime
        except OSError as exc:
            log.warning("Could not read cached thumbnail %s: %s", cache_file, exc)
            return None

    def _prewarm_loop(self) -> None:
        self._stop_event.wait(1.0)
        with self._lock:
            initial_missing = [aid for aid in self._assets if aid not in self._cached_ids]
        if initial_missing:
            self.enqueue_prewarm(initial_missing, front=False)

        while not self._stop_event.is_set():
            next_id: str | None = None
            with self._lock:
                if self._prewarm_queue:
                    next_id = self._prewarm_queue.popleft()

            if next_id is None:
                if self.cfg.prewarm_interval_sec <= 0:
                    self._prewarm_event.wait()
                    self._prewarm_event.clear()
                    continue
                self._prewarm_event.wait(timeout=self.cfg.prewarm_interval_sec)
                self._prewarm_event.clear()
                if self._stop_event.is_set():
                    break
                with self._lock:
                    has_queued = bool(self._prewarm_queue)
                if not has_queued:
                    assets = self.scan(force=True)
                    missing = [
                        aid for aid, item in assets.items() if not self._cache_path(item).is_file()
                    ]
                    if missing:
                        self.enqueue_prewarm(missing, front=False)
                continue

            # Yield to live thumbnail requests before starting a background encode
            with self._urgent_cond:
                while self._urgent_count > 0 and not self._stop_event.is_set():
                    self._urgent_cond.wait(timeout=1.0)
            if self._stop_event.is_set():
                break

            with self._lock:
                asset = self._assets.get(next_id)
            if asset is not None and not self._cache_path(asset).is_file():
                self._ensure_cached(asset, urgent=False)
                self._stop_event.wait(0.25)

    def _prune_disk_cache(self, valid_ids: set[str]) -> None:
        if not self.cfg.cache_dir.is_dir():
            return
        removed = 0
        for entry in self.cfg.cache_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.name.startswith(".tmp_"):
                with contextlib.suppress(OSError):
                    if time.time() - entry.stat().st_mtime > 300:
                        entry.unlink()
                continue
            prefix = entry.name.split("_", 1)[0].lower()
            if prefix not in valid_ids:
                with contextlib.suppress(OSError):
                    entry.unlink()
                    removed += 1
        if removed:
            log.info("Pruned %d orphaned thumbnails from %s", removed, self.cfg.cache_dir)


def make_handler(cfg: Config, library: PhotoLibrary) -> type[BaseHTTPRequestHandler]:
    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            log.info("%s - %s", self.client_address[0], format % args)

        def _client_allowed(self) -> bool:
            if not cfg.allowed_subnets:
                return True
            try:
                ip = ipaddress.ip_address(self.client_address[0])
                if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                    ip = ip.ipv4_mapped
            except ValueError:
                return False
            return any(ip in net for net in cfg.allowed_subnets)

        def _check_api_key(self) -> bool:
            provided = (self.headers.get("x-api-key") or "").strip()
            if not cfg.api_key or not provided:
                return False
            return hmac.compare_digest(provided, cfg.api_key)

        def _require_api_key(self) -> bool:
            if not self._check_api_key():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid API key"})
                return False
            return True

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.close_connection = True
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                log.debug("Client disconnected before JSON response completed.")

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            data: bytes,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.close_connection = True
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for key, value in extra_headers.items():
                        self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                log.debug("Client disconnected before image response completed.")

        def do_GET(self) -> None:
            if not self._client_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                return

            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path == "/health":
                self._send_json(HTTPStatus.OK, library.health_snapshot())
                return

            if path in ("/api/server/ping", "/api/server/ping/"):
                self._send_json(HTTPStatus.OK, {"res": "pong"})
                return

            if path in ("/api/albums", "/api/albums/"):
                if not self._require_api_key():
                    return
                name_filter = query["name"][0] if "name" in query and query["name"] else None
                self._send_json(HTTPStatus.OK, library.list_albums(name_filter=name_filter))
                return

            m_album = ALBUM_PATH_RE.match(path)
            if m_album:
                if not self._require_api_key():
                    return
                album_id = m_album.group(1)
                if not UUID_RE.match(album_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid album ID"})
                    return
                raw_wo = (query.get("withoutAssets", [""])[0] or "").strip().lower()
                without_assets = raw_wo in {"1", "true", "yes"}
                album = library.get_album(album_id, without_assets=without_assets)
                if album is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Album not found"})
                    return
                self._send_json(HTTPStatus.OK, album)
                return

            m_thumb = THUMB_PATH_RE.match(path)
            if m_thumb:
                if not self._require_api_key():
                    return
                asset_id = m_thumb.group(1)
                if not UUID_RE.match(asset_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid asset ID"})
                    return
                thumb = library.get_thumbnail(asset_id)
                if thumb is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found"})
                    return
                data, mime = thumb
                self._send_bytes(HTTPStatus.OK, mime, data)
                return

            m_orig = ORIGINAL_PATH_RE.match(path)
            if m_orig:
                if not self._require_api_key():
                    return
                asset_id = m_orig.group(1)
                if not UUID_RE.match(asset_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid asset ID"})
                    return
                original = library.get_original(asset_id)
                if original is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found"})
                    return
                data, mime, safe_name = original
                self._send_bytes(
                    HTTPStatus.OK,
                    mime,
                    data,
                    extra_headers={"Content-Disposition": build_content_disposition(safe_name)},
                )
                return

            m_asset = ASSET_PATH_RE.match(path)
            if m_asset:
                if not self._require_api_key():
                    return
                asset_id = m_asset.group(1)
                if not UUID_RE.match(asset_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid asset ID"})
                    return
                meta = library.get_asset_metadata(asset_id)
                if meta is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found"})
                    return
                self._send_json(HTTPStatus.OK, meta)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._client_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                return

            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path not in ("/api/search/random", "/api/search/random/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return

            if not self._require_api_key():
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length < 0:
                length = 0
            if length > 65536:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Payload too large"})
                return

            body_raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(body_raw.decode("utf-8")) if body_raw.strip() else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                return

            if not isinstance(payload, dict):
                payload = {}

            req_type = payload.get("type")
            if req_type is not None and str(req_type).upper() != "IMAGE":
                self._send_json(HTTPStatus.OK, [])
                return

            raw_size = payload.get("size")
            if raw_size is None:
                raw_size = payload.get("count")
            if raw_size is None or isinstance(raw_size, bool):
                size = 30
            else:
                try:
                    size = int(raw_size)
                except (TypeError, ValueError):
                    size = 30
            size = max(1, min(200, size))

            album_ids = payload.get("albumIds")
            if not isinstance(album_ids, list):
                album_ids = None

            items = library.random_assets(size=size, album_ids=album_ids)
            self._send_json(HTTPStatus.OK, items)

    return BridgeHandler


def _print_albums(library: PhotoLibrary, *, as_json: bool) -> int:
    albums = library.list_albums(force=True)
    if as_json:
        print(json.dumps(albums, indent=2, ensure_ascii=False))
        return 0
    if not albums:
        print(f"No subfolder albums found in {library.cfg.photo_dir}")
        return 0
    print(f"{'UUID':<38} {'COUNT':>5}  ALBUM")
    print("-" * 70)
    for album in albums:
        print(f"{album['id']:<38} {album['assetCount']:>5}  {album['albumName']}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="mini-immich-bridge",
        description="Lightweight read-only Immich-compatible API bridge for local photo folders.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print version and exit.",
    )
    parser.add_argument(
        "--list-albums",
        action="store_true",
        help="Scan PHOTO_DIR, print subfolder album UUIDs (no API_KEY required), and exit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output --list-albums as JSON.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.version:
        print(f"mini-immich-bridge {__version__}")
        return 0

    cfg = Config()
    library = PhotoLibrary(cfg)

    if args.list_albums:
        return _print_albums(library, as_json=args.json)

    if not cfg.api_key:
        log.error("API_KEY environment variable is required and must not be empty.")
        return 1
    if Image is None:
        log.warning("Pillow (PIL) is not installed; serving original images without EXIF/resizing.")

    initial = library.scan(force=True)
    library.start_prewarmer()
    log.info(
        "Starting mini-immich-bridge v%s on %s:%d "
        "(photo_dir=%s, photos=%d, cached=%d, max_dim=%d, format=%s)",
        __version__,
        cfg.bind_host,
        cfg.port,
        cfg.photo_dir,
        len(initial),
        library.cached_count(initial),
        cfg.max_dimension,
        cfg.output_format,
    )

    server = ThreadingHTTPServer((cfg.bind_host, cfg.port), make_handler(cfg, library))
    server.daemon_threads = True

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        log.info("Received SIGTERM; shutting down mini-immich-bridge.")
        threading.Thread(target=server.shutdown, daemon=True).start()

    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down mini-immich-bridge.")
    finally:
        library.stop_prewarmer()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
