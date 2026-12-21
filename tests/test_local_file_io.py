"""Local storage behavior across staging, renames, catalog updates and restart."""

import hashlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from test_library_api import make_photo

from kira.errors import KiraError
from kira.library import Library
from kira.media import edit_pixel_digest


class LocalFileIOTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "Library"
        self.root.mkdir()
        self.card = self.base / "Card"
        self.card.mkdir()
        self.lib = Library(self.base / "data", self.root)
        self.addCleanup(self.lib.close)

    def corrupt_readback(self, data: bytes):
        """Make the staged copy read back with its last byte changed."""
        real_open = Path.open

        def opener(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if path.parent.name == ".kira-staging" and mode == "rb":
                handle.close()
                return io.BytesIO(data[:-1] + b"!")
            return handle

        return patch.object(Path, "open", opener)

    def test_large_copy_checks_the_last_block_and_cleans_up_on_failure(self):
        source = self.card / "clip.mp4"
        data = bytes(range(256)) * 20000 + b"last partial block"
        source.write_bytes(data)
        with patch("kira.library.PIPELINE_MIN_BYTES", 1), patch("kira.library.LARGE_STREAM_CHUNK", 64 * 1024):
            staged, digest, size = self.lib._stage(source, source.name)
            self.assertEqual((size, digest), (len(data), hashlib.sha256(data).hexdigest()))
            self.assertEqual(staged.read_bytes(), data)
            staged.unlink()
            with self.corrupt_readback(data), self.assertRaises(KiraError):
                self.lib._stage(source, source.name)
        self.assertEqual(source.read_bytes(), data)
        self.assertEqual(list(staged.parent.iterdir()), [])

    def test_standard_copy_verifies_and_cleans_up_on_failure(self):
        source = self.card / "photo.arw"
        data = b"raw-image-payload" * 4096
        source.write_bytes(data)
        staged, digest, size = self.lib._stage(source, source.name)
        self.assertEqual((size, digest), (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual(staged.read_bytes(), data)
        staged.unlink()
        with self.corrupt_readback(data), self.assertRaises(KiraError):
            self.lib._stage(source, source.name)
        self.assertEqual(source.read_bytes(), data)
        self.assertEqual(list(staged.parent.iterdir()), [])

    def test_edit_comparison_preserves_single_pixel_and_profile_changes(self):
        image = Image.new("RGB", (50, 100), "red")
        path = self.card / "export.png"
        image.save(path)
        original = edit_pixel_digest(path)
        self.assertIsNotNone(original)
        image.save(path, icc_profile=b"different color profile")
        self.assertNotEqual(edit_pixel_digest(path), original)
        image.putpixel((49, 99), (254, 0, 0))
        image.save(path)
        self.assertNotEqual(edit_pixel_digest(path), original)
        path.write_bytes(b"unreadable")
        self.assertIsNone(edit_pixel_digest(path))

    def test_pixel_identical_skips_raw_files_without_rehashing(self):
        raw = self.card / "DSC00001.ARW"
        raw.write_bytes(b"raw-bytes")
        shoot = {"path": self.root / "2026" / "Album"}
        photo = {"files": [{"name": "DSC00001.JPG", "role": "original"}]}
        with patch("kira.library.media_identity", side_effect=AssertionError("should not hash RAW")):
            self.assertIsNone(self.lib._pixel_identical(raw, shoot, photo))

    def test_burst_frames_in_the_same_second_skip_visual_comparison(self):
        sid = self.lib.create_shoot("Burst", "2026")["id"]
        make_photo(self.card / "DSC00001.JPG", taken="2026:01:02 12:34:56", seed=1)
        make_photo(self.card / "DSC00002.JPG", taken="2026:01:02 12:34:56", seed=2)
        with patch.object(Library, "_signature_of", side_effect=AssertionError("should not decode a preview")):
            report = self.lib.import_folder(self.card, sid)
        self.assertEqual(report["counts"], {"new": 2})

    def test_move_rejects_collisions_and_does_not_copy_on_access_errors(self):
        source = self.root / "first.jpg"
        target = self.root / "sub" / "second.jpg"
        source.write_bytes(b"first")
        target.parent.mkdir()
        target.write_bytes(b"second")
        with self.assertRaises(KiraError):
            self.lib._move(source, target)
        self.assertEqual(target.read_bytes(), b"second")
        target.unlink()
        with patch("kira.library.os.rename", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.lib._move(source, target)
        self.assertEqual(source.read_bytes(), b"first")
        self.assertFalse(target.exists())

    def test_failed_move_restores_files_and_read_only_flags(self):
        source = self.lib.create_shoot("Source")
        dest = self.lib.create_shoot("Destination")
        for i in (1, 2):
            make_photo(self.card / f"IMG_{i}.JPG", taken=f"2026:02:01 12:00:0{i}", seed=i)
        self.lib.import_folder(self.card, source["id"])
        ids = list(source["photos"])
        before = self.lib.shoot_view_json(source["id"])
        move = self.lib._move

        def fail_second(path, target):
            if target == dest["path"] / "IMG_2.JPG":
                raise PermissionError("locked")
            move(path, target)

        with patch.object(self.lib, "_move", side_effect=fail_second), self.assertRaisesRegex(KiraError, "locked"):
            self.lib.move_photos(source["id"], ids, dest["id"])
        self.assertEqual(self.lib.shoot_view(source["id"]), json.loads(before))
        self.assertFalse(dest["photos"])
        for original in self.card.iterdir():
            restored = source["path"] / original.name
            self.assertEqual(restored.read_bytes(), original.read_bytes())
            self.assertFalse(restored.stat().st_mode & stat.S_IWRITE)
            self.assertFalse((dest["path"] / original.name).exists())

    def test_summary_cover_follows_grid_order_and_skips_unavailable_photos(self):
        shoot = self.lib.create_shoot("Album")
        for stem, time in [("IMG_1", ""), ("IMG_10", "03"), ("IMG_2", "03"), ("missing", "02"), ("reject", "01")]:
            shoot["photos"][stem] = {
                "id": stem,
                "stem": stem,
                "capture": {"time": time},
                "rejected": stem == "reject",
                "files": [{"name": stem + ".jpg", "role": "original", "missing": stem == "missing"}],
            }
        summary = self.lib.shoot_summary(shoot)
        self.assertEqual(summary["cover"], {"photo_id": "IMG_2", "file": "IMG_2.jpg"})
        self.assertEqual((summary["first_capture"], summary["last_capture"]), ("01", "03"))

    def test_summary_and_offline_catalog_follow_updates_and_trash(self):
        sid = self.lib.create_shoot("Album", "2026")["id"]
        self.assertEqual(self.lib.overview()["shoots"][0]["photo_count"], 0)
        source = make_photo(self.card / "one.jpg", taken="2026:01:02 12:34:56")
        self.lib.import_folder(self.card, sid)
        view = self.lib.shoot_view(sid)
        self.assertEqual(json.loads(self.lib.shoot_view_json(sid)), view)
        self.assertEqual(view["photo_count"], 1)
        photo_id = view["photos"][0]["id"]
        self.lib.set_rejected(sid, [photo_id], True)
        self.assertTrue(json.loads(self.lib.shoot_view_json(sid))["photos"][0]["rejected"])
        self.assertEqual(self.lib.overview()["shoots"][0]["rejected_count"], 1)
        self.lib.rename_shoot(sid, "Renamed")
        self.lib.update_tags(sid, [photo_id], ["spring"], [])
        self.assertEqual(self.lib.rescan(sid)["missing"], [])
        with patch.object(self.lib, "_save", side_effect=AssertionError("unexpected write")):
            self.lib.set_rejected(sid, [photo_id], True)
            self.lib.update_tags(sid, [photo_id], ["spring"], [])
        self.lib.open(self.base / "unplugged")
        cached = self.lib.shoot_view(sid)
        self.assertEqual(cached["photos"][0]["tags"], ["spring"])
        self.assertEqual(Path(cached["path"]).name, "Renamed")
        self.lib.open(self.root)
        self.assertEqual(self.lib.shoot_view(sid)["photos"], cached["photos"])
        self.lib.delete_file(sid, photo_id)
        self.assertEqual(json.loads(self.lib.shoot_view_json(sid))["photos"], [])
        self.assertEqual(self.lib.overview()["shoots"][0]["rejected_count"], 0)
        self.assertEqual(Path(self.lib.trash_items()[0]["trash_path"]).read_bytes(), source.read_bytes())
