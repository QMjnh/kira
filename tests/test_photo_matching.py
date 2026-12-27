"""Which photo a file belongs to when its capture time does not tell."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from test_library_api import make_photo

from kira import tiles
from kira.ipad import Outbox
from kira.library import LOOKS_THE_SAME, NO_MATCH, Library, stem_key
from kira.tasks import TaskRunner
from kira.tiles import TileMaker

UNNAMED = "ipad-20261224-210457.jpg"


class PhotoMatchingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "Library").mkdir()
        self.lib = Library(self.base / "data", self.base / "Library")
        self.addCleanup(self.lib.close)
        self.ipad = Outbox(self.lib)
        self.addCleanup(self.ipad.close)
        self.maker = TileMaker(self.lib, TaskRunner())
        for name, value in (("GAP_SECONDS", 0), ("drive_idle_time", lambda path: None)):
            patcher = patch.object(tiles, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def undated(self, source: Path, name: str, *, moved: int = 0) -> Path:
        """The picture as a social app saves it: smaller and without a date. ``moved`` makes it another shot."""
        path = self.base / "saved" / name
        path.parent.mkdir(exist_ok=True)
        with Image.open(source) as image:
            picture = image.convert("RGB")
        if moved:
            ImageDraw.Draw(picture).rectangle((300 + moved, 60, 420 + moved, 420), fill=(10, 20, 30))
        picture.resize((480, 360)).save(path, "JPEG", quality=70)
        return path

    def add(self, shoot: str, *paths: Path) -> list[dict]:
        found = self.lib.find_shoot(shoot) or self.lib.create_shoot(shoot, "2026")
        return [self.lib.ingest_file(path, found["id"], source_kind="folder") for path in paths]

    def receive(self, path: Path, name: str = UNNAMED) -> dict:
        staged = self.lib.staging_path(name)
        staged.write_bytes(path.read_bytes())
        return self.ipad.receive(staged, name)

    def edit(self, name: str, taken: str, seed: int) -> Path:
        return make_photo(self.base / name, taken=taken, seed=seed, software="Adobe Lightroom 12.1", tint=15)

    def suggested(self) -> list[tuple[str, list[str], str]]:
        return [
            (
                item["reason"],
                [found["photo_id"] for found in item["candidates"]],
                self.lib.shoot(item["shoot_id"])["name"],
            )
            for item in self.lib.review_items()
        ]

    def test_uploads_without_a_name_in_the_same_second_have_nothing_to_do_with_each_other(self):
        window = make_photo(self.base / "IMG_8480.jpg", taken="2026:12:03 16:51:25", seed=1)
        [filed] = self.add("Sydney", window)
        self.ipad.send(filed["shoot_id"], [filed["photo_id"]])
        self.assertEqual(self.receive(self.edit("a.jpg", "2026:12:03 16:51:25", 1))["photo_id"], filed["photo_id"])

        result = self.receive(self.edit("b.jpg", "2026:07:28 01:07:30", 5))
        self.assertEqual((result["status"], result["detail"]), ("review", NO_MATCH))
        self.assertEqual(self.suggested(), [(NO_MATCH, [], "Sydney")])

    def test_a_real_name_still_leads_to_a_photo_that_lost_its_date(self):
        [filed] = self.add("Trip", make_photo(self.base / "DSC01609.jpg", taken="2026:05:01 10:00:00", seed=2))
        self.assertEqual(
            self.add("Trip", self.undated(self.base / "DSC01609.jpg", "DSC01609.png.jpg"))[0]["role"], "copy"
        )
        self.assertEqual(len(self.lib.photo(filed["shoot_id"], filed["photo_id"])[1]["files"]), 2)

    def test_the_whole_library_is_searched_and_the_user_confirms(self):
        original = make_photo(self.base / "selfie.jpg", taken="2026:07:27 23:53:17", seed=3)
        [saved] = self.add("NYC", self.undated(original, "8ABC2795.jpg"))
        other = make_photo(self.base / "bridge.jpg", taken="2026:07:27 23:40:00", seed=6)
        self.add("NYC", other)
        [sent] = self.add("Sydney", make_photo(self.base / "DSC07316.jpg", taken="2026:12:04 22:38:31", seed=1))
        self.ipad.send(sent["shoot_id"], [sent["photo_id"]])

        result = self.receive(self.edit("selfie-edit.jpg", "2026:07:27 23:53:17", 3))
        self.assertEqual(result["status"], "review")
        self.assertEqual(self.suggested(), [(LOOKS_THE_SAME, [saved["photo_id"]], "NYC")])
        self.lib.resolve_review(result["review_id"], "edit", saved["shoot_id"], saved["photo_id"])
        roles = [record["role"] for record in self.lib.photo(saved["shoot_id"], saved["photo_id"])[1]["files"]]
        self.assertEqual((roles, self.lib.review_count()), (["original", "edit"], 0))

    def test_a_photo_taken_at_another_time_is_not_suggested(self):
        self.add("Trip", make_photo(self.base / "one.jpg", taken="2026:05:01 10:00:00", seed=2))
        self.assertTrue(self.maker.fill())
        self.receive(self.edit("two.jpg", "2026:05:01 10:00:09", 2))
        self.assertEqual(self.suggested(), [(NO_MATCH, [], "Trip")])

    def test_undated_files_are_only_held_back_for_the_same_picture(self):
        original = make_photo(self.base / "fountain.jpg", taken="2026:05:01 10:00:00", seed=2)
        [filed] = self.add("Trip", original)
        self.assertTrue(self.maker.fill())
        same, another = self.add(
            "Phone", self.undated(original, "A9AE719F.jpg"), self.undated(original, "FSFL7163.jpg", moved=60)
        )
        self.assertEqual((same["status"], another["status"]), ("review", "new"))
        self.assertEqual(self.suggested(), [(LOOKS_THE_SAME, [filed["photo_id"]], "Phone")])

    def test_photos_from_a_camera_are_not_looked_up(self):
        with patch.object(self.lib, "_signature_of", side_effect=AssertionError("decoded for nothing")):
            self.add("Trip", make_photo(self.base / "one.jpg", taken="2026:05:01 10:00:00"))

    def test_blank_pictures_do_not_match_each_other(self):
        paths = [self.base / "black.png", self.base / "white.png"]
        for path, color in zip(paths, ("black", "white"), strict=True):
            Image.new("RGB", (200, 100), color).save(path)
        self.assertEqual([result["status"] for result in self.add("Trip", *paths)], ["new", "new"])

    def test_files_that_already_wait_get_better_suggestions_once_the_library_is_signed(self):
        original = make_photo(self.base / "skyline.jpg", taken="2026:07:28 01:07:30", seed=4)
        [saved] = self.add("NYC", self.undated(original, "EC05AA9C.jpg"))
        [window] = self.add("Sydney", make_photo(self.base / "IMG_8480.jpg", taken="2026:12:03 16:51:25", seed=1))
        shoot, photo = self.lib.photo(window["shoot_id"], window["photo_id"])
        photo["files"][0]["original_name"] = UNNAMED
        self.lib.state.execute("DELETE FROM signatures")
        self.lib._signatures.clear()
        with patch.object(
            self.lib, "_classify_photo", return_value=self.lib._review([(shoot, photo)], "Same name, but different")
        ):
            self.receive(self.edit("skyline-edit.jpg", "2026:07:28 01:07:30", 4))
        self.assertEqual(self.suggested(), [(NO_MATCH, [], "Sydney")])

        self.lib.state.set("preview_enabled:grid", "0")
        self.assertTrue(self.maker.fill())
        self.assertEqual((self.lib.unsigned_photos(), len(self.lib.preview_cache.keys("grid"))), ([], 0))
        self.assertEqual(self.suggested(), [(LOOKS_THE_SAME, [saved["photo_id"]], "Sydney")])

    def test_shots_of_the_same_second_stay_suggested(self):
        taken = "2026:05:01 10:00:00"
        photos = self.add("Trip", *(make_photo(self.base / f"DSC{n}.jpg", taken=taken, seed=n) for n in (1, 2)))
        with patch.object(self.lib, "_closest", return_value=None):
            self.receive(self.edit("edit.jpg", taken, 7))
        [(reason, found, _)] = self.suggested()
        self.assertEqual(reason, "Several photos were taken in the same second")
        self.assertEqual(sorted(found), sorted(photo["photo_id"] for photo in photos))

    def test_signatures_survive_a_restart_and_a_damaged_tile(self):
        [one, two] = self.add(
            "Trip", *(make_photo(self.base / f"{n}.jpg", taken=f"2026:05:01 10:00:0{n}", seed=n) for n in (1, 2))
        )
        digest = self.lib.photo(one["shoot_id"], one["photo_id"])[1]["files"][0]["sha256"]
        self.assertTrue(self.maker.fill())
        self.lib.preview_cache.put("grid", {f"{digest}-480": b"\xff\xd8 damaged \xff\xd9"}, one["shoot_id"])
        self.lib.state.execute("DELETE FROM signatures")
        self.lib._signatures.clear()
        self.assertTrue(self.maker.fill())
        self.assertEqual(self.lib.unsigned_photos(), [(one["shoot_id"], one["photo_id"])])
        with patch.object(self.lib, "sign_photo", side_effect=AssertionError("tried in vain again")):
            self.assertTrue(self.maker.fill())
        self.lib.flush()
        again = Library(self.base / "data", self.base / "Library")
        self.addCleanup(again.close)
        self.assertEqual(again.unsigned_photos(), [(one["shoot_id"], one["photo_id"])])

    def test_numbers_after_a_clock_time_count_different_photos(self):
        whatsapp = "WhatsApp Image 2026-08-18 at 02.47.56"
        names = [f"{whatsapp}{number}.jpeg" for number in ("", " (1)", " (2)", " (3)")]
        self.assertEqual(len({stem_key(name) for name in names}), 4)
        self.assertEqual(stem_key(f"{whatsapp} (1)_edit2.jpeg"), stem_key(names[1]))
        for name in ("IMG_1234 (1).jpg", "IMG_1234(2).jpg", "IMG_1234  (3).jpg", "IMG_1234 (1) (1).jpg"):
            self.assertEqual(stem_key(name), "img_1234")

        base = make_photo(self.base / "group.jpg", taken="2026:08:18 02:47:56", seed=2)
        results = self.add(
            "Baltimore", *(self.undated(base, name, moved=number * 50) for number, name in enumerate(names))
        )
        self.assertEqual([result["status"] for result in results], ["new"] * 4)
        self.assertEqual([result["file"] for result in results], names)

    def test_the_review_count_does_not_look_for_suggestions(self):
        self.receive(self.edit("a.jpg", "2026:05:01 10:00:00", 1))
        with patch.object(self.lib, "_same_picture", side_effect=AssertionError("searched for a number")):
            self.assertEqual((self.lib.review_count(), self.lib.review_count("ipad")), (1, 1))
            self.assertEqual((self.lib.review_count("folder"), self.lib.overview()["review_count"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
