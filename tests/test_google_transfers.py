"""Unit tests for the optimized Google Drive and Google Photos transfer paths."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor"))

import requests  # noqa: E402
from requests.cookies import RequestsCookieJar, create_cookie, get_cookie_header  # noqa: E402

from kira import archives, google_auth, http_pool  # noqa: E402
from kira import drive as drive_mod  # noqa: E402
from kira import gphotos as gphotos_mod  # noqa: E402
from kira.drive import DriveBackup  # noqa: E402
from kira.errors import KiraError  # noqa: E402
from kira.google_auth import DRIVE_SCOPE, PHOTOS_APPEND_SCOPE, GoogleAuth, protect_json  # noqa: E402
from kira.google_photos_web import GooglePhotosWebService  # noqa: E402
from kira.gphotos import PhotosSync  # noqa: E402
from kira.gpindex import dedup_key_of  # noqa: E402
from kira.library import Library  # noqa: E402
from kira.tasks import Task  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.content = body
        self.headers = {"Content-Length": str(len(body)), **(headers or {})}

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


class GoogleTransferOptimizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="kira-xfer-test-")
        self.root = Path(self.tmp.name)
        self.data_root = self.root / "data"
        self.lib_root = self.root / "library"
        self.data_root.mkdir()
        self.lib_root.mkdir()
        self.lib = Library(self.data_root, self.lib_root)
        self.auth = GoogleAuth(self.data_root, self.root)
        protect_json(
            self.auth.token_path,
            {
                "access_token": "tok-123",
                "refresh_token": "ref-123",
                "scope": f"{DRIVE_SCOPE} {PHOTOS_APPEND_SCOPE}",
                "expires_at": time.time() + 3600,
            },
        )

    def tearDown(self) -> None:
        self.lib.state.close()
        self.tmp.cleanup()

    def test_access_token_caches_in_memory_without_repeated_decrypt(self) -> None:
        with patch("kira.google_auth.unprotect_json", wraps=google_auth.unprotect_json) as spy:
            self.assertEqual(self.auth.access_token(DRIVE_SCOPE), "tok-123")
            self.assertEqual(self.auth.access_token(DRIVE_SCOPE), "tok-123")
            self.assertEqual(self.auth.access_token(PHOTOS_APPEND_SCOPE), "tok-123")
            self.assertEqual(spy.call_count, 1)

    def test_drive_multipart_upload_verifies_inline_checksum_and_detects_local_change(self) -> None:
        drive = DriveBackup(self.lib, self.auth)
        payload = b"hello drive multipart bytes" * 100
        digest = hashlib.sha256(payload).hexdigest()
        sample = self.root / "photo.jpg"
        sample.write_bytes(payload)

        seen_urls: list[str] = []

        def fake_send_bytes(url, data, headers, method="POST", timeout=300):
            seen_urls.append(url)
            self.assertEqual(method, "POST")
            self.assertIn("uploadType=multipart", url)
            self.assertIn("sha256Checksum", url)
            self.assertIn(payload, data)
            body = json.dumps({"id": "drv-1", "sha256Checksum": digest, "size": str(len(payload))}).encode()
            return 200, {}, body

        with (
            patch.object(drive_mod, "send_bytes", fake_send_bytes),
            patch.object(drive_mod, "request_json", side_effect=AssertionError("should not GET checksum")),
        ):
            file_id = drive._upload(sample, "photo.jpg", "parent-1", digest)
        self.assertEqual(file_id, "drv-1")
        self.assertEqual(len(seen_urls), 1)

        # If the local file changed before upload, single-read check raises CONFLICT without uploading.
        sample.write_bytes(payload + b"modified")
        with patch.object(drive_mod, "send_bytes", side_effect=AssertionError("must not upload changed bytes")):
            with self.assertRaises(KiraError):
                drive._upload(sample, "photo.jpg", "parent-1", digest)

    def test_shoot_zip_only_selects_still_finals_and_their_originals(self) -> None:
        shoot = self.lib.create_shoot("Selection", "2026")

        def add(pid, names, pin=None):
            records = []
            for i, (role, name) in enumerate(names):
                data = name.encode()
                (shoot["path"] / name).write_bytes(data)
                records.append(
                    dict(name=name, role=role, size=len(data), sha256=hashlib.sha256(data).hexdigest(), edit=i)
                )
            shoot["photos"][pid] = {"id": pid, "files": records, "final": pin}

        add("raw", [("original", "x.arw"), ("edit", "x1.jpg"), ("edit", "x2.jpg")])
        add("pair", [("original", "b.ARW"), ("original", "b.JPG"), ("edit", "b1.jpg")])
        add("pinned", [("original", "k.ARW"), ("original", "k.JPG")], "k.JPG")
        add("unedited", [("original", "u.ARW"), ("original", "u.JPG")])
        add("rawpin", [("original", "r.ARW"), ("original", "r.JPG")], "r.ARW")
        add("phone", [("original", "p.JPEG"), ("live", "p.mov"), ("copy", "p2.jpg"), ("edit", "p1.png")])
        add("unpaired", [("edit", "single.jpg")])
        add("video", [("original", "v.mp4"), ("edit", "v1.mp4")])
        add("missing", [("original", "m.jpg"), ("edit", "m1.jpg")], "m1.jpg")
        shoot["photos"]["missing"]["files"][-1]["missing"] = True
        finals = ["Finals/b1.jpg", "Finals/k.JPG", "Finals/p1.png", "Finals/single.jpg", "Finals/x2.jpg"]
        jpegs = ["Unedited/b.JPG", "Unedited/p.JPEG"]
        raws = ["Unedited/b.ARW", "Unedited/k.ARW", "Unedited/x.arw"]
        # Drive gets RAW and JPEG, or whichever a photo has. A card has its own RAW files.
        [plan] = DriveBackup(self.lib, self.auth)._plan()
        self.assertEqual([m.name for m in plan.members], sorted(finals + jpegs + raws))
        [plan] = archives.plan(self.lib)
        self.assertEqual([m.name for m in plan.members], finals + jpegs)
        (shoot["path"] / "p.JPEG").write_bytes(b"changed")
        with self.assertRaises(KiraError):
            plan.write(self.root / "invalid.zip")

    def test_drive_zip_patch_reuses_file_and_invalidates_a_deleted_backup(self) -> None:
        drive = DriveBackup(self.lib, self.auth)
        shoot = self.lib.create_shoot("Changed", "2026")
        path = shoot["path"] / "original.jpg"
        path.write_bytes(b"jpeg")
        record = dict(name=path.name, role="original", sha256=hashlib.sha256(b"jpeg").hexdigest(), size=4)
        shoot["photos"]["p"] = {"id": "p", "files": [record], "final": path.name}
        [archive] = archives.plan(self.lib)
        drive._save_archive(archive, "existing", "previous-checksum")
        shoot["photos"]["p"]["files"].append(
            dict(name="edit.jpg", role="edit", sha256=hashlib.sha256(b"edited").hexdigest(), size=6, edit=1)
        )
        (shoot["path"] / "edit.jpg").write_bytes(b"edited")
        shoot["photos"]["p"]["final"] = None
        calls = []

        def send(url, data, headers, method="POST", timeout=300):
            calls.append(method)
            if method == "PATCH":
                self.assertTrue(url.startswith(drive_mod.DRIVE_UPLOAD + "/existing?"))
                self.assertNotIn("parents", json.loads(data))
                return 200, {"location": "session"}, b""
            self.assertEqual(url, "session")
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                self.assertEqual(z.read("Finals/edit.jpg"), b"edited")
            return 200, {}, json.dumps({"id": "existing", "sha256Checksum": hashlib.sha256(data).hexdigest()}).encode()

        with (
            patch.object(drive, "_folder", return_value="year"),
            patch.object(drive_mod, "request_json", return_value={"sha256Checksum": "previous-checksum"}),
            patch.object(drive_mod, "send_bytes", side_effect=send),
        ):
            self.assertEqual(drive.backup()["updated"], 1)
        self.assertEqual(calls, ["PATCH", "PUT"])

        # Stopping ends an upload between two chunks and says meanwhile how far it is.
        (shoot["path"] / "edit.jpg").write_bytes(b"edited")
        big = self.root / "big.zip"
        big.write_bytes(b"x" * 3_000_000)
        task, sent = Task("drive-backup", "Back up"), []

        def chunk(url, data, headers, method="POST", timeout=300):
            if method == "PATCH":
                return 200, {"location": "session"}, b""
            sent.append(task.current)
            if len(sent) == 2:
                task.cancelled.set()
            return 308, {}, b""

        with (
            patch.object(drive, "_folder", return_value="year"),
            patch.object(drive, "_token", return_value="token"),
            patch.object(drive_mod, "RESUMABLE_CHUNK_SIZE", 1_000_000),
            patch.object(drive_mod, "send_bytes", side_effect=chunk),
            self.assertRaises(InterruptedError),
        ):
            previous = drive._stored()[shoot["id"]]
            drive._upload_resumable(big, 3_000_000, "big.zip", "year", "digest", previous, task)
        self.assertEqual(sent, ["big.zip: 0 of 3 MB", "big.zip: 1 of 3 MB"])
        self.assertEqual(drive.status()["pending"], 0)
        with patch.object(drive_mod, "request_json", return_value={"trashed": True}):
            self.assertFalse(drive._check_remote(drive._stored()[shoot["id"]]))
        self.assertEqual(drive.status()["pending"], 1)
        self.assertEqual(self.lib.state.execute("SELECT * FROM drive_sources"), [])

    def test_photos_upload_finals_batches_50_items_per_batch_create(self) -> None:
        shoot = self.lib.create_shoot("BatchTest", "2026")
        shoot_dir = shoot["path"]
        # Create 55 tracked final files so batchCreate should run twice: 50 + 5.
        with self.lib.lock:
            for i in range(55):
                name = f"P_{i:03d}.JPG"
                data = f"jpeg-body-{i}".encode()
                p = shoot_dir / name
                p.write_bytes(data)
                sha = hashlib.sha256(data).hexdigest()
                pid = f"ph-{i:03d}"
                shoot["photos"][pid] = {
                    "id": pid,
                    "stem": f"P_{i:03d}",
                    "kind": "photo",
                    "origin": "camera",
                    "capture": {},
                    "rejected": False,
                    "final": name,
                    "tags": [],
                    "files": [
                        {
                            "name": name,
                            "role": "original",
                            "sha256": sha,
                            "size": len(data),
                            "mtime_ns": p.stat().st_mtime_ns,
                            "added_at": "2026-07-04T00:00:00+00:00",
                            "source": "card",
                            "original_name": name,
                        }
                    ],
                }
            self.lib._save(shoot)

        web = GooglePhotosWebService(self.data_root)
        photos = PhotosSync(self.lib, self.auth, web)
        batch_sizes: list[int] = []
        uploaded_count = 0
        lock = threading.Lock()

        def fake_send_file(url, path, headers, method="POST", offset=0):
            nonlocal uploaded_count
            with lock:
                uploaded_count += 1
                tok = f"tok-{path.name}"
            return 200, {}, tok.encode()

        def fake_request_json(url, method="GET", token=None, payload=None, **_kwargs):
            if url.endswith("/albums"):
                return {"id": "alb-1"}
            if url.endswith("/mediaItems:batchCreate"):
                items = payload["newMediaItems"]
                batch_sizes.append(len(items))
                return {
                    "newMediaItemResults": [
                        {"uploadToken": it["simpleMediaItem"]["uploadToken"], "mediaItem": {"id": f"id-{idx}"}}
                        for idx, it in enumerate(items)
                    ]
                }
            raise AssertionError(f"Unexpected request_json: {url}")

        with (
            patch.object(gphotos_mod, "send_file", fake_send_file),
            patch.object(gphotos_mod, "request_json", fake_request_json),
        ):
            report = photos.upload_finals()

        self.assertEqual(report["uploaded"], 55)
        self.assertEqual(report["failed"], [])
        self.assertEqual(uploaded_count, 55)
        self.assertEqual(sorted(batch_sizes), [5, 50])

    def test_multi_stream_range_download_and_200_fallback(self) -> None:
        raw = os.urandom(128 * 1024)
        expected_sha256 = hashlib.sha256(raw).hexdigest()
        expected_sha1 = hashlib.sha1(raw).digest()
        ranges_seen: list[str] = []

        class RangeSession:
            def __init__(self, support_range: bool) -> None:
                self.support_range = support_range

            def get(self, url, headers=None, stream=True, timeout=60):
                rng = (headers or {}).get("Range")
                if rng and self.support_range:
                    ranges_seen.append(rng)
                    s, e = (int(x) for x in rng.split("=", 1)[1].split("-", 1))
                    return FakeResponse(206, raw[s : e + 1], {"Content-Range": f"bytes {s}-{e}/{len(raw)}"})
                return FakeResponse(200, raw)

        # 1. Parallel 206 ranged download
        dest1 = self.root / "ranged.bin"
        sha256, sha1, size, _ = http_pool.download_file(
            "https://example.test/big.bin",
            dest1,
            expected_size=len(raw),
            range_threshold=32 * 1024,
            range_chunk=32 * 1024,
            streams=4,
            session_getter=lambda: RangeSession(True),
            compute_sha1=True,
        )
        self.assertEqual(len(ranges_seen), 4)
        self.assertEqual(size, len(raw))
        self.assertEqual(sha256, expected_sha256)
        self.assertEqual(sha1, expected_sha1)
        self.assertEqual(dest1.read_bytes(), raw)

        # 2. Automatic fallback when server ignores Range and returns 200
        dest2 = self.root / "fallback.bin"
        sha256_b, sha1_b, size_b, _ = http_pool.download_file(
            "https://example.test/big.bin",
            dest2,
            expected_size=len(raw),
            range_threshold=32 * 1024,
            range_chunk=32 * 1024,
            streams=4,
            session_getter=lambda: RangeSession(False),
            compute_sha1=True,
        )
        self.assertEqual(size_b, len(raw))
        self.assertEqual(sha256_b, expected_sha256)
        self.assertEqual(sha1_b, expected_sha1)
        self.assertEqual(dest2.read_bytes(), raw)

    def test_uploads_of_any_size_state_their_length_once(self) -> None:
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.headers["Transfer-Encoding"], body))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        path = self.root / "final.jpg"
        for size in (0, 5, google_auth.CHUNK_COPY_SIZE + 5):
            content = os.urandom(size)
            path.write_bytes(content)
            status, _, _ = google_auth.send_file(f"http://127.0.0.1:{server.server_port}/", path, {})
            self.assertEqual(status, 200)
            self.assertEqual(received.pop(), (None, content))

    def test_upload_retries_transient_statuses_but_not_client_errors(self) -> None:
        replies = iter([(503, {}, b""), (429, {}, b""), (200, {}, b"ok")])
        with patch("kira.google_auth.time.sleep") as sleep:
            self.assertEqual(google_auth.upload_with_retries(lambda: next(replies))[2], b"ok")
            self.assertEqual(sleep.call_count, 2)
            with self.assertRaises(google_auth.GoogleError) as caught:
                google_auth.upload_with_retries(lambda: (400, {}, b'{"error": {"message": "bad"}}'))
        self.assertEqual((str(caught.exception), caught.exception.status), ("bad", 400))

    def test_download_stops_past_max_size_and_survives_a_span_ignoring_range(self) -> None:
        raw = os.urandom(96 * 1024)

        class PartialRangeSession:
            """Honours Range only for the first span, like a server that changes its mind."""

            def get(self, url, headers=None, stream=True, timeout=60):
                rng = (headers or {}).get("Range")
                if rng and rng.startswith("bytes=0-"):
                    s, e = (int(x) for x in rng.split("=", 1)[1].split("-", 1))
                    return FakeResponse(206, raw[s : e + 1])
                return FakeResponse(200, raw)

        with self.assertRaises(http_pool.SizeExceeded):
            http_pool.download_file(
                "https://example.test/a", self.root / "capped.bin", max_size=1024, session_getter=PartialRangeSession
            )
        target = self.root / "mixed.bin"
        download = http_pool.download_file(
            "https://example.test/a",
            target,
            expected_size=len(raw),
            range_threshold=1,
            range_chunk=32 * 1024,
            streams=3,
            session_getter=PartialRangeSession,
        )
        self.assertEqual((download.size, download.sha256), (len(raw), hashlib.sha256(raw).hexdigest()))
        self.assertEqual(target.read_bytes(), raw)

    def test_photos_bulk_zip_matches_by_sha1_and_falls_back_for_unmatched_items(self) -> None:
        # Build 16 photos (2 with identical filenames!) + 1 simulated Live Photo whose size won't match still-only zip.
        items = []
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for i in range(16):
                data = f"photo-content-{i:02d}".encode() * 20
                sha1_b64 = base64.b64encode(hashlib.sha1(data).digest()).decode("ascii")
                fname = "DUPLICATE.JPG" if i < 2 else f"IMG_{i:02d}.JPG"
                items.append(
                    {
                        "media_key": f"k{i:02d}",
                        "dedup_key": dedup_key_of(sha1_b64),
                        "file_name": fname,
                        "size": len(data),
                        "original_quality": True,
                        "video": False,
                    }
                )
                zf.writestr(f"DUPLICATE ({i}).JPG" if i == 1 else fname, data)
        # Add 1 item whose combined size (Live Photo) is larger than any zip entry -> must fall back.
        items.append(
            {
                "media_key": "live1",
                "dedup_key": "nonmatching",
                "file_name": "LIVE.HEIC",
                "size": 999999,
                "original_quality": True,
                "video": False,
            }
        )
        zbytes = buf.getvalue()

        class FakePayloads:
            @staticmethod
            def GetDownloadToken(keys):
                return SimpleNamespace(kind="token", keys=keys)

            @staticmethod
            def CheckDownloadToken(token):
                return SimpleNamespace(kind="check", token=token)

        class FakeClient:
            def send_api_request(self, payload):
                if payload.kind == "token":
                    return SimpleNamespace(data=["zip-tok"])
                return SimpleNamespace(data=SimpleNamespace(download_url="https://lh3.googleusercontent.com/z.zip"))

        class FakeZipSession:
            def get(self, url, stream=True, timeout=60):
                return FakeResponse(200, zbytes, {"Content-Type": "application/zip"})

        service = GooglePhotosWebService(self.data_root, FakeClient, FakePayloads)
        cancelled = threading.Event()
        with (
            patch.object(service, "_client") as cm,
            patch.object(service, "_media_session", return_value=FakeZipSession()),
        ):
            cm.return_value.__enter__.return_value = (FakeClient(), FakePayloads)
            matched, fallback = service.download_zip_batch(
                items, lambda it: self.root / f"staged-{it['media_key']}.jpg", cancelled
            )

        self.assertEqual(len(matched), 16)
        self.assertEqual([it["media_key"] for it in fallback], ["live1"])
        # Verify both colliding DUPLICATE.JPG items got their exact distinct bytes.
        p0, sha0 = matched["k00"]
        p1, sha1 = matched["k01"]
        self.assertNotEqual(sha0, sha1)
        self.assertEqual(hashlib.sha256(p0.read_bytes()).hexdigest(), sha0)
        self.assertEqual(hashlib.sha256(p1.read_bytes()).hexdigest(), sha1)

    def test_a_renewed_cookie_replaces_the_saved_one_whatever_the_dot(self) -> None:
        def cookie(value: str, domain: str, **extra):
            return create_cookie("OSID", value, domain=domain, **extra)

        host = "photos.fife.usercontent.google.com"
        for saved, renewed in ((f".{host}", host), (host, f".{host}")):
            jar = RequestsCookieJar()
            for item in (cookie("old", saved), cookie("other", "photos.google.com"), cookie("path", saved, path="/u")):
                jar.set_cookie(item)
            session = http_pool.new_session(jar)
            session.cookies.set_cookie(cookie("new", renewed))
            sent = get_cookie_header(session.cookies, requests.Request("GET", f"https://{host}/pw/1").prepare())
            self.assertEqual(sent, "OSID=new")
            self.assertEqual(sorted(item.value for item in session.cookies), ["new", "other", "path"])


if __name__ == "__main__":
    unittest.main()
