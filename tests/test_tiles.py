"""Grid tiles made in the background: which ones, and when they have to wait."""

import os
import shutil
import tempfile
import threading
import time
import unittest
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from test_library_api import make_photo

from kira import tiles
from kira.errors import KiraError
from kira.library import Library
from kira.tasks import TaskRunner
from kira.tiles import TileMaker
from kira.winshell import drive_idle_time


class TileMakerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "Library"
        self.root.mkdir()
        self.lib = Library(self.base / "data", self.root)
        self.addCleanup(self.lib.close)
        self.tasks = TaskRunner()
        self.maker = TileMaker(self.lib, self.tasks)
        self.addCleanup(self.maker.close)
        self.idle_share = 1.0
        self.clock = 0
        for name, value in (
            ("drive_idle_time", self.drive_idle_time),
            ("CHECK_SECONDS", 0.01),
            ("GAP_SECONDS", 0.001),
            ("QUIET_SECONDS", 0.01),
        ):
            patcher = patch.object(tiles, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def drive_idle_time(self, path):
        self.assertEqual(path, self.root)
        self.clock += 100
        return self.clock * self.idle_share, self.clock

    def add_photos(self, name: str, year: str, count: int = 3) -> str:
        card = self.base / name
        for number in range(count):
            make_photo(card / f"{name}{number}.jpg", taken=f"{year}:01:02 12:34:5{number}", seed=number)
        shoot_id = self.lib.create_shoot(name, year)["id"]
        self.lib.import_folder(card, shoot_id)
        return shoot_id

    def names(self) -> list[str]:
        return [name for _, _, name, _ in self.lib.missing_tiles()]

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, "nothing happened in time")
            time.sleep(0.005)

    def test_it_makes_the_tiles_the_grid_asks_for_newest_shoot_first(self):
        self.add_photos("Old", "2024")
        shoot_id = self.add_photos("New", "2026")
        self.assertEqual(self.names(), ["New0.jpg", "New1.jpg", "New2.jpg", "Old0.jpg", "Old1.jpg", "Old2.jpg"])
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.names(), [])
        self.assertEqual(len(self.lib.preview_cache.keys("grid")), 6)

        photo_id = next(iter(self.lib.shoots[shoot_id]["photos"]))
        self.lib.set_quick_edit(shoot_id, photo_id, {"brightness": 40})
        [(_, _, name, qe)] = self.lib.missing_tiles()
        cover = self.lib.shoot_summary(self.lib.shoots[shoot_id])["cover"]
        self.assertEqual((cover["photo_id"], cover["quick_edit_hash"]), (photo_id, qe))
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.names(), [])
        with patch.object(self.lib, "_render", side_effect=AssertionError("the tile was not there")):
            self.assertEqual(self.lib.preview(shoot_id, photo_id, name, 480, qe=qe)[:2], b"\xff\xd8")

    def test_it_waits_for_tasks_and_for_other_programs_on_the_drive(self):
        self.add_photos("Trip", "2026")
        finish = threading.Event()
        self.addCleanup(finish.set)
        self.idle_share = 0.5
        self.tasks.start("import", "Import", lambda task: finish.wait(10))
        self.maker.start()
        for step in (lambda: None, finish.set):
            step()
            seen = self.clock
            self.wait_for(lambda seen=seen: self.clock > seen + 2000)  # it looked at the drive ten more times
            self.assertEqual(len(self.names()), 3)
        self.wait_for(lambda: not self.tasks.busy)
        self.idle_share = 1.0
        self.wait_for(lambda: not self.names())

    def test_a_task_that_starts_halfway_gets_the_drive_after_the_current_tile(self):
        self.add_photos("Trip", "2026")
        finish = threading.Event()
        self.addCleanup(finish.set)
        real = self.lib.preview

        def preview(*args, **kwargs):
            if not self.tasks.busy:
                self.tasks.start("import", "Import", lambda task: finish.wait(10))
            return real(*args, **kwargs)

        with patch.object(self.lib, "preview", preview):
            self.maker.start()
            self.wait_for(lambda: len(self.names()) == 2)
            seen = self.clock
            self.wait_for(lambda: self.clock > seen + 2000)
            self.assertEqual(len(self.names()), 2)
            self.maker.close()

    def test_new_photos_get_their_tiles_without_asking(self):
        self.maker.start()
        self.add_photos("One", "2025")
        self.wait_for(lambda: not self.names())
        self.add_photos("Two", "2026")
        self.wait_for(lambda: not self.names())
        self.assertEqual(len(self.lib.preview_cache.keys("grid")), 6)

    def test_a_change_halfway_starts_over(self):
        shoot_id = self.add_photos("Trip", "2026")
        real, asked = self.lib.preview, []

        def preview(shoot_id, photo_id, name, size, *, qe):
            asked.append(name)
            if len(asked) == 1:
                self.lib.update_tags(shoot_id, [photo_id], ["to-edit"], [])
            return real(shoot_id, photo_id, name, size, qe=qe)

        with patch.object(self.lib, "preview", preview):
            self.assertFalse(self.maker.fill())
            self.assertTrue(self.maker.fill())
        self.assertEqual(asked, ["Trip0.jpg", "Trip1.jpg", "Trip2.jpg"])
        self.assertEqual(len(self.lib.shoots[shoot_id]["photos"]), 3)

    def test_previews_in_the_working_folder_move_to_the_library_drive(self):
        shoot_id = self.add_photos("Trip", "2026")
        digests = [photo["files"][0]["sha256"] for photo in self.lib.shoots[shoot_id]["photos"].values()]
        self.lib.state.executemany(
            """INSERT INTO gp_items (media_key, dedup_key, local_time, thumbnail_url, width, height, video, archived, owned,
               seen_at) VALUES (?, 'd', ?, '', 1, 1, 0, 0, 1, '')""",
            [("AF1-Qip-400-x", "2026:07:01 10:00:00"), ("AF1_b", "")],
        )

        def jpeg(name: str) -> bytes:
            return b"\xff\xd8" + name.encode() + b"\xff\xd9"

        old = {
            "thumbnails": [
                f"{digests[0]}-480",
                f"{digests[1]}-480-qe-abc",
                f"{digests[1]}-1600",
                "f00d-480",
                "damaged",
            ],
            "gphotos-thumbnails": ["AF1-Qip-400-x-400", "AF1-Qip-400-x-1600", "AF1_b-400", "gone-400"],
        }
        for folder, names in old.items():
            (self.lib.data_root / folder).mkdir()
            for name in names:
                (self.lib.data_root / folder / f"{name}.jpg").write_bytes(jpeg(name))
        (self.lib.data_root / "thumbnails" / f"{digests[2]}-480.jpg").write_bytes(b"\xff\xd8 cut off")
        (self.lib.data_root / "gphotos-thumbnails" / "AF1_b-400-123.tmp").write_bytes(b"left over")
        Image.new("RGBA", (400, 300), "teal").save(self.lib.data_root / "gphotos-thumbnails" / "AF1_b-1600.jpg", "PNG")
        cache = self.lib.preview_cache
        cache.put("grid", {f"{digests[0]}-480": jpeg("newer")}, shoot_id)

        with patch.object(cache, "put", return_value=False), self.assertRaises(OSError):
            self.maker.fill()
        self.assertTrue((self.lib.data_root / "thumbnails" / f"{digests[1]}-1600.jpg").exists())

        self.assertTrue(self.maker.fill())
        self.assertEqual([name for name in old if (self.lib.data_root / name).exists()], [])
        self.assertEqual(cache.get("grid", f"{digests[0]}-480"), jpeg("newer"))
        for name in (f"{digests[1]}-480-qe-abc", f"{digests[1]}-1600"):
            self.assertEqual(cache.get("large" if "1600" in name else "grid", name), jpeg(name))
        self.assertIsNone(cache.get("grid", "f00d-480"))
        self.assertEqual(cache.get("google_grid", "AF1-Qip-400-x"), jpeg("AF1-Qip-400-x-400"))
        self.assertEqual(cache.get("google_large", "AF1-Qip-400-x"), jpeg("AF1-Qip-400-x-1600"))
        self.assertEqual(cache.get("google_grid", "AF1_b"), jpeg("AF1_b-400"))
        with Image.open(BytesIO(cache.get("google_large", "AF1_b"))) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (400, 300)))
        self.assertEqual(cache.keys("google_grid"), {"AF1-Qip-400-x", "AF1_b"})
        self.assertEqual(self.names(), [])  # the damaged one was made again, and so was the one nobody had

    def test_cleared_tiles_come_back_on_request_and_none_are_made_while_switched_off(self):
        self.add_photos("Trip", "2026")
        self.maker.start()
        self.wait_for(lambda: not self.names())
        self.lib.state.set("preview_enabled:grid", "0")
        self.lib.preview_cache.clear("grid")
        with patch.object(self.lib, "preview", side_effect=AssertionError("switched off")) as preview:
            self.maker.invalidate()
            self.assertTrue(self.maker.fill())
            time.sleep(0.1)
            preview.assert_not_called()
        self.assertEqual(len(self.names()), 3)
        self.lib.state.set("preview_enabled:grid", "1")
        self.maker.invalidate()
        self.wait_for(lambda: not self.names())

    def test_a_request_tries_files_without_a_preview_again(self):
        self.add_photos("Trip", "2026", count=1)
        with patch.object(self.lib, "preview", side_effect=KiraError(HTTPStatus.NOT_FOUND, "No preview")):
            self.assertTrue(self.maker.fill())
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.names(), ["Trip0.jpg"])
        self.maker.invalidate()
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.names(), [])

    def test_a_tile_that_failed_is_tried_again_at_the_end(self):
        self.add_photos("Trip", "2026")
        real, asked = self.lib.preview, []

        def preview(shoot_id, photo_id, name, size, *, qe):
            asked.append(name)
            if len(asked) == 1:
                raise KiraError(HTTPStatus.NOT_FOUND, "No preview")
            return real(shoot_id, photo_id, name, size, qe=qe)

        with patch.object(self.lib, "preview", preview):
            self.assertTrue(self.maker.fill())
        self.assertEqual(asked, ["Trip0.jpg", "Trip1.jpg", "Trip2.jpg", "Trip0.jpg"])
        self.assertEqual(self.names(), [])

    def test_a_file_without_a_preview_is_not_read_forever(self):
        shoot_id = self.add_photos("Trip", "2026", count=2)
        broken = next(iter(self.lib.shoots[shoot_id]["photos"].values()))["files"][0]
        path = self.lib.shoots[shoot_id]["path"] / broken["name"]
        path.chmod(0o666)
        path.write_bytes(b"not a photo")
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.names(), [broken["name"]])
        with patch.object(self.lib, "preview", side_effect=AssertionError("read again")):
            self.assertTrue(self.maker.fill())

    def test_it_goes_on_where_it_was_when_the_drive_comes_back(self):
        self.add_photos("Trip", "2026")
        real, away = self.lib.preview, self.base / "Unplugged"

        def unplug(*args, **kwargs):
            shutil.move(self.root, away)
            return real(*args, **kwargs)

        with patch.object(self.lib, "preview", unplug):
            self.assertFalse(self.maker.fill())
        self.assertFalse(self.maker.fill())
        shutil.move(away, self.root)
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.names(), [])

    @unittest.skipUnless(os.name == "nt", "Windows counts how busy a drive is")
    def test_windows_tells_how_long_a_drive_rested(self):
        before = drive_idle_time(self.base)
        time.sleep(0.05)
        after = drive_idle_time(self.base)
        self.assertGreater(after[1], before[1])
        self.assertLessEqual(after[0] - before[0], (after[1] - before[1]) * 1.2)
        self.assertIsNone(drive_idle_time(Path("//server/share/photos")))


if __name__ == "__main__":
    unittest.main()
