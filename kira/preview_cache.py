"""Keeps previews on the library's own drive, next to the photo folder.

Large previews are looked at one by one and are ordinary JPEG files. The grid tiles of one shoot, or of one month
of Google Photos, lie one after the other in a single file, in the order they were made, so one read from a hard
drive brings a whole screen of them. Kira's database knows where in that file each tile is.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from io import BytesIO
from pathlib import Path

from PIL import Image

from .errors import KiraError
from .logs import log
from .media import safe_filename
from .statedb import StateDB

BUCKETS = ("grid", "large", "google_grid", "google_large")
TILES = ("grid", "google_grid")
CACHE_DIR = "Kira Cache"  # beside the photo folder
ROOT_CACHE_DIR = ".kira-cache"  # inside it when that is a whole drive. Kira's scans skip names with a dot.
SUFFIXES = (".tiles", ".jpg", ".tmp")
QUALITY = 72
READ_BEHIND, READ_AHEAD = 128 * 1024, 896 * 1024  # what is read along with a tile, for little more than the seek costs
MEMORY_BYTES = 32 * 1024 * 1024


def cache_folder(root: Path) -> Path:
    """Where the previews of the library in ``root`` belong. The same folder under any drive letter."""
    root = Path(os.path.abspath(root))
    relative = os.path.normcase(root.relative_to(root.anchor))
    digest = hashlib.sha256(relative.replace("\\", "/").encode("utf-8", "surrogatepass")).hexdigest()[:12]
    parent = root / ROOT_CACHE_DIR if root.parent == root else root.parent / CACHE_DIR
    return parent / f"{safe_filename(os.path.basename(relative), 'library')}-{digest}"


def encode_preview(image: Image.Image, size: int) -> bytes:
    """An upright picture as a JPEG of at most ``size`` a side."""
    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    output = BytesIO()
    image.convert("RGB").save(output, "JPEG", quality=QUALITY, optimize=True)
    return output.getvalue()


def is_whole_jpeg(data: bytes) -> bool:
    """False for what an unplugged drive cut off, and for a place in a file that now holds something else."""
    return data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")


class PreviewCache:
    """Previews by bucket and key. Without the photo folder there are none and nothing is written. Every file is
    closed after use, so the drive can be ejected.
    """

    def __init__(self, state: StateDB) -> None:
        self.state = state
        self._lock = threading.Lock()  # one read or write at a time, which is also what a hard drive likes best
        self._root: Path | None = None
        self._home = Path()
        self._warned: set[str] = set()
        self._memory: OrderedDict[tuple[str, str], bytes] = OrderedDict()  # tiles, read without the lock
        self._memory_bytes = 0

    def set_root(self, root: Path) -> None:
        with self._lock:
            self._root, self._home = root, cache_folder(root)
            self._warned.clear()
            self._forget()
        for bucket in TILES:
            with self._drive("read"):  # tiles whose file somebody deleted are missing
                there = {file.name.removesuffix(".tiles") for file in self._files(bucket)}
                rows = self._rows("SELECT DISTINCT pack FROM tiles WHERE folder=?", self._folder(bucket))
                for (pack,) in rows:
                    if pack not in there:
                        self._rows("DELETE FROM tiles WHERE folder=? AND pack=?", self._folder(bucket), pack)

    def get(self, bucket: str, key: str) -> bytes | None:
        """The preview, or None when there is none or it cannot be read."""
        if data := self._memory.get((bucket, key)):
            return data
        with self._drive("read"):
            if bucket not in TILES:
                data = self._path(bucket, key).read_bytes()
                return data if is_whole_jpeg(data) else None
            # Another thread may just have read it along.
            return self._memory.get((bucket, key)) or self._read_around(bucket, key)
        return None

    def put(self, bucket: str, previews: dict[str, bytes], pack: str = "") -> bool:
        """Keep previews, in place of any with the same keys. Tiles go to the end of the file ``pack``.

        False when that was not possible.
        """
        with self._drive("write"):
            path = self._path(bucket, pack)
            path.parent.mkdir(parents=True, exist_ok=True)
            if bucket in TILES:
                with path.open("ab") as file:
                    start = file.tell()
                    file.write(b"".join(previews.values()))
                self._place(bucket, pack, start, previews)
            else:
                for key, data in previews.items():
                    self._replace(self._path(bucket, key), data)
            return True
        return False

    def keys(self, bucket: str) -> set[str]:
        """The tiles there are."""
        return {key for (key,) in self._rows("SELECT key FROM tiles WHERE folder=?", self._folder(bucket))}

    def discard(self, digests: set[str]) -> None:
        """Free the space of previews whose files are gone for good, with all their Quick Edit variants."""
        packs: dict[str, dict[str, tuple[int, int]]] = {}
        for pack, key, start, length in self._rows(
            "SELECT pack, key, start, length FROM tiles WHERE folder=? ORDER BY pack, start", self._folder("grid")
        ):
            packs.setdefault(pack, {})[key] = start, length
        for pack, tiles in packs.items():
            kept = {key: place for key, place in tiles.items() if key.partition("-")[0] not in digests}
            if len(kept) < len(tiles):
                with self._drive("remove"):
                    self._forget()
                    path = self._path("grid", pack)
                    data = path.read_bytes()
                    previews = {key: data[start : start + length] for key, (start, length) in kept.items()}
                    self._replace(path, b"".join(previews.values()))
                    self._place("grid", pack, 0, previews)
        with self._drive("remove"):
            for file in self._files("large"):
                if file.name.partition("-")[0] in digests:
                    os.unlink(file)

    def clear(self, bucket: str) -> None:
        with self._lock:
            self._forget()
            try:
                for file in self._files(bucket):
                    os.unlink(file)
            except OSError as exc:
                raise KiraError(HTTPStatus.CONFLICT, f"Could not clear all previews: {exc}") from exc
            self._rows("DELETE FROM tiles WHERE folder=?", self._folder(bucket))

    def stats(self) -> dict:
        """Where the previews are, and how many and how large they are in each bucket."""
        buckets = {bucket: {"bytes": 0, "count": 0} for bucket in BUCKETS}
        online = False
        for bucket, found in buckets.items():
            with self._drive("read"):
                files = self._files(bucket)
                found["bytes"] = sum(file.stat().st_size for file in files)
                found["count"] = len(self.keys(bucket)) if bucket in TILES else len(files)
                online = True
        return {"path": str(self._home), "online": online, "buckets": buckets}

    # -- On the drive, with the lock held -------------------------------------------

    @contextmanager
    def _drive(self, action: str) -> Iterator[None]:
        """Hold the drive, and go on without the preview when it lets Kira down."""
        with self._lock:
            try:
                yield
            except FileNotFoundError:
                pass
            except OSError as exc:
                if action not in self._warned:  # once per library, not once per tile
                    self._warned.add(action)
                    log.warning("Could not %s previews in %s: %s", action, self._home, exc)

    def _require_drive(self) -> None:
        # Asking for the photo folder itself keeps Kira off another drive that got the same letter.
        if self._root is None or not self._root.is_dir():
            raise FileNotFoundError("The library drive is not connected")

    def _path(self, bucket: str, name: str) -> Path:
        self._require_drive()
        return self._home / bucket / f"{name}{'.tiles' if bucket in TILES else '.jpg'}"

    def _files(self, bucket: str) -> list[os.DirEntry]:
        """Everything Kira stored in a bucket, with the sizes a hard drive is slow to look up one by one."""
        self._require_drive()
        folder = self._home / bucket
        if not folder.is_dir():
            return []
        with os.scandir(folder) as entries:
            return [entry for entry in entries if entry.name.endswith(SUFFIXES)]

    @staticmethod
    def _replace(path: Path, data: bytes) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)

    def _read_around(self, bucket: str, key: str) -> bytes | None:
        """A tile, with the ones next to it brought into memory."""
        folder = self._folder(bucket)
        for pack, at in self._rows("SELECT pack, start FROM tiles WHERE folder=? AND key=?", folder, key):
            near = self._rows(
                "SELECT key, start, length FROM tiles WHERE folder=? AND pack=? AND start BETWEEN ? AND ? ORDER BY start",
                *(folder, pack, at - READ_BEHIND, at + READ_AHEAD),
            )
            first, end = near[0]["start"], near[-1]["start"] + near[-1]["length"]
            with self._path(bucket, pack).open("rb") as file:
                file.seek(first)
                block = file.read(end - first)
            tiles = {name: block[start - first : start - first + length] for name, start, length in near}
            tiles = {name: data for name, data in tiles.items() if is_whole_jpeg(data)}
            self._remember(bucket, tiles)
            return tiles.get(key)
        return None

    # -- Where each tile is ---------------------------------------------------------

    def _folder(self, bucket: str) -> str:
        return f"{self._home.name}/{bucket}"

    def _rows(self, sql: str, *parameters: object) -> list:
        return self.state.execute(sql, parameters)

    def _place(self, bucket: str, pack: str, start: int, previews: dict[str, bytes]) -> None:
        """Note previews written to a pack from ``start`` on, where nothing else can be any more."""
        folder = self._folder(bucket)
        self._rows("DELETE FROM tiles WHERE folder=? AND pack=? AND start>=?", folder, pack, start)
        rows = []
        for key, data in previews.items():
            rows.append((folder, key, pack, start, len(data)))
            start += len(data)
        self.state.executemany("INSERT OR REPLACE INTO tiles VALUES (?,?,?,?,?)", rows)
        self._remember(bucket, previews)

    # -- In memory ------------------------------------------------------------------

    def _remember(self, bucket: str, previews: dict[str, bytes]) -> None:
        for key, data in previews.items():
            self._memory_bytes += len(data) - len(self._memory.pop((bucket, key), b""))
            self._memory[bucket, key] = data
        while self._memory_bytes > MEMORY_BYTES:
            self._memory_bytes -= len(self._memory.popitem(last=False)[1])

    def _forget(self) -> None:
        self._memory.clear()
        self._memory_bytes = 0
