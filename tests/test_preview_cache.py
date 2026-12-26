"""Previews kept beside the photo folder: what survives, what is made again, and what is never touched."""

import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from kira import preview_cache
from kira.errors import KiraError
from kira.preview_cache import BUCKETS, INDEX_NAME, PreviewCache, cache_folder


def tile(number: int, size: int = 2000) -> bytes:
    return f"tile {number} ".encode().ljust(size, bytes([number % 256]))


class PreviewCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.drive = Path(tmp.name).resolve() / "drive"
        self.root = self.drive / "photos"
        self.root.mkdir(parents=True)
        self.home = cache_folder(self.root)
        self.cache = self.open()
        self.reads = []

    def open(self, root: Path | None = None) -> PreviewCache:
        cache = PreviewCache()
        cache.set_root(root or self.root)
        return cache

    def count_reads(self):
        """Note every file opened for reading from here on."""
        original = Path.open

        def opened(path, mode="r", *args, **kwargs):
            if mode == "rb":
                self.reads.append(path.name)
            return original(path, mode, *args, **kwargs)

        patcher = patch.object(Path, "open", opened)
        patcher.start()
        self.addCleanup(patcher.stop)

    def packs(self, bucket: str = "grid") -> list[Path]:
        return sorted((self.home / bucket).glob("*.pack"))

    def snapshot(self) -> dict[str, bytes]:
        return {str(path): path.read_bytes() for path in self.drive.rglob("*") if path.is_file()}

    # -- Keeping previews -----------------------------------------------------------

    def test_previews_are_kept_beside_the_photo_folder(self):
        self.assertEqual(self.home.parent, self.drive / "Kira Cache")
        for number, bucket in enumerate(BUCKETS):
            self.assertIsNone(self.cache.get(bucket, "a", group="s"))
            self.cache.put(bucket, "a", tile(number), group="s")
        for cache in (self.cache, self.open()):
            for number, bucket in enumerate(BUCKETS):
                self.assertEqual(cache.get(bucket, "a", group="s"), tile(number))
                self.assertEqual(cache.keys(bucket), {"a"})
        self.assertEqual(os.listdir(self.root), [])

        stats = self.cache.stats()
        self.assertEqual((stats["path"], stats["online"]), (str(self.home), True))
        self.assertEqual(set(stats["buckets"]), set(BUCKETS))
        self.assertEqual(stats["buckets"]["grid"]["count"], 1)
        size = sum(path.stat().st_size for path in (self.home / "grid").iterdir())
        self.assertEqual(stats["buckets"]["grid"]["bytes"], size)

    def test_keys_and_groups_are_never_paths(self):
        names = ["../../x", "C:\\Windows\\x", "a/b", "nul", "", '\u00e9 \u5199 \n\0"', "\ud800", "x" * 5000]
        for number, name in enumerate(names):
            self.cache.put("grid", name, tile(number), group=name)
        cache = self.open()
        self.assertEqual(cache.keys("grid"), set(names))
        for number, name in enumerate(names):
            self.assertEqual(cache.get("grid", name), tile(number))
        self.assertEqual(sorted(os.listdir(self.drive)), ["Kira Cache", "photos"])
        self.assertEqual(os.listdir(self.home), ["grid"])
        self.assertEqual(len(self.packs()), len(names))

    def test_a_key_stays_unique_when_its_group_changes(self):
        self.cache.put("grid", "a", tile(1), group="old")
        self.assertEqual(self.cache.get("grid", "a", group="new"), tile(1))
        before = self.snapshot()
        self.cache.put("grid", "a", tile(1), group="new")  # the same preview is not stored twice
        self.assertEqual(self.snapshot(), before)
        self.cache.put("grid", "a", tile(2), group="new")
        for cache in (self.cache, self.open()):
            self.assertEqual(cache.get("grid", "a", group="old"), tile(2))
            self.assertEqual(cache.keys("grid"), {"a"})
            self.assertEqual(cache.stats()["buckets"]["grid"]["count"], 1)

    def test_an_unknown_bucket_is_a_mistake(self):
        for call in (self.cache.keys, self.cache.clear, lambda bucket: self.cache.get(bucket, "a")):
            self.assertRaises(ValueError, call, "../grid")
        self.assertRaises(ValueError, self.cache.put, "other", "a", b"")

    # -- Reading few times ----------------------------------------------------------

    def test_one_read_brings_the_neighbouring_tiles(self):
        for number in range(40):
            self.cache.put("grid", f"k{number}", tile(number), group="shoot")
            self.cache.put("grid", f"other{number}", tile(number), group="elsewhere")
        self.assertEqual(len(self.packs()), 2)
        cache = self.open()
        cache.keys("grid")
        self.count_reads()
        for number in reversed(range(40)):
            self.assertEqual(cache.get("grid", f"k{number}", group="shoot"), tile(number))
        self.assertEqual(len(self.reads), 1)

    def test_a_read_brings_one_block_and_a_pack_does_not_grow_forever(self):
        with patch.object(preview_cache, "BLOCK_BYTES", 10_000), patch.object(preview_cache, "PACK_BYTES", 50_000):
            for number in range(60):
                self.cache.put("grid", f"k{number}", tile(number), group="shoot")
            self.assertEqual([path.stat().st_size for path in self.packs()], [50_000, 50_000, 20_000])
            cache = self.open()
            cache.keys("grid")
            self.count_reads()
            for number in range(60):
                self.assertEqual(cache.get("grid", f"k{number}"), tile(number))
            self.assertEqual(len(self.reads), 12)
            cache.put("grid", "k60", tile(60), group="shoot")  # goes on in the last pack
            self.assertEqual(self.packs()[-1].stat().st_size, 22_000)

    def test_large_previews_are_read_one_at_a_time(self):
        for number in range(3):
            self.cache.put("large", f"k{number}", tile(number), group="shoot")
        self.count_reads()
        for number in range(3):
            self.assertEqual(self.cache.get("large", f"k{number}"), tile(number))
        self.assertEqual(len(self.reads), 3)
        self.assertEqual(self.cache._memory_bytes, 0)

    def test_memory_is_bounded(self):
        with patch.object(preview_cache, "MEMORY_BYTES", 9_000), patch.object(preview_cache, "BLOCK_BYTES", 4_000):
            for number in range(20):
                self.cache.put("grid", f"k{number}", tile(number))
            for number in [*range(20), *range(20)]:
                self.assertEqual(self.cache.get("grid", f"k{number}"), tile(number))
                self.assertLessEqual(self.cache._memory_bytes, 9_000)
                self.assertEqual(self.cache._memory_bytes, sum(map(len, self.cache._memory.values())))

    # -- Clearing and switching -----------------------------------------------------

    def test_clear_empties_one_bucket_and_leaves_other_files(self):
        for bucket in BUCKETS:
            self.cache.put(bucket, "a", tile(1))
        self.cache.get("grid", "a")
        mine = [self.home / "grid" / name for name in ("notes.txt", "holiday.pack", "photo.jpg")]
        for path in mine:
            path.write_text("mine")
        self.cache.clear("grid")
        self.assertIsNone(self.cache.get("grid", "a"))
        self.assertEqual(self.cache.keys("grid"), set())
        self.assertEqual(sorted((self.home / "grid").iterdir()), sorted(mine))
        self.assertEqual(self.cache.stats()["buckets"]["grid"], {"bytes": 0, "count": 0})
        for bucket in BUCKETS[1:]:
            self.assertEqual(self.cache.get(bucket, "a"), tile(1))
        self.cache.put("grid", "a", tile(2))
        self.assertEqual(self.cache.get("grid", "a"), tile(2))

    def test_compaction_frees_bytes_and_keeps_google_and_other_shoots(self):
        cache = self.cache
        for bucket in BUCKETS:
            cache.put(bucket, "gone-480", tile(1), group="first")
            cache.put(bucket, "gone-480-qe-abc", tile(2), group="first")
            cache.put(bucket, "keep-480", tile(3), group="first")
            cache.put(bucket, "another-480", tile(4), group="second")
        before = cache.stats()
        cache.get("grid", "gone-480")
        cache.discard_photos({"gone"})
        self.assertIsNone(cache.get("grid", "gone-480"))
        for reopened in (cache, self.open()):
            for bucket in ("grid", "large"):
                self.assertEqual(reopened.keys(bucket), {"keep-480", "another-480"})
                self.assertEqual(reopened.get(bucket, "keep-480"), tile(3))
                self.assertEqual(reopened.get(bucket, "another-480"), tile(4))
                self.assertLess(reopened.stats()["buckets"][bucket]["bytes"], before["buckets"][bucket]["bytes"])
            for bucket in ("google_grid", "google_large"):
                self.assertEqual(reopened.stats()["buckets"][bucket], before["buckets"][bucket])

    def test_failed_replacement_leaves_no_partial_packs_and_can_be_retried(self):
        self.cache.put("grid", "one-480", tile(1))
        self.cache.put("grid", "two-480", tile(2))
        before = self.snapshot()
        with patch.object(os, "replace", side_effect=OSError("disk full")), self.assertLogs("kira", "WARNING"):
            self.cache.discard_photos({"one"})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.open().get("grid", "two-480"), tile(2))
        self.cache.discard_photos({"one"})
        self.assertEqual(self.open().keys("grid"), {"two-480"})

    def test_a_clear_that_fails_says_so_and_still_forgets_the_previews(self):
        self.cache.put("grid", "a", tile(1))
        self.cache.get("grid", "a")
        original = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.suffix == ".pack":
                raise PermissionError("in use")
            original(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink), self.assertRaises(KiraError):
            self.cache.clear("grid")
        self.assertIsNone(self.cache.get("grid", "a"))
        self.assertGreater(self.cache.stats()["buckets"]["grid"]["bytes"], 0)
        self.cache.clear("grid")
        self.assertEqual(self.cache.stats()["buckets"]["grid"]["bytes"], 0)

    def test_every_library_has_its_own_previews(self):
        other = self.drive / "photos 2"
        other.mkdir()
        self.assertEqual(cache_folder(other).parent, self.home.parent)
        self.cache.put("grid", "a", tile(1))
        self.cache.get("grid", "a")
        self.cache.set_root(other)
        self.assertIsNone(self.cache.get("grid", "a"))
        self.cache.put("grid", "a", tile(2))
        self.cache.set_root(self.root)
        self.assertEqual(self.cache.get("grid", "a"), tile(1))

    @unittest.skipUnless(os.name == "nt", "drive letters")
    def test_the_folder_does_not_depend_on_the_drive_letter(self):
        folder = cache_folder(Path("G:/photos"))
        self.assertEqual(folder.parent, Path("G:/Kira Cache"))
        self.assertEqual(cache_folder(Path("h:/Photos/")).name, folder.name)
        self.assertEqual(cache_folder(Path("G:/")).parent, Path("G:/.kira-cache"))
        self.assertEqual(cache_folder(Path("//nas/photos")).parent, Path("//nas/photos/.kira-cache"))

    def test_another_kira_may_change_the_files(self):
        other = self.open()
        self.cache.put("grid", "a", tile(1))
        self.assertEqual(other.get("grid", "a"), tile(1))
        other.put("grid", "b", tile(2))
        self.assertEqual(self.cache.keys("grid"), {"a", "b"})
        other.clear("grid")
        self.assertEqual(self.cache.keys("grid"), set())
        self.assertIsNone(self.cache.get("grid", "b"))

    # -- Without the drive ----------------------------------------------------------

    def assert_away(self, cache: PreviewCache):
        cache.put("grid", "new", tile(9))
        cache.clear("large")
        self.assertIsNone(cache.get("grid", "new"))
        self.assertIsNone(cache.get("large", "a"))
        self.assertEqual(cache.keys("grid"), set())
        stats = cache.stats()
        self.assertFalse(stats["online"])
        self.assertEqual(stats["buckets"]["grid"], {"bytes": 0, "count": 0})

    def test_without_a_library_nothing_is_kept(self):
        for cache in (PreviewCache(), self.cache):
            cache.set_root(None)
            self.assert_away(cache)
            self.assertEqual(cache.stats()["path"], "")
        self.assertEqual(os.listdir(self.drive), ["photos"])

    def test_an_unplugged_drive_is_left_alone_and_works_again_later(self):
        self.cache.put("grid", "a", tile(1))
        self.cache.put("large", "a", tile(2))
        away = self.drive.with_name("unplugged")
        self.drive.rename(away)
        self.assert_away(self.cache)
        self.assertFalse(self.drive.exists())
        away.rename(self.drive)
        self.assertEqual(self.cache.keys("grid"), {"a"})
        self.assertEqual(self.cache.get("grid", "a"), tile(1))
        self.assertEqual(self.cache.get("large", "a"), tile(2))

    def test_another_drive_with_the_same_letter_gets_no_files(self):
        self.root.rmdir()
        self.assert_away(self.cache)
        self.assertEqual(os.listdir(self.drive), [])

    def test_a_drive_that_cannot_be_written_still_shows_its_previews(self):
        self.cache.put("grid", "a", tile(1))
        original = Path.open

        def opened(path, mode="r", *args, **kwargs):
            if mode != "rb":
                raise PermissionError("write-protected")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", opened), self.assertLogs("kira", "WARNING") as logs:
            for number in range(5):
                self.cache.put("grid", f"k{number}", tile(number))
            self.assertEqual(self.cache.get("grid", "a"), tile(1))
        self.assertEqual(len(logs.records), 1)
        self.cache.put("grid", "b", tile(2))
        self.assertEqual(self.open().keys("grid"), {"a", "b"})

    # -- Damage ---------------------------------------------------------------------

    def test_a_damaged_preview_is_missing_until_it_is_made_again(self):
        for number in range(3):
            self.cache.put("grid", f"k{number}", tile(number))
        [pack] = self.packs()
        data = bytearray(pack.read_bytes())
        data[2500] ^= 1
        pack.write_bytes(data)
        cache = self.open()
        self.assertEqual(cache.get("grid", "k0"), tile(0))
        self.assertIsNone(cache.get("grid", "k1"))
        self.assertEqual(cache.get("grid", "k2"), tile(2))
        self.assertEqual(cache.keys("grid"), {"k0", "k2"})
        cache.put("grid", "k1", tile(1))
        self.assertEqual(self.open().get("grid", "k1"), tile(1))

    def test_missing_and_shortened_packs(self):
        self.cache.put("grid", "a", tile(1), group="1")
        self.cache.put("grid", "b", tile(2), group="2")
        self.cache.put("grid", "c", tile(3), group="2")
        entries = dict(self.cache._indexes["grid"].entries)
        (self.home / "grid" / entries["a"].pack).unlink()
        os.truncate(self.home / "grid" / entries["b"].pack, 3000)
        for cache in (self.cache, self.open()):
            self.assertIsNone(cache.get("grid", "a"))
            self.assertEqual(cache.get("grid", "b"), tile(2))
            self.assertIsNone(cache.get("grid", "c"))
            self.assertEqual(cache.keys("grid"), {"b"})

    def test_a_damaged_index_keeps_its_good_lines(self):
        self.cache.put("grid", "a", tile(1))
        self.cache.put("grid", "b", tile(2))
        pack = self.packs()[0].name.encode()
        crc = self.cache._indexes["grid"].entries["a"].crc
        with (self.home / "grid" / INDEX_NAME).open("ab") as handle:
            for line in (
                b"\0" * 100,
                b"[" * 100_000,
                b"5",
                b'{"a": 1}',
                b'["x","../../photos/x.jpg",0,1,0]',
                b'["x","%s",-5,1,0]' % pack,
                b'["x","%s",0,99999999999999,0]' % pack,
                b'["x",["%s"],0,1,0]' % pack,
                b'["renamed","%s",0,2000,%d]' % (pack, crc),
                b'["a","%s",0,99999,0]' % pack,  # the good line before it is out of date
                b'["cut off","0123',
            ):
                handle.write(b"\n" + line)
        cache = self.open()
        self.assertIsNone(cache.get("grid", "a"))
        self.assertIsNone(cache.get("grid", "renamed"))  # the checksum covers the key too
        self.assertEqual(cache.get("grid", "b"), tile(2))
        self.assertEqual(cache.keys("grid"), {"b"})
        cache.put("grid", "c", tile(3))
        self.assertEqual(self.open().get("grid", "c"), tile(3))

    def test_a_put_cut_off_halfway_leaves_the_rest_usable(self):
        self.cache.put("grid", "a", tile(1))
        original = Path.open

        def opened(path, mode="r", *args, **kwargs):
            if path.name == INDEX_NAME and mode == "ab":
                raise OSError("the drive is full")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", opened), self.assertLogs("kira", "WARNING"):
            self.cache.put("grid", "b", tile(2))
        self.assertIsNone(self.cache.get("grid", "b"))
        self.cache.put("grid", "b", tile(3))
        for cache in (self.cache, self.open()):
            self.assertEqual([cache.get("grid", key) for key in "ab"], [tile(1), tile(3)])

    # -- Links ----------------------------------------------------------------------

    @staticmethod
    def link(path: Path, target: Path) -> None:
        if os.name == "nt":  # a junction needs no special rights
            subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)], check=True, capture_output=True)
        else:
            path.symlink_to(target, target_is_directory=True)

    @staticmethod
    def unlink(path: Path) -> None:
        os.rmdir(path) if os.name == "nt" else path.unlink()  # the link alone, never what it leads to

    def test_linked_folders_are_neither_written_nor_cleared(self):
        self.cache.put("grid", "a", tile(1))
        target = self.drive.with_name("elsewhere")
        for linked in (self.home / "grid", self.home, self.home.parent):
            with self.subTest(linked=linked.name):
                linked.rename(target)
                self.link(linked, target)
                try:
                    before = {path: path.stat().st_mtime_ns for path in target.rglob("*")}
                    cache = self.open()
                    with self.assertLogs("kira", "WARNING"):
                        self.assertIsNone(cache.get("grid", "a"))
                        cache.put("grid", "b", tile(2))
                        self.assertFalse(cache.stats()["online"])
                    self.assertRaises(KiraError, cache.clear, "grid")
                    self.assertEqual({path: path.stat().st_mtime_ns for path in target.rglob("*")}, before)
                finally:
                    self.unlink(linked)
                    target.rename(linked)
        self.assertEqual(self.open().get("grid", "a"), tile(1))

    def test_a_link_in_place_of_a_file_is_not_followed(self):
        self.cache.put("grid", "a", tile(1))
        for path in (*self.packs(), self.home / "grid" / INDEX_NAME):
            path.unlink(missing_ok=True)
            self.link(path, self.root)
            cache = self.open()
            with self.assertLogs("kira", "WARNING"):
                cache.put("grid", "b", tile(2))
                self.assertIsNone(cache.get("grid", "a"))
            cache.clear("grid")
            self.assertTrue(os.path.lexists(path))
            self.unlink(path)
        self.assertEqual(os.listdir(self.root), [])

    # -- Threads --------------------------------------------------------------------

    def test_threads_never_see_a_wrong_or_cleared_preview(self):
        errors = []
        stop = threading.Event()

        def work(worker: int):
            try:
                for step in range(50):
                    number = (worker * 7 + step) % 40
                    self.cache.put("grid", str(number), tile(number), group=str(step % 3))
                    if self.cache.get("grid", str(number)) not in (None, tile(number)):
                        errors.append(number)
                    self.cache.keys("grid")
            except Exception as exc:
                errors.append(exc)

        def disturb():
            try:
                while not stop.wait(0.002):
                    self.cache.clear("grid")
                    self.cache.set_root(self.root)
                    self.cache.stats()
            except Exception as exc:
                errors.append(exc)

        workers = [threading.Thread(target=work, args=(number,)) for number in range(6)]
        disturber = threading.Thread(target=disturb)
        for thread in (disturber, *workers):
            thread.start()
        for thread in workers:
            thread.join(60)
        stop.set()
        disturber.join(60)
        self.assertEqual(errors, [])
        self.cache.clear("grid")
        self.assertEqual([self.cache.get("grid", str(number)) for number in range(40)], [None] * 40)

    def test_tiles_in_memory_do_not_wait_for_the_drive(self):
        self.cache.put("grid", "a", tile(1))
        self.cache.get("grid", "a")
        found = []
        thread = threading.Thread(target=lambda: found.append(self.cache.get("grid", "a")), daemon=True)
        with self.cache._disk:
            thread.start()
            thread.join(5)
            self.assertEqual(found, [tile(1)])

    def test_no_file_stays_open(self):
        self.cache.put("grid", "a", tile(1))
        self.cache.get("grid", "a")
        self.cache.stats()
        self.drive.rename(self.drive.with_name("moved"))  # Windows refuses this while a file inside is open


if __name__ == "__main__":
    unittest.main()
