#!/usr/bin/env python3
"""Unit and integration tests for mini-immich-bridge."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import immich_bridge  # noqa: E402

HAS_PILLOW = immich_bridge.Image is not None

# Valid 1x1 JPEG for stdlib-only tests when Pillow is not installed
TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP///////////////////////////////////////"
    "///////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAA"
    "AAAAAAAAAAAAAAAAAP/aAAgBAQABPxA="
)
# Valid 1x1 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmM"
    "IQAAAABJRU5ErkJggg=="
)


def _create_sample_library(photo_dir: Path, escape_target: Path | None = None) -> dict[str, Path]:
    """Populate photo_dir with nested albums, root image, and ignored files."""
    paths: dict[str, Path] = {}
    vacation = photo_dir / "Vacation"
    family = photo_dir / "Family" / "2025"
    hidden_dir = photo_dir / ".secret"
    vacation.mkdir(parents=True)
    family.mkdir(parents=True)
    hidden_dir.mkdir(parents=True)

    beach = vacation / "beach.jpg"
    root_png = photo_dir / "root.png"
    dinner = family / "dinner.webp"

    if HAS_PILLOW:
        assert immich_bridge.Image is not None
        # Landscape 400x200 with EXIF Orientation=6 (rotated 90 CW -> portrait 200x400)
        img = immich_bridge.Image.new("RGB", (400, 200), (20, 120, 200))
        exif = img.getexif()
        exif[274] = 6  # Orientation: Rotate 90 CW
        exif[306] = "2025:07:15 14:30:00"  # DateTime
        exif[36867] = "2025:07:15 14:30:00"  # DateTimeOriginal
        img.save(beach, format="JPEG", exif=exif.tobytes())

        rgba = immich_bridge.Image.new("RGBA", (120, 80), (255, 0, 0, 128))
        rgba.save(root_png, format="PNG")

        wp = immich_bridge.Image.new("RGB", (100, 100), (10, 180, 50))
        wp.save(dinner, format="WEBP")
    else:
        beach.write_bytes(TINY_JPEG)
        root_png.write_bytes(TINY_PNG)
        dinner.write_bytes(
            b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x30\x01\x00\x9d\x01\x2a\x01\x00\x01\x00"
        )

    paths["beach"] = beach
    paths["root"] = root_png
    paths["dinner"] = dinner

    # Ignored files
    (photo_dir / ".hidden.jpg").write_bytes(TINY_JPEG)
    (hidden_dir / "ignored.jpg").write_bytes(TINY_JPEG)
    (photo_dir / "empty.jpg").write_bytes(b"")
    (photo_dir / "notes.txt").write_text("not an image", encoding="utf-8")

    if escape_target is not None:
        escape_target.write_bytes(TINY_JPEG)
        link = photo_dir / "escape.jpg"
        with contextlib.suppress(OSError):
            link.symlink_to(escape_target)

    return paths


class TestHelpers(unittest.TestCase):
    def test_sanitize_header_filename(self) -> None:
        self.assertEqual(immich_bridge.sanitize_header_filename('a"b\\c\r\n;d.jpg'), "c___d.jpg")
        self.assertEqual(immich_bridge.sanitize_header_filename('a"b\r\n;d.jpg'), "a_b___d.jpg")
        self.assertEqual(immich_bridge.sanitize_header_filename("../../evil.png"), "evil.png")
        self.assertEqual(immich_bridge.sanitize_header_filename('""'), "__")

    def test_build_content_disposition(self) -> None:
        self.assertEqual(
            immich_bridge.build_content_disposition("beach.jpg"),
            'inline; filename="beach.jpg"',
        )
        hdr = immich_bridge.build_content_disposition("München_🏖️.jpg")
        self.assertIn('filename="M_nchen___.jpg"', hdr)
        self.assertIn("filename*=UTF-8''M%C3%BCnchen_%F0%9F%8F%96%EF%B8%8F.jpg", hdr)
        hdr.encode("latin-1")

        emoji_hdr = immich_bridge.build_content_disposition("🏖️.jpg")
        self.assertIn('filename="image.jpg"', emoji_hdr)
        emoji_hdr.encode("latin-1")

    def test_parse_exif_datetime(self) -> None:
        self.assertEqual(
            immich_bridge.parse_exif_datetime("2025:07:15 14:30:00"),
            "2025-07-15T14:30:00",
        )
        self.assertIsNone(immich_bridge.parse_exif_datetime("1900:01:01 00:00:00"))
        self.assertIsNone(immich_bridge.parse_exif_datetime("not-a-date"))

    def test_defaults_are_neutral(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = immich_bridge.Config()
            self.assertEqual(cfg.photo_dir, Path("/photos"))
            self.assertEqual(cfg.cache_dir, Path("/cache"))
            self.assertEqual(cfg.prewarm_interval_sec, 0)
            self.assertFalse(cfg.caption_date_fallback_mtime)


class TestBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.photo_dir = self.root / "photos"
        self.cache_dir = self.root / "cache"
        self.outside_file = self.root / "outside.jpg"
        self.photo_dir.mkdir()
        self.cache_dir.mkdir()
        self.files = _create_sample_library(self.photo_dir, escape_target=self.outside_file)

        self.cfg = immich_bridge.Config()
        self.cfg.api_key = "test-secret-key"
        self.cfg.photo_dir = self.photo_dir
        self.cfg.cache_dir = self.cache_dir
        self.cfg.max_dimension = 160
        self.cfg.jpeg_quality = 80
        self.cfg.output_format = "jpeg"
        self.cfg.caption_show_date = True
        self.cfg.caption_date_fallback_mtime = False
        self.cfg.caption_show_folder = True
        self.cfg.caption_folder_mode = "leaf"
        self.cfg.allowed_subnets = immich_bridge.parse_subnets("127.0.0.0/8,::1/128")
        self.cfg.scan_min_interval_sec = 0
        self.cfg.cache_prune_interval_sec = 0

        self.library = immich_bridge.PhotoLibrary(self.cfg)
        self.library.scan(force=True)
        handler = immich_bridge.make_handler(self.cfg, self.library)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.library.stop_prewarmer()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _req(
        self,
        path: str,
        *,
        method: str = "GET",
        api_key: str | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers: dict[str, str] = {}
        if api_key is not None:
            headers["x-api-key"] = api_key
        data: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(json_body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()

    def test_health_and_ping_public(self) -> None:
        status, _, body = self._req("/health")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["version"], immich_bridge.__version__)
        self.assertEqual(data["photoCount"], 3)
        self.assertEqual(data["albumCount"], 2)
        self.assertTrue(data["photoDirMounted"])
        self.assertEqual(data["prewarmMode"], "event-driven")

        status, _, body = self._req("/api/server/ping")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"res": "pong"})

    def test_subnet_block_returns_403(self) -> None:
        self.cfg.allowed_subnets = immich_bridge.parse_subnets("10.0.0.0/8")
        status, _, _ = self._req("/health")
        self.assertEqual(status, 403)
        status, _, _ = self._req("/api/server/ping")
        self.assertEqual(status, 403)

    def test_api_key_enforced(self) -> None:
        albums = self.library.list_albums()
        album_id = albums[0]["id"]
        asset_id = next(iter(self.library.scan().keys()))
        protected = [
            ("GET", "/api/albums", None),
            ("GET", f"/api/albums/{album_id}", None),
            ("GET", f"/api/assets/{asset_id}", None),
            ("GET", f"/api/assets/{asset_id}/thumbnail", None),
            ("GET", f"/api/assets/{asset_id}/original", None),
            ("POST", "/api/search/random", {"size": 5}),
        ]
        for method, path, payload in protected:
            with self.subTest(method=method, path=path):
                status, _, _ = self._req(path, method=method, api_key=None, json_body=payload)
                self.assertEqual(status, 401)
                status, _, _ = self._req(
                    path, method=method, api_key="wrong-key", json_body=payload
                )
                self.assertEqual(status, 401)

    def test_albums_and_album_detail(self) -> None:
        status, _, body = self._req("/api/albums", api_key="test-secret-key")
        self.assertEqual(status, 200)
        albums = json.loads(body)
        self.assertEqual([a["albumName"] for a in albums], ["Family/2025", "Vacation"])
        vac = next(a for a in albums if a["albumName"] == "Vacation")
        self.assertEqual(vac["assetCount"], 1)
        self.assertIsNotNone(vac["albumThumbnailAssetId"])
        self.assertTrue(vac["createdAt"].endswith("Z"))
        self.assertTrue(vac["updatedAt"].endswith("Z"))

        # Exact name filter
        status, _, body = self._req("/api/albums?name=Vacation", api_key="test-secret-key")
        self.assertEqual(status, 200)
        filtered = json.loads(body)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["id"], vac["id"])

        # Album detail with assets
        status, _, body = self._req(f"/api/albums/{vac['id']}", api_key="test-secret-key")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertEqual(len(detail["assets"]), 1)
        self.assertEqual(detail["assets"][0]["originalFileName"], "beach.jpg")
        self.assertIsNone(detail["assets"][0]["fileCreatedAt"])

        # Album detail withoutAssets=true
        status, _, body = self._req(
            f"/api/albums/{vac['id']}?withoutAssets=true",
            api_key="test-secret-key",
        )
        self.assertEqual(status, 200)
        self.assertNotIn("assets", json.loads(body))

        # Invalid & unknown UUIDs
        status, _, _ = self._req("/api/albums/not-a-uuid", api_key="test-secret-key")
        self.assertEqual(status, 400)
        status, _, _ = self._req(
            "/api/albums/00000000-0000-4000-8000-000000000000",
            api_key="test-secret-key",
        )
        self.assertEqual(status, 404)

    def test_search_random_options(self) -> None:
        # Non-IMAGE returns []
        status, _, body = self._req(
            "/api/search/random",
            method="POST",
            api_key="test-secret-key",
            json_body={"type": "VIDEO", "size": 5},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), [])

        # count alias
        status, _, body = self._req(
            "/api/search/random",
            method="POST",
            api_key="test-secret-key",
            json_body={"count": 2},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)), 2)

        # albumIds filter + leaf folder caption
        albums = self.library.list_albums()
        fam = next(a for a in albums if a["albumName"] == "Family/2025")
        status, _, body = self._req(
            "/api/search/random",
            method="POST",
            api_key="test-secret-key",
            json_body={"size": 10, "albumIds": [fam["id"]]},
        )
        self.assertEqual(status, 200)
        items = json.loads(body)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["originalFileName"], "dinner.webp")
        self.assertEqual(items[0]["exifInfo"]["city"], "2025")
        self.assertIsNone(items[0]["fileCreatedAt"])

        # full folder mode
        self.cfg.caption_folder_mode = "full"
        self.library.scan(force=True)
        status, _, body = self._req(
            "/api/search/random",
            method="POST",
            api_key="test-secret-key",
            json_body={"size": 10, "albumIds": [fam["id"]]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)[0]["exifInfo"]["city"], "Family / 2025")

    def test_asset_metadata_and_original(self) -> None:
        vac = next(a for a in self.library.list_albums() if a["albumName"] == "Vacation")
        asset_id = vac["albumThumbnailAssetId"]

        status, _, body = self._req(f"/api/assets/{asset_id}", api_key="test-secret-key")
        self.assertEqual(status, 200)
        meta = json.loads(body)
        self.assertEqual(meta["id"], asset_id)
        self.assertEqual(meta["originalFileName"], "beach.jpg")
        self.assertEqual(meta["originalMimeType"], "image/jpeg")
        self.assertIsNone(meta["fileCreatedAt"])
        if HAS_PILLOW:
            self.assertEqual(meta["localDateTime"], "2025-07-15T14:30:00")
        else:
            self.assertIsNone(meta["localDateTime"])

        status, headers, raw = self._req(
            f"/api/assets/{asset_id}/original", api_key="test-secret-key"
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "image/jpeg")
        self.assertEqual(headers.get("content-disposition"), 'inline; filename="beach.jpg"')
        self.assertEqual(raw, self.files["beach"].read_bytes())

        # Invalid & missing UUIDs
        for suffix in ("", "/original", "/thumbnail"):
            status, _, _ = self._req(f"/api/assets/bad-id{suffix}", api_key="test-secret-key")
            self.assertEqual(status, 400)
            status, _, _ = self._req(
                f"/api/assets/00000000-0000-4000-8000-000000000000{suffix}",
                api_key="test-secret-key",
            )
            self.assertEqual(status, 404)

    def test_thumbnail_and_cache_pruning(self) -> None:
        vac = next(a for a in self.library.list_albums() if a["albumName"] == "Vacation")
        asset_id = vac["albumThumbnailAssetId"]

        status, headers, thumb_bytes = self._req(
            f"/api/assets/{asset_id}/thumbnail?size=preview",
            api_key="test-secret-key",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "image/jpeg")
        self.assertTrue(len(thumb_bytes) > 0)

        if HAS_PILLOW:
            assert immich_bridge.Image is not None
            with immich_bridge.Image.open(io.BytesIO(thumb_bytes)) as img:
                # Resized to max_dimension=160 and rotated from 400x200 to portrait (80x160)
                self.assertEqual(max(img.size), 160)
                self.assertGreater(img.height, img.width)
            cached_files = list(self.cache_dir.glob(f"{asset_id}_*.jpg"))
            self.assertEqual(len(cached_files), 1)

            # Orphan cache file gets pruned on scan
            orphan = self.cache_dir / "11111111-1111-4111-8111-111111111111_1_1_160_80.jpg"
            orphan.write_bytes(b"stale")
            self.library.scan(force=True)
            self.assertFalse(orphan.exists())
            self.assertTrue(cached_files[0].exists())

            # Transparent RGBA PNG composites cleanly to JPEG
            root_id = next(
                aid for aid, item in self.library.scan().items() if item["filename"] == "root.png"
            )
            status, headers, png_thumb = self._req(
                f"/api/assets/{root_id}/thumbnail",
                api_key="test-secret-key",
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("content-type"), "image/jpeg")
            with immich_bridge.Image.open(io.BytesIO(png_thumb)) as pimg:
                self.assertEqual(pimg.mode, "RGB")

    def test_mtime_fallback_setting(self) -> None:
        root_id = next(
            aid for aid, item in self.library.scan().items() if item["filename"] == "root.png"
        )
        # Fallback off -> no EXIF date => None
        meta_off = self.library.get_asset_metadata(root_id)
        assert meta_off is not None
        self.assertIsNone(meta_off["localDateTime"])
        self.assertIsNone(meta_off["fileCreatedAt"])

        # Fallback on -> populated localDateTime, fileCreatedAt still None
        self.cfg.caption_date_fallback_mtime = True
        meta_on = self.library.get_asset_metadata(root_id)
        assert meta_on is not None
        self.assertIsNotNone(meta_on["localDateTime"])
        self.assertIsNone(meta_on["fileCreatedAt"])

    def test_stdlib_fallback_when_pillow_missing(self) -> None:
        vac = next(a for a in self.library.list_albums() if a["albumName"] == "Vacation")
        asset_id = vac["albumThumbnailAssetId"]
        with (
            mock.patch.object(immich_bridge, "Image", None),
            mock.patch.object(immich_bridge, "ImageOps", None),
        ):
            status, headers, raw = self._req(
                f"/api/assets/{asset_id}/thumbnail",
                api_key="test-secret-key",
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("content-type"), "image/jpeg")
            self.assertEqual(raw, self.files["beach"].read_bytes())

            with mock.patch.object(Path, "read_bytes", side_effect=OSError("disk error")):
                self.assertIsNone(self.library.get_thumbnail(asset_id))

    def test_original_unicode_filename_header(self) -> None:
        uni_dir = self.photo_dir / "Trips"
        uni_dir.mkdir(exist_ok=True)
        uni_file = uni_dir / "München_🏖️.jpg"
        uni_file.write_bytes(TINY_JPEG)
        self.library.scan(force=True)
        asset_id = next(
            aid for aid, item in self.library.scan().items() if item["filename"] == uni_file.name
        )
        status, headers, raw = self._req(
            f"/api/assets/{asset_id}/original",
            api_key="test-secret-key",
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, TINY_JPEG)
        disp = headers.get("content-disposition") or ""
        self.assertIn("filename*=UTF-8''", disp)
        self.assertIn('filename="M_nchen___.jpg"', disp)

    def test_cli_version_and_list_albums(self) -> None:
        script = str(Path(__file__).resolve().parent.parent / "immich_bridge.py")
        env = dict(os.environ)
        env["PHOTO_DIR"] = str(self.photo_dir)
        env.pop("API_KEY", None)

        res_ver = subprocess.run(
            [sys.executable, script, "--version"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn(immich_bridge.__version__, res_ver.stdout)

        res_tbl = subprocess.run(
            [sys.executable, script, "--list-albums"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Vacation", res_tbl.stdout)
        self.assertIn("Family/2025", res_tbl.stdout)

        res_json = subprocess.run(
            [sys.executable, script, "--list-albums", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(res_json.stdout)
        self.assertEqual([a["albumName"] for a in parsed], ["Family/2025", "Vacation"])


if __name__ == "__main__":
    unittest.main()
