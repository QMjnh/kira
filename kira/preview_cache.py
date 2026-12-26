"""Keeps the grid tiles and larger previews on the library's own drive, next to the photo folder.

Each bucket is a folder of packs and one index. A pack holds the previews of one group (a shoot, a month)
one after the other in the order they were made, so one read from a hard drive brings a whole screen of
tiles. Emptying the trash compacts affected packs. A checksum tells whether an
entry survived an unplugged drive, and a damaged one counts as missing until it is made again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import zlib
from collections import OrderedDict
from collections.abc import Iterable
from contextlib import ExitStack, suppress
from http import HTTPStatus
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple

from .errors import KiraError
from .logs import log
from .media import safe_filename

BUCKETS = ("grid", "large", "google_grid", "google_large")
READ_AHEAD_BUCKETS = {"grid", "google_grid"}
CACHE_DIR = "Kira Cache"  # beside the photo folder
ROOT_CACHE_DIR = ".kira-cache"  # inside it when that is a whole drive. Kira's scans skip names with a dot.
INDEX_NAME = "index.jsonl"
PACK_NAME = re.compile(r"([0-9a-f]{16})-(\d{1,6})\.pack")
BLOCK_BYTES = 1024 * 1024  # what one grid read brings: some 40 tiles, for little more than the seek costs
PACK_BYTES = 64 * 1024 * 1024  # a longer group goes on in another pack
MEMORY_BYTES = 32 * 1024 * 1024
LINK_TAG = 0x20000000  # the reparse tag bit of symlinks and junctions, but not of cloud placeholders


class _Entry(NamedTuple):
    pack: str
    offset: int
    length: int
    crc: int

    @property
    def block(self) -> tuple[str, int]:
        return self.pack, self.offset // BLOCK_BYTES


class _Index:
    """What the index file of one bucket says, as of ``signature``."""

    def __init__(self, signature: tuple[int, int] | None) -> None:
        self.signature = signature
        self.entries: dict[str, _Entry] = {}
        self.blocks: dict[tuple[str, int], set[str]] = {}
        self.last_pack: dict[str, int] = {}

    def add(self, key: str, entry: _Entry) -> None:
        self.drop(key)
        self.entries[key] = entry
        self.blocks.setdefault(entry.block, set()).add(key)

    def drop(self, key: str) -> None:
        entry = self.entries.pop(key, None)
        if entry:
            self.blocks[entry.block].discard(key)


def cache_folder(root: Path) -> Path:
    """Where the previews of the library in ``root`` belong. The same folder under any drive letter."""
    root = Path(os.path.abspath(root))
    relative = os.path.normcase(root.relative_to(root.anchor))
    digest = hashlib.sha256(relative.replace("\\", "/").encode("utf-8", "surrogatepass")).hexdigest()[:12]
    parent = root / ROOT_CACHE_DIR if root.parent == root else root.parent / CACHE_DIR
    return parent / f"{safe_filename(os.path.basename(relative), 'library')}-{digest}"


def _checksum(key: str, data: bytes) -> int:
    return zlib.crc32(data, zlib.crc32(key.encode("utf-8", "surrogatepass")))


def _refuse_link(path: Path) -> os.stat_result:
    """The file's own details. Fails for a link, which could lead Kira to files that are not its own."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & LINK_TAG:
        raise OSError(f"{path} is a link")
    return info


def _signature(folder: Path) -> tuple[int, int] | None:
    try:
        info = _refuse_link(folder / INDEX_NAME)
    except FileNotFoundError:
        return None
    return info.st_size, info.st_mtime_ns


def _own_files(folder: Path) -> dict[str, int]:
    """The sizes of the index and packs in a bucket, leaving out everything Kira did not make."""
    with os.scandir(folder) as entries:
        return {
            entry.name: entry.stat(follow_symlinks=False).st_size
            for entry in entries
            if (entry.name == INDEX_NAME or PACK_NAME.fullmatch(entry.name)) and entry.is_file(follow_symlinks=False)
        }


