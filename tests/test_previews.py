"""Which previews Kira makes, which it takes from the camera's own file, and which it saves."""

import struct
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageOps
from test_library_api import make_photo
from test_local_file_io import camera_jpeg

from kira.errors import KiraError
from kira.library import Library
from kira.sources import SourceBrowser

TAKEN = "2026:01:02 12:34:56"


def camera_raw(path: Path, preview_size=(1616, 1080), *, orientation=8, cut=0, full=False) -> Path:
    """A Sony ARW without sensor data: a blue preview and, like newer cameras, a green full-size JPEG."""

    def jpeg(size, color) -> bytes:
        out = BytesIO()
        Image.new("RGB", size, color).save(out, "JPEG")
        return out.getvalue()

    def ifd(entries, next_offset=0) -> bytes:
        rows = b"".join(struct.pack("<HHLL", *entry) for entry in entries)
        return struct.pack("<H", len(entries)) + rows + struct.pack("<L", next_offset)

    preview = jpeg(preview_size, "blue")
    large = jpeg((3000, 2000), "green") if full else b""
    main_at, large_at, exif_at, make_at, taken_at, jpeg_at = 8, 128, 192, 256, 272, 300
    main = [
        (0x0100, 4, 1, 3000),
        (0x0101, 4, 1, 2000),
        (0x010F, 2, 5, make_at),
        (0x0112, 3, 1, orientation),
        (0x0201, 4, 1, jpeg_at),
        (0x0202, 4, 1, len(preview)),
        (0x8769, 4, 1, exif_at),
    ]
    data = b"II\x2a\x00" + struct.pack("<L", main_at) + ifd(main, large_at if full else 0)
    data = data.ljust(large_at, b"\0") + ifd([(0x0201, 4, 1, jpeg_at + len(preview)), (0x0202, 4, 1, len(large))])
    data = data.ljust(exif_at, b"\0") + ifd([(0x9003, 2, 20, taken_at)])
    data = data.ljust(make_at, b"\0") + b"SONY"
    data = data.ljust(taken_at, b"\0") + TAKEN.encode()
    data = data.ljust(jpeg_at, b"\0") + preview + large
    path.write_bytes(data[: len(data) - cut])
    return path


def color(data: bytes) -> str:
    with Image.open(BytesIO(data)) as image:
        pixel = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
    return ("red", "green", "blue")[pixel.index(max(pixel))]


def shown_size(data: bytes) -> tuple[int, int]:
    with Image.open(BytesIO(data)) as image:
        return ImageOps.exif_transpose(image).size


class PreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "Drive" / "Library"
        self.root.mkdir(parents=True)
        self.card = self.base / "Card"
        self.card.mkdir()
        self.lib = Library(self.base / "data", self.root)
        self.addCleanup(self.lib.close)

    def add(self) -> tuple[str, dict]:
        """Import the card, which holds one photo."""
        shoot_id = self.lib.create_shoot("Trip", "2026")["id"]
        self.lib.import_folder(self.card, shoot_id)
        (photo,) = self.lib.shoots[shoot_id]["photos"].values()
        return shoot_id, photo

    def view(self, shoot_id: str, photo: dict, name: str, size: int, **options) -> bytes:
        return self.lib.preview(shoot_id, photo["id"], name, size, **options)

    def saved(self) -> tuple[int, int]:
        return len(self.lib.preview_cache.keys("grid")), len(self.lib.preview_cache.keys("large"))

    # -- The camera's own preview ---------------------------------------------------

    def test_a_sony_jpeg_and_raw_show_their_stored_preview_large_without_saving_it(self):
        jpeg = camera_jpeg(self.card / "DSC1.JPG", make="SONY")
        raw = camera_raw(self.card / "DSC2.ARW", full=True)
        with patch.object(self.lib, "_render", side_effect=AssertionError("rendered")):
            for source in (jpeg, raw):
                data = self.lib._preview_of(source, source.stem, 1600)
                self.assertEqual((shown_size(data), color(data)), ((1080, 1616), "blue"))
                # The compressed picture, from its first table to its end, is a plain copy.
                self.assertIn(data[data.index(b"\xff\xdb") :], source.read_bytes())
        self.assertEqual(self.saved(), (0, 0))

    def test_the_stored_preview_is_turned_the_way_the_photo_is(self):
        for orientation, size in ((1, (1616, 1080)), (3, (1616, 1080)), (6, (1080, 1616)), (8, (1080, 1616))):
            source = camera_raw(self.card / f"{orientation}.ARW", orientation=orientation)
            data = self.lib._preview_of(source, source.stem, 1600)
            with Image.open(BytesIO(data)) as image:
                self.assertEqual(image.getexif().get(0x0112, 1), orientation)
            self.assertEqual(shown_size(data), size)

    def test_stored_previews_that_cannot_stand_in_for_the_photo_are_passed_over(self):
        photos = {
            "gain-map": {"kind": 0},
            "padded": {"preview_size": (1920, 1080)},
            "small": {"preview_size": (1440, 960)},
            "edited": {"software": "Adobe Lightroom 9.0"},
            "phone": {"make": "Apple"},
        }
        for name, options in photos.items():
            with self.subTest(name):
                source = camera_jpeg(self.card / f"{name}.jpg", **{"make": "SONY", **options})
                data = self.lib._preview_of(source, name, 1600)
                self.assertEqual((shown_size(data), color(data)), ((1067, 1600), "red"))

    def test_damaged_stored_previews_are_passed_over(self):
        whole = camera_jpeg(self.card / "whole.jpg", make="SONY").read_bytes()
        damaged = {"cut": whole[:-2000], "zeros": whole[:-9000] + bytes(9000)}
        for name, data in damaged.items():
            with self.subTest(name):
                source = self.card / f"{name}.jpg"
                source.write_bytes(data)
                self.assertEqual(color(self.lib._preview_of(source, name, 1600)), "red")

    def test_a_raw_without_a_usable_preview_falls_back_to_its_largest_jpeg(self):
        source = camera_raw(self.card / "small.ARW", (640, 427), full=True)
        data = self.lib._preview_of(source, "small", 1600)
        self.assertEqual((shown_size(data), color(data)), ((1067, 1600), "green"))
        with self.assertRaises(KiraError):
            self.lib._preview_of(camera_raw(self.card / "cut.ARW", cut=2000), "cut", 1600)

    def test_an_edit_never_shows_the_preview_left_in_it(self):
        source = camera_jpeg(self.card / "DSC1.JPG", make="SONY")
        self.assertEqual(color(self.lib._preview_of(source, "one", 1600, original=False)), "red")

    # -- What is saved --------------------------------------------------------------

    def test_a_raw_and_jpeg_pair_saves_one_tile(self):
        make_photo(self.card / "DSC1.JPG", taken=TAKEN)
        camera_raw(self.card / "DSC1.ARW")
        shoot_id, photo = self.add()
        self.assertEqual([tile[2] for tile in self.lib.missing_tiles()], ["DSC1.JPG"])
        names = [record["name"] for record in photo["files"]]
        self.assertEqual(sorted(names), ["DSC1.ARW", "DSC1.JPG"])
        for name in names:
            self.assertEqual(max(shown_size(self.view(shoot_id, photo, name, 480))), 480)
        self.assertEqual(self.saved(), (1, 0))
        self.assertEqual(self.lib.missing_tiles(), [])

    def test_large_views_are_saved_unless_fetched_ahead(self):
        make_photo(self.card / "one.jpg", taken=TAKEN, size=(2400, 1600))
        shoot_id, photo = self.add()
        ahead = self.view(shoot_id, photo, "one.jpg", 1600, prefetch=True)
        self.assertEqual(self.saved(), (0, 0))
        self.assertEqual(self.view(shoot_id, photo, "one.jpg", 1600), ahead)
        self.assertEqual(self.saved(), (0, 1))
        self.view(shoot_id, photo, "one.jpg", 480, prefetch=True)
        self.assertEqual(self.saved(), (1, 1))

    def test_switched_off_previews_are_still_shown_but_not_saved(self):
        make_photo(self.card / "one.jpg", taken=TAKEN)
        shoot_id, photo = self.add()
        for bucket in ("grid", "large"):
            self.assertTrue(self.lib.preview_enabled(bucket))
            self.lib.state.set(f"preview_enabled:{bucket}", "0")
            self.assertFalse(self.lib.preview_enabled(bucket))
        tile = self.view(shoot_id, photo, "one.jpg", 480)
        self.view(shoot_id, photo, "one.jpg", 1600)
        self.assertEqual(self.saved(), (0, 0))
        self.lib.state.set("preview_enabled:grid", "1")
        self.view(shoot_id, photo, "one.jpg", 480)
        self.lib.state.set("preview_enabled:grid", "0")
        with patch.object(self.lib, "_render", side_effect=AssertionError("the saved tile was not used")):
            self.assertEqual(self.view(shoot_id, photo, "one.jpg", 480), tile)

    def test_nothing_is_saved_for_a_library_that_was_closed_meanwhile(self):
        make_photo(self.card / "one.jpg", taken=TAKEN)
        shoot_id, photo = self.add()
        other = self.base / "Other" / "Library"
        other.mkdir(parents=True)
        real = self.lib._render

        def render(*args, **kwargs):
            image = real(*args, **kwargs)
            self.lib.open(other)
            return image

        with patch.object(self.lib, "_render", render):
            self.view(shoot_id, photo, "one.jpg", 480)
        self.assertEqual(self.saved(), (0, 0))
        self.lib.open(self.root)
        self.assertEqual(self.saved(), (0, 0))

    # -- Quick edits ----------------------------------------------------------------

    def test_a_tile_with_a_tight_crop_is_cut_from_the_large_view_which_is_not_saved(self):
        make_photo(self.card / "one.jpg", taken=TAKEN, size=(4000, 3000))
        shoot_id, photo = self.add()
        crop = {"x": 0.25, "y": 0.25, "w": 0.3, "h": 0.3}
        qe = self.lib.set_quick_edit(shoot_id, photo["id"], {"crop": crop})["quick_edit_hash"]
        self.assertEqual(shown_size(self.view(shoot_id, photo, "one.jpg", 480, qe=qe)), (480, 360))
        self.assertEqual(self.saved(), (1, 0))
        self.assertEqual(self.lib.missing_tiles(), [])
        # The grid shows the edited tile, so looking at the untouched one leaves nothing behind.
        self.view(shoot_id, photo, "one.jpg", 480)
        self.assertEqual(self.saved(), (1, 0))
        self.view(shoot_id, photo, "one.jpg", 1600, qe="1")
        self.assertEqual(self.saved(), (1, 1))

    def test_a_large_quick_edit_of_a_sony_photo_starts_from_the_photo_itself(self):
        camera_jpeg(self.card / "DSC1.JPG", make="SONY")
        shoot_id, photo = self.add()
        qe = self.lib.set_quick_edit(shoot_id, photo["id"], {"rotate90": 90})["quick_edit_hash"]
        large = self.view(shoot_id, photo, "DSC1.JPG", 1600, qe=qe)
        self.assertEqual((shown_size(large), color(large)), ((1600, 1067), "red"))
        self.assertEqual(color(self.view(shoot_id, photo, "DSC1.JPG", 1600)), "blue")

    # -- Files that are gone, cards and the review queue ----------------------------

    def test_saved_previews_outlive_their_file_and_can_still_be_edited(self):
        make_photo(self.card / "one.jpg", taken=TAKEN, size=(2400, 1600))
        shoot_id, photo = self.add()
        large = self.view(shoot_id, photo, "one.jpg", 1600)
        self.lib.set_quick_edit(shoot_id, photo["id"], {"rotate90": 90})
        path = self.lib.shoots[shoot_id]["path"] / "one.jpg"
        path.chmod(0o666)
        path.unlink()
        self.assertEqual(self.view(shoot_id, photo, "one.jpg", 1600), large)
        self.assertEqual(shown_size(self.view(shoot_id, photo, "one.jpg", 480, qe="1")), (320, 480))
        self.assertEqual(shown_size(self.view(shoot_id, photo, "one.jpg", 480)), (480, 320))
        self.lib.preview_cache.clear("large")
        with self.assertRaises(KiraError):
            self.view(shoot_id, photo, "one.jpg", 1600)

    def test_empty_trash_removes_only_unreferenced_previews(self):
        make_photo(self.card / "one.jpg", taken=TAKEN)
        make_photo(self.card / "two.jpg", taken="2026:01:02 12:35:00", seed=2)
        shoot_id = self.lib.create_shoot("Trip", "2026")["id"]
        self.lib.import_folder(self.card, shoot_id)
        one, two = list(self.lib.shoots[shoot_id]["photos"].values())
        for photo in (one, two):
            for size in (480, 1600):
                self.view(shoot_id, photo, photo["files"][0]["name"], size)
        self.assertEqual(self.saved(), (2, 2))
        self.lib.delete_file(shoot_id, one["id"])
        self.assertEqual(self.saved(), (2, 2))
        self.lib.empty_trash()
        self.lib.open(self.root)
        self.assertEqual(self.saved(), (1, 1))
        with patch.object(self.lib, "_render", side_effect=AssertionError("lost surviving preview")):
            for size in (480, 1600):
                self.view(shoot_id, two, two["files"][0]["name"], size)

    def test_browsing_a_card_keeps_tiles_in_memory_only(self):
        source = make_photo(self.card / "one.jpg", taken=TAKEN)
        browser = SourceBrowser(self.lib)
        tile = browser.preview(str(source), 480)
        browser.preview(str(source), 1600)
        self.assertEqual(self.saved(), (0, 0))
        self.assertEqual([path.name for path in self.card.iterdir()], ["one.jpg"])
        with patch.object(self.lib, "_preview_of", side_effect=AssertionError("read again")):
            self.assertEqual(browser.preview(str(source), 480), tile)
        make_photo(source, taken=TAKEN, seed=3, size=(300, 200))
        self.assertEqual(shown_size(browser.preview(str(source), 480)), (300, 200))

    def test_a_waiting_file_has_a_preview(self):
        path = make_photo(self.root / "_unmatched" / "abc_one.jpg", taken=TAKEN)
        self.lib.state.execute(
            "INSERT INTO review (id, created_at, kind, path, payload) VALUES (?,?,?,?,?)",
            ("abc", "2026", "unmatched", str(path), '{"sha256": "f00d", "shoot_id": "s", "edited": true}'),
        )
        self.assertEqual(shown_size(self.lib.review_preview("abc", 480)), (480, 360))


if __name__ == "__main__":
    unittest.main()
