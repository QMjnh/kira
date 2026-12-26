"""Previews kept beside the photo folder: what survives, what is made again, and what is never touched."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from kira import preview_cache
from kira.errors import KiraError
from kira.preview_cache import BUCKETS, PreviewCache, cache_folder
from kira.statedb import StateDB


def tile(number: int, size: int = 2000) -> bytes:
    return b"\xff\xd8" + f"tile {number} ".encode().ljust(size, bytes([number % 200])) + b"\xff\xd9"


class PreviewCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name).resolve()
        self.root = self.temp / "drive" / "photos"
        self.root.mkdir(parents=True)
        self.home = cache_folder(self.root)
        self.state = StateDB(self.temp / "data" / "kira.sqlite3")
        self.addCleanup(self.state.close)
        self.cache = self.open()

    def open(self, root: Path | None = None) -> PreviewCache:
        """A cache that remembers nothing, as after a restart."""
        cache = PreviewCache(self.state)
        cache.set_root(root or self.root)
        return cache

    def fill(self, count: int = 5, pack: str = "trip") -> dict[str, bytes]:
        tiles = {f"{pack}{number}-480": tile(number) for number in range(count)}
        for key, data in tiles.items():
            self.assertTrue(self.cache.put("grid", {key: data}, pack))
        return tiles

    def shown(self, tiles: dict[str, bytes], cache: PreviewCache | None = None) -> list[str]:
        """The keys that are still there. None of them may show another picture."""
        cache = cache or self.open()
        found = {key: cache.get("grid", key) for key in tiles}
        self.assertEqual({key: data for key, data in found.items() if data}, {k: tiles[k] for k in found if found[k]})
        return [key for key, data in found.items() if data]

    def test_previews_are_kept_beside_the_photo_folder_and_apart_by_kind(self):
        self.assertEqual(self.home.parent, self.root.parent / "Kira Cache")
        for number, bucket in enumerate(BUCKETS):
            self.assertIsNone(self.cache.get(bucket, "same"))
            self.assertTrue(self.cache.put(bucket, {"same": tile(number)}, "2026-07"))
        again = self.open()
        self.assertEqual([again.get(bucket, "same") for bucket in BUCKETS], [tile(number) for number in range(4)])
        stats = again.stats()
        self.assertEqual((stats["path"], stats["online"]), (str(self.home), True))
        self.assertEqual(stats["buckets"], {bucket: {"bytes": len(tile(0)), "count": 1} for bucket in BUCKETS})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_library_on_a_whole_drive_keeps_them_inside(self):
        drive = Path(self.root.anchor)
        self.assertEqual(cache_folder(drive).parent, drive / ".kira-cache")
        if drive.drive:
            self.assertEqual(cache_folder(Path("G:/photos")).parts[1:], cache_folder(Path("Q:/Photos")).parts[1:])
        self.assertNotEqual(cache_folder(self.root), cache_folder(self.root.parent / "other" / "photos"))

    def test_one_read_brings_the_tiles_made_around_it(self):
        with patch.multiple(preview_cache, READ_BEHIND=5000, READ_AHEAD=10000):
            tiles = self.fill(20)
            cache, reads = self.open(), []
            real = cache._read_around
            with patch.object(cache, "_read_around", lambda *wanted: reads.append(wanted[1]) or real(*wanted)):
                self.assertEqual(self.shown(tiles, cache), list(tiles))
                self.assertEqual(reads, ["trip0-480", "trip5-480", "trip10-480", "trip15-480"])
                self.shown(tiles, cache)
                self.assertEqual(len(reads), 4)

    def test_memory_is_bounded(self):
        with patch.object(preview_cache, "MEMORY_BYTES", 10_000):
            tiles = self.fill(20)
            self.assertEqual(self.shown(tiles, self.cache), list(tiles))
            self.assertLessEqual(sum(map(len, self.cache._memory.values())), 10_000)
            self.assertEqual(self.cache._memory_bytes, sum(map(len, self.cache._memory.values())))

    def test_a_new_preview_replaces_the_old_one(self):
        self.fill()
        for bucket in ("grid", "large"):
            for number in (7, 8):
                self.cache.put(bucket, {"trip1-480": tile(number)}, "elsewhere")
            self.assertEqual(self.open().get(bucket, "trip1-480"), tile(8))
        self.assertEqual(len(self.cache.keys("grid")), 5)

    def test_discarding_photos_frees_their_space_and_nothing_else(self):
        trip, other = self.fill(), self.fill(pack="other")
        self.cache.put("grid", {"trip1-480-qe-abc": tile(9)}, "trip")
        self.cache.put("large", {"trip1-1600": tile(1), "trip1-1600-qe-abc": tile(1), "trip2-1600": tile(2)})
        self.cache.put("google_grid", {"trip1": tile(1)}, "2026-07")
        self.cache.discard({"trip1", "unknown"})
        self.assertEqual(self.shown(trip), [key for key in trip if key != "trip1-480"])
        self.assertEqual(self.shown(other), list(other))
        self.assertIsNone(self.open().get("grid", "trip1-480-qe-abc"))
        self.assertEqual((self.home / "grid" / "trip.tiles").stat().st_size, 4 * len(tile(0)))
        self.assertEqual([path.name for path in (self.home / "large").iterdir()], ["trip2-1600.jpg"])
        self.assertEqual(self.open().get("google_grid", "trip1"), tile(1))

    def test_clear_empties_one_bucket_and_leaves_other_files(self):
        tiles = self.fill()
        self.cache.put("large", {"trip1-1600": tile(1)})
        own = self.home / "grid" / "my notes.txt"
        own.write_text("mine")
        self.cache.clear("grid")
        self.assertEqual((self.shown(tiles), self.cache.keys("grid")), ([], set()))
        self.assertEqual(list((self.home / "grid").iterdir()), [own])
        self.assertEqual(self.open().get("large", "trip1-1600"), tile(1))
        self.assertEqual(self.shown(self.fill()), list(tiles))

        with patch.object(preview_cache.os, "unlink", side_effect=PermissionError("in use")):
            with self.assertRaises(KiraError):
                self.cache.clear("grid")

    def test_an_unplugged_drive_is_left_alone_and_works_again_later(self):
        tiles = self.fill()
        cache = self.open()
        away = self.root.rename(self.temp / "away")
        self.assertEqual(self.shown(tiles, cache), [])
        self.assertFalse(cache.put("grid", {"new-480": tile(1)}, "trip"))
        self.assertFalse(cache.put("large", {"new-1600": tile(1)}))
        cache.discard({"trip1"})
        with self.assertRaises(KiraError):
            cache.clear("grid")
        self.assertFalse(cache.stats()["online"])
        self.assertFalse(self.root.exists())
        away.rename(self.root)
        self.assertEqual(self.shown(tiles, cache), list(tiles))

    def test_a_drive_that_cannot_be_written_still_shows_its_previews(self):
        tiles = self.fill()
        with (
            patch.object(Path, "open", side_effect=PermissionError("write protected")),
            self.assertLogs("kira") as logs,
        ):
            for _ in range(3):
                self.assertFalse(self.cache.put("grid", {"new-480": tile(1)}, "trip"))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.shown(tiles), list(tiles))

    def test_tiles_of_a_deleted_file_are_missing(self):
        trip, other = self.fill(), self.fill(pack="other")
        (self.home / "grid" / "trip.tiles").unlink()
        self.assertEqual(self.shown(trip), [])
        self.assertEqual(self.cache.keys("grid"), set(other))

    def test_damaged_previews_are_missing_and_never_show_another_photo(self):
        tiles = self.fill()
        pack = self.home / "grid" / "trip.tiles"
        whole, each = pack.read_bytes(), len(tile(0))
        self.cache.put("large", {"cut-1600": tile(1)})
        (self.home / "large" / "cut-1600.jpg").write_bytes(tile(1)[:-100])
        self.assertIsNone(self.open().get("large", "cut-1600"))

        # An unplugged drive can lose the end of what was written, or keep zeros in its place.
        pack.write_bytes(whole[: 3 * each + 10])
        self.assertEqual(self.shown(tiles), list(tiles)[:3])
        pack.write_bytes(whole[: 3 * each] + bytes(2 * each))
        self.assertEqual(self.shown(tiles), list(tiles)[:3])

        # New tiles then lie where the lost ones were.
        pack.write_bytes(whole[: 3 * each])
        self.cache.put("grid", {"new-480": tile(50)}, "trip")
        self.assertEqual(self.shown({**tiles, "new-480": tile(50)}), [*list(tiles)[:3], "new-480"])
        self.assertEqual(len(self.cache.keys("grid")), 4)

    def test_many_threads_get_the_right_tiles(self):
        with patch.multiple(preview_cache, READ_BEHIND=4000, READ_AHEAD=8000, MEMORY_BYTES=20_000):
            tiles = self.fill(40)
            cache, wrong = self.open(), []

            def read(offset: int) -> None:
                for number in range(120):
                    key = f"trip{(number * 7 + offset) % 40}-480"
                    if cache.get("grid", key) != tiles[key]:
                        wrong.append(key)

            def write() -> None:
                for number in range(40):
                    cache.put("grid", {f"more{number}-480": tile(number)}, "trip")

            threads = [threading.Thread(target=read, args=(n,)) for n in range(6)] + [threading.Thread(target=write)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(wrong, [])

    def test_tiles_in_memory_do_not_wait_for_the_drive(self):
        self.fill()
        with self.cache._lock:
            self.assertEqual(self.cache.get("grid", "trip1-480"), tile(1))

    def test_no_file_stays_open(self):
        self.shown(self.fill())
        self.cache.put("large", {"trip1-1600": tile(1)})
        self.cache.discard({"trip2"})
        self.home.rename(self.home.with_name("moved"))  # Windows refuses this while a file is open


if __name__ == "__main__":
    unittest.main()
