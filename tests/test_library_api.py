"""End-to-end checks of the library workflow over a real loopback HTTP server."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import shutil
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import av
from PIL import Image, ImageDraw

from kira import archives
from kira.api import APP_ROOT, KiraHTTPServer, KiraRequestHandler
from kira.app import KiraApp
from kira.errors import KiraError
from kira.google_photos_web import GooglePhotosWebError
from kira.gphotos import google_hash_of
from kira.gpindex import dedup_key_of
from kira.ipad import SHORTCUT_INSTALLER, SHORTCUT_VERSIONS
from kira.library import Library
from kira.main import STATIC_ROOT
from kira.metadata import read_metadata
from kira.statedb import StateDB
from kira.tasks import Task


def make_photo(
    path: Path,
    *,
    taken: str,
    make: str = "SONY",
    model: str = "ILCE-7M4",
    software: str = "",
    seed: int = 0,
    size: tuple[int, int] = (640, 480),
    tint: int = 0,
) -> Path:
    image = Image.new("RGB", size, (40 + seed * 30, 90, 140))
    draw = ImageDraw.Draw(image)
    for index in range(6):
        offset = (seed * 37 + index * 53) % (size[0] - 120)
        draw.rectangle((offset, index * 70, offset + 110, index * 70 + 50), fill=(220, 200 - index * 20, 60))
    if tint:
        image = Image.eval(image, lambda value: min(255, value + tint))
    exif = Image.Exif()
    exif[271] = make
    exif[272] = model
    if software:
        exif[305] = software
    exif.get_ifd(0x8769)[36867] = taken
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "JPEG", quality=92, exif=exif.tobytes())
    return path


class FakeWeb:
    """Stands in for the Google Photos web client: holds a set of exact files."""

    def __init__(self) -> None:
        self.held: dict[str, dict] = {}
        self.states: dict[str, dict] = {}
        self.archived: list[str] = []
        self.trashed: list[str] = []
        self.albums: dict[str, list[str]] = {}

    def hold(self, path: Path, **state: bool) -> str:
        value = google_hash_of(path)
        self.held[value] = {"media_key": f"m-{len(self.held)}", "dedup_key": f"d-{len(self.held)}"}
        self.states[self.held[value]["media_key"]] = state
        return self.held[value]["media_key"]

    def lookup_hashes(self, hashes: list[str]) -> dict[str, dict]:
        return {value: self.held[value] for value in hashes if value in self.held}

    def cleanup_states(self, items: list[dict]) -> dict[str, dict]:
        usual = {"favorite": False, "original_quality": True, "app_upload": False, "shared": False}
        return {
            key: {**usual, **self.states.get(key, {}), "archived": key in self.archived}
            for key in (item["media_key"] for item in items)
            if key not in self.trashed
        }

    def trash(self, items: list[dict]) -> None:
        self.trashed += [item["media_key"] for item in items]

    def archive(self, items: list[dict]) -> list[str]:
        self.archived += [item["media_key"] for item in items]
        return [item["media_key"] for item in items]

    def organize(self, media_keys: list[str], album_title: str) -> None:
        self.albums.setdefault(album_title, []).extend(media_keys)
        self.archived += media_keys

    def status(self) -> dict:
        return {"connected": True}

    def sync_final_album(self, title, desired, previous, *, prune):
        before = set(self.albums.get(title, []))
        managed = set(previous.get("keys", []))
        after = (before - managed if prune else before) | set(desired)
        self.albums[title] = sorted(after)
        keys = set(desired) if prune else managed | set(desired)
        return {"album": title, "keys": sorted(keys), "added": len(after - before), "removed": len(before - after)}

    def close(self) -> None:
        pass


class LibraryWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="kira-test-")).resolve()  # Windows may shorten it
        self.data = self.temp / "data"
        self.library_root = self.temp / "Library"
        self.card = self.temp / "card" / "DCIM"
        self.app = KiraApp(self.data, APP_ROOT)
        self.server = KiraHTTPServer(("127.0.0.1", 0), self.app, STATIC_ROOT)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.token = self.request("GET", "/api/bootstrap")["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for path in self.temp.rglob("*"):
            if path.is_file():
                path.chmod(0o666)
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_invalid_requests_leave_their_cause_in_the_log(self) -> None:
        with self.assertLogs("kira", "WARNING") as logs, self.assertRaises(urllib.error.HTTPError) as invalid:
            self.request("GET", "/api/source/preview?size=big&path=x")
        self.assertEqual(invalid.exception.code, 400)
        self.assertIn("GET /api/source/preview", logs.output[0])
        self.assertIn("invalid literal for int() with base 10: 'big'", logs.output[0])

    def request(self, method: str, path: str, body: object = None, *, raw: bytes | None = None, headers=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if getattr(self, "token", None):
            request.add_header("X-Kira-Token", self.token)
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read()
            if response.headers.get("Content-Type", "").startswith("application/json"):
                return json.loads(payload)
            return payload

    def wait(self, task: dict) -> dict:
        for _ in range(200):
            task = self.request("GET", f"/api/tasks/{task['id']}")
            if task["state"] != "running":
                return task
            time.sleep(0.05)
        self.fail("task did not finish")

    def import_card(self, shoot_name: str = "2026-07 NYC") -> dict:
        task = self.request("POST", "/api/import", {"source": str(self.card), "shoot_name": shoot_name})
        done = self.wait(task)
        self.assertEqual(done["state"], "done", done.get("error"))
        return done["result"]

    def test_preview_cache_separates_tiles_large_images_and_speculative_reads(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        source = make_photo(self.card / "IMG_001.JPG", taken="2026:07:01 09:00:00", make="Apple", model="iPhone")
        shoot_id = self.import_card()["shoot_id"]
        photo = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]
        url = f"/api/shoots/{shoot_id}/photos/{photo['id']}/{photo['cover']}/preview"
        settings = "/api/preview-cache"

        def action(bucket, operation):
            return self.request("POST", settings, {"bucket": bucket, "action": operation})["buckets"]

        self.assertTrue(self.request("GET", url + "?size=1600&prefetch=1"))
        self.assertEqual(self.request("GET", settings)["buckets"]["large"]["count"], 0)
        tile = self.request("GET", url + "?size=480")
        request = urllib.request.Request(
            self.base + url + "?size=480", headers={"X-Kira-Token": self.token}, method="HEAD"
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(int(response.headers["Content-Length"]), len(tile))
            self.assertEqual(response.read(), b"")
        large = self.request("GET", url + "?size=1600")
        stats = self.request("GET", settings)
        self.assertTrue(stats["online"])
        self.assertTrue(Path(stats["path"]).is_relative_to(self.library_root.parent))
        self.assertFalse(Path(stats["path"]).is_relative_to(self.data))
        self.assertFalse((self.data / "thumbnails").exists())
        self.assertEqual(stats["buckets"]["grid"]["count"], 1)
        self.assertEqual(stats["buckets"]["large"]["count"], 1)
        self.assertGreaterEqual(stats["buckets"]["large"]["bytes"], len(large))

        with patch.object(self.app.library.preview_cache, "clear", side_effect=KiraError(409, "Drive is busy")):
            with self.assertRaises(urllib.error.HTTPError) as failed:
                action("large", "clear")
            self.assertEqual(failed.exception.code, 409)
        self.assertTrue(self.request("GET", settings)["buckets"]["large"]["enabled"])
        buckets = action("large", "clear")
        self.assertFalse(buckets["large"]["enabled"])
        self.assertEqual(buckets["large"]["count"], 0)
        self.assertEqual(buckets["grid"]["count"], 1)
        self.assertEqual(self.request("GET", url + "?size=1600"), large)
        self.assertEqual(action("large", "enable")["large"]["count"], 0)
        self.request("GET", url + "?size=1600")
        self.assertEqual(action("grid", "disable")["grid"]["count"], 1)
        with patch.object(self.app.tiles, "invalidate") as invalidate:
            buckets = action("grid", "rebuild")
            invalidate.assert_called_once()
        self.assertTrue(buckets["grid"]["enabled"])
        self.assertEqual(buckets["grid"]["count"], 0)
        self.assertEqual(buckets["large"]["count"], 1)
        self.assertTrue(source.is_file())
        self.assertEqual(self.request("GET", url + "?size=480"), tile)

    def test_preview_cache_controls_validate_requests_without_creating_missing_drive(self) -> None:
        settings = "/api/preview-cache"
        self.assertFalse(self.request("GET", settings)["online"])
        with patch.object(KiraRequestHandler, "_is_loopback", return_value=False):
            for method in ("GET", "POST"):
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    self.request(method, settings)
                self.assertEqual(denied.exception.code, 403)
        for action, bucket, expected in (("clear", "../", 400), ("drop", "grid", 400), ("clear", "large", 409)):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request("POST", settings, {"bucket": bucket, "action": action})
            self.assertEqual(error.exception.code, expected)
        self.assertFalse(self.library_root.exists())

    def test_google_preview_rejects_broken_response_and_recovers_on_reconnect(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        self.app.library.state.execute(
            """INSERT INTO gp_items (media_key, dedup_key, thumbnail_url, width, height, video, archived, owned, seen_at)
               VALUES ('k', 'd', 'https://example.invalid/preview', 32, 20, 0, 0, 1, '')"""
        )
        url = "/api/gphotos/thumbnail?key=k&size=400"
        folder = self.temp / "away"
        buf = BytesIO()
        Image.new("RGB", (32, 20), "red").save(buf, "JPEG")
        with patch.object(self.app.gphotos_index.web, "thumbnail", return_value=b"invalid") as fetch:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request("GET", url)
            self.assertEqual(error.exception.code, 502)
            fetch.return_value = buf.getvalue()
            self.library_root.rename(folder)
            try:
                self.assertTrue(self.request("GET", url))
                self.assertFalse(self.library_root.exists())
                self.assertFalse((self.data / "gphotos-thumbnails").exists())
            finally:
                folder.rename(self.library_root)
            expected = self.request("GET", url)
            self.assertEqual(self.request("GET", url), expected)
            self.assertEqual(fetch.call_count, 3)

    def test_import_recognises_files_already_in_library_without_copying(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        first = make_photo(self.card / "DSC00001.JPG", taken="2026:07:01 10:00:00", seed=1)
        second = make_photo(self.card / "DSC00002.JPG", taken="2026:07:01 10:05:00", seed=2)
        # A different photo with the same name and size as a library file (JPEG ignores trailing bytes).
        stranger = make_photo(self.temp / "stranger" / "DSC00002.JPG", taken="2026:07:02 09:00:00", seed=5)
        smaller, larger = sorted((second, stranger), key=lambda path: path.stat().st_size)
        with smaller.open("ab") as handle:
            handle.write(b"\0" * (larger.stat().st_size - smaller.stat().st_size))
        shoot_id = self.import_card()["shoot_id"]

        # The same files reached by another path have no receipts, yet nothing is copied for them.
        moved_card = self.temp / "card-again" / "DCIM"
        shutil.copytree(self.card, moved_card)
        shutil.copy(stranger, (moved_card / "other").mkdir() or moved_card / "other" / "DSC00002.JPG")
        with patch.object(Library, "_stage", autospec=True, side_effect=Library._stage) as stage:
            task = self.request("POST", "/api/import", {"source": str(moved_card), "shoot_id": shoot_id})
            report = self.wait(task)["result"]
        self.assertEqual(report["recognised"], 2)
        self.assertEqual(report["counts"].get("duplicate"), 2)
        self.assertEqual([call.args[1] for call in stage.call_args_list], [moved_card / "other" / "DSC00002.JPG"])
        self.assertEqual(report["failed"], [])
        self.assertEqual(sum(report["counts"].values()), 3)

        # Recognised files got receipts: the card checks as imported, and a second import recognises all.
        check = self.request("POST", "/api/import/check", {"source": str(moved_card)})
        self.assertEqual(check["imported"], 3)
        with patch.object(Library, "_stage", autospec=True, side_effect=Library._stage) as stage:
            task = self.request("POST", "/api/import", {"source": str(moved_card), "shoot_id": shoot_id})
            again = self.wait(task)["result"]
        self.assertEqual(again["counts"], {"duplicate": 3})
        self.assertEqual(stage.call_count, 0)
        self.assertEqual(first.read_bytes(), (self.library_root / "2026" / "2026-07 NYC" / first.name).read_bytes())

    def test_import_uses_scan_for_renamed_files_and_rechecks_changed_files(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        first = make_photo(self.card / "one.JPG", taken="2026:07:01 10:00:00")
        shoot_id = self.import_card()["shoot_id"]
        renamed = first.rename(self.card / "renamed.JPG")
        self.assertEqual(self.app.sources.scan(self.card)["hashed"], 1)

        with (
            patch.object(Library, "_stage", side_effect=AssertionError("recopied a scanned file")),
            patch("kira.library.sha256_file", side_effect=AssertionError("rehashed a scanned file")),
        ):
            report = self.app.library.import_folder(self.card, shoot_id)
        self.assertEqual(report["recognised"], 1)
        make_photo(renamed, taken="2026:07:02 11:30:00", seed=3)
        report = self.app.library.import_folder(self.card, shoot_id)
        self.assertEqual(report["counts"], {"new": 1})
        scan = self.app.sources.scan(self.card)
        self.assertEqual((scan["reused"], scan["hashed"]), (1, 0))

    def test_upgrading_forgets_hashes_from_partial_samples(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        first = make_photo(self.card / "same.JPG", taken="2026:07:01 10:00:00")
        first.write_bytes(first.read_bytes() + bytes(256 * 1024))
        original_hash = hashlib.sha256(first.read_bytes()).hexdigest()
        shoot_id = self.import_card()["shoot_id"]
        second = self.temp / "next-card" / first.name
        second.parent.mkdir()
        second.write_bytes(first.read_bytes()[:-1] + b"x")
        info = second.stat()
        # A partial match that an older Kira already carried over to Local drives.
        db = self.app.library.state
        db.execute(
            "INSERT INTO receipts VALUES (?,?,?)",
            (f"{second}|{info.st_size}|{info.st_mtime_ns}", original_hash, "2026-01-01"),
        )
        db.execute(
            "INSERT INTO source_hashes VALUES (?,?,?,?,?,?)",
            (str(second), str(second.parent), info.st_size, info.st_mtime_ns, original_hash, "2026-01-02"),
        )
        kept = db.execute("SELECT * FROM receipts WHERE source_key LIKE 'sha256|%'")
        self.assertTrue(kept)
        db.execute("PRAGMA user_version=0")
        StateDB(self.data / "kira.sqlite3").close()
        self.assertEqual(db.execute("SELECT * FROM receipts"), kept)
        self.assertEqual(self.app.library.check_source(second.parent)["not_imported"], [first.name])
        report = self.app.library.import_folder(second.parent, shoot_id)
        self.assertEqual(report["recognised"], 0)
        self.assertEqual(report["failed"], [])
        self.assertIn(hashlib.sha256(second.read_bytes()).hexdigest(), self.app.library.by_sha)

    def test_repeat_import_preserves_loose_files_and_sidecars(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "DSC00001.JPG", taken="2026:07:01 10:00:00")
        (self.card / "DSC00001.xmp").write_bytes(b"first")
        (self.card / "unrelated.psd").write_bytes(b"project")
        report = self.import_card()
        self.assertEqual(report["counts"], {"new": 1, "sidecar": 1, "loose": 1})
        other = self.temp / "other-card"
        shutil.copytree(self.card, other)
        with patch.object(Library, "_stage", side_effect=AssertionError("staged a duplicate")):
            repeat = self.app.library.import_folder(other, report["shoot_id"])
        self.assertEqual(repeat["counts"], {"duplicate": 3})
        (other / "DSC00001.xmp").write_bytes(b"second")
        self.assertEqual(self.app.library.check_source(other)["not_imported"], ["DSC00001.xmp"])
        changed = self.app.library.import_folder(other, report["shoot_id"])
        self.assertEqual(changed["counts"], {"duplicate": 2, "sidecar": 1})

    def test_clear_ipad_outbox_preserves_download_history_for_returned_edits(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "DSC00001.JPG", taken="2026:07:01 10:00:00", seed=1)
        make_photo(self.card / "DSC00002.JPG", taken="2026:07:01 10:05:00", seed=2)
        shoot_id = self.import_card()["shoot_id"]
        photos = self.request("GET", f"/api/shoots/{shoot_id}")["photos"]
        photo_ids = {photo["stem"]: photo["id"] for photo in photos}
        outbox = "/api/ipad/outbox"

        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": list(photo_ids.values())})
        items = {item["stem"]: item for item in self.request("GET", outbox)["items"]}
        downloaded = f"{outbox}/{items['DSC00001']['id']}"
        pending = f"{outbox}/{items['DSC00002']['id']}"
        self.request("GET", downloaded)
        self.request("GET", pending)
        # The iPad already has both, so sending again needs an explicit resend.
        again = {"shoot_id": shoot_id, "photo_ids": list(photo_ids.values()), "format": "jpeg"}
        skipped = self.request("POST", "/api/ipad/send", again)
        self.assertEqual((skipped["queued"], sorted(skipped["on_ipad"])), (0, ["DSC00001", "DSC00002"]))
        self.request("POST", "/api/ipad/send", {**again, "photo_ids": [photo_ids["DSC00002"]], "resend": True})
        waiting = self.request("GET", f"{outbox}?state=waiting")["items"]
        self.assertEqual(len(waiting), 1)

        # Clearing marks sent entries cleared and cancels the waiting one.
        self.assertEqual(self.request("DELETE", outbox)["cleared"], 3)
        self.assertEqual(self.request("DELETE", outbox)["cleared"], 0)
        self.assertEqual(self.request("GET", outbox)["items"], [])
        self.assertEqual(self.request("GET", f"{outbox}?format=urls"), b"")
        self.assertEqual(self.request("GET", "/api/library")["outbox_waiting"], 0)
        for path in (downloaded, pending, f"{outbox}/{waiting[0]['id']}"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request("GET", path)
            self.assertEqual(caught.exception.code, 404)

        edit = make_photo(self.temp / "export.jpg", taken="2026:07:01 10:05:00", software="Lightroom", seed=2, tint=40)
        returned = self.request("POST", "/api/ipad/receive?name=export.jpg", raw=edit.read_bytes())
        self.assertEqual(returned["role"], "edit")
        self.assertEqual(returned["photo_id"], photo_ids["DSC00002"])
        self.assertFalse(
            any(shoot["name"] == "Mobile inbox" for shoot in self.request("GET", "/api/library")["shoots"])
        )
        # Clearing keeps the delivery record, so the iPad still counts as having it.
        resend = {"shoot_id": shoot_id, "photo_ids": [photo_ids["DSC00002"]]}
        self.assertEqual(self.request("POST", "/api/ipad/send", resend)["on_ipad"], ["DSC00002"])
        queued = self.request("POST", "/api/ipad/send", {**resend, "resend": True})
        self.assertEqual(queued["queued"], 1)

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_ipad_shortcuts_confirm_each_import_and_return_edits(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        originals = [make_photo(self.card / f"Photo {i}.JPG", taken=f"2026:07:01 10:0{i}:00", seed=i) for i in (1, 2)]
        shoot_id = self.import_card()["shoot_id"]
        photos = self.request("GET", f"/api/shoots/{shoot_id}")["photos"]
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [p["id"] for p in photos]})
        outbox = self.request("GET", "/api/ipad/outbox")
        manifest = outbox["import_url"]
        upload = outbox["return_url"]

        # Use only the addresses passed to Shortcuts, without a browser authentication header.
        def fetch(url, body=None):
            with urllib.request.urlopen(url, data=body, timeout=10) as response:
                return response.read()

        self.assertEqual(fetch(manifest + "&limit=1&format=return").decode(), upload)
        connect = manifest + "&connect=1"
        with patch("kira.api.discover_local_ip", return_value="192.168.1.55"):
            self.assertEqual(fetch(connect + "&format=return").decode(), upload.replace("127.0.0.1", "192.168.1.55"))
        self.assertEqual(json.loads(fetch(connect)), [])
        with self.assertRaises(urllib.error.HTTPError) as unauthorized:
            fetch(self.base + "/api/ipad/import?connect=1&format=return")
        self.assertEqual(unauthorized.exception.code, 401)
        urls = json.loads(fetch(manifest + "&limit=0"))
        self.assertEqual(len(urls), 2)
        self.assertEqual(json.loads(fetch(manifest + "&limit=1")), urls[:1])
        self.assertNotIn(self.token, manifest + upload + "".join(urls))
        for url in (upload.replace("/ipad/receive", "/library"), manifest.replace("/import", "/outbox")):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                fetch(url)
            self.assertEqual(caught.exception.code, 401)

        self.assertEqual(fetch(urls[0]), originals[0].read_bytes())
        self.assertEqual(json.loads(fetch(manifest)), urls)  # Interrupted before Lightroom confirmed.
        fetch(urls[0], b"{}")
        fetch(urls[0], b"{}")  # Retrying the confirmation only affects that photo.
        self.assertEqual(json.loads(fetch(manifest)), urls[1:])
        self.assertEqual(fetch(urls[1]), originals[1].read_bytes())
        fetch(urls[1], b"")
        self.assertEqual(json.loads(fetch(manifest)), [])
        self.assertEqual(fetch(connect + "&format=return").decode(), upload)
        self.assertEqual(json.loads(fetch(connect)), [])

        for i in (1, 2):
            edit = make_photo(
                self.temp / "export.jpg", taken=f"2026:07:01 10:0{i}:00", software="Lightroom", seed=i, tint=35
            )
            send = f"{upload}&version={SHORTCUT_VERSIONS['Send to Kira']}"
            self.assertEqual(fetch(send, edit.read_bytes()).decode(), f"Saved Photo {i}_edit1.jpg")
            self.assertIn("already in the library", fetch(send, edit.read_bytes()).decode())
        self.assertTrue(all(item["returned"] for item in self.request("GET", "/api/ipad/outbox")["items"]))

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_ipad_shortcuts_hear_about_newer_versions_of_themselves(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        outbox = self.request("GET", "/api/ipad/outbox")
        upload, manifest, cleanup = outbox["return_url"], outbox["import_url"], outbox["replace_url"]

        def fetch(url, body=None):
            with urllib.request.urlopen(url, data=body, timeout=10) as response:
                return response.read()

        def shortcuts(state):
            return {item["name"] for item in self.request("GET", "/api/ipad/outbox")["shortcuts"] if item[state]}

        self.assertEqual({item["name"] for item in outbox["shortcuts"]}, set(SHORTCUT_VERSIONS))
        self.assertEqual(shortcuts("installed") | shortcuts("outdated"), set())

        # The first shortcuts did not send a version, but each makes requests of its own. The connection test does not count.
        fetch(manifest + "&connect=1&format=return")
        fetch(manifest + "&connect=1")
        self.assertEqual(shortcuts("installed"), set())
        edit = make_photo(self.temp / "export.jpg", taken="2026:07:01 10:00:00", seed=1)
        first_run = {
            "Kira Import": (manifest,),
            "Kira Photos": (manifest + "&destination=photos&mode=chunks",),
            "Kira Cleanup": (cleanup,),
            "Send to Kira": (upload, edit.read_bytes()),
            "Kira + Photos": (upload + "&photos=1", edit.read_bytes()),
        }
        for count, request in enumerate(first_run.values(), start=1):
            fetch(*request)
            self.assertEqual(shortcuts("outdated"), set(list(first_run)[:count]))

        # Sharing says so too, once a day.
        self.assertEqual(self.app.outbox.update_hint("Send to Kira"), "")
        self.app.outbox._update_hints.clear()
        self.assertTrue(
            fetch(*first_run["Send to Kira"]).decode().endswith(" · Update Send to Kira on Kira's Mobile page")
        )
        self.assertNotIn("Update", fetch(*first_run["Send to Kira"]).decode())
        self.assertIn(" · Update Kira + Photos on", fetch(*first_run["Kira + Photos"]).decode())

        def address(link):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
            self.assertEqual((link.split("?")[0], query["name"]), ("shortcuts://run-shortcut", [SHORTCUT_INSTALLER]))
            return query["text"][0]

        links = {item["name"]: item["url"] for item in outbox["shortcuts"]}
        self.assertEqual(fetch(address(links["Kira Cleanup"]) + "&name=1&version=1"), b"Kira Cleanup")
        self.assertEqual(shortcuts("installed") - set(first_run), {SHORTCUT_INSTALLER})
        self.assertIn("Kira Cleanup", shortcuts("outdated"))  # Only asked for its name so far.
        for name in SHORTCUT_VERSIONS:
            with urllib.request.urlopen(address(links[name]), timeout=10) as response:
                self.assertEqual(response.headers.get_filename(), f"{name}.shortcut")
                self.assertEqual(response.read(), (STATIC_ROOT / "shortcuts" / f"{name}.shortcut").read_bytes())
            self.assertIn(name, shortcuts("installed"))
            self.assertNotIn(name, shortcuts("outdated"))
        fetch(cleanup)  # An old "Kira Cleanup 2" that is still around.
        self.assertEqual(shortcuts("outdated"), {"Kira Cleanup"})
        fetch(cleanup + f"&version={SHORTCUT_VERSIONS['Kira Cleanup']}")
        self.assertEqual(shortcuts("outdated"), set())

        for refused_url, status in (
            (cleanup + "&version=x", 400),
            (address(links["Kira Cleanup"]).replace("Cleanup", "Import"), 401),
            (self.base + "/api/ipad/shortcut/Kira%20Cleanup.shortcut", 401),
        ):
            with self.assertRaises(urllib.error.HTTPError) as refused:
                fetch(refused_url)
            self.assertEqual(refused.exception.code, status)

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_apple_photos_import_uses_one_camera_jpeg_and_leaves_raw_only_for_lightroom(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "Only.ARW", taken="2026:07:01 10:00:00", seed=1)
        make_photo(self.card / "Pair.ARW", taken="2026:07:01 10:01:00", seed=2)
        jpeg = make_photo(self.card / "Pair.JPG", taken="2026:07:01 10:01:00", seed=2, tint=5)
        make_photo(self.card / "Last.JPG", taken="2026:07:01 10:02:00", seed=3)
        shoot_id = self.import_card()["shoot_id"]
        photos = self.request("GET", f"/api/shoots/{shoot_id}")["photos"]
        ids = {photo["stem"]: photo["id"] for photo in photos}
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": list(ids.values())})
        outbox = self.request("GET", "/api/ipad/outbox")
        self.assertEqual(outbox["photos_count"], 2)
        manifest = outbox["import_url"]
        apple = manifest + "&destination=photos"

        def fetch(url, body=None):
            with urllib.request.urlopen(url, data=body, timeout=10) as response:
                return response.read()

        self.assertIn("/Pair.ARW?", fetch(manifest).decode())
        urls = json.loads(fetch(apple))
        self.assertEqual(len(urls), 2)
        self.assertEqual(json.loads(fetch(apple + "&limit=1")), urls[:1])
        pair = next(url for url in urls if "/Pair.JPG?" in url)
        self.assertEqual(fetch(pair), jpeg.read_bytes())
        self.assertEqual(json.loads(fetch(apple)), urls)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            fetch(pair.replace("/import/photos/", "/import/"))
        self.assertEqual(denied.exception.code, 401)

        # Explicitly queuing both formats still saves the paired JPEG only once.
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [ids["Pair"]], "format": "jpeg"})
        self.assertEqual(json.loads(fetch(apple)), urls)
        fetch(pair, b"{}")
        fetch(pair, b"{}")
        with self.assertRaises(urllib.error.HTTPError) as stale:
            fetch(pair)
        self.assertEqual(stale.exception.code, 404)
        self.assertEqual(json.loads(fetch(apple)), [url for url in urls if url != pair])
        self.assertIn("/Only.ARW?", fetch(manifest).decode())
        saved = self.request("GET", "/api/ipad/outbox?state=sent")["items"]
        self.assertEqual([item["file_name"] for item in saved], ["Pair.JPG"])
        # Photos saved the JPEG, so asking for the RAW again does not resend the photo.
        again = self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [ids["Pair"], ids["Last"]]})
        self.assertEqual((again["queued"], again["on_ipad"]), (0, ["Pair"]))

    def test_repeat_lightroom_exports_do_not_create_versions_or_change_the_final(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Camera.JPG", taken=taken)
        shoot_id = self.import_card()["shoot_id"]
        shoot = f"/api/shoots/{shoot_id}"
        upload = "/api/ipad/receive?name=export.jpg"

        def export(number, tint):
            return make_photo(
                self.temp / "export.jpg", taken=taken, software=f"Adobe Lightroom {number}", tint=tint
            ).read_bytes()

        first = export(1, 20)
        repeat = export(2, 20)
        self.assertNotEqual(first, repeat)
        result = self.request("POST", upload, raw=first)
        self.assertEqual(result["file"], "Camera_edit1.jpg")
        again = self.request("POST", "/api/ipad/receive?name=renamed", raw=repeat)
        self.assertEqual((again["status"], again["file"]), ("duplicate", result["file"]))
        second = self.request("POST", upload, raw=export(3, 21))
        self.assertEqual(second["file"], "Camera_edit2.jpg")
        older = self.request("POST", shoot + "/upload?name=older.jpg", raw=export(4, 20))
        self.assertEqual((older["status"], older["file"]), ("duplicate", result["file"]))
        photo = self.request("GET", shoot)["photos"][0]
        self.assertEqual(photo["final"], second["file"])
        self.assertEqual([f["role"] for f in photo["files"]], ["original", "edit", "edit"])
        self.assertEqual(self.request("GET", "/api/ipad/received")["total"], 2)
        self.assertEqual(len(list(self.app.library.all_files())), 3)
        self.assertEqual(list((self.library_root / ".kira-staging").iterdir()), [])

    def test_existing_edits_group_without_changing_files_and_keep_the_pinned_final(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Camera.JPG", taken=taken)
        shoot_id = self.import_card()["shoot_id"]
        shoot = f"/api/shoots/{shoot_id}"
        lib = self.app.library
        # Simulate older Kira versions that saved every metadata variant.
        with patch.object(lib, "_repeat_upload", return_value=None):
            for number in range(5):
                path = make_photo(self.temp / "export.jpg", taken=taken, software=f"Lightroom {number}", tint=30)
                result = self.request("POST", "/api/ipad/receive?name=export.jpg", raw=path.read_bytes())
        lib.open(self.library_root)
        with patch("kira.library.edit_pixel_digest", side_effect=AssertionError("grid should open first")):
            self.assertTrue(self.request("GET", shoot + "?defer=1")["checking_edits"])
        photo = self.request("GET", shoot)["photos"][0]
        self.assertNotIn("checking_edits", self.request("GET", shoot + "?defer=1"))
        self.assertEqual(photo["final"], "Camera_edit5.jpg")
        self.assertEqual([r["name"] for r in photo["files"]], ["Camera.JPG", "Camera_edit5.jpg"])
        self.assertEqual(len(photo["files"][1]["duplicates"]), 4)
        selected = {"photo_id": result["photo_id"], "name": "Camera_edit1.jpg"}
        pinned = self.request("POST", shoot + "/final", selected)
        self.assertEqual([r["name"] for r in pinned["files"]], ["Camera.JPG", selected["name"]])
        gallery = self.request("GET", "/api/ipad/received?limit=1")
        self.assertEqual((gallery["total"], gallery["items"][0]["name"]), (1, selected["name"]))
        self.assertEqual(len(list(lib.all_files())), 6)
        with patch("kira.library.edit_pixel_digest", side_effect=AssertionError("already indexed")):
            reopened = Library(self.data, self.temp / "unplugged")
            try:
                self.assertEqual(json.loads(reopened.shoot_view_json(shoot_id))["photos"][0], pinned)
            finally:
                reopened.close()
        self.request("POST", shoot + "/delete", selected)
        after = self.request("GET", shoot)["photos"][0]
        self.assertEqual(after["files"][1]["name"], "Camera_edit5.jpg")
        self.assertEqual(len(after["files"][1]["duplicates"]), 3)

    def test_received_gallery_tracks_saved_versions_across_shoots_and_review(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        gallery = "/api/ipad/received"
        with self.assertRaises(urllib.error.HTTPError) as unauthorized:
            urllib.request.urlopen(self.base + gallery, timeout=10)
        self.assertEqual(unauthorized.exception.code, 401)
        self.assertEqual(self.request("GET", gallery), {"items": [], "total": 0, "review_count": 0})

        photos = []
        for i in (1, 2):
            taken = f"2026:07:0{i} 10:00:00"
            make_photo(self.card / f"Photo{i}.JPG", taken=taken, seed=i)
            shoot_id = self.import_card(f"Day {i}")["shoot_id"]
            photo_id = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]["id"]
            photos.append((shoot_id, photo_id))
            self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [photo_id]})

        upload = "/api/ipad/receive?name=export.jpg"
        first = make_photo(self.temp / "a.jpg", taken="2026:07:01 10:00:00", seed=1, tint=20).read_bytes()
        second = make_photo(self.temp / "b.jpg", taken="2026:07:02 10:00:00", seed=2, tint=30).read_bytes()
        with patch("kira.library.utc_now", return_value="2026-07-02T10:00:00+00:00"):
            self.request("POST", upload, raw=first)
        self.assertEqual(self.request("POST", upload, raw=first)["status"], "duplicate")
        lib = self.app.library
        with patch.object(lib, "_classify_photo", return_value=lib._review([], "Test")):
            review = self.request("POST", upload, raw=second)
        self.assertEqual(self.request("GET", gallery)["review_count"], 1)
        with patch("kira.library.utc_now", return_value="2026-07-02T10:01:00+00:00"):
            lib.resolve_review(review["review_id"], "copy", *photos[1])
        lib.state.execute(
            "INSERT INTO drive_files VALUES (?,?,?,?)", ("saved.jpg", "id", hashlib.sha256(first).hexdigest(), "now")
        )
        self.request("DELETE", "/api/ipad/outbox")
        result = self.request("GET", gallery)
        self.assertEqual((result["total"], result["review_count"]), (2, 0))
        copy, edit = result["items"]
        self.assertEqual([copy["role"], edit["role"]], ["copy", "edit"])
        self.assertEqual([copy["drive_backup"], edit["drive_backup"]], [False, True])
        self.assertEqual((edit["width"], edit["height"]), (640, 480))
        for item, ids, data in [(copy, photos[1], second), (edit, photos[0], first)]:
            self.assertEqual((item["shoot_id"], item["photo_id"]), ids)
            self.assertEqual(self.request("GET", f"/api/shoots/{ids[0]}/photos/{ids[1]}/{item['name']}"), data)
        page = self.request("GET", gallery + "?limit=1")
        self.assertEqual((page["total"], page["items"]), (2, [copy]))

    def test_ipad_bulk_download_streams_one_zip_for_waiting_photos(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        original = make_photo(self.card / "DSC00001.JPG", taken="2026:07:01 10:00:00", seed=1)
        first_bytes = original.read_bytes()
        make_photo(self.card / "DSC00002.JPG", taken="2026:07:01 10:05:00", seed=2)
        first_shoot = self.import_card()["shoot_id"]
        first_photos = self.request("GET", f"/api/shoots/{first_shoot}")["photos"]
        self.request("POST", "/api/ipad/send", {"shoot_id": first_shoot, "photo_ids": [p["id"] for p in first_photos]})
        items = self.request("GET", "/api/ipad/outbox")["items"]
        sent = next(item for item in items if item["stem"] == "DSC00002")
        self.request("GET", f"/api/ipad/outbox/{sent['id']}")

        second_bytes = make_photo(original, taken="2026:07:02 10:00:00", seed=3).read_bytes()
        second_shoot = self.import_card("Day two")["shoot_id"]
        second_photo = self.request("GET", f"/api/shoots/{second_shoot}")["photos"][0]
        self.request("POST", "/api/ipad/send", {"shoot_id": second_shoot, "photo_ids": [second_photo["id"]]})

        path = "/api/ipad/outbox.zip"
        with self.assertRaises(urllib.error.HTTPError) as unauthorized:
            urllib.request.urlopen(self.base + path, timeout=30)
        self.assertEqual(unauthorized.exception.code, 401)
        url = f"{self.base}{path}?token={self.token}"
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as response:
            self.assertEqual(response.headers.get_content_type(), "application/zip")
            self.assertIn("Kira Photos.zip", response.headers["Content-Disposition"])
            self.assertEqual(response.read(), b"")
        self.assertEqual(self.request("GET", "/api/library")["outbox_waiting"], 2)

        with patch("kira.api.shutil.copyfileobj", side_effect=OSError("Connection lost")):
            with self.assertRaises(http.client.IncompleteRead):
                self.request("GET", path)
        self.assertEqual(self.request("GET", "/api/library")["outbox_waiting"], 2)

        # Exercise ZIP64 using small fixtures, and allow download clients to request a range.
        with patch("zipfile.ZIP64_LIMIT", 1024):
            payload = self.request("GET", path, headers={"Range": "bytes=0-"})
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            names = archive.namelist()
            self.assertEqual(set(names), {"DSC00001.JPG", "DSC00001 (2).JPG"})
            self.assertCountEqual([archive.read(name) for name in names], [first_bytes, second_bytes])
            self.assertIsNone(archive.testzip())
        self.assertEqual(self.request("GET", "/api/library")["outbox_waiting"], 0)
        with self.assertRaises(urllib.error.HTTPError) as empty:
            self.request("GET", path)
        self.assertEqual(empty.exception.code, 404)

    def test_full_round_trip(self) -> None:
        overview = self.request("GET", "/api/library")
        self.assertFalse(overview["configured"])
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})

        make_photo(self.card / "DSC00001.JPG", taken="2026:07:01 10:00:00", seed=1)
        make_photo(self.card / "DSC00002.JPG", taken="2026:07:01 10:05:00", seed=2)
        shutil.copy(self.card / "DSC00001.JPG", self.card / "DSC00001 copy.JPG")

        report = self.import_card()
        self.assertEqual(report["counts"].get("new"), 2)
        self.assertEqual(report["counts"].get("duplicate"), 1)
        shoot_id = report["shoot_id"]
        again = self.import_card()
        self.assertEqual(again["counts"], {"duplicate": 3})

        shoot = self.request("GET", f"/api/shoots/{shoot_id}")
        self.assertEqual(len(shoot["photos"]), 2)
        first = next(photo for photo in shoot["photos"] if photo["stem"] == "DSC00001")
        self.assertTrue((self.library_root / "2026" / "2026-07 NYC" / "DSC00001.JPG").exists())
        self.assertTrue((self.library_root / "2026" / "2026-07 NYC" / "_kira.json").exists())

        # The card is in the library but nothing is backed up yet, so it isn't safe to wipe.
        check = self.request("POST", "/api/import/check", {"source": str(self.card)})
        self.assertEqual(check["imported"], 3)
        self.assertFalse(check["safe_to_wipe"])

        # Send to the iPad; the Shortcut gets a plain list of links and downloads each.
        sent = self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [first["id"]]})
        self.assertEqual(sent["queued"], 1)
        urls = self.request("GET", "/api/ipad/outbox?format=urls").decode().split()
        self.assertEqual(len(urls), 1)
        path = "/api/" + urls[0].split("/api/", 1)[1]
        original = self.request("GET", path)
        self.assertEqual(original, (self.card / "DSC00001.JPG").read_bytes())
        self.assertEqual(self.request("GET", "/api/ipad/outbox?format=urls"), b"")

        # Lightroom exports an edit: same capture, new pixels, renamed, sent without an extension.
        edit = make_photo(
            self.temp / "export" / "IMG_7001.jpg",
            taken="2026:07:01 10:00:00",
            software="Adobe Lightroom 9.0 (iOS)",
            seed=1,
            tint=40,
            size=(1200, 900),
        )
        result = self.request("POST", "/api/ipad/receive?name=IMG_7001", raw=edit.read_bytes())
        self.assertEqual(result["role"], "edit")
        self.assertEqual(result["photo_id"], first["id"])
        self.assertEqual(result["file"], "DSC00001_edit1.jpg")
        # The same export sent twice is recognised.
        self.assertEqual(
            self.request("POST", "/api/ipad/receive?name=x.jpg", raw=edit.read_bytes())["status"], "duplicate"
        )
        # A damaged transfer is refused.
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request(
                "POST", "/api/ipad/receive?name=y.jpg", raw=b"\xff\xd8\xffjunk", headers={"X-Kira-Sha256": "0" * 64}
            )
        self.assertEqual(caught.exception.code, 409)

        shoot = self.request("GET", f"/api/shoots/{shoot_id}")
        first = next(photo for photo in shoot["photos"] if photo["id"] == first["id"])
        self.assertEqual(first["final"], "DSC00001_edit1.jpg")
        outbox = self.request("GET", "/api/ipad/outbox")["items"]
        self.assertTrue(outbox[0]["returned"])

        # A second edit becomes edit2 and the newest edit is the Final until one is pinned.
        edit2 = make_photo(
            self.temp / "export" / "IMG_7002.jpg", taken="2026:07:01 10:00:00", software="Lightroom", seed=1, tint=80
        )
        self.assertEqual(
            self.request("POST", "/api/ipad/receive?name=IMG_7002.jpg", raw=edit2.read_bytes())["file"],
            "DSC00001_edit2.jpg",
        )
        pinned = self.request(
            "POST", f"/api/shoots/{shoot_id}/final", {"photo_id": first["id"], "name": "DSC00001_edit1.jpg"}
        )
        self.assertEqual(pinned["final"], "DSC00001_edit1.jpg")

        # Rejecting moves files into _rejects; nothing is deleted.
        second = next(photo for photo in shoot["photos"] if photo["stem"] == "DSC00002")
        self.request("POST", f"/api/shoots/{shoot_id}/reject", {"photo_ids": [second["id"]], "rejected": True})
        self.assertTrue((self.library_root / "2026" / "2026-07 NYC" / "_rejects" / "DSC00002.JPG").exists())

        # Only the matching JPEG and pinned Final are backed up, regardless of other edits or rejects.
        [archive] = archives.plan(self.app.library)
        self.assertEqual([m.name for m in archive.members], ["Finals/DSC00001_edit1.jpg", "Unedited/DSC00001.JPG"])

        # Only the pinned Final is waiting to go to Google Photos.
        todo, _ = self.app.photos.pending_finals()
        self.assertEqual([record["name"] for _, _, record in todo], ["DSC00001_edit1.jpg"])

        # Clean-up offers to hide the other edit if Google Photos holds it, and only on request.
        fake = FakeWeb()
        self.app.photos.web = fake
        folder = self.library_root / "2026" / "2026-07 NYC"
        fake.hold(folder / "DSC00001_edit2.jpg")
        fake.hold(folder / "DSC00001_edit1.jpg")
        plan = self.app.photos.cleanup_plan()
        self.assertEqual([item["name"] for item in plan["items"]], ["DSC00001_edit2.jpg"])
        self.assertEqual(fake.archived, [])
        self.app.photos.cleanup_apply([plan["items"][0]["media_key"]])
        self.assertEqual(fake.archived, [plan["items"][0]["media_key"]])
        self.assertEqual(self.app.photos.cleanup_plan()["items"], [])

        # Album sync has work even when there are no files left to upload.
        fake.hold(folder / "DSC00001.JPG")
        fake.hold(folder / "_rejects" / "DSC00002.JPG")
        with patch.object(self.app.photos, "_upload_new", side_effect=AssertionError("already in Photos")):
            result = self.app.photos.upload_finals()
            self.assertEqual((result["uploaded"], result["albums"], result["added"]), (0, 2, 2))
            self.assertEqual(fake.albums, {"★ All Finals": ["d-1"], "Finals · 2026-07 NYC": ["d-1"]})
            self.assertEqual(self.app.photos.upload_finals()["added"], 0)
            plan = self.app.photos.cleanup_plan()
            self.assertEqual({item["reason"] for item in plan["items"]}, {"original", "rejected"})
            self.app.library.set_final(shoot_id, first["id"], None)
            self.assertEqual(self.app.photos.upload_finals()["removed"], 2)
            self.assertEqual(fake.albums["★ All Finals"], ["d-0"])
            self.app.library.set_rejected(shoot_id, [first["id"]], True)
            self.assertEqual(self.app.photos.upload_finals()["removed"], 2)
            self.assertEqual(fake.albums["★ All Finals"], [])
            self.assertEqual(fake.archived, ["m-0"])

    def test_a_small_export_never_replaces_a_full_size_final_and_says_so(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Shot.JPG", taken=taken, size=(3600, 2400))
        shoot_id = self.import_card("Trip")["shoot_id"]
        photo_id = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]["id"]
        warning = "Small copy (2048 px)"

        def send(width: int, tint: int, height: int = 0) -> str:
            size = (width, height or width * 2 // 3)
            edit = make_photo(self.temp / "edit.jpg", taken=taken, software="Lightroom", size=size, tint=tint)
            query = f"name=x.jpg&format=text&version={SHORTCUT_VERSIONS['Send to Kira']}"
            return self.request("POST", f"/api/ipad/receive?{query}", raw=edit.read_bytes()).decode()

        def view() -> dict:
            return self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]

        # With nothing better it is the Final, but the iPad hears about it right away.
        self.assertRegex(send(2048, 10), rf"^Saved Shot_edit1.jpg · {re.escape(warning)}")
        self.assertEqual((view()["final"], view()["small"]), ("Shot_edit1.jpg", ["Shot_edit1.jpg"]))
        self.assertEqual(send(3600, 20), "Saved Shot_edit2.jpg")
        self.assertEqual(view()["final"], "Shot_edit2.jpg")
        self.assertIn(warning, send(2048, 40))
        self.assertEqual((view()["final"], view()["small"]), ("Shot_edit2.jpg", ["Shot_edit1.jpg", "Shot_edit3.jpg"]))
        self.assertEqual([m.name for m in archives.plan(self.app.library)[0].members][0], "Finals/Shot_edit2.jpg")

        # A tight crop has few pixels too, but nobody shrank it.
        self.assertEqual(send(1500, 50, 900), "Saved Shot_edit4.jpg")
        self.assertEqual(view()["final"], "Shot_edit4.jpg")
        # Choosing the small one by hand still works.
        self.request("POST", f"/api/shoots/{shoot_id}/final", {"photo_id": photo_id, "name": "Shot_edit3.jpg"})
        self.assertEqual(view()["final"], "Shot_edit3.jpg")

    def test_a_small_export_of_a_small_photo_is_an_ordinary_edit(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Shot.JPG", taken=taken, size=(2048, 1365))
        self.import_card("Trip")
        edit = make_photo(self.temp / "edit.jpg", taken=taken, software="Lightroom", size=(2048, 1365), tint=20)
        self.assertFalse(self.request("POST", "/api/ipad/receive?name=x.jpg", raw=edit.read_bytes())["small"])

    def test_clean_up_waits_until_google_photos_has_the_final(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Shot.JPG", taken=taken)
        shoot_id = self.import_card("Trip")["shoot_id"]
        photos, fake = self.app.photos, FakeWeb()
        photos.web = fake
        folder = self.app.library.shoot(shoot_id)["path"]

        def edit(tint: int) -> Path:
            export = make_photo(self.temp / "edit.jpg", taken=taken, software="Lightroom", tint=tint)
            return folder / self.request("POST", "/api/ipad/receive?name=x.jpg", raw=export.read_bytes())["file"]

        fake.hold(folder / "Shot.JPG")
        fake.hold(edit(20))
        second = edit(40)
        # The first edit is the only one Google Photos shows, so hiding it would leave the photo without any.
        self.assertEqual(photos.cleanup_plan()["items"], [])
        fake.hold(second)
        items = photos.cleanup_plan()["items"]
        self.assertEqual({item["name"] for item in items}, {"Shot.JPG", "Shot_edit1.jpg"})

        # A list from before a newer edit arrived must not hide them either.
        third = edit(60)
        keys = [item["media_key"] for item in items]
        with self.assertRaisesRegex(KiraError, "Find copies again"):
            photos.cleanup_apply(keys)
        self.assertEqual(fake.archived, [])
        fake.hold(third)
        self.assertEqual(photos.cleanup_apply(keys), {"trash": 0, "archive": 2, "reject": 0})

        # A rejected photo has no Final to wait for.
        photo_id = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]["id"]
        self.request("POST", f"/api/shoots/{shoot_id}/reject", {"photo_ids": [photo_id], "rejected": True})
        self.assertTrue(photos.cleanup_plan()["items"])

    def test_tidy_up_only_trashes_what_no_phone_holds(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Shot.JPG", taken=taken)
        make_photo(self.card / "Miss.JPG", taken="2026:07:01 11:00:00", seed=3)
        shoot_id = self.import_card("Trip")["shoot_id"]
        library, photos, fake = self.app.library, self.app.photos, FakeWeb()
        photos.web = fake
        state = library.state
        folder = library.shoot(shoot_id)["path"]
        by_stem = {photo["stem"]: photo for photo in library.shoots[shoot_id]["photos"].values()}

        def edit(tint: int, *, uploaded: bool = True, **google: bool) -> str:
            export = make_photo(self.temp / "edit.jpg", taken=taken, software="Lightroom", tint=tint)
            name = self.request("POST", "/api/ipad/receive?name=x.jpg", raw=export.read_bytes())["file"]
            digest = hashlib.sha256((folder / name).read_bytes()).hexdigest()
            if uploaded:
                state.execute("INSERT INTO gphotos_uploads VALUES (?,'id',NULL,'now')", (digest,))
            return fake.hold(folder / name, app_upload=uploaded, **google), digest

        ours, ours_sha = edit(10)
        on_ipad, on_ipad_sha = edit(20)
        state.execute("INSERT INTO ipad_replacements VALUES ('item',?,'verified',1)", (on_ipad_sha,))
        shared, _ = edit(30, shared=True)
        favorite, _ = edit(40, favorite=True)
        from_phone, _ = edit(50, uploaded=False)
        final, _ = edit(60, uploaded=False)
        self.request("POST", f"/api/shoots/{shoot_id}/reject", {"photo_ids": [by_stem["Miss"]["id"]], "rejected": True})
        miss = fake.hold(folder / "_rejects" / "Miss.JPG")

        # Google's file search never returns a photo it compressed. The last scan still lists it.
        original = google_hash_of(folder / "Shot.JPG")
        state.execute(
            """INSERT INTO gp_items (media_key, dedup_key, thumbnail_url, width, height, video, archived, owned, seen_at)
               VALUES ('m-small',?,'',640,480,0,0,1,'now')""",
            (dedup_key_of(original),),
        )

        def actions() -> dict[str, str]:
            return {item["media_key"]: item["action"] for item in photos.cleanup_plan()["items"]}

        # With the Final itself archived, every other version is all the timeline has.
        fake.archived = [final]
        self.assertEqual(actions(), {miss: "reject"})
        fake.archived = []
        # A compressed Final is no reason to give up a better file.
        fake.states[final]["original_quality"] = False
        self.assertEqual(actions()[ours], "archive")
        fake.states[final]["original_quality"] = True
        expected = {ours: "trash", on_ipad: "archive", shared: "archive", from_phone: "archive", "m-small": "archive"}
        self.assertEqual(actions(), {**expected, miss: "reject"})

        # Saved to the iPad after the list was made: the trash would reach the iPad too.
        state.execute("INSERT INTO ipad_replacements VALUES ('item',?,'verified',1)", (ours_sha,))
        with self.assertRaisesRegex(KiraError, "Find copies again"):
            photos.cleanup_apply([ours])
        self.assertEqual((fake.trashed, fake.archived), ([], []))
        state.execute("DELETE FROM ipad_replacements WHERE edit_sha=?", (ours_sha,))

        everything = [item["media_key"] for item in self.request("GET", "/api/photos/cleanup")["items"]]
        done = self.wait(self.request("POST", "/api/photos/cleanup/apply", {"media_keys": everything}))
        self.assertEqual(done["result"], {"trash": 1, "archive": 4, "reject": 1})
        self.assertEqual((fake.trashed, fake.albums), ([ours], {"Rejects": [miss]}))
        self.assertEqual(set(fake.archived), {on_ipad, shared, from_phone, "m-small", miss})
        self.assertEqual(self.request("GET", "/api/photos/cleanup")["items"], [])
        self.assertEqual(actions(), {})
        self.assertNotIn(favorite, fake.archived)
        # Chosen as the Final again later, the trashed edit has to be uploaded again.
        self.assertFalse(state.execute("SELECT 1 FROM gphotos_uploads WHERE sha256=?", (ours_sha,)))

    def test_ipad_auto_backup_keeps_one_uploader_in_both_orders(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Shot.JPG", taken=taken, size=(3600, 2400))
        shoot_id = self.import_card("Trip")["shoot_id"]
        lib = self.app.library
        shoot = lib.shoots[shoot_id]
        photo = next(iter(shoot["photos"].values()))
        photos = self.app.photos
        fake = FakeWeb()
        photos.web = fake
        setting = "/api/photos/ipad-auto-backup"
        with self.assertRaises(urllib.error.HTTPError) as invalid:
            self.request("POST", setting, {"enabled": "false"})
        self.assertEqual(invalid.exception.code, 400)
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [photo["id"]]})
        item = self.app.outbox.items("waiting")[0]
        with patch("kira.ipad.utc_now", return_value=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()):
            self.app.outbox.confirm_photos(item["id"], item["file_name"])
        self.app.outbox.set_replace_mode("fast")
        self.request("POST", setting, {"enabled": True})

        def receive(width):
            edit = make_photo(self.temp / "edit.jpg", taken=taken, software="Lightroom", size=(width, width * 2 // 3))
            result = self.request("POST", "/api/ipad/receive?name=Shot.jpg", raw=edit.read_bytes())
            return shoot["path"] / result["file"]

        with patch.object(photos, "_upload_new", side_effect=AssertionError("iPad edit sent twice")):
            small = receive(2048)
            self.assertEqual(photos.pending_finals()[0], [])
            self.assertEqual(photos.status()["waiting_for_ipad"], 1)
            self.assertEqual(photos.upload_finals()["waiting_for_ipad"], [{"shoot": "Trip", "file": small.name}])
            self.assertFalse(fake.albums)
            self.assertEqual(self.app.outbox.replacement_window()["count"], 0)
            self.assertEqual(self.app.outbox.replacement_candidates(), {})
            self.assertEqual(self.app.outbox.replacement_plan()[0]["status"], "waiting_full_size")
            lib.set_final(shoot_id, photo["id"], small.name)
            self.assertEqual(self.app.outbox.replacement_window()["count"], 1)
            with patch.object(fake, "status", return_value={"connected": False}):
                self.assertEqual(photos.upload_finals()["uploaded"], 0)
            lib.set_final(shoot_id, photo["id"], None)

            # A pre-existing small backup must stay in albums until the replacement arrives.
            fake.hold(small)
            self.assertEqual(photos.upload_finals()["added"], 2)
            large = receive(3600)
            self.assertEqual(self.app.outbox.replace_mode(), "exact")
            self.assertEqual(self.app.outbox.replacement_window()["count"], 1)
            self.assertEqual(photos.upload_finals()["removed"], 0)
            self.assertEqual(fake.albums["★ All Finals"], ["d-0"])
            self.assertIn("Finals/" + large.name, [m.name for m in archives.plan(lib)[0].members])
            fake.hold(large)
            self.assertEqual(photos.check_ipad_backups(Task("check", "check"))["confirmed"], 1)
            self.assertEqual(photos.status()["waiting_for_ipad"], 0)
            result = photos.upload_finals()
            self.assertEqual((result["uploaded"], result["added"], result["removed"]), (0, 2, 2))
            self.assertEqual(fake.albums["★ All Finals"], ["d-1"])
            self.assertEqual(photos.upload_finals()["added"], 0)
            self.assertEqual(fake.archived, [])

        self.request("POST", setting, {"enabled": False})
        self.assertEqual(self.app.outbox.replace_mode(), "fast")

    def test_ipad_auto_backup_does_not_block_desktop_uploads(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "One.JPG", taken="2026:07:01 10:00:00")
        make_photo(self.card / "Two.JPG", taken="2026:07:01 10:10:00", seed=1)
        shoot_id = self.import_card("Trip")["shoot_id"]
        lib = self.app.library
        for photo in lib.shoots[shoot_id]["photos"].values():
            lib.set_final(shoot_id, photo["id"], photo["files"][0]["name"])
        edit = make_photo(self.temp / "edit.jpg", taken="2026:07:01 10:00:00", software="Lightroom", tint=30)
        result = self.request("POST", "/api/ipad/receive?name=One.jpg", raw=edit.read_bytes())
        photo = next(p for p in lib.shoots[shoot_id]["photos"].values() if p["stem"] == "One")
        lib.set_final(shoot_id, photo["id"], result["file"])
        photos = self.app.photos
        self.assertEqual(len(photos.pending_finals()[0]), 2)
        lib.set_ipad_auto_backup(True)
        with patch.object(photos, "_upload_new") as upload:
            report = photos.upload_finals()
            self.assertEqual([r["name"] for _, _, r in upload.call_args.args[0]], ["Two.JPG"])
            self.assertEqual(len(report["waiting_for_ipad"]), 1)
        lib.set_ipad_auto_backup(False)
        self.assertEqual(len(photos.pending_finals()[0]), 2)

    def test_ipad_archive_waits_for_larger_visible_final_and_skips_changed_edits(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "Shot.JPG", taken="2026:07:01 10:00:00")
        shoot_id = self.import_card("Trip")["shoot_id"]
        library = self.app.library
        shoot = library.shoots[shoot_id]
        photo = next(iter(shoot["photos"].values()))
        photos = self.app.photos
        fake = FakeWeb()
        photos.web = fake
        fake.status = lambda: {"account": "owner", "connected": True}
        task = Task("test", "iPad archive")
        state = library.state
        state.execute("INSERT INTO outbox VALUES ('item',?,?,'Shot.JPG','sent','now','now')", (shoot_id, photo["id"]))

        def edit(number, width, color):
            path = shoot["path"] / f"Shot_edit{number}.jpg"
            Image.new("RGB", (width, width), color).save(path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            photo["files"].append(
                dict(name=path.name, role="edit", edit=number, source="ipad", width=width, height=width, sha256=digest)
            )
            return path, digest

        small, old_sha = edit(1, 500, "red")
        large, new_sha = edit(2, 1500, "red")
        fake.hold(small)
        state.execute("INSERT INTO gphotos_uploads VALUES (?,'id',NULL,'now')", (old_sha,))
        state.execute("INSERT INTO ipad_replacements VALUES ('item',?,'verified',1)", (new_sha,))
        self.assertFalse(photos.ipad_archive_enabled("owner"))
        with patch.object(self.app, "check_ipad_backups") as check:
            self.request("POST", "/api/photos/ipad-archive", {"enabled": True})
            check.assert_called_once()
        self.assertFalse(photos.ipad_archive_enabled("other"))
        self.assertEqual(photos.archive_ipad_previews(task)["archived"], 0)
        fake.hold(large)
        photo["final"] = small.name
        self.assertEqual(photos.archive_ipad_previews(task)["archived"], 0)
        photo["final"] = None
        different, changed_sha = edit(3, 1500, "blue")
        fake.hold(different)
        state.execute("INSERT INTO ipad_replacements VALUES ('item',?,'verified',1)", (changed_sha,))
        self.assertEqual(photos.archive_ipad_previews(task)["archived"], 0)
        photo["final"] = large.name

        def archive(batch, account, still_valid):
            self.assertEqual(account, "owner")
            self.assertTrue(still_valid(batch))
            photo["final"] = small.name
            self.assertFalse(still_valid(batch))
            photo["final"] = large.name
            return fake.archive([p["old"] for p in batch])

        fake.archive_ipad_previews = archive
        self.assertEqual(photos.archive_ipad_previews(task)["archived"], 1)
        self.assertEqual(photos.archive_ipad_previews(task)["archived"], 0)
        self.assertEqual(fake.archived, ["m-0"])
        self.assertTrue(photos._present(old_sha)["archived"])
        self.assertFalse(photos._present(new_sha)["archived"])
        self.request("POST", "/api/photos/ipad-archive", {"enabled": False})
        self.assertFalse(photos.ipad_archive_enabled("owner"))

    def test_phone_check_is_independent_of_drive_selection(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "IMG_0001.JPG", taken="2026:07:02 09:00:00", make="Apple", model="iPhone 15 Pro", seed=3)
        shoot_id = self.import_card("Phone")["shoot_id"]
        photo_path = self.app.library.shoot(shoot_id)["path"] / "IMG_0001.JPG"
        self.assertEqual(archives.plan(self.app.library), [])

        fake = FakeWeb()
        fake.hold(photo_path)
        self.app.photos.web = fake
        result = self.app.photos.check()
        self.assertEqual(result["present"], 1)
        self.assertEqual(archives.plan(self.app.library), [])

        # A cancelled or unreadable check cannot mark unexamined files absent.
        task = Task("check", "Check")
        task.cancelled.set()
        self.assertTrue(self.app.photos.check(task)["cancelled"])
        with patch.object(self.app.photos, "_google_hash", side_effect=OSError("unavailable")):
            with self.assertRaises(KiraError):
                self.app.photos.check()
        self.assertEqual(archives.plan(self.app.library), [])

        # A phone original is never uploaded again as a Final.
        shoot = self.request("GET", f"/api/shoots/{shoot_id}")
        photo_id = shoot["photos"][0]["id"]
        self.request("POST", f"/api/shoots/{shoot_id}/final", {"photo_id": photo_id, "name": "IMG_0001.JPG"})
        self.assertEqual(self.app.photos.pending_finals()[0], [])
        [archive] = archives.plan(self.app.library)
        self.assertEqual([m.name for m in archive.members], ["Finals/IMG_0001.JPG"])

    def test_move_photos_keeps_live_pairs_and_renames_on_stem_collision(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "IMG_5085.JPG", taken="2026:02:11 17:44:18", make="Apple", model="iPhone 15 Pro", seed=1)
        make_photo(self.card / "IMG_5102.JPG", taken="2026:02:19 13:25:43", make="Apple", model="iPhone 15 Pro", seed=2)
        (self.card / "IMG_5085.MOV").write_bytes(b"live-clip")
        london_id = self.import_card("London")["shoot_id"]
        dest = self.request("POST", "/api/shoots", {"name": "Nott", "year": "2026"})
        make_photo(self.temp / "existing.JPG", taken="2026:01:01 10:00:00", make="Apple", model="iPhone 15 Pro", seed=3)
        self.app.library.ingest_file(
            self.temp / "existing.JPG", dest["id"], source_kind="upload", original_name="IMG_5085.JPG"
        )

        london = self.request("GET", f"/api/shoots/{london_id}")
        photo_ids = [photo["id"] for photo in london["photos"] if photo["stem"] in {"IMG_5085", "IMG_5102"}]
        self.assertEqual(len(photo_ids), 2)
        result = self.request(
            "POST", f"/api/shoots/{london_id}/move", {"photo_ids": photo_ids, "dest_shoot_id": dest["id"]}
        )
        self.assertEqual(result["moved"], 2)
        self.assertEqual(result["dest_shoot_id"], dest["id"])

        london = self.request("GET", f"/api/shoots/{london_id}")
        nott = self.request("GET", f"/api/shoots/{dest['id']}")
        self.assertEqual(london["photo_count"], 0)
        self.assertEqual({photo["stem"] for photo in nott["photos"]}, {"IMG_5085", "IMG_5085-2", "IMG_5102"})
        moved = next(photo for photo in nott["photos"] if photo["stem"] == "IMG_5085-2")
        self.assertEqual({record["role"] for record in moved["files"]}, {"original", "live"})
        self.assertEqual(moved["origin"], "phone")
        london_dir = self.app.library.shoot(london_id)["path"]
        nott_dir = self.library_root / "2026" / "Nott"
        self.assertFalse((london_dir / "IMG_5085.JPG").exists())
        self.assertFalse((london_dir / "IMG_5085.MOV").exists())
        self.assertTrue((nott_dir / "IMG_5085-2.JPG").exists())
        self.assertTrue((nott_dir / "IMG_5085-2.MOV").exists())
        self.assertTrue((nott_dir / "IMG_5102.JPG").exists())

    def test_skipped_google_photos_items_leave_the_default_view_and_downloads(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index = self.app.gphotos_index
        index.web = FakeWeb()
        index.state.executemany(
            """INSERT INTO gp_items (media_key, file_name, size, taken_ms, local_time, dedup_key, thumbnail_url,
                                     width, height, video, archived, owned, seen_at, status)
               VALUES (?,?,10,0,?,?,?,0,0,0,0,1,'now',?)""",
            [
                ("shot", "Screenshot.PNG", "2026:03:01 10:00:00", "d1", "https://lh3.example/shot", "missing"),
                ("keep", "IMG_1.JPG", "2026:03:01 09:00:00", "d2", "https://lh3.example/keep", "missing"),
                ("known", "IMG_2.JPG", "2026:02:01 09:00:00", "d3", "https://lh3.example/known", "library"),
            ],
        )
        index.state.set("gp_index_scanned_at", "now")

        # Items already in the library can't be skipped; unknown keys are ignored.
        changed = self.request("POST", "/api/gphotos/skip", {"media_keys": ["shot", "known", "gone"]})
        self.assertEqual(changed, {"changed": 1})
        listing = index.listing("all")
        self.assertEqual([item["media_key"] for item in listing["items"]], ["keep", "known"])
        self.assertEqual((listing["total_missing"], listing["totals"]["skipped"]), (1, 1))
        march = next(month for month in listing["months"] if month["month"] == "2026-03")
        self.assertEqual((march["missing"], march["skipped"], march["cover"]), (1, 1, "keep"))
        skipped = index.listing("all", "skipped")["items"]
        self.assertEqual([(item["media_key"], item["selectable"]) for item in skipped], [("shot", False)])
        self.assertEqual(index.listing("all", kind="photo")["total_missing"], 1)
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.request("POST", "/api/gphotos/import", {"shoot_name": "Trip", "media_keys": ["shot"]})
        self.assertEqual(refused.exception.code, 409)

        # The mark outlives the snapshot a rescan replaces.
        rows = [dict(row) for row in index.state.execute("SELECT * FROM gp_items")]
        for row in rows:
            row["video"], row["archived"], row["owned"] = bool(row["video"]), bool(row["archived"]), True
        index._store(rows)
        self.assertEqual(index.listing("all", "skipped")["items"][0]["media_key"], "shot")

        self.request("POST", "/api/gphotos/skip", {"media_keys": ["shot"], "skipped": False})
        self.assertEqual(index.listing("all")["total_missing"], 2)
        with self.assertRaises(urllib.error.HTTPError) as invalid:
            self.request("POST", "/api/gphotos/skip", {"media_keys": []})
        self.assertEqual(invalid.exception.code, 400)

    def test_google_photos_items_are_matched_to_the_library_without_downloads(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        for number in (1, 2, 4):
            make_photo(
                self.card / f"IMG_000{number}.JPG", taken=f"2026:07:02 09:0{number}:00", make="Apple", seed=number
            )
        shoot_id = self.import_card("Phone")["shoot_id"]
        shoot_dir = self.app.library.shoot(shoot_id)["path"]

        def item(key, name, taken, size, dedup):
            return {
                "media_key": key,
                "dedup_key": dedup,
                "taken_ms": 0,
                "local_time": taken,
                "thumbnail_url": f"https://lh3.example/{key}",
                "width": 640,
                "height": 480,
                "video": False,
                "archived": False,
                "owned": True,
                "details": {"file_name": name, "size": size, "original_quality": True},
            }

        exact = shoot_dir / "IMG_0001.JPG"
        confirmed = shoot_dir / "IMG_0004.JPG"
        items = [
            # Same bytes; the dedup key is the file's SHA-1.
            item(
                "g1", "IMG_0001.JPG", "2026:07:02 09:01:00", exact.stat().st_size, dedup_key_of(google_hash_of(exact))
            ),
            # Same capture as IMG_0002 but other bytes (e.g. HEIC on the phone, JPEG in the library).
            item("g2", "IMG_0002.HEIC", "2026:07:02 09:02:01", 999, "other"),
            # Not in the library at all.
            item("g3", "IMG_0003.HEIC", "2026:07:02 09:03:00", 1234, "new"),
            # Same bytes, but the dedup key isn't a plain SHA-1; Google confirms the hash instead.
            item("g4", "IMG_0004.JPG", "2026:07:02 09:04:00", confirmed.stat().st_size, "opaque"),
        ]
        fake = FakeWeb()
        fake.held[google_hash_of(confirmed)] = {"media_key": "g4", "dedup_key": "opaque"}
        fake.library_items = lambda progress=None, cancelled=None: [
            {k: v for k, v in entry.items() if k != "details"} for entry in items
        ]
        fake.media_details = lambda keys, progress=None, cancelled=None: {
            entry["media_key"]: entry["details"] for entry in items if entry["media_key"] in keys
        }
        self.app.photos.web = fake
        self.app.gphotos_index.web = fake

        result = self.wait(self.request("POST", "/api/gphotos/scan"))
        self.assertEqual(result["state"], "done", result.get("error"))
        self.assertEqual(
            (result["result"]["library"], result["result"]["similar"], result["result"]["missing"]), (2, 1, 1)
        )

        index = self.request("GET", "/api/gphotos/index?month=2026-07")
        self.assertEqual(index["months"][0]["month"], "2026-07")
        status = {entry["media_key"]: entry for entry in index["items"]}
        self.assertEqual(status["g1"]["match"]["shoot_id"], shoot_id)
        self.assertEqual((status["g2"]["status"], status["g2"]["match"]["file"]), ("similar", "IMG_0002.JPG"))
        self.assertEqual(status["g3"]["status"], "missing")
        self.assertEqual(status["g4"]["status"], "library")
        missing = self.request("GET", "/api/gphotos/index?month=all&status=missing")["items"]
        self.assertEqual([entry["media_key"] for entry in missing], ["g3"])

        # Thumbnails come through Kira's session, once, and only for scanned items.
        fetched = []
        source = BytesIO()
        Image.new("RGB", (400, 400), "teal").save(source, "PNG")
        fake.thumbnail = lambda url, size: fetched.append((url, size)) or source.getvalue()
        for _ in range(2):
            tile = self.request("GET", "/api/gphotos/thumbnail?key=g1&size=400")
            with Image.open(BytesIO(tile)) as image:
                self.assertEqual((image.format, image.size), ("JPEG", (400, 400)))
        self.assertEqual(fetched, [("https://lh3.example/g1", 400)])
        self.request("GET", "/api/gphotos/thumbnail?key=g1&size=1600")
        self.assertEqual(fetched[-1], ("https://lh3.example/g1", 1600))
        cleared = self.request("POST", "/api/preview-cache", {"action": "clear", "bucket": "google_grid"})
        self.assertEqual(cleared["buckets"]["google_grid"]["count"], 0)
        self.assertEqual(cleared["buckets"]["google_large"]["count"], 1)
        self.request("GET", "/api/gphotos/thumbnail?key=g1&size=400")
        self.assertEqual(self.request("GET", "/api/preview-cache")["buckets"]["google_grid"]["count"], 0)
        self.assertFalse((self.data / "gphotos-thumbnails").exists())
        with self.assertRaises(urllib.error.HTTPError) as unknown:
            self.request("GET", "/api/gphotos/thumbnail?key=..%5C..%5Cconfig&size=400")
        self.assertEqual(unknown.exception.code, 404)

        # Failures and cancellation after the timeline arrives must not publish a partial snapshot.
        original = self.app.gphotos_index.listing("all")
        items[0]["dedup_key"] = "changed"
        del items[2]
        with patch.object(fake, "media_details", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.app.gphotos_index.scan()
        self.assertEqual(self.app.gphotos_index.listing("all"), original)
        task = Task("scan", "Scan")
        with patch.object(fake, "lookup_hashes", side_effect=lambda hashes: task.cancelled.set() or {}):
            self.assertTrue(self.app.gphotos_index.scan(task)["cancelled"])
        self.assertEqual(self.app.gphotos_index.listing("all"), original)

        # A later scan forgets items deleted from Google Photos.
        self.wait(self.request("POST", "/api/gphotos/scan"))
        self.assertEqual(self.request("GET", "/api/gphotos/index")["totals"]["items"], 3)

    def test_download_scanned_photos_to_a_shoot_without_changing_google(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index = self.app.gphotos_index
        index.web = fake = FakeWeb()
        data = make_photo(self.card / "photo.jpg", taken="2025:12:05 07:02:12").read_bytes()
        image = BytesIO()
        Image.new("RGB", (123, 99), "red").save(image, format="PNG")
        payloads = {"a": data, "b": image.getvalue(), "fail": data}
        items = [
            {
                "media_key": key,
                "file_name": "other.png" if key == "b" else f"{key}.jpg",
                "dedup_key": f"d-{key}",
                "size": len(payloads.get(key, data)),
                "original_quality": key != "b",
                "taken_ms": 0,
                "local_time": "2025:12:06 12:00:00",
                "video": key == "video",
                "thumbnail_url": "",
                "width": 123,
                "height": 99,
                "owned": True,
                "archived": False,
                "status": "library" if key == "known" else "similar" if key == "a" else "missing",
                "match": None,
            }
            for key in ("a", "b", "fail", "known", "video")
        ]
        index._store(items)
        seen = []

        def fetch(item, url, path, cancelled, **_):
            key = item["media_key"]
            seen.append(key)
            path.write_bytes(payloads[key])
            if key == "fail":
                raise GooglePhotosWebError("Interrupted")
            return hashlib.sha256(payloads[key]).hexdigest(), key == "a"

        fake.original_batches = lambda items, cancelled: [[(item, "test") for item in items]]
        fake.download_original = fetch
        body = {"shoot_name": "December", "year": "2025"}
        for keys in ([], ["unknown"], ["video"], ["known"], "a"):
            with self.assertRaises(urllib.error.HTTPError):
                self.request("POST", "/api/gphotos/import", {**body, "media_keys": keys})
        self.assertFalse(self.app.library.shoots)
        done = self.wait(
            self.request("POST", "/api/gphotos/import", {**body, "media_keys": ["a", "a", "known", "fail", "b"]})
        )
        self.assertEqual(done["state"], "done", done.get("error"))
        r = done["result"]
        self.assertCountEqual(seen, ["a", "b", "fail"])
        self.assertEqual(r["completed"], ["a", "b"])
        self.assertEqual(r["counts"], {"new": 2})
        self.assertEqual(r["failed"], [{"name": "fail.jpg", "error": "Interrupted"}])
        self.assertEqual(fake.archived, [])
        self.assertEqual(fake.albums, {})
        folder = self.library_root / "2025" / "December"
        self.assertEqual((folder / "a.jpg").read_bytes(), data)
        self.assertEqual((folder / "other.png").read_bytes(), payloads["b"])
        self.assertEqual(list(self.app.library.staging_path("x.jpg").parent.iterdir()), [])
        shoot = self.request("GET", f"/api/shoots/{r['shoot_id']}")
        self.assertEqual(
            sorted(p["capture_time"] for p in shoot["photos"]), ["2025:12:05 07:02:12", "2025:12:06 12:00:00"]
        )
        self.assertEqual(index.listing()["totals"]["library"], 3)
        self.assertEqual([row["media_key"] for row in index.state.execute("SELECT media_key FROM gphotos")], ["a"])
        # The download receipt also survives a rescan of recompressed media.
        self.assertEqual(index._match(items[:2])["library"], 2)
        fake.download_original = lambda item, url, path, cancelled, **_: fetch(items[0], url, path, cancelled)
        retry = self.wait(
            self.request("POST", "/api/gphotos/import", {"shoot_id": r["shoot_id"], "media_keys": ["fail"]})
        )
        self.assertEqual(retry["result"]["counts"], {"duplicate": 1})
        self.assertEqual(len(self.app.library.shoots), 1)

    def test_grid_filters_previews_and_imports_video_alongside_a_same_name_photo(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index = self.app.gphotos_index
        still = make_photo(self.temp / "pair.JPG", taken="2026:01:01 00:00:00")
        clip = self.temp / "pair.MP4"
        with av.open(str(clip), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
            frame = av.VideoFrame.from_image(Image.new("RGB", (64, 48), "blue"))
            container.mux(stream.encode(frame))
            container.mux(stream.encode())
        items = [
            {
                "media_key": key,
                "file_name": path.name,
                "dedup_key": "upload-hash" if video else dedup_key_of(google_hash_of(path)),
                "size": path.stat().st_size - int(video) * 24,
                "original_quality": not video,
                "taken_ms": 0,
                "local_time": "2026:01:01 00:00:00",
                "video": video,
                "thumbnail_url": f"https://lh3.googleusercontent.com/{key}",
                "width": 64,
                "height": 48,
                "owned": True,
                "archived": False,
                "status": "missing",
                "match": None,
            }
            for key, path, video in [("still", still, False), ("clip", clip, True)]
        ]
        index._store(items)
        media = {"still": still.read_bytes(), "clip=dv": clip.read_bytes()}
        calls = []

        def get(url, **kwargs):
            key = url.rsplit("/", 1)[1]
            calls.append(key)
            data = media[key]
            response = BytesIO(data)
            response.status_code = 200
            response.headers = {
                "Content-Type": "video/mp4" if key == "clip=dv" else "image/jpeg",
                "Content-Length": str(len(data)),
            }
            response.iter_content = lambda size: iter([data])
            return response

        def links(entries, cancelled):
            return [[(item, item["thumbnail_url"] + ("=dv" if item["video"] else "")) for item in entries]]

        with (
            patch.object(index.web, "status", return_value={"connected": True}),
            patch.object(index.web, "refresh_session"),
            patch.object(index.web, "_media_session") as session,
            patch.object(index.web, "original_batches", links),
        ):
            session.return_value.get.side_effect = get
            videos = self.request("GET", "/api/gphotos/index?kind=video&month=all&status=missing")
            self.assertEqual(videos["total_missing"], 2)
            self.assertEqual(videos["months"][0]["items"], 1)
            self.assertEqual([(v["media_key"], v["selectable"]) for v in videos["items"]], [("clip", True)])
            photos = self.request("GET", "/api/gphotos/index?kind=photo&month=2026-01")
            self.assertEqual([v["media_key"] for v in photos["items"]], ["still"])
            self.assertEqual(calls, [])
            for key in ("still", "unknown"):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.request("GET", f"/api/gphotos/video?key={key}")
                self.assertEqual(caught.exception.code, 404)
            self.assertEqual(self.request("GET", "/api/gphotos/video?key=clip"), media["clip=dv"])
            self.assertFalse(self.app.library.shoots)
            result = self.wait(
                self.request(
                    "POST",
                    "/api/gphotos/import",
                    {"media_keys": ["still", "clip"], "year": "2026", "shoot_name": "Together"},
                )
            )
            self.assertEqual(result["state"], "done", result.get("error"))
            report = result["result"]
            self.assertEqual(report["failed"], [])
            self.assertEqual(report["completed"], ["still", "clip"])
            self.assertEqual(report["counts"], {"new": 2})
            self.assertCountEqual(calls, ["still", "clip=dv", "clip=dv"])
            shoot = self.request("GET", f"/api/shoots/{report['shoot_id']}")
            self.assertCountEqual([entry["kind"] for entry in shoot["photos"]], ["photo", "video"])
            self.assertEqual(index._match(items)["library"], 2)
            self.assertFalse(index.listing("all", kind="video")["items"][0]["selectable"])
            self.assertFalse(index.state.execute("SELECT * FROM gphotos WHERE media_key='clip'"))

    def google_items(self, *paths: Path) -> list[dict]:
        """Scanned Google Photos items for ``paths``, as the index stores them."""
        return [
            {
                "media_key": path.stem,
                "file_name": path.name,
                "dedup_key": dedup_key_of(google_hash_of(path)),
                "size": path.stat().st_size,
                "original_quality": True,
                "taken_ms": 0,
                "local_time": "2025:12:05 07:02:12",
                "video": False,
                "thumbnail_url": "",
                "width": 640,
                "height": 480,
                "owned": True,
                "archived": False,
                "status": "missing",
                "match": None,
            }
            for path in paths
        ]

    def test_google_import_downloads_in_parallel_and_files_albums_only_on_request(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index, photos = self.app.gphotos_index, self.app.photos
        index.web = photos.web = fake = FakeWeb()
        source = self.temp / "google"
        paths = [
            make_photo(source / f"IMG_010{n}.JPG", taken=f"2025:12:0{n + 1} 07:02:12", seed=n, make="Apple")
            for n in range(4)
        ]
        index._store(self.google_items(*paths))
        gate = threading.Barrier(2)

        def fetch(item, url, staged, cancelled, **_):
            gate.wait(timeout=4)
            shutil.copyfile(source / item["file_name"], staged)
            return hashlib.sha256(staged.read_bytes()).hexdigest(), True

        fake.original_batches = lambda items, cancelled: [[(item, "test") for item in items]]
        fake.download_original = fetch

        def download(*chosen: Path, **options) -> dict:
            body = {"media_keys": [path.stem for path in chosen], **options}
            done = self.wait(self.request("POST", "/api/gphotos/import", body))
            self.assertEqual(done["state"], "done", done.get("error"))
            self.assertEqual((done["result"]["failed"], done["result"]["counts"]), ([], {"new": 2}))
            self.assertCountEqual(done["result"]["completed"], body["media_keys"])
            return done["result"]

        report = download(*paths[:2], shoot_name="Phone", year="2025")
        self.assertNotIn("google", report)
        self.assertEqual((fake.archived, fake.albums), ([], {}))

        report = download(*paths[2:], shoot_id=report["shoot_id"], organize=True)
        self.assertEqual(report["google"], {"album": "Phone", "archived": 2, "error": None})
        self.assertEqual(sorted(fake.albums["Phone"]), ["IMG_0102", "IMG_0103"])
        self.assertEqual(sorted(fake.archived), ["IMG_0102", "IMG_0103"])
        for body in ({"media_keys": []}, {"media_keys": ["IMG_0100"]}, {"media_keys": ["unknown"]}):
            with self.assertRaises(urllib.error.HTTPError):  # nothing chosen, already here, not scanned
                self.request("POST", "/api/gphotos/import", {**body, "shoot_id": report["shoot_id"]})

    def test_google_live_photo_keeps_its_clip_and_checks_combined_size_before_filing(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index = self.app.gphotos_index
        index.web = fake = FakeWeb()
        still = make_photo(self.temp / "IMG_1050.JPG", taken="2025:12:05 07:02:12")
        video = b"motion"
        item = {
            "media_key": "live",
            "file_name": still.name,
            "dedup_key": dedup_key_of(google_hash_of(still)),
            "size": still.stat().st_size + len(video),
            "archived": False,
        }
        gate = threading.Barrier(2)

        def fetch(part, url, staged, cancelled, **_):
            gate.wait(timeout=4)
            data = video if part.get("motion") else still.read_bytes()
            staged.write_bytes(data)
            return hashlib.sha256(data).hexdigest(), bool(part.get("live"))

        fake.original_batches = lambda items, cancelled: [
            [({**items[0], "live": True}, "photo"), ({**items[0], "motion": True}, "clip")]
        ]
        fake.download_original = fetch
        task = Task("download", "Test")
        short = index.import_selected([{**item, "size": item["size"] + 1}], "", "Live", "2025", task)
        self.assertEqual(short["completed"], [])
        self.assertIn("Incomplete Live Photo", short["failed"][0]["error"])
        self.assertFalse(self.app.library.shoots)
        self.assertEqual(list(self.app.library.staging_path("x.jpg").parent.iterdir()), [])
        report = index.import_selected([item], "", "Live", "2025", task)
        self.assertEqual(report["completed"], ["live"])
        shoot = self.app.library.shoot(report["shoot_id"])
        self.assertEqual(len(shoot["photos"]), 1)
        photo = next(iter(shoot["photos"].values()))
        self.assertEqual([record["role"] for record in photo["files"]], ["original", "live"])
        self.assertEqual((shoot["path"] / "IMG_1050.MOV").read_bytes(), video)
        again = index.import_selected([item], shoot["id"], "", "", task)
        self.assertEqual(again["counts"], {"duplicate": 1})
        self.assertEqual(len(photo["files"]), 2)
        self.assertEqual(list(self.app.library.staging_path("x.jpg").parent.iterdir()), [])

    def test_the_file_path_of_a_picture_follows_the_file_on_disk(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        lib = self.app.library
        name = "Bến Thành & #1.JPG"
        source = make_photo(self.card / name, taken="2026:07:01 10:00:00")
        shoot_id = self.import_card()["shoot_id"]
        photo = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]
        picture = f"/api/shoots/{shoot_id}/photos/{photo['id']}/{urllib.parse.quote(photo['cover'])}"

        def path_of(shown: str) -> Path:
            url = urllib.parse.quote(f"{self.base}{shown}&token={self.token}", safe="")
            return Path(self.request("GET", f"/api/file-path?url={url}")["path"])

        folder = lib.shoot(shoot_id)["path"]
        self.assertEqual(path_of(f"{picture}/preview?size=1600"), folder / photo["cover"])
        self.assertEqual(path_of(f"{picture}?inline=1"), folder / photo["cover"])
        self.assertTrue((folder / photo["cover"]).is_file())
        self.request("POST", f"/api/shoots/{shoot_id}/reject", {"photo_ids": [photo["id"]], "rejected": True})
        rejected = path_of(f"{picture}/preview?size=480")
        self.assertNotEqual(rejected.parent, folder)
        self.assertTrue(rejected.is_file())

        on_card = urllib.parse.quote(str(source), safe="")
        self.assertEqual(path_of(f"/api/source/preview?size=480&path={on_card}"), source)
        self.assertEqual(path_of(f"/api/source/file?path={on_card}"), source)
        with patch.object(lib, "_classify_photo", return_value=lib._review([], "Test")):
            other = make_photo(self.temp / "Other.JPG", taken="2026:07:02 10:00:00", seed=3)
            review = lib.ingest_file(other, shoot_id, source_kind="upload")["review_id"]
        self.assertEqual(path_of(f"/api/review/{review}/preview?size=480"), lib.review_path(review))

        for elsewhere in ("/api/gphotos/thumbnail?size=400&key=k", "/media/kira_light.png?", f"{picture}x/preview?"):
            with self.subTest(elsewhere), self.assertRaises(urllib.error.HTTPError) as missing:
                path_of(elsewhere)
            self.assertEqual(missing.exception.code, 404)

    def test_review_keeps_live_photo_components_together(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        lib = self.app.library
        shoot_id = lib.create_shoot("Review", "2025")["id"]
        still = make_photo(self.temp / "IMG_2121.JPG", taken="2025:12:05 07:02:12")
        with patch.object(lib, "_classify_photo", return_value=lib._review([], "Test")):
            result = lib.ingest_file(still, shoot_id, source_kind="gphotos")
        clip = lib.staging_path("clip.MOV")
        clip.write_bytes(b"motion")
        lib.file_live_video(result, clip, hashlib.sha256(b"motion").hexdigest(), {"kind": "video"})
        waiting = lib.review_path(result["review_id"]).with_suffix(".MOV")
        self.assertTrue(waiting.exists())
        resolved = lib.resolve_review(result["review_id"], "new")
        owner, photo = lib.photo(shoot_id, resolved["photo_id"])
        self.assertEqual([record["role"] for record in photo["files"]], ["original", "live"])
        self.assertFalse(waiting.exists())
        self.assertEqual((owner["path"] / "IMG_2121.MOV").read_bytes(), b"motion")

    def test_a_failed_page_of_links_keeps_the_finished_downloads_and_allows_retry(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index = self.app.gphotos_index
        index.web = fake = FakeWeb()
        source = make_photo(self.temp / "first.jpg", taken="2025:12:05 07:02:12")
        items = [
            {"media_key": name, "dedup_key": name, "file_name": f"{name}.jpg", "archived": False}
            for name in ("first", "broken", "later")
        ]

        def links(items, cancelled):
            yield [(item, "test") for item in items[:2]]
            raise GooglePhotosWebError("Sign in again")

        def fetch(item, url, staged, cancelled, **_):
            if item["media_key"] == "broken":
                raise GooglePhotosWebError("Interrupted")
            shutil.copyfile(source, staged)
            return hashlib.sha256(staged.read_bytes()).hexdigest(), True

        fake.original_batches = links
        fake.download_original = fetch
        report = index.import_selected(items, "", "Mixed", "2025", Task("download", "Test"))
        self.assertEqual(report["error"], "Sign in again")
        self.assertEqual(report["completed"], ["first"])
        self.assertEqual(report["failed"], [{"name": "broken.jpg", "error": "Interrupted"}])
        self.assertEqual((self.library_root / "2025" / "Mixed" / "first.jpg").read_bytes(), source.read_bytes())
        self.assertEqual(list(self.app.library.staging_path("x.jpg").parent.iterdir()), [])

    def test_cancelled_grid_download_cleans_staging_and_does_not_create_shoot(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        index = self.app.gphotos_index
        index.web = fake = FakeWeb()

        def fetch(item, url, path, cancelled, **_):
            path.write_bytes(b"partial")
            cancelled.set()
            return "unused", False

        fake.original_batches = lambda items, cancelled: [[(item, "test") for item in items]]
        fake.download_original = fetch
        task = Task("download", "Test")
        report = index.import_selected([{"file_name": "photo.jpg", "media_key": "photo"}], "", "Unused", "2026", task)
        self.assertFalse(report["completed"])
        self.assertFalse(self.app.library.shoots)
        self.assertEqual(list(self.app.library.staging_path("x.jpg").parent.iterdir()), [])

    def test_drive_zip_backup_update_and_restore(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        original = make_photo(self.card / "DSC00010.JPG", taken="2026:07:03 08:00:00", seed=4)
        (self.card / "DSC00010.xmp").write_text("sidecar")
        shoot_id = self.import_card("Drive")["shoot_id"]
        drive = self.app.drive
        library = self.app.library
        shoot = library.shoot(shoot_id)
        photo = next(iter(shoot["photos"].values()))
        self.assertEqual(drive.status()["pending"], 0)
        edit = make_photo(self.temp / "edit.jpg", taken="2026:07:03 08:00:00", seed=4, tint=20)
        self.request("POST", "/api/ipad/receive?name=edit.jpg", raw=edit.read_bytes())
        status = self.request("GET", "/api/google/status")["drive"]
        self.assertEqual((status["pending"], status["finals"], status["unedited"]), (1, 1, 1))
        self.assertEqual(status["pending_bytes"], original.stat().st_size + edit.stat().st_size)
        saved = self.temp / "saved.zip"

        def upload(path, name, parent, digest, task=None):
            self.assertEqual((name, parent), ("Drive.zip", f"folder:{shoot['year']}"))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
            shutil.copyfile(path, saved)
            return "zip-id"

        drive._verify_root = lambda: None
        drive._folder = lambda relative: f"folder:{relative}"
        drive._upload = upload
        drive._check_remote = lambda previous: True
        self.assertEqual(drive.backup()["uploaded"], 1)
        self.assertEqual(drive.backup()["unchanged"], 1)
        self.assertEqual(drive.status()["pending"], 0)
        with zipfile.ZipFile(saved) as z:
            self.assertEqual(z.namelist(), ["Finals/DSC00010_edit1.jpg", "Unedited/DSC00010.JPG"])
            self.assertEqual(z.read("Unedited/DSC00010.JPG"), original.read_bytes())
            self.assertEqual(z.read("Finals/DSC00010_edit1.jpg"), edit.read_bytes())
        check = self.request("POST", "/api/import/check", {"source": str(self.card)})
        self.assertEqual(check["backed_up"], 1)
        self.assertFalse(check["safe_to_wipe"])  # sidecar was excluded

        edit2 = make_photo(self.temp / "edit2.jpg", taken="2026:07:03 08:00:00", seed=4, tint=60)
        self.request("POST", "/api/ipad/receive?name=edit2.jpg", raw=edit2.read_bytes())
        with patch.object(drive, "_upload_resumable", side_effect=OSError("interrupted")):
            self.assertEqual(len(drive.backup()["failed"]), 1)
        self.assertEqual(drive.status()["pending"], 1)

        def update(path, size, name, parent, digest, previous, task=None):
            self.assertEqual(previous["file_id"], "zip-id")
            return upload(path, name, parent, digest)

        drive._upload_resumable = update
        self.assertEqual(drive.backup()["updated"], 1)
        records = library.state.execute("SELECT member FROM drive_members ORDER BY member")
        self.assertEqual([r["member"] for r in records], ["Finals/DSC00010_edit2.jpg", "Unedited/DSC00010.JPG"])

        for name in ["DSC00010.JPG", "DSC00010_edit2.jpg"]:
            path = shoot["path"] / name
            path.chmod(0o666)
            path.unlink()
        library.rescan(shoot_id)
        self.assertTrue(drive.backup()["failed"])  # no downgrade to edit1 while edit2 is missing
        self.assertEqual(len(drive.missing()), 2)
        with patch.object(drive, "_download", return_value="bad"):
            self.assertEqual(len(drive.restore()["failed"]), 2)

        def download(file_id, path, **kwargs):
            self.assertEqual(file_id, "zip-id")
            shutil.copyfile(saved, path)
            return hashlib.sha256(path.read_bytes()).hexdigest()

        with patch.object(drive, "_download", side_effect=download) as fetch:
            self.assertEqual(drive.restore()["restored"], 2)
            fetch.assert_called_once()
        self.assertEqual((shoot["path"] / "DSC00010_edit2.jpg").read_bytes(), edit2.read_bytes())
        self.assertEqual((shoot["path"] / "DSC00010.JPG").read_bytes(), original.read_bytes())
        self.assertEqual(drive.missing(), [])
        self.assertEqual(library.effective_final(photo), "DSC00010_edit2.jpg")

    def test_card_export_optional_all_jpegs_and_reserve(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "DSC00010.JPG", taken="2026:07:03 08:00:00", seed=4)
        shoot = self.app.library.shoot(self.import_card("Card")["shoot_id"])
        destination = self.temp / "backup"
        destination.mkdir()
        body = {"folder": str(destination)}
        done = self.wait(self.request("POST", "/api/backup/card", body))
        self.assertEqual(done["result"]["written"], 0)
        body["all_jpegs"] = True
        with patch("kira.archives.shutil.disk_usage") as usage:
            usage.return_value.total = 1000000
            usage.return_value.free = 250000
            done = self.wait(self.request("POST", "/api/backup/card", body))
            self.assertIn("25%", done["error"])
            self.assertEqual(list(destination.iterdir()), [])
            usage.return_value.free = 950000
            done = self.wait(self.request("POST", "/api/backup/card", body))
            self.assertEqual(done["result"]["written"], 1)
            path = Path(done["result"]["folder"]) / shoot["year"] / "Card.zip"
            with zipfile.ZipFile(path) as z:
                self.assertEqual(z.namelist(), ["Unedited/DSC00010.JPG"])
            self.assertEqual(archives.export_card(self.app.library, destination, True)["unchanged"], 1)
            self.assertEqual(self.app.library.state.execute("SELECT * FROM drive_sources"), [])

    def test_deleting_a_shoot_moves_its_folder_to_the_trash(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "DSC00020.JPG", taken="2026:07:05 08:00:00", seed=6)
        shoot_id = self.import_card("Delete me")["shoot_id"]
        folder = self.app.library.shoot(shoot_id)["path"]
        self.assertTrue((folder / "DSC00020.JPG").exists())

        result = self.request("POST", f"/api/shoots/{shoot_id}/trash")
        self.assertEqual(result["trashed"], 2)  # the photo and the manifest
        self.assertFalse(folder.exists())
        self.assertTrue((Path(result["trash_folder"]) / "DSC00020.JPG").exists())
        self.assertNotIn(shoot_id, [shoot["id"] for shoot in self.request("GET", "/api/library")["shoots"]])
        self.assertEqual(len(self.request("GET", "/api/trash")["items"]), 2)

        # The same photo can be imported again, and a reopened library does not resurrect the shoot.
        self.assertEqual(self.import_card("Again")["counts"].get("new"), 1)
        self.app.library.open(self.library_root)
        self.assertEqual([shoot["name"] for shoot in self.app.library.shoots.values()], ["Again"])

        self.request("POST", "/api/trash/empty", {"confirm": True})
        self.assertFalse(Path(result["trash_folder"]).exists())

    def test_videos_show_a_frame_and_play_inline(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        self.card.mkdir(parents=True)
        with av.open(str(self.card / "C0001.MP4"), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
            for _ in range(5):
                frame = av.VideoFrame.from_image(Image.new("RGB", (64, 48), (200, 30, 30)))
                container.mux(stream.encode(frame))
            container.mux(stream.encode())
        shoot_id = self.import_card()["shoot_id"]

        video = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]
        self.assertEqual((video["kind"], video["cover"]), ("video", "C0001.MP4"))
        base = f"/api/shoots/{shoot_id}/photos/{video['id']}/C0001.MP4"
        preview = Image.open(BytesIO(self.request("GET", f"{base}/preview?size=480")))
        self.assertEqual(preview.size, (64, 48))
        self.assertGreater(preview.getpixel((32, 24))[0], 150)
        inline = self.request("GET", f"{base}?inline=1", headers={"Range": "bytes=0-9"})
        self.assertEqual(inline, (self.card / "C0001.MP4").read_bytes()[:10])

    def test_unfinal_and_to_edit_category(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_photo(self.card / "DSC00001.JPG", taken="2026:07:01 10:00:00", seed=1)
        make_photo(self.card / "DSC00002.JPG", taken="2026:07:01 10:05:00", seed=2)
        shoot_id = self.import_card()["shoot_id"]

        shoot = self.request("GET", f"/api/shoots/{shoot_id}")
        first, second = shoot["photos"]
        self.assertEqual(shoot["to_edit_count"], 0)
        self.assertIsNone(first["final"])
        self.assertFalse(first["final_pinned"])

        # Pinning an original as Final and then clearing it leaves no Final.
        pinned = self.request(
            "POST", f"/api/shoots/{shoot_id}/final", {"photo_id": first["id"], "name": "DSC00001.JPG"}
        )
        self.assertEqual(pinned["final"], "DSC00001.JPG")
        self.assertTrue(pinned["final_pinned"])
        self.assertEqual(self.request("GET", f"/api/shoots/{shoot_id}")["edited_count"], 1)

        unpinned = self.request("POST", f"/api/shoots/{shoot_id}/final", {"photo_id": first["id"], "name": None})
        self.assertIsNone(unpinned["final"])
        self.assertFalse(unpinned["final_pinned"])
        self.assertEqual(self.request("GET", f"/api/shoots/{shoot_id}")["edited_count"], 0)

        # Marking photos to edit updates shoot and overview counts, excluding rejects.
        self.request(
            "POST",
            f"/api/shoots/{shoot_id}/tags",
            {"photo_ids": [first["id"], second["id"]], "add": ["to-edit"], "remove": []},
        )
        self.assertEqual(self.request("GET", f"/api/shoots/{shoot_id}")["to_edit_count"], 2)
        self.assertEqual(self.request("GET", "/api/library")["shoots"][0]["to_edit_count"], 2)

        self.request("POST", f"/api/shoots/{shoot_id}/reject", {"photo_ids": [second["id"]], "rejected": True})
        self.assertEqual(self.request("GET", f"/api/shoots/{shoot_id}")["to_edit_count"], 1)

        self.request("POST", f"/api/shoots/{shoot_id}/reject", {"photo_ids": [second["id"]], "rejected": False})
        self.assertEqual(self.request("GET", f"/api/shoots/{shoot_id}")["to_edit_count"], 2)

        self.request(
            "POST",
            f"/api/shoots/{shoot_id}/tags",
            {"photo_ids": [first["id"], second["id"]], "add": [], "remove": ["to-edit"]},
        )
        self.assertEqual(self.request("GET", f"/api/shoots/{shoot_id}")["to_edit_count"], 0)

    def test_static_web_assets_include_compare(self) -> None:
        for path in ("/", "/shoot.js", "/compare.js", "/app.js", "/styles.css"):
            with urllib.request.urlopen(f"{self.base}{path}") as response:
                self.assertEqual(response.status, 200)
                body = response.read().decode("utf-8")
                if path == "/":
                    self.assertIn('id="compare-dialog"', body)
                    self.assertIn('id="compare-selected"', body)
                    self.assertIn('src="/compare.js"', body)
                    self.assertIn('src="/shoot.js"', body)
                elif path == "/compare.js":
                    self.assertIn("KiraCompare", body)

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_kira_and_photos_only_saves_new_exports_to_the_camera_roll(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        make_photo(self.card / "Photo.JPG", taken=taken)
        shoot_id = self.import_card()["shoot_id"]
        photo = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [photo["id"]]})
        version = SHORTCUT_VERSIONS["Kira + Photos"]
        upload = self.request("GET", "/api/ipad/outbox")["return_url"] + f"&photos=1&version={version}"

        def send(tint):
            edit = make_photo(self.temp / "edit.jpg", taken=taken, software="Lightroom", tint=tint)
            with urllib.request.urlopen(upload, data=edit.read_bytes(), timeout=10) as response:
                return response.read().decode()

        self.assertEqual(send(10), "Saved Photo_edit1.jpg in Kira")
        self.assertEqual(send(10), "Already in Kira as Photo_edit1.jpg. Skipped Photos.")
        self.assertEqual(send(30), "Saved Photo_edit2.jpg in Kira")
        self.assertEqual(self.request("GET", "/api/ipad/received")["total"], 2)
        lib = self.app.library
        with patch.object(lib, "_classify_photo", return_value=lib._review([], "Test")):
            self.assertRegex(send(50), r"^Saved .* in Kira for review$")

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_update_photos_only_pairs_verified_apple_photos_imports_with_verified_new_edits(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        taken = "2026:07:01 10:00:00"
        original = make_photo(self.card / "Photo.JPG", taken=taken)
        shoot_id = self.import_card()["shoot_id"]
        photo_id = self.request("GET", f"/api/shoots/{shoot_id}")["photos"][0]["id"]
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": [photo_id]})
        outbox = self.request("GET", "/api/ipad/outbox")
        plan = outbox["replace_url"]

        def pairs():
            box = self.app.outbox
            return {
                i["source"]: i["target"] for i in box.replacement_candidates().values() if box.replacement_verified(i)
            }

        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(plan.replace("/replace", "/outbox"), timeout=10)
        self.assertEqual(denied.exception.code, 401)
        edit = make_photo(self.temp / "export.jpg", taken=taken, software="Lightroom", tint=30)
        item = outbox["items"][0]
        sent_at = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        with patch("kira.ipad.utc_now", return_value=sent_at):
            self.app.outbox.confirm_photos(item["id"], item["file_name"])
        self.assertEqual(pairs(), {})
        result = self.request("POST", "/api/ipad/receive?name=export.jpg", raw=edit.read_bytes())
        self.request("DELETE", "/api/ipad/outbox")
        expected = {hashlib.sha256(original.read_bytes()).hexdigest(): hashlib.sha256(edit.read_bytes()).hexdigest()}
        self.assertEqual(pairs(), expected)

        def fetch(address, body=None, content_type=None):
            headers = {"Content-Type": content_type} if content_type else {}
            req = urllib.request.Request(address, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.read()

        with patch("kira.ipad.sha256_file", side_effect=AssertionError("Only hash requested files")):
            window = json.loads(fetch(plan))
            self.assertEqual(self.request("GET", "/api/ipad/outbox")["replacement_counts"], {"pending": 1})
        self.assertEqual(window["count"], 1)
        self.assertTrue(window["start"].startswith("2026-06-29"))
        self.assertTrue(window["end"].startswith("2026-07-03"))
        match_url = window["match_url"]

        # Token isolation: the import token cannot open the replace plan, the plan token cannot match.
        for other in (
            outbox["import_url"].replace("/import", "/replace"),
            plan.replace("/replace?", "/replace/match?"),
        ):
            with self.assertRaises(urllib.error.HTTPError) as denied:
                fetch(other, b"{}" if "/match" in other else None)
            self.assertEqual(denied.exception.code, 401)

        # Match the original using orientation-swapped dimensions (tests EXIF rotation tolerance).
        lib = self.app.library
        shoot, photo = lib.photo(shoot_id, photo_id)
        orig_rec = lib.file_record(photo, item["file_name"])
        match_payload = json.dumps(
            {
                "names": "Other\nPhoto",
                "widths": f"1000\n{orig_rec['height']}",
                "heights": f"1000\n{orig_rec['width']}",
                "exts": "PNG\nJPG",
                "dates": "2026-07-01T08:00:00Z\n2026-07-01T10:00:00",
            }
        ).encode("utf-8")
        with patch("kira.ipad.sha256_file", side_effect=AssertionError("Match uses metadata only")):
            matched = json.loads(fetch(match_url, match_payload, "application/json"))
        self.assertEqual(matched["indices"], [2])
        self.assertEqual(len(matched["chunks"]), 1)

        # Download the verified ZIP chunk and confirm exact edit bytes inside.
        chunk_bytes = fetch(matched["chunks"][0])
        with zipfile.ZipFile(BytesIO(chunk_bytes)) as archive:
            self.assertEqual(archive.namelist(), ["Photo-Kira.jpg"])
            self.assertEqual(archive.read("Photo-Kira.jpg"), edit.read_bytes())

        # Corrupting either original or edit on disk rejects chunk download with 409.
        for name in (item["file_name"], result["file"]):
            path = lib.file_path(shoot, photo, lib.file_record(photo, name))
            saved = path.read_bytes()
            path.chmod(0o666)
            path.write_bytes(b"corrupt")
            self.assertEqual(pairs(), {})
            with self.assertRaises(urllib.error.HTTPError) as damaged:
                fetch(matched["chunks"][0])
            self.assertEqual(damaged.exception.code, 409)
            path.write_bytes(saved)

        # Invalid stage rejected; saved/verified stages update replacement counts and clear pending.
        with self.assertRaises(urllib.error.HTTPError) as invalid:
            fetch(matched["done_url"] + "&stage=deleted", b"{}")
        self.assertEqual(invalid.exception.code, 400)
        for stage in ("saved", "verified"):
            fetch(matched["done_url"] + "&stage=" + stage, b"{}")
            self.assertEqual(json.loads(fetch(plan))["count"], 0)
            self.assertEqual(self.request("GET", "/api/ipad/outbox")["replacement_counts"], {stage: 1})

        # Retry resets status to pending while remembering saved=1 so edits are not re-downloaded.
        self.request("POST", "/api/ipad/replace/retry", {})
        self.assertEqual(json.loads(fetch(plan))["count"], 1)
        rematched = json.loads(fetch(match_url, match_payload, "application/json"))
        self.assertEqual(rematched["indices"], [2])
        self.assertEqual(rematched["chunks"], [])

        # Ambiguous duplicates (two matching originals) are never selected for deletion.
        dup_payload = json.dumps(
            {
                "names": "Photo\nPhoto",
                "widths": f"{orig_rec['width']}\n{orig_rec['width']}",
                "heights": f"{orig_rec['height']}\n{orig_rec['height']}",
                "exts": "JPG\nJPG",
                "dates": "2026-07-01T10:00:00\n2026-07-01T10:00:00",
            }
        ).encode("utf-8")
        ambig = json.loads(fetch(match_url, dup_payload, "application/json"))
        self.assertEqual(ambig["indices"], [])
        self.assertEqual(self.request("GET", "/api/ipad/outbox")["replacement_counts"], {"ambiguous": 1})

        # Changing the final back to original invalidates chunk downloads.
        self.request("POST", "/api/ipad/replace/retry", {})
        photo["final"] = item["file_name"]
        self.assertEqual(pairs(), {})
        self.assertEqual(json.loads(fetch(plan))["count"], 0)
        with self.assertRaises(urllib.error.HTTPError) as stale:
            fetch(matched["chunks"][0])
        self.assertEqual(stale.exception.code, 409)
        photo["final"] = None
        self.assertEqual(pairs(), expected)
        lib.state.execute("DELETE FROM ipad_photo_saves")
        self.assertEqual(pairs(), {})
        self.assertEqual(json.loads(fetch(plan))["count"], 0)

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_ipad_update_limits_pending_edits_and_scopes_retry(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        plan = self.request("GET", "/api/ipad/outbox")["replace_url"]
        candidates = [
            dict(
                id=str(i),
                stem=f"Image {i}",
                source="a" * 64,
                target="b" * 64,
                capture_time=f"2026:07:{1 + i:02d} 10:00:00",
                capture_offset="+00:00",
                sent_at="2026-07-10T10:00:00+00:00",
                status="missing" if i == 0 else "pending",
                saved=0,
            )
            for i in range(8)
        ]
        with patch.object(self.app.outbox, "replacement_plan", return_value=candidates):
            with urllib.request.urlopen(plan, timeout=10) as response:
                window = json.load(response)
        self.assertEqual(window["count"], 7)
        self.assertTrue(window["start"].startswith("2026-06-30"))
        self.assertTrue(window["end"].startswith("2026-07-10"))
        self.assertTrue(window["match_url"])
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(plan.replace("/replace?", "/replace/retry?"), data=b"{}", timeout=10)
        self.assertEqual(denied.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as denied_mode:
            urllib.request.urlopen(plan.replace("/replace?", "/replace/mode?"), data=b'{"mode":"fast"}', timeout=10)
        self.assertEqual(denied_mode.exception.code, 401)
        self.assertEqual(self.request("GET", "/api/ipad/outbox")["replace_mode"], "exact")
        self.assertEqual(self.request("POST", "/api/ipad/replace/mode", {"mode": "fast"}), {"mode": "fast"})
        self.assertEqual(self.request("GET", "/api/ipad/outbox")["replace_mode"], "fast")
        self.assertEqual(self.request("POST", "/api/ipad/replace/mode", {"mode": "exact"}), {"mode": "exact"})

    @patch("kira.api.discover_local_ip", return_value="127.0.0.1")
    def test_chunked_apple_photos_import_packs_zip_and_confirms_batch(self, _local_ip) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        first = make_photo(self.card / "One.JPG", taken="2026:07:01 10:00:00", seed=1)
        second = make_photo(self.card / "Two.JPG", taken="2026:07:01 10:01:00", seed=2)
        shoot_id = self.import_card()["shoot_id"]
        photo_ids = [photo["id"] for photo in self.request("GET", f"/api/shoots/{shoot_id}")["photos"]]
        self.request("POST", "/api/ipad/send", {"shoot_id": shoot_id, "photo_ids": photo_ids})
        manifest = self.request("GET", "/api/ipad/outbox")["import_url"]

        def fetch(address, body=None):
            with urllib.request.urlopen(address, data=body, timeout=10) as response:
                return response.read()

        chunk_urls = json.loads(fetch(manifest + "&destination=photos&mode=chunks"))
        self.assertEqual(len(chunk_urls), 1)
        raw_zip = fetch(chunk_urls[0])
        with zipfile.ZipFile(BytesIO(raw_zip)) as archive:
            self.assertEqual(sorted(archive.namelist()), ["One.JPG", "Two.JPG"])
            self.assertEqual(archive.read("One.JPG"), first.read_bytes())
            self.assertEqual(archive.read("Two.JPG"), second.read_bytes())
        # Still waiting until POST confirmation succeeds.
        self.assertEqual(self.request("GET", "/api/ipad/outbox")["photos_count"], 2)
        fetch(chunk_urls[0], b"{}")
        self.assertEqual(self.request("GET", "/api/ipad/outbox")["photos_count"], 0)
        saved = self.app.library.state.execute("SELECT COUNT(*) FROM ipad_photo_saves")[0][0]
        self.assertEqual(saved, 2)

    def test_ipad_setup_downloads_signed_shortcuts_with_their_launch_names(self) -> None:
        page = self.request("GET", "/").decode()
        for name in SHORTCUT_VERSIONS:
            filename = f"{name}.shortcut"
            path = "/shortcuts/" + filename.replace(" ", "%20")
            self.assertIn(f'href="{path}"', page)
            with urllib.request.urlopen(self.base + path, timeout=10) as response:
                self.assertEqual(response.headers.get_filename(), filename)
                self.assertEqual(response.headers.get_content_disposition(), "attachment")
                payload = response.read()
            self.assertTrue(payload.startswith(b"AEA1"))
            self.assertEqual(payload, (STATIC_ROOT / "shortcuts" / filename).read_bytes())
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request("GET", "/shortcuts/other.shortcut")
        self.assertEqual(caught.exception.code, 404)

    def test_wrong_token_is_rejected(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.token, token = "wrong", self.token
            try:
                self.request("GET", "/api/library")
            finally:
                self.token = token
        self.assertEqual(caught.exception.code, 401)

    def test_corrupt_exif_falls_back_to_xmp_and_files_as_edit(self) -> None:
        def jpeg_with_app1(path: Path, segments: list[bytes]) -> Path:
            buf = BytesIO()
            Image.new("RGB", (64, 48), (120, 80, 40)).save(buf, "JPEG", quality=90)
            raw = buf.getvalue()
            injected = b"".join(b"\xff\xe1" + struct.pack(">H", len(seg) + 2) + seg for seg in segments)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw[:2] + injected + raw[2:])
            return path

        def corrupt_exif() -> bytes:
            exif = Image.Exif()
            exif[271] = "\x06"
            exif[272] = "\x00\x00\x00"
            detail = exif.get_ifd(0x8769)
            detail[36867] = "\x06\x00\x03\x01"
            detail[36881] = "\x06"
            detail[37521] = "163"
            return b"Exif\x00\x00" + exif.tobytes().removeprefix(b"Exif\x00\x00")

        adobe_xmp = (
            b"http://ns.adobe.com/xap/1.0/\x00"
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmp:CreatorTool="Adobe Lightroom 12.0.11 (iOS)" '
            b'xmp:CreateDate="2026-12-03T16:59:55.163-07:00" '
            b'xmp:ModifyDate="2026-12-20T16:08:49+07:00">'
            b"<xmpMM:DerivedFrom/></rdf:Description></rdf:RDF></x:xmpmeta>"
        )
        apple_xmp = (
            b"http://ns.adobe.com/xap/1.0/\x00"
            b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmp:CreateDate="2026-12-03T16:59:55-07:00"/>'
            b"</rdf:RDF></x:xmpmeta>"
        )

        # Adobe XMP followed by Apple XMP (without sub-seconds) must keep subsec, offset, software, and reject garbage.
        export = jpeg_with_app1(self.temp / "IMG_2023.JPG", [corrupt_exif(), adobe_xmp, apple_xmp])
        meta = read_metadata(export)
        self.assertEqual(meta["capture_time"], "2026:12:03 16:59:55")
        self.assertEqual(meta["subsec"], "163")
        self.assertEqual(meta["offset"], "-07:00")
        self.assertEqual(meta["software"], "Adobe Lightroom 12.0.11 (iOS)")
        self.assertEqual((meta["make"], meta["model"], meta["edited"]), ("", "", True))

        # Reversed packet order (Apple first, Adobe second) without EXIF subsec must still recover XMP sub-seconds.
        no_subsec_exif = Image.Exif()
        no_subsec_exif.get_ifd(0x8769)[36867] = "\x06"
        reversed_export = jpeg_with_app1(self.temp / "IMG_2024.JPG", [no_subsec_exif.tobytes(), apple_xmp, adobe_xmp])
        self.assertEqual(read_metadata(reversed_export)["subsec"], "163")

        # Valid EXIF capture_time still takes precedence over a differing XMP CreateDate, while invalid offsets drop.
        good_exif = Image.Exif()
        good_exif[271] = "Apple"
        good_exif[272] = "iPhone 15 Pro"
        good_exif.get_ifd(0x8769)[36867] = "2026:11:01 10:00:00"
        good_exif.get_ifd(0x8769)[36881] = "+99:00"
        valid_file = jpeg_with_app1(self.temp / "valid.JPG", [good_exif.tobytes(), adobe_xmp])
        valid_meta = read_metadata(valid_file)
        self.assertEqual((valid_meta["capture_time"], valid_meta["offset"]), ("2026:11:01 10:00:00", ""))

        # Ingesting the renamed corrupt-EXIF export with a wrong Google provenance date attaches it as an edit.
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        orig = self.card / "IMG_8495.JPG"
        exif = Image.Exif()
        exif[271], exif[272] = "Apple", "iPhone 15 Pro"
        exif.get_ifd(0x8769)[36867] = "2026:12:03 16:59:55"
        exif.get_ifd(0x8769)[37521] = "163"
        exif.get_ifd(0x8769)[36881] = "-07:00"
        orig.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), (20, 40, 60)).save(orig, "JPEG", quality=92, exif=exif.tobytes())
        shoot_id = self.import_card("Sydney")["shoot_id"]

        result = self.app.library.ingest_file(
            export,
            shoot_id,
            source_kind="gphotos",
            original_name="IMG_2023.JPG",
            provenance={"capture_time": "2026:12:20 16:08:49"},
        )
        self.assertEqual((result["status"], result["file"]), ("edit", "IMG_8495_edit1.jpg"))

    def test_google_photos_matches_renamed_photo_by_unique_time_and_subsec(self) -> None:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        for name, taken, subsec, seed in (
            ("QSCY1514.JPG", "2026:06:22 14:07:30", "778", 1),
            ("DUP_A.JPG", "2026:06:22 15:00:00", "250", 2),
            ("DUP_B.JPG", "2026:06:22 15:00:00", "250", 3),
        ):
            path = self.card / name
            exif = Image.Exif()
            exif[271], exif[272] = "Apple", "iPhone 15 Pro"
            exif.get_ifd(0x8769)[36867] = taken
            exif.get_ifd(0x8769)[37521] = subsec
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 48), (seed * 50, 90, 120)).save(path, "JPEG", quality=92, exif=exif.tobytes())
        self.import_card("Phone")

        def gp(key, name, local_time, taken_ms, *, video=False):
            return {
                "media_key": key,
                "dedup_key": f"d-{key}",
                "taken_ms": taken_ms,
                "local_time": local_time,
                "thumbnail_url": "",
                "width": 64,
                "height": 48,
                "video": video,
                "archived": False,
                "owned": True,
                "file_name": name,
                "size": 123,
                "original_quality": True,
            }

        items = [
            gp("renamed", "52B4749C-UUID.HEIC", "2026:06:22 14:07:30", 1782137250778),
            gp("zero_ms", "OTHER.JPG", "2026:06:22 14:07:30", 1782137250000),
            gp("video", "CLIP.MOV", "2026:06:22 14:07:30", 1782137250778, video=True),
            gp("ambig", "AMBIG.JPG", "2026:06:22 15:00:00", 1782140400250),
        ]
        counts = self.app.gphotos_index._match(items)
        by_key = {item["media_key"]: item for item in items}
        self.assertEqual(counts, {"library": 0, "similar": 1, "missing": 3})
        self.assertEqual(by_key["renamed"]["status"], "similar")
        self.assertEqual(json.loads(by_key["renamed"]["match"])["file"], "QSCY1514.JPG")
        self.assertEqual(by_key["zero_ms"]["status"], "missing")
        self.assertEqual(by_key["video"]["status"], "missing")
        self.assertEqual(by_key["ambig"]["status"], "missing")


if __name__ == "__main__":
    unittest.main()
