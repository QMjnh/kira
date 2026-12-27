"""Local storage behavior across staging, renames, catalog updates and restart."""

import hashlib
import io
import json
import os
import re
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from test_library_api import make_photo

from kira.errors import KiraError
from kira.library import COPIES_DIR, Library
from kira.media import edit_pixel_digest
from kira.sources import SourceBrowser


def camera_jpeg(path: Path, preview_size=(1616, 1080), kind=0x010002, make="", software="") -> Path:
    """A red photo, turned on its side, with a blue image stored after it like cameras and phones do."""
    exif = Image.Exif()
    exif[0x0112] = 6
    out = io.BytesIO()
    preview = Image.new("RGB", preview_size, "blue")
    Image.new("RGB", (3000, 2000), "red").save(out, "MPO", save_all=True, append_images=[preview], exif=exif)
    data = out.getvalue()
    with Image.open(io.BytesIO(data)) as photo:
        size = photo.mpinfo[0xB002][1]["Size"]
        photo.seek(1)
        start = photo.offset
    entry, turned = struct.pack("<LL", 0, size), struct.pack(">HHLH", 0x0112, 3, 1, 6)
    assert (data.count(entry), data[start:].count(turned)) == (1, 1)
    stored = data[start:].replace(turned, struct.pack(">HHLH", 0x0112, 3, 1, 1))  # only the photo says it is turned
    photo = data[:start].replace(entry, struct.pack("<LL", kind, size))
    if make:  # the stored offsets count from the block after this one, so it can grow
        exif[0x010F], exif[0x0131] = make, software
        block = exif.tobytes()
        marker = photo.index(b"\xff\xe1")
        end = marker + 2 + struct.unpack_from(">H", photo, marker + 2)[0]
        photo = photo[: marker + 2] + struct.pack(">H", len(block) + 2) + block + photo[end:]
    path.write_bytes(photo + stored)
    return path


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

    def apple_export(self, folder: Path) -> None:
        """An iPhone export of one edited photo: original, edited render and both adjustment files."""
        make_photo(folder / "IMG_4860.JPG", taken="2026:01:15 21:48:01", seed=1)
        # Edited renders can carry a later time than the capture.
        make_photo(folder / "IMG_E4860.JPG", taken="2026:01:15 21:48:35", seed=1, tint=60)
        (folder / "IMG_4860.AAE").write_bytes(b"<plist>edit</plist>")
        (folder / "IMG_O4860.AAE").write_bytes(b"<plist>original</plist>")

    def test_regrouping_keeps_sidecars_of_the_edit_in_place(self):
        sid = self.lib.create_shoot("2026-01 iPhone", "2026")["id"]
        make_photo(self.card / "IMG_4860.JPG", taken="2026:01:15 21:48:01", seed=1)
        make_photo(self.card / "IMG_E4860.JPG", taken="2026:01:15 21:48:35", seed=1, tint=60)
        (self.card / "IMG_E4860.xmp").write_bytes(b"<xmp/>")
        with patch("kira.library.APPLE_VARIANT", re.compile(r"(?!)(.)(.)(.)")):
            self.lib.import_folder(self.card, sid)
        self.assertEqual(self.lib.rescan(sid)["regrouped"], ["IMG_E4860"])
        (photo,) = self.lib.shoot(sid)["photos"].values()
        names = sorted(record["name"] for record in photo["files"])
        self.assertEqual(names, ["IMG_4860.JPG", "IMG_4860_edit1.jpg", "IMG_E4860.xmp"])
        self.assertTrue((self.lib.shoot(sid)["path"] / "IMG_E4860.xmp").is_file())

    def test_rescan_files_an_adjustment_file_with_its_photo_in_another_shoot(self):
        trip = self.lib.create_shoot("Baltimore", "2026")["id"]
        month = self.lib.create_shoot("2026-05 iPhone", "2026")["id"]
        make_photo(self.card / "IMG_7268.JPG", taken="2026:05:26 07:54:03", seed=1)
        self.lib.import_folder(self.card, trip)
        later = self.base / "later"
        later.mkdir()
        (later / "IMG_O7268.AAE").write_bytes(b"<plist>original</plist>")
        self.lib.import_folder(later, month)
        self.assertEqual([record["name"] for record in self.lib.shoot(month)["loose"]], ["IMG_O7268.AAE"])

        self.assertEqual(self.lib.rescan(month)["regrouped"], ["IMG_O7268.AAE"])
        self.assertEqual(self.lib.shoot(month)["loose"], [])
        (photo,) = self.lib.shoot(trip)["photos"].values()
        self.assertIn("IMG_O7268.AAE", [record["name"] for record in photo["files"]])
        self.assertTrue((self.lib.shoot(trip)["path"] / "IMG_O7268.AAE").is_file())
        self.assertFalse((self.lib.shoot(month)["path"] / "IMG_O7268.AAE").exists())
        self.lib.open(self.root)
        (photo,) = self.lib.shoot(trip)["photos"].values()
        self.assertIn("IMG_O7268.AAE", [record["name"] for record in photo["files"]])

    def undated_original_and_dated_edit(self) -> tuple[Path, Path]:
        """A download that lost its metadata, and an edit of it that kept the capture time."""
        dated = make_photo(self.base / "dated.jpg", taken="2026:07:27 23:53:04", seed=3)
        original = self.card / "6A36569A.jpg"
        with Image.open(dated) as image:
            image.save(original, "JPEG", quality=92)
        edit = self.base / "edit" / "6A36569A__google2.jpg"
        edit.parent.mkdir()
        with Image.open(dated) as image:
            exif = image.getexif()
            retouched = image.copy()
        ImageDraw.Draw(retouched).ellipse((200, 120, 440, 360), fill=(250, 250, 250))
        retouched.save(edit, "JPEG", quality=92, exif=exif.tobytes())
        return original, edit

    def test_dated_edit_joins_the_same_named_photo_that_has_no_capture_time(self):
        sid = self.lib.create_shoot("NYC", "2026")["id"]
        original, edit = self.undated_original_and_dated_edit()
        self.lib.import_folder(self.card, sid)
        self.lib.import_folder(edit.parent, sid)
        (photo,) = self.lib.shoot(sid)["photos"].values()
        self.assertEqual([record["role"] for record in photo["files"]], ["original", "edit"])
        self.assertEqual(photo["capture"]["time"], "2026:07:27 23:53:04")

    def test_rescan_clears_empty_entries_and_folds_split_photos(self):
        sid = self.lib.create_shoot("NYC", "2026")["id"]
        original, edit = self.undated_original_and_dated_edit()
        self.lib.import_folder(self.card, sid)
        # Older versions filed the dated edit as its own photo, and kept entries whose files were trashed.
        with patch.object(Library, "_classify_photo", return_value={"action": "new", "role": "edit"}):
            self.lib.import_folder(edit.parent, sid)
        shoot = self.lib.shoot(sid)
        shoot["photos"]["ghost"] = {"id": "ghost", "stem": "DSC02968", "kind": "photo", "capture": {}, "files": []}
        split = next(photo for photo in shoot["photos"].values() if photo["capture"].get("time"))
        self.assertEqual(split["stem"], "6A36569A-2")

        report = self.lib.rescan(sid)
        self.assertEqual(sorted(report["regrouped"]), ["6A36569A-2", "DSC02968"])
        (photo,) = self.lib.shoot(sid)["photos"].values()
        self.assertEqual(
            {record["name"]: record["role"] for record in photo["files"]},
            {"6A36569A.jpg": "original", "6A36569A_edit1.jpg": "edit"},
        )
        self.assertEqual(photo["capture"]["time"], "2026:07:27 23:53:04")
        self.assertIn((sid, photo["id"]), self.lib.by_time["2026:07:27 23:53:04"])
        self.assertTrue((shoot["path"] / "6A36569A_edit1.jpg").is_file())

    def test_rescan_gives_back_camera_names_that_leftover_entries_blocked(self):
        sid = self.lib.create_shoot("Paris", "2026")["id"]
        shoot = self.lib.shoot(sid)
        shoot["photos"]["ghost"] = {"id": "ghost", "stem": "DSC02968", "kind": "photo", "capture": {}, "files": []}
        make_photo(self.card / "DSC02968.JPG", taken="2026:03:08 09:24:25", seed=1)
        (self.card / "DSC02968.JPG.xmp").write_bytes(b"<xmp/>")
        self.lib.import_folder(self.card, sid)
        (photo,) = [p for p in shoot["photos"].values() if p["files"]]
        self.assertEqual(photo["stem"], "DSC02968-2")
        # Another photo whose clean name is still taken keeps its suffix.
        make_photo(self.base / "other" / "DSC00001.JPG", taken="2026:03:08 10:00:00", seed=2)
        make_photo(self.base / "other2" / "DSC00001.JPG", taken="2026:03:08 10:00:05", seed=3)
        self.lib.import_folder(self.base / "other", sid)
        self.lib.import_folder(self.base / "other2", sid)

        report = self.lib.rescan(sid)
        self.assertEqual(sorted(report["regrouped"]), ["DSC02968", "DSC02968-2"])
        self.assertEqual(photo["stem"], "DSC02968")
        self.assertEqual(sorted(r["name"] for r in photo["files"]), ["DSC02968.JPG", "DSC02968.JPG.xmp"])
        self.assertEqual(self.lib.by_sha[photo["files"][0]["sha256"]], (sid, photo["id"], "DSC02968.JPG"))
        names = {path.name for path in shoot["path"].iterdir()}
        self.assertTrue({"DSC02968.JPG", "DSC02968.JPG.xmp", "DSC00001.JPG", "DSC00001-2.JPG"} <= names)
        self.assertNotIn("DSC02968-2.JPG", names)
        self.assertFalse(os.access(shoot["path"] / "DSC02968.JPG", os.W_OK))
        self.assertEqual(self.lib.rescan(sid)["regrouped"], [])

    def test_rescan_rejoins_a_raw_and_jpeg_filed_as_two_photos(self):
        sid = self.lib.create_shoot("Paris", "2026")["id"]
        make_photo(self.card / "DSC02989.JPG", taken="2026:03:08 09:38:20", model="DSC-RX100M7", seed=1)
        self.lib.import_folder(self.card, sid)
        shoot = self.lib.shoot(sid)
        (jpeg,) = shoot["photos"].values()
        self.assertTrue(self.lib._rename_stem(shoot, jpeg, "DSC02989-2"))
        raw = shoot["path"] / "DSC02989-3.ARW"
        raw.write_bytes(b"raw sensor data")
        record = self.lib._record(
            raw, raw.name, "original", hashlib.sha256(raw.read_bytes()).hexdigest(), "DSC02989.ARW", "folder"
        )
        shoot["photos"]["raw"] = {
            "id": "raw",
            "stem": "DSC02989-3",
            "kind": "photo",
            "capture": dict(jpeg["capture"]),
            "files": [record],
        }
        shoot["photos"]["ghost"] = {"id": "ghost", "stem": "DSC02989", "kind": "photo", "capture": {}, "files": []}

        report = self.lib.rescan(sid)
        self.assertEqual(report["added"], [])
        (photo,) = shoot["photos"].values()
        self.assertEqual(photo["stem"], "DSC02989")
        self.assertEqual(
            {r["name"]: r["role"] for r in photo["files"]}, {"DSC02989.JPG": "original", "DSC02989.ARW": "original"}
        )
        self.assertEqual({p.name for p in shoot["path"].iterdir()} - {"_kira.json"}, {"DSC02989.JPG", "DSC02989.ARW"})

    def assert_one_edited_photo(self, sid: str) -> dict:
        photos = list(self.lib.shoot(sid)["photos"].values())
        self.assertEqual(len(photos), 1)
        files = {record["name"]: record["role"] for record in photos[0]["files"]}
        self.assertEqual(
            files,
            {
                "IMG_4860.JPG": "original",
                "IMG_4860_edit1.jpg": "edit",
                "IMG_4860.AAE": "sidecar",
                "IMG_O4860.AAE": "sidecar",
            },
        )
        folder = self.lib.shoot(sid)["path"]
        self.assertEqual({path.name for path in folder.iterdir() if path.is_file()} - {"_kira.json"}, set(files))
        self.assertEqual(self.lib.shoot(sid)["loose"], [])
        return photos[0]

    def test_iphone_edit_exports_file_as_versions_of_their_photo(self):
        sid = self.lib.create_shoot("2026-01 iPhone", "2026")["id"]
        self.apple_export(self.card)
        self.lib.import_folder(self.card, sid)
        photo = self.assert_one_edited_photo(sid)
        self.assertEqual(self.lib.effective_final(photo), "IMG_4860_edit1.jpg")
        self.assertEqual((self.card / "IMG_O4860.AAE").read_bytes(), b"<plist>original</plist>")

    def test_rescan_regroups_iphone_edits_filed_by_older_imports(self):
        sid = self.lib.create_shoot("2026-01 iPhone", "2026")["id"]
        self.apple_export(self.card)
        with patch("kira.library.APPLE_VARIANT", re.compile(r"(?!)(.)(.)(.)")):
            self.lib.import_folder(self.card, sid)
        shoot = self.lib.shoot(sid)
        self.assertEqual(sorted(photo["stem"] for photo in shoot["photos"].values()), ["IMG_4860", "IMG_E4860"])
        self.assertEqual([record["name"] for record in shoot["loose"]], ["IMG_O4860.AAE"])
        edited = next(photo for photo in shoot["photos"].values() if photo["stem"] == "IMG_E4860")
        self.lib.update_tags(sid, [edited["id"]], ["keep"], [])
        digest = edited["files"][0]["sha256"]

        report = self.lib.rescan(sid)
        self.assertEqual(sorted(report["regrouped"]), ["IMG_E4860", "IMG_O4860.AAE"])
        self.assertEqual(report["added"], [])
        photo = self.assert_one_edited_photo(sid)
        self.assertEqual(photo["tags"], ["keep"])
        self.assertEqual(self.lib.by_sha[digest], (sid, photo["id"], "IMG_4860_edit1.jpg"))
        self.assertFalse(os.access(self.lib.shoot(sid)["path"] / "IMG_4860_edit1.jpg", os.W_OK))
        self.lib.open(self.root)
        self.assert_one_edited_photo(sid)
        self.assertEqual(self.lib.rescan(sid)["regrouped"], [])

    def two_sizes(self) -> tuple[Path, Path]:
        """The same photo twice, first as a small export and then in full size."""
        full = make_photo(self.card / "full" / "T.JPG", taken="2026:07:01 12:00:00", size=(1280, 960))
        small = self.card / "small" / "T.JPG"
        small.parent.mkdir()
        with Image.open(full) as image:
            image.resize((640, 480)).save(small, "JPEG", quality=92, exif=image.info["exif"])
        return small, full

    def names_on_disk(self, library: Library) -> dict[str, str]:
        """What the library says each file is called, by the digest of the bytes that are really there."""
        names = {}
        for digest, (shoot_id, photo_id, name) in library.by_sha.items():
            shoot, photo = library.photo(shoot_id, photo_id)
            path = library.file_path(shoot, photo, library.file_record(photo, name))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest, name)
            self.assertFalse(path.stat().st_mode & stat.S_IWRITE, name)
            names[digest] = name
        return names

    def test_a_better_original_takes_the_name_and_both_files_can_still_be_found(self):
        small, full = self.two_sizes()
        shoot_id = self.lib.create_shoot("2026-07 Trip")["id"]
        self.lib.import_folder(small.parent, shoot_id)
        self.lib.import_folder(full.parent, shoot_id)
        names = {hashlib.sha256(p.read_bytes()).hexdigest(): n for p, n in ((small, "T_copy1.jpg"), (full, "T.JPG"))}
        self.assertEqual(self.names_on_disk(self.lib), names)
        self.assertEqual(self.lib.ingest_file(small, shoot_id, source_kind="folder")["file"], "T_copy1.jpg")

        outside = self.base / "Outside"
        outside.mkdir()
        (outside / "again.jpg").write_bytes(small.read_bytes())
        sources = SourceBrowser(self.lib)
        sources.scan(outside)
        cleaned = sources.trash_library_copies(str(outside))
        self.assertEqual((cleaned["moved"], cleaned["failed"]), (1, []))

        reopened = Library(self.base / "data", self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(self.names_on_disk(reopened), names)

    def test_a_deleted_lower_quality_copy_no_longer_counts_as_imported(self):
        small, full = self.two_sizes()
        for name, in_kira in (("By hand", False), ("In Kira", True)):
            with self.subTest(name):
                shoot = self.lib.shoot(self.lib.create_shoot(name)["id"])
                self.lib.import_folder(small.parent, shoot["id"])
                photo_id = self.lib.ingest_file(full, shoot["id"], source_kind="folder")["photo_id"]
                if in_kira:
                    self.lib.delete_file(shoot["id"], photo_id, "T_copy1.jpg")
                else:
                    copy = shoot["path"] / COPIES_DIR / "T_copy1.jpg"
                    copy.chmod(stat.S_IWRITE)
                    copy.unlink()
                    self.assertEqual(self.lib.rescan(shoot["id"])["missing"], ["T_copy1.jpg"])
                self.assertEqual(self.lib.check_source(small.parent)["not_imported"], ["T.JPG"])
                self.assertEqual(self.lib.import_folder(small.parent, shoot["id"])["counts"], {"copy": 1})
                self.lib.delete_shoot(shoot["id"])

    def test_a_better_original_that_cannot_be_filed_leaves_the_library_as_it_was(self):
        small, full = self.two_sizes()
        shoot = self.lib.shoot(self.lib.create_shoot("2026-07 Trip")["id"])
        photo_id = self.lib.ingest_file(small, shoot["id"], source_kind="folder")["photo_id"]
        self.lib.set_final(shoot["id"], photo_id, "T.JPG")
        before = json.dumps(shoot["photos"][photo_id]), dict(self.lib.by_sha)
        with patch.object(self.lib, "_move", side_effect=OSError("in use")), self.assertRaises(OSError):
            self.lib.ingest_file(full, shoot["id"], source_kind="folder")
        self.assertEqual((json.dumps(shoot["photos"][photo_id]), dict(self.lib.by_sha)), before)

        # The old original has made room, but the better one cannot take its place.
        def move(source, target, real=self.lib._move):
            if target.parent.name != COPIES_DIR:
                raise OSError("in use")
            real(source, target)

        with patch.object(self.lib, "_move", move), self.assertRaises(OSError):
            self.lib.ingest_file(full, shoot["id"], source_kind="folder")
        self.lib.flush()
        self.assertEqual(list(self.names_on_disk(self.lib).values()), ["T_copy1.jpg"])
        reopened = Library(self.base / "data", self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(list(self.names_on_disk(reopened).values()), ["T_copy1.jpg"])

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
        self.assertEqual(json.loads(self.lib.shoot_view_json(source["id"])), json.loads(before))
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
        self.assertEqual(summary["cover"], {"photo_id": "IMG_2", "file": "IMG_2.jpg", "quick_edit_hash": ""})
        self.assertEqual((summary["first_capture"], summary["last_capture"]), ("01", "03"))

    def tile(self, path: Path, size: int = 480) -> tuple[tuple[int, int], str]:
        with Image.open(io.BytesIO(self.lib._preview_of(path, path.stem, size))) as image:
            red, _, blue = image.getpixel((image.width // 2, image.height // 2))
            return image.size, "photo" if red > blue else "preview"

    def test_grid_tiles_come_from_the_preview_a_camera_stores_after_the_photo(self):
        path = camera_jpeg(self.card / "sony.jpg")
        self.assertEqual(self.tile(path), ((321, 480), "preview"))

    def test_grid_tiles_skip_stored_images_that_are_not_the_photo(self):
        whole = ((320, 480), "photo")
        self.assertEqual(self.tile(camera_jpeg(self.card / "gain-map.jpg", (1500, 1000), kind=0)), whole)
        self.assertEqual(self.tile(camera_jpeg(self.card / "padded.jpg", (1440, 1080))), whole)
        self.assertEqual(self.tile(camera_jpeg(self.card / "tiny.jpg", (300, 200))), whole)
        cut = camera_jpeg(self.card / "cut-off.jpg")
        cut.write_bytes(cut.read_bytes()[:-2000])
        self.assertEqual(self.tile(cut), whole)
        gone = camera_jpeg(self.card / "gone.jpg")
        with Image.open(gone) as photo:
            photo.seek(1)
            start = photo.offset
        gone.write_bytes(gone.read_bytes()[:start])
        self.assertEqual(self.tile(gone), whole)

    def test_summary_and_offline_catalog_follow_updates_and_trash(self):
        sid = self.lib.create_shoot("Album", "2026")["id"]
        self.assertEqual(self.lib.overview()["shoots"][0]["photo_count"], 0)
        source = make_photo(self.card / "one.jpg", taken="2026:01:02 12:34:56")
        self.lib.import_folder(self.card, sid)
        view = json.loads(self.lib.shoot_view_json(sid))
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
        cached = json.loads(self.lib.shoot_view_json(sid))
        self.assertEqual(cached["photos"][0]["tags"], ["spring"])
        self.assertEqual(Path(cached["path"]).name, "Renamed")
        self.lib.open(self.root)
        self.assertEqual(json.loads(self.lib.shoot_view_json(sid))["photos"], cached["photos"])
        self.lib.delete_file(sid, photo_id)
        self.assertEqual(json.loads(self.lib.shoot_view_json(sid))["photos"], [])
        self.assertEqual(self.lib.overview()["shoots"][0]["rejected_count"], 0)
        self.assertEqual(Path(self.lib.trash_items()[0]["trash_path"]).read_bytes(), source.read_bytes())