class PreviewCache:
    """Compressed previews by bucket and key. Reads and writes never fail: a preview that cannot be read is
    missing, and one that cannot be written is not kept. Without the photo folder nothing is written at all.
    """

    def __init__(self) -> None:
        self._disk = threading.Lock()  # one read or write at a time, which is also what a hard drive likes best
        self._root: Path | None = None
        self._home: Path | None = None
        self._indexes: dict[str, _Index] = {}
        self._warned: set[str] = set()
        self._memory_lock = threading.Lock()  # held only briefly, so tiles read ahead never wait for the drive
        self._memory: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._memory_bytes = 0

    def set_root(self, root: Path | None) -> None:
        with self._disk:
            self._root = None if root is None else Path(os.path.abspath(root))
            self._home = None if root is None else cache_folder(root)
            self._indexes.clear()
            self._warned.clear()
            self._forget()

    def get(self, bucket: str, key: str, *, group: str = "") -> bytes | None:
        """The preview, or None. ``group`` is not needed: the index knows where the key was stored."""
        self._check(bucket)
        data = self._remembered(bucket, key)
        if data is not None:
            return data
        with self._disk:
            data = self._remembered(bucket, key)  # another thread may just have read this block
            if data is not None:
                return data
            try:
                folder = self._folder(bucket)
                return self._read(folder, bucket, key) if folder else None
            except OSError as exc:
                self._warn("read", exc)
                return None

    def put(self, bucket: str, key: str, data: bytes, *, group: str = "") -> None:
        """Keep a preview, stored beside the others of its group. It replaces the key's previous one."""
        self._check(bucket)
        data = bytes(data)
        with self._disk:
            try:
                folder = self._folder(bucket, create=True)
                if folder:
                    self._write(folder, bucket, key, data, group)
            except OSError as exc:
                self._indexes.pop(bucket, None)  # part of it may have been written
                self._warn("write", exc)
            finally:
                self._forget(bucket, [key])

    def keys(self, bucket: str) -> set[str]:
        """Every stored key. Empty while the drive is unplugged."""
        self._check(bucket)
        with self._disk:
            try:
                folder = self._folder(bucket)
                return set(self._index(folder, bucket).entries) if folder else set()
            except OSError as exc:
                self._warn("read", exc)
                return set()

    def clear(self, bucket: str) -> None:
        """Delete a bucket's previews. Does nothing while the drive is unplugged."""
        self._check(bucket)
        with self._disk:
            self._indexes.pop(bucket, None)
            self._forget(bucket)
            try:
                folder = self._folder(bucket)
                if folder is None:
                    return
                # Without the index the packs mean nothing, so it goes first.
                for name in sorted(_own_files(folder), key=lambda name: name != INDEX_NAME):
                    (folder / name).unlink(missing_ok=True)
            except OSError as exc:
                raise KiraError(HTTPStatus.CONFLICT, f"Could not clear all previews: {exc}") from exc

    def discard_photos(self, digests: set[str]) -> None:
        """Reclaim space for permanently removed library files, including all their Quick Edit variants."""
        if not digests:
            return
        with self._disk:
            for bucket in ("grid", "large"):
                try:
                    folder = self._folder(bucket)
                    if not folder:
                        continue
                    index = self._index(folder, bucket)
                    removed = {key for key in index.entries if key.partition("-")[0] in digests}
                    if removed:
                        self._forget(bucket, removed)
                        self._compact(folder, index, removed)
                except OSError as exc:
                    self._warn("compact", exc)
                finally:
                    self._indexes.pop(bucket, None)

    @staticmethod
    def _compact(folder: Path, index: _Index, removed: set[str]) -> None:
        """Publish the new index before retiring the old packs. Never rewrite a live pack in place."""
        affected = {index.entries[key].pack for key in removed}
        keep = {key: entry for key, entry in index.entries.items() if key not in removed}
        survivors = {name: [] for name in affected}
        for key, entry in keep.items():
            if entry.pack in affected:
                survivors[entry.pack].append((key, entry))
        # If the disk fills up, leave the original index usable and remove only
        # the new files we created exclusively during this attempt.
        with ExitStack() as rollback:
            for name, records in survivors.items():
                if not records:
                    continue
                source = folder / name
                _refuse_link(source)
                group = name.split("-")[0]
                index.last_pack[group] += 1
                target = folder / f"{group}-{index.last_pack[group]}.pack"
                with source.open("rb") as old, target.open("xb") as new:
                    rollback.callback(target.unlink, missing_ok=True)
                    for key, entry in sorted(records, key=lambda pair: pair[1].offset):
                        old.seek(entry.offset)
                        data = old.read(entry.length)
                        if len(data) != entry.length or _checksum(key, data) != entry.crc:
                            del keep[key]
                            continue
                        keep[key] = entry._replace(pack=target.name, offset=new.tell())
                        new.write(data)
            output = NamedTemporaryFile(mode="w", encoding="ascii", dir=folder, delete=False)
            temporary = Path(output.name)
            rollback.callback(temporary.unlink, missing_ok=True)
            with output:
                for key, entry in keep.items():
                    output.write(json.dumps([key, *entry], separators=(",", ":")) + "\n")
            os.replace(temporary, folder / INDEX_NAME)
            rollback.pop_all()
        for name in affected:
            (folder / name).unlink(missing_ok=True)

    def stats(self) -> dict:
        """Where the previews are and how much space each bucket takes, replaced previews included."""
        buckets = {bucket: {"bytes": 0, "count": 0} for bucket in BUCKETS}
        with self._disk:
            online = self._root is not None and os.path.isdir(self._root)
            try:
                for bucket, found in buckets.items():
                    folder = self._folder(bucket)
                    if folder:
                        found["bytes"] = sum(_own_files(folder).values())
                        found["count"] = len(self._index(folder, bucket).entries)
            except OSError as exc:
                self._warn("read", exc)
                online = False
            return {"path": str(self._home or ""), "online": online, "buckets": buckets}

    # -- On the drive, with the disk lock held --------------------------------------

    @staticmethod
    def _check(bucket: str) -> None:
        if bucket not in BUCKETS:
            raise ValueError(f"Unknown preview bucket {bucket!r}")

    def _folder(self, bucket: str, *, create: bool = False) -> Path | None:
        """The bucket's folder, or None when there is none or the photo folder is away."""
        # Asking for the photo folder itself keeps Kira off another drive that got the same letter.
        if self._root is None or not os.path.isdir(self._root):
            self._indexes.clear()
            return None
        folder = self._home / bucket
        for path in (self._home.parent, self._home, folder):
            if create:
                with suppress(FileExistsError):
                    path.mkdir()
            try:
                info = _refuse_link(path)
            except FileNotFoundError:
                return None
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(f"{path} is not a folder")
        return folder

    def _index(self, folder: Path, bucket: str) -> _Index:
        """The bucket's index, read again only when something else changed the file."""
        signature = _signature(folder)
        index = self._indexes.get(bucket)
        if index is None or index.signature != signature:
            self._forget(bucket)
            index = self._indexes[bucket] = self._load(folder, signature)
        return index

    @staticmethod
    def _load(folder: Path, signature: tuple[int, int] | None) -> _Index:
        index = _Index(signature)
        sizes = _own_files(folder)
        for name in sizes:
            if found := PACK_NAME.fullmatch(name):
                group, number = found[1], int(found[2])
                index.last_pack[group] = max(number, index.last_pack.get(group, 0))
        lines = (folder / INDEX_NAME).read_bytes().split(b"\n") if signature else []
        for line in lines:
            try:
                key, *place = json.loads(line)
                entry = _Entry(*place)
            except (ValueError, TypeError, RecursionError):  # cut off or damaged
                continue
            if not isinstance(key, str) or any(type(number) is not int or number < 0 for number in entry[1:]):
                continue
            if (
                isinstance(entry.pack, str)
                and PACK_NAME.fullmatch(entry.pack)
                and entry.offset + entry.length <= sizes.get(entry.pack, -1)
            ):
                index.add(key, entry)
            else:
                index.drop(key)  # an older entry of the same key is out of date
        return index

    def _read(self, folder: Path, bucket: str, key: str) -> bytes | None:
        index = self._index(folder, bucket)
        wanted = index.entries.get(key)
        if wanted is None:
            return None
        ahead = bucket in READ_AHEAD_BUCKETS
        entries = {name: index.entries[name] for name in (index.blocks[wanted.block] if ahead else (key,))}
        start = min(entry.offset for entry in entries.values())
        end = max(entry.offset + entry.length for entry in entries.values())
        try:
            path = folder / wanted.pack
            _refuse_link(path)
            with path.open("rb") as handle:
                handle.seek(start)
                block = handle.read(end - start)
        except FileNotFoundError:
            block = b""
        found = {}
        for name, entry in entries.items():
            data = block[entry.offset - start : entry.offset - start + entry.length]
            if len(data) == entry.length and _checksum(name, data) == entry.crc:
                found[name] = data
            else:
                index.drop(name)
        if ahead:
            self._remember(bucket, found)
        return found.get(key)

    def _write(self, folder: Path, bucket: str, key: str, data: bytes, group: str) -> None:
        index = self._index(folder, bucket)
        crc = _checksum(key, data)
        current = index.entries.get(key)
        if current and (current.length, current.crc) == (len(data), crc):
            return
        digest = hashlib.sha256(group.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        number = index.last_pack.get(digest, 0)
        path = folder / f"{digest}-{number}.pack"
        with suppress(FileNotFoundError):
            while _refuse_link(path).st_size >= PACK_BYTES:
                number += 1
                path = folder / f"{digest}-{number}.pack"
        with path.open("ab") as handle:
            offset = handle.tell()
            handle.write(data)
        entry = _Entry(path.name, offset, len(data), crc)
        with (folder / INDEX_NAME).open("ab") as handle:
            # The line break comes first, so it also ends a line that an unplugged drive cut off.
            handle.write(b"\n" + json.dumps([key, *entry], separators=(",", ":")).encode("ascii"))
        index.last_pack[digest] = number
        index.add(key, entry)
        index.signature = _signature(folder)

    def _warn(self, action: str, exc: OSError) -> None:
        if action not in self._warned:  # once per library, not once per tile
            self._warned.add(action)
            log.warning("Could not %s previews in %s: %s", action, self._home, exc)

    # -- In memory ------------------------------------------------------------------

    def _remembered(self, bucket: str, key: str) -> bytes | None:
        with self._memory_lock:
            data = self._memory.get((bucket, key))
            if data is not None:
                self._memory.move_to_end((bucket, key))
            return data

    def _remember(self, bucket: str, previews: dict[str, bytes]) -> None:
        with self._memory_lock:
            for key, data in previews.items():
                self._memory_bytes += len(data) - len(self._memory.pop((bucket, key), b""))
                self._memory[bucket, key] = data
            while self._memory_bytes > MEMORY_BYTES:
                self._memory_bytes -= len(self._memory.popitem(last=False)[1])

    def _forget(self, bucket: str | None = None, keys: Iterable[str] | None = None) -> None:
        """Drop the given keys, a whole bucket, or everything."""
        with self._memory_lock:
            if keys is None:
                keys = [key for owner, key in self._memory if bucket in (None, owner)]
            for owner in BUCKETS if bucket is None else (bucket,):
                for key in keys:
                    self._memory_bytes -= len(self._memory.pop((owner, key), b""))
