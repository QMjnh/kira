"""The photo library: one folder per shoot, originals and their edits side by side.

Every file that reaches Kira, by any route, goes through :meth:`Library.ingest_file`.
It decides whether the file is already known, a new capture, another original of a
known capture (RAW + JPEG), an edit, or a lower-quality copy, and files it next to
the photo it belongs to. Nothing is discarded while that decision is uncertain: the
file waits in the review queue.

Each shoot folder carries a ``_kira.json`` manifest, which is the source of truth
and survives the loss of Kira's working data. Folders stay usable without Kira::

    <library>/2026/2026-07 NYC/
        DSC01234.ARW            original (read-only)
        DSC01234.JPG            original (read-only)
        DSC01234_edit1.jpg      edit (read-only)
        DSC01234.ARW.xmp        sidecar, keeps its exact name
        _rejects/               culled photos, never deleted
        _copies/                recompressed duplicates
        _kira.json
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from http import HTTPStatus
from io import BytesIO
from itertools import groupby
from pathlib import Path

from PIL import Image, ImageOps

from . import quick_edit, visual, winshell
from .errors import KiraError
from .media import (
    APPLE_VARIANT,
    EDIT_SUFFIX,
    INVALID_FILENAME,
    JPEG_EXTENSIONS,
    MEDIA_EXTENSIONS,
    RAW_EXTENSIONS,
    VIDEO_EXTENSIONS,
    atomic_write_bytes,
    clean_folder_name,
    edit_pixel_digest,
    match_key,
    media_identity,
    natural_key,
    resolve_directory,
    safe_filename,
    sha256_file,
    utc_now,
)
from .metadata import embedded_preview, file_kind, origin_of, read_metadata
from .preview_cache import CACHE_DIR, PreviewCache
from .statedb import StateDB
from .tasks import ordered_parallel

try:  # Optional: PyAV pulls a frame out of videos for their thumbnails.
    import av
except ImportError:  # pragma: no cover - Windows then supplies the frame
    av = None

# Library files are the user's own; panoramas and stitched scans exceed Pillow's bomb guard.
Image.MAX_IMAGE_PIXELS = None

MANIFEST_NAME = "_kira.json"
REJECTS_DIR = "_rejects"
COPIES_DIR = "_copies"
TRASH_DIR = "_trash"
UNMATCHED_DIR = "_unmatched"
STAGING_DIR = ".kira-staging"
MANIFEST_SCHEMA = 1
MEDIA_ROLES = {"original", "edit", "copy", "live"}
READ_ONLY_ROLES = {"original", "edit", "copy", "live"}
TO_EDIT_TAG = "to-edit"
REJECT_SOURCE_DIRS = {"unselect", "unselected", "unselected_jpeg", "rejects", "_rejects"}
SKIPPED_SOURCE_DIRS = {
    CACHE_DIR.casefold(),
    "$recycle.bin",
    "system volume information",
    ".kira-staging",
    "_trash",
    "_unmatched",
    ".trashes",
    ".spotlight-v100",
    "thmbnl",  # Sony's own thumbnails of the videos on a card
}
TEMPORARY_SUFFIXES = {".tmp", ".part", ".crdownload", ".download", ".kira-download"}
SETTLE_SECONDS = 2.0
SAVE_EVERY = 100
HASH_WORKERS = 4
# Copying new files: 4 workers overlap source reads, hashing, and verification around 1 sequential writer.
STAGE_WORKERS = 4
# A second thread helps a single large stream. Small photos already overlap across files.
PIPELINE_MIN_BYTES = 32 * 1024 * 1024
LARGE_STREAM_CHUNK = 8 * 1024 * 1024
MAX_VISUAL_POOL = 4000
LOOSE_NAME_MATCH = 20
LIVE_PAIR_SECONDS = 5
SMALL_EXPORT = 2048  # long side of what Lightroom's plain Share sends
GRID_SIZE = 480
LARGE_SIZE = 1600
CAMERA_PREVIEW_SIDES = (LARGE_SIZE, 2560)  # long side of a stored preview that can stand in for the large view
CAMERA_PREVIEW_BYTES = 4 * 1024 * 1024  # larger ones are the full photo, too slow to send for one view


def format_group(name: str) -> str:
    suffix = os.path.splitext(name)[1].casefold()
    if suffix in RAW_EXTENSIONS:
        return "raw"
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    return "still"


def base_stem(name: str) -> str:
    """The capture's stem with edit suffixes removed, keeping the original case."""
    stem = Path(name).stem.strip()
    if Path(stem).suffix.casefold() in MEDIA_EXTENSIONS:
        stem = Path(stem).stem
    previous = None
    while stem != previous:
        previous = stem
        stem = EDIT_SUFFIX.sub("", stem).strip(" _-")
    stem = INVALID_FILENAME.sub("_", stem).strip(". ")
    return stem or "photo"


def stem_key(name: str) -> str:
    """Case-insensitive key shared by every file name that belongs to one capture."""
    return APPLE_VARIANT.sub(r"\1_\3", match_key(base_stem(name) + ".x"))


def _camera_stem(stem: str) -> str:
    """The stem without the -2, -3 suffixes added when a name was already taken."""
    return re.sub(r"(?:-\d+)+$", "", stem)


def apple_variant(name: str) -> str:
    """'E', 'O' or 'A' for an iPhone export's edit, adjustments or archive name, else ''."""
    found = APPLE_VARIANT.match(base_stem(name))
    return found.group(2).upper() if found else ""


def is_small_export(photo: dict, record: dict) -> bool:
    """An edit at exactly Lightroom's small size, of a photo that has more to give. A tight crop is not one."""

    def side(item: dict) -> int:
        return max(item.get("width") or 0, item.get("height") or 0)

    return (
        record["role"] == "edit"
        and side(record) == SMALL_EXPORT
        and any(side(item) > SMALL_EXPORT for item in photo["files"] if item["role"] == "original")
    )


def _capture_seconds(value: str) -> float | None:
    try:
        # Camera times are wall-clock values. The desktop's DST rules do not apply.
        return (datetime.strptime(value, "%Y:%m:%d %H:%M:%S") - datetime(1970, 1, 1)).total_seconds()
    except (ValueError, OverflowError):
        return None


def _set_read_only(path: Path, read_only: bool) -> None:
    try:
        os.chmod(path, stat.S_IREAD if read_only else stat.S_IREAD | stat.S_IWRITE)
    except OSError:
        pass


def is_to_edit(photo: dict) -> bool:
    return any(tag.casefold() == TO_EDIT_TAG for tag in photo.get("tags", []))


class Library:
    def __init__(self, data_root: Path, root: Path | None = None) -> None:
        self.data_root = data_root.resolve()
        self.cache_root = self.data_root / "manifest-cache"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.state = StateDB(self.data_root / "kira.sqlite3")
        self.lock = threading.RLock()
        self._stage_write_lock = threading.Lock()
        self.thumbnail_slots = threading.Semaphore(2)
        self.preview_cache = PreviewCache()
        self.root: Path | None = None
        self.changes = 0  # a different number means that shoots were loaded or changed since
        self._changed_at: dict[str, int] = {}  # shoot id to the value of ``changes`` it last caused
        self.shoots: dict[str, dict] = {}
        self._summaries: dict[str, dict] = {}
        self._last_view: tuple[str, bytes] | None = None
        self.by_sha: dict[str, tuple[str, str, str]] = {}
        self.by_time: dict[str, set[tuple[str, str]]] = {}
        self._signatures: dict[str, tuple[int, int] | None] = {}
        self._edit_pixels = {
            row["sha256"]: row["pixels"] for row in self.state.execute("SELECT sha256, pixels FROM edit_pixels")
        }
        self.online = False
        if root is not None:
            self.open(root)

    # -- Loading and saving ---------------------------------------------------------

    def open(self, root: Path) -> None:
        """Load every shoot manifest, or the cached copies when the drive is unplugged."""
        with self.lock:
            self.root = Path(root)
            self.changes += 1
            self._changed_at.clear()
            self.shoots.clear()
            self._summaries.clear()
            self._last_view = None
            self.by_sha.clear()
            self.by_time.clear()
            self.online = self.root.is_dir()
            self.preview_cache.set_root(self.root)
            if self.online:
                for name in (TRASH_DIR, UNMATCHED_DIR, STAGING_DIR):
                    (self.root / name).mkdir(exist_ok=True)
                manifests = sorted(
                    path
                    for path in self.root.glob(f"*/*/{MANIFEST_NAME}")
                    if not path.parent.parent.name.startswith(("_", "."))
                )
                seen: set[str] = set()
                for path in manifests:
                    shoot = self._read_manifest(path)
                    if shoot is None or shoot["id"] in seen:
                        continue
                    seen.add(shoot["id"])
                    shoot["path"] = path.parent
                    self._adopt(shoot)
                    cache = self.cache_root / f"{shoot['id']}.json"
                    data = self._manifest_bytes(shoot)
                    if not cache.is_file() or cache.read_bytes() != data:
                        atomic_write_bytes(cache, data)
                for cached in self.cache_root.glob("*.json"):
                    if cached.stem not in seen:
                        cached.unlink(missing_ok=True)
            else:
                for cached in sorted(self.cache_root.glob("*.json")):
                    shoot = self._read_manifest(cached)
                    if shoot is not None:
                        shoot["path"] = self.root / str(shoot.get("relative_path", ""))
                        self._adopt(shoot)

    def _read_manifest(self, path: Path) -> dict | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            return None
        if int(payload.get("schema", 1)) > MANIFEST_SCHEMA:
            raise KiraError(HTTPStatus.CONFLICT, "This library was created by a newer Kira version")
        photos = payload.get("photos", [])
        payload["photos"] = {photo["id"]: photo for photo in photos if isinstance(photo, dict) and photo.get("id")}
        payload.setdefault("loose", [])
        return payload

    def _adopt(self, shoot: dict) -> None:
        self.shoots[shoot["id"]] = shoot
        for photo in shoot["photos"].values():
            for record in photo["files"]:
                self._index_file(shoot, photo, record)
            self._index_time(shoot, photo)

    def _index_file(self, shoot: dict, photo: dict, record: dict) -> None:
        if record["role"] in MEDIA_ROLES and not record.get("missing"):
            self.by_sha.setdefault(record["sha256"], (shoot["id"], photo["id"], record["name"]))

    def _index_time(self, shoot: dict, photo: dict) -> None:
        captured = photo["capture"].get("time")
        if captured:
            self.by_time.setdefault(captured, set()).add((shoot["id"], photo["id"]))

    def _manifest_bytes(self, shoot: dict) -> bytes:
        """Both copies use the same portable, library-relative path and photo order."""
        payload = {key: value for key, value in shoot.items() if key not in {"path", "photos", "dirty"}}
        payload["schema"] = MANIFEST_SCHEMA
        payload["photos"] = sorted(shoot["photos"].values(), key=lambda photo: natural_key(photo["stem"]))
        payload["relative_path"] = shoot["path"].relative_to(self.root).as_posix()
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def _invalidate_views(self, shoot_id: str) -> None:
        self.changes += 1
        self._changed_at[shoot_id] = self.changes
        self._summaries.pop(shoot_id, None)
        if self._last_view and self._last_view[0] == shoot_id:
            self._last_view = None

    def _save(self, shoot: dict) -> None:
        self._invalidate_views(shoot["id"])
        shoot["updated_at"] = utc_now()
        data = self._manifest_bytes(shoot)
        atomic_write_bytes(shoot["path"] / MANIFEST_NAME, data)
        atomic_write_bytes(self.cache_root / f"{shoot['id']}.json", data)
        shoot["dirty"] = 0

    def _require_online(self) -> Path:
        if self.root is None:
            raise KiraError(HTTPStatus.CONFLICT, "Choose a library folder first")
        if not self.root.is_dir():
            self.online = False
            raise KiraError(HTTPStatus.SERVICE_UNAVAILABLE, "The library drive is not connected")
        if not self.online:
            self.open(self.root)
        return self.root

    # -- Lookups --------------------------------------------------------------------

    def shoot(self, shoot_id: str) -> dict:
        shoot = self.shoots.get(str(shoot_id))
        if shoot is None:
            raise KiraError(HTTPStatus.NOT_FOUND, "Shoot not found")
        return shoot

    def photo(self, shoot_id: str, photo_id: str) -> tuple[dict, dict]:
        shoot = self.shoot(shoot_id)
        photo = shoot["photos"].get(str(photo_id))
        if photo is None:
            raise KiraError(HTTPStatus.NOT_FOUND, "Photo not found")
        return shoot, photo

    def file_record(self, photo: dict, name: str) -> dict:
        for record in photo["files"]:
            if record["name"] == name:
                return record
        raise KiraError(HTTPStatus.NOT_FOUND, "File not found")

    @staticmethod
    def _folder_for(shoot: dict, photo: dict, role: str) -> Path:
        if role == "copy":
            return shoot["path"] / COPIES_DIR
        if photo.get("rejected"):
            return shoot["path"] / REJECTS_DIR
        return shoot["path"]

    def file_path(self, shoot: dict, photo: dict, record: dict) -> Path:
        return self._folder_for(shoot, photo, record["role"]) / record["name"]

    def relative_path(self, shoot: dict, photo: dict, record: dict) -> str:
        return self.file_path(shoot, photo, record).relative_to(self.root).as_posix()

    def all_files(self):
        """Yield (shoot, photo, record) for every tracked file that is present."""
        for shoot in list(self.shoots.values()):
            for photo in list(shoot["photos"].values()):
                for record in list(photo["files"]):
                    if not record.get("missing"):
                        yield shoot, photo, record

    @property
    def ipad_auto_backup(self) -> bool:
        # The upload guard must survive web sign-out and upload-only mode.
        return bool(self.root and self.state.get(f"ipad_auto_backup:{self.root}") == "1")

    def set_ipad_auto_backup(self, enabled: bool) -> None:
        with self.lock:
            if not self.root:
                raise KiraError(HTTPStatus.CONFLICT, "Choose a library first.")
            self.state.set(f"ipad_auto_backup:{self.root}", "1" if enabled else "0")

    @staticmethod
    def effective_final(photo: dict) -> str | None:
        """The pinned Final, otherwise the newest edit; unedited photos have none.

        A small export never takes over from a full-size edit.
        """
        pinned = photo.get("final")
        edits = []
        for record in photo["files"]:
            if pinned and record["name"] == pinned and record["role"] in {"original", "edit"}:
                return pinned
            if record["role"] == "edit" and not record.get("missing"):
                edits.append(record)
        if len(edits) > 1:
            edits.sort(key=lambda record: (not is_small_export(photo, record), record.get("edit", 0)))
        return edits[-1]["name"] if edits else None

    def _edit_identity(self, path: Path, record: dict) -> str | None:
        """Cache by file content so renames, moves and offline browsing retain the comparison."""
        digest = record["sha256"]
        try:
            info = path.stat()
            if (info.st_size, info.st_mtime_ns) != (record["size"], record["mtime_ns"]):
                return None  # A desktop editor changed the file. Wait for Rescan.
            if digest in self._edit_pixels:
                return self._edit_pixels[digest]
            pixels = edit_pixel_digest(path)
            if pixels:
                after = path.stat()
                if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                    return None
                self.state.execute("INSERT OR REPLACE INTO edit_pixels VALUES (?,?)", (digest, pixels))
                self._edit_pixels[digest] = pixels
            return pixels
        except OSError:
            return None

    def prepare_edit_versions(self, shoot_id: str | None = None, *, defer: bool = False) -> bool:
        """Backfill existing multi-edit photos outside the library lock. No shoot means iPad history."""
        with self.lock:
            if not self.online:
                return True
            shoots = [self.shoot(shoot_id)] if shoot_id else self.shoots.values()
            pending = []
            for shoot in shoots:
                for photo in shoot["photos"].values():
                    edits = [
                        r
                        for r in photo["files"]
                        if r["role"] == "edit"
                        and not r.get("missing")
                        and (shoot_id or r.get("source") == "ipad")
                        and format_group(r["name"]) == "still"
                    ]
                    if len(edits) > 1:
                        pending.extend(
                            (self.file_path(shoot, photo, r), r) for r in edits if r["sha256"] not in self._edit_pixels
                        )
        if defer and len(pending) > 4:
            return False
        for path, record in pending:
            self._edit_identity(path, record)
        return True

    def version_files(self, photo: dict, *, source: str | None = None) -> list[dict]:
        """Show each distinct edit once, keeping the Final or newest matching file accessible."""
        files = []
        groups = {}
        final = self.effective_final(photo)
        for record in photo["files"]:
            if source and record.get("source") != source:
                continue
            if record["role"] != "edit" or record.get("missing"):
                files.append(record)
                continue
            key = self._edit_pixels.get(record["sha256"], record["sha256"])
            if key not in groups:
                groups[key] = len(files)
                files.append(record)
                continue
            index = groups[key]
            previous = files[index]
            use_new = record["name"] == final or (
                previous["name"] != final and record.get("edit", 0) > previous.get("edit", 0)
            )
            visible, hidden = (record, previous) if use_new else (previous, record)
            files[index] = {**visible, "duplicates": [*previous.get("duplicates", []), hidden["name"]]}
        return files

    def _repeat_upload(self, staged: Path, shoot: dict, photo: dict) -> dict | None:
        edits = [
            r
            for r in photo["files"]
            if r["role"] == "edit" and not r.get("missing") and format_group(r["name"]) == "still"
        ]
        if not edits:
            return None
        pixels = edit_pixel_digest(staged)
        if not pixels:
            return None
        final = self.effective_final(photo)
        for record in sorted(edits, key=lambda r: (r["name"] == final, r["edit"]), reverse=True):
            path = self.file_path(shoot, photo, record)
            if self._edit_identity(path, record) == pixels:
                return record
        return None

    def _stem_keys(self, photo: dict) -> set[str]:
        keys = {stem_key(photo["stem"] + ".x")}
        for record in photo["files"]:
            if record["role"] in MEDIA_ROLES and record.get("original_name"):
                keys.add(stem_key(record["original_name"]))
        return keys

    def _shoot_stems(self, shoot: dict) -> set[str]:
        return {photo["stem"].casefold() for photo in shoot["photos"].values()}

    @staticmethod
    def _unique_stem(taken: set[str], wanted: str) -> str:
        stem = wanted
        index = 2
        while stem.casefold() in taken:
            stem = f"{wanted}-{index}"
            index += 1
        return stem

    # -- Shoots ---------------------------------------------------------------------

    def create_shoot(self, name: str, year: str | None = None, *, adopt: bool = False) -> dict:
        """``adopt`` turns an existing folder without a manifest (copied in by hand) into the shoot."""
        root = self._require_online()
        clean = clean_folder_name(name)
        if clean.startswith(("_", ".")):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Shoot names cannot start with _ or .")
        with self.lock:
            this_year = str(datetime.now().year)
            named = re.match(r"(?:19|20)\d\d(?!\d)", clean)  # "2025-12 Xmas" belongs to 2025, whenever it is imported
            folder_year = str(year or min(named.group() if named else this_year, this_year))
            if not re.fullmatch(r"\d{4}", folder_year):
                raise KiraError(HTTPStatus.BAD_REQUEST, "Year must have four digits")
            folder = root / folder_year / clean
            if folder.exists() and not (adopt and folder.is_dir() and not (folder / MANIFEST_NAME).exists()):
                raise KiraError(HTTPStatus.CONFLICT, f"A shoot named {clean} already exists in {folder_year}")
            folder.mkdir(parents=True, exist_ok=True)
            shoot = {
                "id": uuid.uuid4().hex[:12],
                "name": clean,
                "year": folder_year,
                "created_at": utc_now(),
                "photos": {},
                "loose": [],
                "path": folder,
            }
            self.shoots[shoot["id"]] = shoot
            self._save(shoot)
            return shoot

    def find_shoot(self, name: str) -> dict | None:
        wanted = str(name).strip().casefold()
        for shoot in self.shoots.values():
            if shoot["name"].casefold() == wanted:
                return shoot
        return None

    def rename_shoot(self, shoot_id: str, name: str) -> dict:
        self._require_online()
        with self.lock:
            shoot = self.shoot(shoot_id)
            clean = clean_folder_name(name)
            if clean.startswith(("_", ".")):
                raise KiraError(HTTPStatus.BAD_REQUEST, "Shoot names cannot start with _ or .")
            if shoot["name"] == clean and not shoot.get("dirty"):
                return shoot
            target = shoot["path"].parent / clean
            if target != shoot["path"]:
                if target.exists():
                    raise KiraError(HTTPStatus.CONFLICT, f"{clean} already exists")
                try:
                    shoot["path"].rename(target)
                except OSError as exc:
                    raise KiraError(HTTPStatus.CONFLICT, f"Could not rename the shoot folder: {exc}") from exc
                shoot["path"] = target
            shoot["name"] = clean
            self._save(shoot)
            return shoot

    def move_photos(self, shoot_id: str, photo_ids: list[str], dest_shoot_id: str) -> dict:
        """Move photos to another shoot, keeping versions, tags, rejects and Live Photo pairs."""
        self._require_online()
        ids = dict.fromkeys(str(photo_id).strip() for photo_id in photo_ids)
        ids.pop("", None)
        if not ids:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose photos to move")
        if str(shoot_id) == str(dest_shoot_id):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a different shoot")
        with self.lock:
            source = self.shoot(shoot_id)
            dest = self.shoot(dest_shoot_id)
            taken = self._shoot_stems(dest)
            transfers = []
            plan = []
            for photo_id in ids:
                _, photo = self.photo(shoot_id, photo_id)
                new_stem = self._unique_stem(taken, photo["stem"])
                taken.add(new_stem.casefold())
                transfers.append((photo, new_stem))
                for record in photo["files"]:
                    new_name = self._renamed_for_stem(record["name"], photo["stem"], new_stem)
                    dest_path = self._folder_for(dest, photo, record["role"]) / new_name
                    if dest_path.exists():
                        raise KiraError(HTTPStatus.CONFLICT, f"{new_name} already exists in {dest['name']}")
                    if record.get("missing"):
                        continue
                    source_path = self.file_path(source, photo, record)
                    if not source_path.exists():
                        raise KiraError(HTTPStatus.CONFLICT, f"{record['name']} is not on disk")
                    plan.append((source_path, dest_path, record["role"] in READ_ONLY_ROLES))
            self._move_group(plan, "photos")
            for photo, new_stem in transfers:
                self._transfer_photo(source, dest, photo, new_stem)
            self._touch(source)
            self._touch(dest)
            self._save(dest)
            self._save(source)
            return {"moved": len(transfers), "dest_shoot_id": dest["id"]}

    def _transfer_photo(self, source: dict, dest: dict, photo: dict, new_stem: str) -> None:
        """Update catalog references once the entire batch is on disk."""
        captured = photo["capture"].get("time")
        if captured:
            self.by_time.get(captured, set()).discard((source["id"], photo["id"]))
        old_stem = photo["stem"]
        photo["stem"] = new_stem
        if photo.get("final"):
            photo["final"] = self._renamed_for_stem(photo["final"], old_stem, new_stem)
        for record in photo["files"]:
            old_name = record["name"]
            record["name"] = self._renamed_for_stem(old_name, old_stem, new_stem)
            known = self.by_sha.get(record["sha256"])
            if known and known[0] == source["id"] and known[1] == photo["id"]:
                self.by_sha[record["sha256"]] = (dest["id"], photo["id"], record["name"])
            elif not record.get("missing"):
                self._index_file(dest, photo, record)
            if old_name != record["name"]:
                self.state.execute(
                    "UPDATE outbox SET shoot_id=?, file_name=? WHERE photo_id=? AND file_name=?",
                    (dest["id"], record["name"], photo["id"], old_name),
                )
        del source["photos"][photo["id"]]
        dest["photos"][photo["id"]] = photo
        self._index_time(dest, photo)
        self.state.execute(
            "UPDATE outbox SET shoot_id=? WHERE photo_id=? AND shoot_id=?", (dest["id"], photo["id"], source["id"])
        )

    @staticmethod
    def _renamed_for_stem(name: str, old_stem: str, new_stem: str) -> str:
        if old_stem == new_stem or not name.casefold().startswith(old_stem.casefold()):
            return name
        return new_stem + name[len(old_stem) :]

    # -- Views ----------------------------------------------------------------------

    def shoot_summary(self, shoot: dict) -> dict:
        with self.lock:
            if shoot["id"] not in self._summaries:
                self._summaries[shoot["id"]] = self._build_summary(shoot)
            return self._summaries[shoot["id"]].copy()

    def _build_summary(self, shoot: dict) -> dict:
        photos = shoot["photos"].values()
        kept = [photo for photo in photos if not photo.get("rejected")]
        times = [photo["capture"]["time"] for photo in photos if photo["capture"].get("time")]
        return {
            "id": shoot["id"],
            "name": shoot["name"],
            "year": shoot["year"],
            "path": str(shoot["path"]),
            "photo_count": len(kept),
            "rejected_count": len(photos) - len(kept),
            "edited_count": sum(1 for photo in kept if self.effective_final(photo)),
            "to_edit_count": sum(map(is_to_edit, kept)),
            "first_capture": min(times, default=""),
            "last_capture": max(times, default=""),
            "cover": self._shoot_cover(kept, has_times=bool(times)),
        }

    @staticmethod
    def _capture_order(photo: dict) -> str:
        return photo["capture"].get("time") or "9999"

    def _photo_order(self, photo: dict) -> tuple:
        return (self._capture_order(photo), natural_key(photo["stem"]))

    def _shoot_cover(self, kept: list[dict], *, has_times: bool) -> dict | None:
        """Use grid order, sorting filenames only for capture times we actually visit."""
        if has_times:
            kept.sort(key=self._capture_order)
            groups = (group for _, group in groupby(kept, key=self._capture_order))
        else:
            groups = [kept]
        for group in groups:
            for photo in sorted(group, key=lambda item: natural_key(item["stem"])):
                if name := self._cover(photo):
                    cover = {"photo_id": photo["id"], "file": name}
                    if photo.get("quick_edit") and photo.get("kind") != "video":
                        cover["quick_edit_hash"] = quick_edit.quick_edit_hash(photo["quick_edit"])
                    return cover
        return None

    def _cover(self, photo: dict) -> str | None:
        """The file whose thumbnail represents the photo: Final, else a still original, RAW, then video."""
        final = self.effective_final(photo)
        if final and format_group(final) == "still":
            return final
        present = [record for record in photo["files"] if not record.get("missing")]
        for group in ("still", "raw"):
            for record in present:
                if record["role"] == "original" and format_group(record["name"]) == group:
                    return record["name"]
        for record in present:
            if record["role"] == "edit" and format_group(record["name"]) == "still":
                return record["name"]
        for record in present:
            if record["role"] == "original" and format_group(record["name"]) == "video":
                return record["name"]
        return None

    def photo_view(self, photo: dict) -> dict:
        qe = photo.get("quick_edit")
        return {
            "id": photo["id"],
            "stem": photo["stem"],
            "kind": photo.get("kind", "photo"),
            "origin": photo.get("origin", "other"),
            "capture_time": photo["capture"].get("time", ""),
            "model": photo["capture"].get("model", ""),
            "rejected": bool(photo.get("rejected")),
            "tags": list(photo.get("tags", [])),
            "final": self.effective_final(photo),
            "final_pinned": bool(photo.get("final")),
            "cover": self._cover(photo),
            "quick_edit": qe,
            "quick_edit_hash": quick_edit.quick_edit_hash(qe),
            "small": [record["name"] for record in photo["files"] if is_small_export(photo, record)],
            "files": [
                {
                    key: record.get(key)
                    for key in (
                        "name",
                        "role",
                        "edit",
                        "size",
                        "sha256",
                        "source",
                        "original_name",
                        "missing",
                        "duplicates",
                    )
                    if record.get(key) is not None
                }
                for record in self.version_files(photo)
            ],
        }

    def _shoot_view(self, shoot_id: str) -> dict:
        shoot = self.shoot(shoot_id)
        ordered = sorted(shoot["photos"].values(), key=self._photo_order)
        view = self.shoot_summary(shoot)
        view["photos"] = [self.photo_view(photo) for photo in ordered]
        view["loose"] = [record["name"] for record in shoot.get("loose", [])]
        return view

    def shoot_view_json(self, shoot_id: str, *, defer: bool = False) -> bytes:
        """Keep at most one encoded response for clients reopening the same shoot."""
        with self.lock:
            if self._last_view and self._last_view[0] == shoot_id:
                return self._last_view[1]
        ready = self.prepare_edit_versions(shoot_id, defer=defer)
        with self.lock:
            view = self._shoot_view(shoot_id)
            if not ready:
                view["checking_edits"] = True
            data = json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if ready:
                self._last_view = (shoot_id, data)
            return data

    def overview(self) -> dict:
        with self.lock:
            shoots = [self.shoot_summary(shoot) for shoot in self.shoots.values()]
            shoots.sort(key=lambda item: (item["last_capture"] or item["year"], item["name"]), reverse=True)
            return {
                "configured": self.root is not None,
                "online": bool(self.root and self.root.is_dir()),
                "root": str(self.root) if self.root else "",
                "shoots": shoots,
                "review_count": len(self.review_items()),
                "trash_count": self.state.execute("SELECT COUNT(*) AS n FROM trash")[0]["n"],
            }

    # -- Ingest ---------------------------------------------------------------------

    def staging_path(self, name: str) -> Path:
        """A fresh path on the library drive. The extension is kept so the file can be read."""
        return self._require_online() / STAGING_DIR / f"{uuid.uuid4().hex}{Path(name).suffix}"

    def _stage(self, source: Path, name: str) -> tuple[Path, str, int]:
        """Copy a file onto the library drive, hashing the stream and verifying the copy.

        Destination writes are serialized so concurrent workers overlap source reads,
        hashing, and verification without thrashing a mechanical external library drive.
        """
        staged = self.staging_path(name)
        digest = hashlib.sha256()
        size = 0
        try:
            with source.open("rb") as incoming:
                large = os.fstat(incoming.fileno()).st_size >= PIPELINE_MIN_BYTES
                if large:
                    # Stream large files one at a time on the destination. Reading, hashing and writing
                    # each keep one chunk in flight, so the slowest of card, CPU and drive sets the pace.
                    checks: list[int] = []

                    def absorb(chunk: bytes) -> None:
                        digest.update(chunk)
                        checks.append(zlib.crc32(chunk))

                    with self._stage_write_lock, staged.open("xb") as outgoing:
                        # Join both stages before flushing or closing either file.
                        with ThreadPoolExecutor(2, thread_name_prefix="kira-write") as stages:
                            pending = ()
                            while chunk := incoming.read(LARGE_STREAM_CHUNK):
                                for future in pending:
                                    future.result()
                                pending = (stages.submit(outgoing.write, chunk), stages.submit(absorb, chunk))
                                size += len(chunk)
                            for future in pending:
                                future.result()
                        outgoing.flush()
                        os.fsync(outgoing.fileno())
                    # A checksum per chunk verifies the copy without a second SHA-256 pass over the clip.
                    with staged.open("rb") as check:
                        copied = [zlib.crc32(chunk) for chunk in iter(partial(check.read, LARGE_STREAM_CHUNK), b"")]
                    verified = copied == checks
                else:
                    # Read and hash smaller files (JPEG/RAW) in parallel, then write contiguously.
                    data = incoming.read()
                    digest.update(data)
                    size = len(data)
                    with self._stage_write_lock, staged.open("xb") as outgoing:
                        outgoing.write(data)
                        outgoing.flush()
                        os.fsync(outgoing.fileno())
                    # The source bytes are still in memory: comparing them catches the same faults as
                    # hashing the copy again, at a fraction of the CPU on a slow laptop.
                    with staged.open("rb") as check:
                        verified = check.read() == data
            if not verified:
                raise KiraError(HTTPStatus.CONFLICT, f"The copy of {source.name} could not be verified")
            return staged, digest.hexdigest(), size
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

    def ingest_file(
        self,
        source: Path,
        shoot_id: str,
        *,
        source_kind: str,
        original_name: str | None = None,
        hints: set[str] | None = None,
        consume: bool = False,
        in_place: bool = False,
        rejected: bool = False,
        batch: dict | None = None,
        provenance: dict | None = None,
        digest: str | None = None,
        prestaged: tuple[Path, str, int] | None = None,
        prepared_metadata: dict | None = None,
    ) -> dict:
        """File one incoming file. Returns what it was and where it went.

        ``consume`` takes ownership of a file already staged on the library drive.
        ``in_place`` adopts an untracked file that already sits in the shoot folder.
        ``digest`` is the file's SHA-256 when the caller already hashed it.
        ``prestaged`` is what ``_stage`` returned for ``source``, copied ahead of time; it is
        discarded afterwards just like a copy made here.
        """
        self._require_online()
        name = safe_filename(original_name or source.name)
        kind = file_kind(name)
        if kind == "other":
            if prestaged:
                prestaged[0].unlink(missing_ok=True)
            return {"name": name, "status": "ignored", "detail": "not a photo, video, sidecar or project file"}
        if consume or in_place:
            staged, digest, size = source, digest or sha256_file(source), source.stat().st_size
        elif prestaged:
            staged, digest, size = prestaged
        else:
            staged, digest, size = self._stage(source, name)
        placed = False
        discard = not consume and not in_place
        try:
            with self.lock:
                shoot = self.shoot(shoot_id)
                known = self.by_sha.get(digest) if kind in {"photo", "video"} else None
                if known:
                    known_shoot, known_photo = self.photo(known[0], known[1])
                    if batch is not None:
                        batch[(str(source.parent), stem_key(name))] = (known_shoot["id"], known_photo["id"])
                    if provenance:
                        self._record_provenance(digest, provenance)
                    if in_place:
                        self._to_trash(shoot, staged, digest)
                        placed = True
                    discard = not in_place
                    return {
                        "name": name,
                        "status": "duplicate",
                        "shoot_id": known_shoot["id"],
                        "photo_id": known_photo["id"],
                        "file": known[2],
                        "detail": f"already in the library as {known[2]}",
                    }
                metadata = (
                    prepared_metadata
                    if prepared_metadata is not None
                    else (read_metadata(staged) if kind in {"photo", "video"} else {"kind": kind})
                )
                metadata["kind"] = kind
                if not metadata.get("capture_time") and provenance and provenance.get("capture_time"):
                    metadata["capture_time"] = provenance["capture_time"]
                if kind in {"sidecar", "project"}:
                    decision = self._classify_component(name, source, shoot, batch)
                elif kind == "video" and provenance and provenance.get("standalone_video"):
                    # Google lists this video separately, even if a still shares its name and time.
                    decision = {"action": "new", "role": "original"}
                elif kind == "video":
                    decision = self._classify_video(name, source, metadata, shoot, batch)
                else:
                    decision = self._classify_photo(staged, name, metadata, shoot, hints, source_kind)
                if (
                    source_kind in {"ipad", "upload"}
                    and not in_place
                    and decision["action"] == "attach"
                    and decision["role"] == "edit"
                    and format_group(name) == "still"
                ):
                    owner, photo = decision["shoot"], decision["photo"]
                    repeat = self._repeat_upload(staged, owner, photo)
                    if repeat:
                        discard = True
                        return {
                            "name": name,
                            "status": "duplicate",
                            "shoot_id": owner["id"],
                            "photo_id": photo["id"],
                            "file": repeat["name"],
                            "detail": f"already in the library as {repeat['name']}",
                        }
                result = self._apply(
                    decision, staged, name, digest, size, metadata, shoot, source_kind, rejected, in_place
                )
                placed = True
                if batch is not None and result.get("photo_id"):
                    batch[(str(source.parent), stem_key(name))] = (result["shoot_id"], result["photo_id"])
                if provenance and kind in {"photo", "video"}:
                    self._record_provenance(digest, provenance)
                return result
        finally:
            # A file handed over with ``consume`` stays put if filing it failed, so it can be retried.
            if not placed and discard:
                staged.unlink(missing_ok=True)

    def file_live_video(self, still: dict, path: Path, digest: str, metadata: dict) -> None:
        """Keep a provider-paired clip with its exact still, even if the still needs review."""
        with self.lock:
            if digest in self.by_sha:
                return
            if still.get("review_id"):
                review_id = still["review_id"]
                target = self.review_path(review_id).with_suffix(".MOV")
                self._move(path, target)
                self.state.execute(
                    "UPDATE review SET payload=json_set(payload, '$.live_sha256', ?) WHERE id=?", (digest, review_id)
                )
                return
            owner, photo = self.photo(still["shoot_id"], still["photo_id"])
            name = Path(still["name"]).with_suffix(".MOV").name
            if any(record["role"] == "live" for record in photo["files"]):
                # Never replace a different clip already attached to this photo.
                decision = {"action": "new", "role": "original"}
            else:
                decision = self._attach((owner, photo), "live", "Google Live Photo video")
            self._apply(decision, path, name, digest, path.stat().st_size, metadata, owner, "gphotos", False, False)

    def _record_provenance(self, digest: str, provenance: dict) -> None:
        if provenance.get("gphotos_media_key"):
            self.state.execute(
                "INSERT OR REPLACE INTO gphotos VALUES (?,?,?,?,?,?,?)",
                (
                    digest,
                    "present",
                    provenance["gphotos_media_key"],
                    provenance.get("gphotos_dedup_key") or None,
                    int(bool(provenance.get("gphotos_archived"))),
                    "download",
                    utc_now(),
                ),
            )

    # -- Deciding what a file is ------------------------------------------------------

    def _candidates(self, metadata: dict, kind: str) -> list[tuple[dict, dict]]:
        """Photos taken at the same moment on a compatible camera."""
        found: list[tuple[dict, dict]] = []
        for shoot_id, photo_id in sorted(self.by_time.get(metadata.get("capture_time", ""), ())):
            shoot = self.shoots.get(shoot_id)
            photo = shoot["photos"].get(photo_id) if shoot else None
            if photo is None or photo.get("kind", "photo") != kind:
                continue
            capture = photo["capture"]
            if metadata.get("model") and capture.get("model") and metadata["model"] != capture["model"]:
                continue
            if metadata.get("subsec") and capture.get("subsec") and metadata["subsec"] != capture["subsec"]:
                continue
            found.append((shoot, photo))
        return found

    def _reference(self, shoot: dict, photo: dict) -> dict | None:
        """The file that best shows what a photo looks like."""
        present = [record for record in photo["files"] if not record.get("missing")]
        for role, group in (("original", "still"), ("original", "raw"), ("edit", "still")):
            for record in present:
                if record["role"] == role and format_group(record["name"]) == group:
                    return record
        return None

    @staticmethod
    def _raw_preview(path: Path) -> Image.Image | None:
        """The JPEG embedded in a RAW file, turned upright like its camera JPEG would be."""
        embedded = embedded_preview(path)
        if embedded is None:
            return None
        image = Image.open(BytesIO(embedded))
        if image.getexif().get(0x0112, 1) != 1:
            return ImageOps.exif_transpose(image)
        turn = {3: 180, 6: 270, 8: 90}.get(read_metadata(path).get("orientation", 1))
        return image.rotate(turn, expand=True) if turn else image

    @staticmethod
    def _seek_camera_preview(photo: Image.Image, size: int) -> None:
        """Switch an opened JPEG to the small preview its camera stored after the photo, if it has one.

        Reading a few hundred KB instead of the whole file is what keeps the grid quick on a USB drive.
        Phones store HDR gain maps in the same place, so only an image marked as a thumbnail counts.
        """
        orientation = photo.getexif().get(0x0112, 1)
        width, height = photo.size
        for index, entry in enumerate(getattr(photo, "mpinfo", {}).get(0xB002, ())):
            if not index or not entry["Attribute"]["MPType"].startswith("Large Thumbnail"):
                continue
            try:
                photo.seek(index)
                preview_width, preview_height = photo.size
                # Black bars pad a preview whose shape differs from the photo's.
                same_shape = abs(preview_width * height / (preview_height * width) - 1) < 0.01
                if same_shape and max(photo.size) >= size:
                    photo.draft("RGB", (size * 2, size * 2))
                    photo.load()
                    photo.getexif()[0x0112] = orientation
                    return
            except (OSError, SyntaxError, ValueError):  # an editor dropped or cut off the preview
                pass
            photo.seek(0)

    @staticmethod
    def _stored_jpegs(path: Path, ranges: list[tuple[int, int]]) -> Iterator[bytes]:
        """Yield the smallest candidate first without loading larger alternatives unnecessarily."""
        with path.open("rb") as handle:
            if path.suffix.casefold() in JPEG_EXTENSIONS:
                with Image.open(handle) as photo:
                    for index, entry in enumerate(getattr(photo, "mpinfo", {}).get(0xB002, ())):
                        if index and entry["Attribute"]["MPType"].startswith("Large Thumbnail"):
                            photo.seek(index)
                            ranges.append((photo.offset, entry["Size"]))
            for start, length in sorted(ranges, key=lambda item: item[1]):
                if 4 <= length <= CAMERA_PREVIEW_BYTES:
                    handle.seek(start)
                    data = handle.read(length)
                    if len(data) == length and data.startswith(b"\xff\xd8"):
                        yield data

    @staticmethod
    def _turned_jpeg(data: bytes, orientation: int) -> bytes:
        """The same compressed picture, with nothing but its orientation left in the EXIF."""
        start = 2
        kept = [data[:2]]
        if orientation in range(2, 9):
            exif = Image.Exif()
            exif[0x0112] = orientation
            block = exif.tobytes()
            kept.append(b"\xff\xe1" + struct.pack(">H", len(block) + 2) + block)
        while data[start] == 0xFF and (0xE0 <= data[start + 1] <= 0xEF or data[start + 1] == 0xFE):
            end = start + 2 + struct.unpack_from(">H", data, start + 2)[0]
            if not data.startswith(b"Exif\x00", start + 4):
                kept.append(data[start:end])
            start = end
        if data.find(b"\xff\xd9", start) < 0:
            raise ValueError("The picture has no end")  # zeros in its place would decode without an error
        return b"".join([*kept, data[start:]])

    def _camera_preview(self, path: Path) -> bytes | None:
        """The screen-size JPEG inside a Sony JPEG or ARW, upright. None when it cannot stand in for the photo."""
        if path.suffix.casefold() not in JPEG_EXTENSIONS | {".arw"}:
            return None
        ranges = []
        metadata = read_metadata(path, raw_previews=ranges)
        # An editor can change the photo and leave the camera's preview of it behind.
        if not metadata["make"].casefold().startswith("sony") or metadata.get("edited") or metadata.get("shared"):
            return None
        width, height = metadata["width"], metadata["height"]
        if metadata["orientation"] in {5, 6, 7, 8}:
            width, height = height, width  # stored previews lie the way the sensor does
        if not width or not height:
            return None
        try:
            for data in self._stored_jpegs(path, ranges):
                orientation = metadata["orientation"]
                try:
                    with Image.open(BytesIO(data)) as preview:
                        # Black bars pad a preview whose shape differs from the photo's.
                        if (
                            preview.mode not in {"L", "RGB"}
                            or not CAMERA_PREVIEW_SIDES[0] <= max(preview.size) <= CAMERA_PREVIEW_SIDES[1]
                            or abs(preview.width * height / (preview.height * width) - 1) >= 0.01
                        ):
                            continue
                        own = preview.getexif().get(0x0112, 1)
                        if path.suffix.casefold() == ".arw" and own != 1:
                            orientation = own
                        preview.draft(None, (preview.width // 8, preview.height // 8))
                        preview.load()  # at an eighth of the size, only to find data that was cut off
                    return self._turned_jpeg(data, orientation)
                except (OSError, SyntaxError, ValueError, ZeroDivisionError, IndexError, struct.error):
                    continue
        except (OSError, SyntaxError, ValueError, IndexError, KeyError, struct.error):
            return None
        return None

    @staticmethod
    def _video_frame(path: Path) -> Image.Image | None:
        """A keyframe about a second in (past any fade from black), turned upright."""
        if av is None:
            return winshell.video_frame(path) if os.name == "nt" else None
        with av.open(str(path)) as container:
            stream = container.streams.video[0]
            stream.codec_context.skip_frame = "NONKEY"
            if (container.duration or 0) > 2 * av.time_base:
                container.seek(av.time_base)
            frame = next(container.decode(stream), None)
            if frame is None:
                return None
            image = frame.to_image()
            return image.rotate(frame.rotation, expand=True) if frame.rotation else image

    def _signature_of(self, path: Path) -> tuple[int, int] | None:
        try:
            if path.suffix.casefold() in RAW_EXTENSIONS:
                preview = self._raw_preview(path)
                return visual.version_signature(preview) if preview else None
            return visual.version_signature(path)
        except Exception:  # an undecodable image simply cannot be compared
            return None

    def _photo_signature(self, shoot: dict, photo: dict) -> tuple[int, int] | None:
        record = self._reference(shoot, photo)
        if record is None:
            return None
        digest = record["sha256"]
        if digest in self._signatures:
            return self._signatures[digest]
        rows = self.state.execute("SELECT frequency, difference FROM signatures WHERE sha256=?", (digest,))
        if rows:
            signature = (int(rows[0]["frequency"]), int(rows[0]["difference"]))
        else:
            signature = self._signature_of(self.file_path(shoot, photo, record))
            if signature:
                self.state.execute(
                    "INSERT OR REPLACE INTO signatures VALUES (?,?,?)", (digest, str(signature[0]), str(signature[1]))
                )
        self._signatures[digest] = signature
        return signature

    def _ranked(self, signature: tuple[int, int] | None, pool: list[tuple[dict, dict]]) -> list[tuple]:
        """Pool members that can be compared, closest first: (distance, shoot, photo)."""
        if signature is None:
            return []
        rows = []
        for shoot, photo in pool:
            other = self._photo_signature(shoot, photo)
            if other is not None:
                rows.append((visual.version_distance(signature, other), shoot, photo))
        rows.sort(key=lambda row: row[0])
        return rows

    def _closest(self, signature: tuple[int, int] | None, pool: list[tuple[dict, dict]]) -> tuple | None:
        """The one pool member a file clearly derives from, or None when unsure."""
        ranked = self._ranked(signature, pool)
        if not ranked or ranked[0][0][0] > visual.EDIT_PHASH:
            return None
        if len(ranked) > 1 and ranked[1][0][0] - ranked[0][0][0] < visual.EDIT_MARGIN:
            return None
        return ranked[0]

    def _original_pixels(self, photo: dict) -> int:
        return max(
            (
                int(record.get("width", 0)) * int(record.get("height", 0))
                for record in photo["files"]
                if record["role"] == "original"
            ),
            default=0,
        )

    def _pixel_identical(self, path: Path, shoot: dict, photo: dict) -> dict | None:
        """An original of the photo holding exactly the same decoded pixels, if any."""
        if format_group(path.name) != "still":
            return None
        still_originals = [
            record
            for record in photo["files"]
            if record["role"] == "original" and not record.get("missing") and format_group(record["name"]) == "still"
        ]
        if not still_originals:
            return None
        try:
            incoming = media_identity(path)
        except OSError:
            return None
        if incoming[0] != "pixels":
            return None
        for record in still_originals:
            try:
                if media_identity(self.file_path(shoot, photo, record)) == incoming:
                    return record
            except OSError:
                continue
        return None

    def _classify_photo(
        self, path: Path, name: str, metadata: dict, shoot: dict, hints: set[str] | None, source_kind: str
    ) -> dict:
        name_key = stem_key(name)
        edit_like = bool(metadata.get("edited")) or source_kind == "ipad"
        if apple_variant(name) == "E":
            # The iPhone's own edit name outranks capture times, which its edited exports may drop or shift.
            named = [
                (shoot, photo)
                for photo in shoot["photos"].values()
                if photo.get("kind", "photo") == "photo"
                and not apple_variant(photo["stem"])
                and name_key in self._stem_keys(photo)
            ]
            if len(named) == 1:
                return self._attach(named[0], "edit", "iPhone edit of the same photo")
            edit_like = True
        pixels = int(metadata.get("width", 0)) * int(metadata.get("height", 0))
        cache: dict[str, tuple[int, int] | None] = {}

        def signature() -> tuple[int, int] | None:
            if "value" not in cache:
                cache["value"] = self._signature_of(path)
            return cache["value"]

        candidates = self._candidates(metadata, "photo")
        if hints:
            hinted = [pair for pair in candidates if pair[1]["id"] in hints]
            candidates = hinted or candidates
        if candidates:
            named = [pair for pair in candidates if name_key in self._stem_keys(pair[1])]
            if edit_like:
                if len(named) == 1:
                    return self._attach(named[0], "edit", "same capture time and name")
                if len(candidates) == 1:
                    return self._attach(candidates[0], "edit", "same capture time")
                closest = self._closest(signature(), candidates)
                if closest:
                    return self._attach(closest[1:], "edit", "same capture time, closest match")
                return self._review(candidates, "Several photos were taken in the same second")
            if len(named) == 1:
                return self._classify_rendition(path, name, metadata, named[0], signature)
            for pair in candidates:
                if self._pixel_identical(path, *pair):
                    return self._attach(pair, "copy", "same pixels, different metadata")
            smaller = [pair for pair in candidates if pixels and pixels < self._original_pixels(pair[1])]
            # Burst frames in the same second are never smaller; skip decoding a preview for nothing.
            closest = self._closest(signature(), smaller) if smaller else None
            if closest:
                role = "copy" if metadata.get("shared") or visual.same_pixels(closest[0]) else "edit"
                return self._attach(closest[1:], role, "smaller rendition of the same capture")
            return {"action": "new", "role": "original"}

        if hints:
            pool = [
                (owner, photo)
                for owner in self.shoots.values()
                for photo in owner["photos"].values()
                if photo["id"] in hints
            ]
        elif not metadata.get("capture_time"):
            pool = [
                (shoot, photo)
                for photo in shoot["photos"].values()
                if photo.get("kind", "photo") == "photo"
                and any(record["role"] in MEDIA_ROLES for record in photo["files"])
            ]
        else:
            # A dated file can still be a version of a same-named photo whose own file had no capture time.
            pool = [
                (shoot, photo)
                for photo in shoot["photos"].values()
                if photo.get("kind", "photo") == "photo"
                and not photo["capture"].get("time")
                and any(record["role"] in MEDIA_ROLES for record in photo["files"])
                and name_key in self._stem_keys(photo)
            ]
            if not pool:
                return {"action": "new", "role": "edit" if metadata.get("edited") else "original"}

        named = [pair for pair in pool if name_key in self._stem_keys(pair[1])]
        if len(named) == 1:
            ranked = self._ranked(signature(), named)
            if not ranked:
                return self._attach(named[0], "edit", "same name")
            distance = ranked[0][0]
            if distance[0] <= LOOSE_NAME_MATCH:
                if metadata.get("shared") or (not edit_like and visual.same_pixels(distance)):
                    return self._attach(named[0], "copy", "same name and same picture")
                return self._attach(named[0], "edit", "same name")
            return self._review(named, "Same name as an existing photo, but it looks different")
        if len(pool) > MAX_VISUAL_POOL:
            return {"action": "new", "role": "original"}
        ranked = self._ranked(signature(), pool)
        if ranked:
            best = ranked[0]
            runner_up = ranked[1][0] if len(ranked) > 1 else None
            if visual.same_pixels(best[0]) and not (runner_up and visual.same_pixels(runner_up)):
                role = "edit" if edit_like else "copy"
                return self._attach(best[1:], role, "same picture without capture metadata")
            if best[0][0] <= visual.EDIT_PHASH and (
                runner_up is None or runner_up[0] - best[0][0] >= visual.EDIT_MARGIN
            ):
                if source_kind == "ipad":
                    return self._attach(best[1:], "edit", "closest match among the photos sent to mobile")
                return self._review([best[1:]], "Looks like an edit of an existing photo")
        if source_kind == "ipad":
            return self._review([row[1:] for row in ranked[:3]], "Could not match this return to a photo")
        return {"action": "new", "role": "original"}

    def _classify_rendition(
        self, path: Path, name: str, metadata: dict, pair: tuple[dict, dict], signature: Callable
    ) -> dict:
        """An unedited-looking file with the same capture time and name as a known photo."""
        shoot, photo = pair
        group = format_group(name)
        originals = [record for record in photo["files"] if record["role"] == "original" and not record.get("missing")]
        same_group = [record for record in originals if format_group(record["name"]) == group]
        has_raw = any(format_group(record["name"]) == "raw" for record in originals)
        if not originals or (not same_group and (group == "raw" or has_raw)):
            return self._attach(pair, "original", "another original of the same capture")
        reference = (same_group or originals)[0]
        identical = self._pixel_identical(path, shoot, photo) is not None
        distance = None
        other = self._photo_signature(shoot, photo)
        mine = signature()
        if mine is not None and other is not None:
            distance = visual.version_distance(mine, other)
        if identical or (distance is not None and visual.same_pixels(distance)):
            pixels = int(metadata.get("width", 0)) * int(metadata.get("height", 0))
            known = int(reference.get("width", 0)) * int(reference.get("height", 0))
            if same_group and not metadata.get("shared") and pixels > known > 0:
                decision = self._attach(pair, "original", "higher-resolution original of the same capture")
                decision["demote"] = reference["name"]
                return decision
            return self._attach(pair, "copy", "same picture, recompressed or with different metadata")
        if metadata.get("shared"):
            return self._attach(pair, "copy", "shared copy of the same capture")
        if distance is None:
            return self._review([pair], "Same capture as an existing photo, but the two files cannot be compared")
        return self._attach(pair, "edit", "same capture, different pixels")

    def _classify_video(self, name: str, source: Path, metadata: dict, shoot: dict, batch: dict | None) -> dict:
        name_key = stem_key(name)
        owners: list[tuple[dict, dict]] = []
        if batch and (str(source.parent), name_key) in batch:
            owners.append(self.photo(*batch[(str(source.parent), name_key)]))
        owners.extend((shoot, photo) for photo in shoot["photos"].values() if name_key in self._stem_keys(photo))
        video_time = _capture_seconds(metadata.get("capture_time", ""))
        for owner, photo in owners:
            if photo.get("kind", "photo") != "photo" or any(record["role"] == "live" for record in photo["files"]):
                continue
            photo_time = _capture_seconds(photo["capture"].get("time", ""))
            if video_time is None or photo_time is None or abs(video_time - photo_time) <= LIVE_PAIR_SECONDS:
                return self._attach((owner, photo), "live", "Live Photo video")
        return {"action": "new", "role": "original"}

    def _classify_component(self, name: str, source: Path, shoot: dict, batch: dict | None) -> dict:
        name_key = stem_key(name)
        if batch and (str(source.parent), name_key) in batch:
            return self._attach(self.photo(*batch[(str(source.parent), name_key)]), file_kind(name), "same name")
        owners = [photo for photo in shoot["photos"].values() if name_key in self._stem_keys(photo)]
        if len(owners) == 1:
            return self._attach((shoot, owners[0]), file_kind(name), "same name")
        return {"action": "loose"}

    @staticmethod
    def _attach(pair: tuple, role: str, reason: str) -> dict:
        return {"action": "attach", "shoot": pair[0], "photo": pair[1], "role": role, "reason": reason}

    @staticmethod
    def _review(pairs: list[tuple], reason: str) -> dict:
        return {"action": "review", "candidates": [(pair[0], pair[1]) for pair in pairs], "reason": reason}

    # -- Placing a file ---------------------------------------------------------------

    def _apply(
        self,
        decision: dict,
        staged: Path,
        name: str,
        digest: str,
        size: int,
        metadata: dict,
        shoot: dict,
        source_kind: str,
        rejected: bool,
        in_place: bool,
    ) -> dict:
        action = decision["action"]
        if action == "review":
            return self._queue_review(decision, staged, name, digest, metadata, shoot, source_kind)
        if action == "loose":
            target = self._free_path(shoot["path"], name)
            self._move(staged, target)
            shoot.setdefault("loose", []).append(self._record(target, target.name, "loose", digest, name, source_kind))
            self._touch(shoot)
            return {"name": name, "status": "loose", "shoot_id": shoot["id"], "file": target.name}

        if action == "new":
            owner = shoot
            photo = {
                "id": uuid.uuid4().hex[:12],
                "stem": self._unique_stem(self._shoot_stems(shoot), base_stem(name)),
                "kind": "video" if metadata["kind"] == "video" else "photo",
                "origin": origin_of(metadata),
                "capture": {},
                "rejected": bool(rejected),
                "final": None,
                "tags": [],
                "files": [],
            }
            shoot["photos"][photo["id"]] = photo
            status = "new"
        else:
            owner, photo = decision["shoot"], decision["photo"]
            status = decision["role"]
        role = decision["role"]

        if decision.get("demote"):
            self._demote(owner, photo, decision["demote"])
        extension = Path(name).suffix
        if role in {"sidecar", "project"}:
            source_stem = base_stem(name)
            rest = name[len(source_stem) :] if name.casefold().startswith(source_stem.casefold()) else extension
            # IMG_O1234.AAE is not IMG_1234.AAE: renaming it to the stem would replace that sidecar.
            file_name = name if apple_variant(name) else f"{photo['stem']}{rest}"
            existing = next((item for item in photo["files"] if item["name"].casefold() == file_name.casefold()), None)
            if existing:
                # Sidecars and project files change in place; the previous state goes to the trash.
                previous = self.file_path(owner, photo, existing)
                if previous.exists() and previous != staged:
                    self._to_trash(owner, previous, existing["sha256"])
                photo["files"].remove(existing)
        elif role == "edit":
            number = max((int(item.get("edit", 0)) for item in photo["files"]), default=0) + 1
            file_name = f"{photo['stem']}_edit{number}{extension.lower()}"
        elif role == "copy":
            number = sum(1 for item in photo["files"] if item["role"] == "copy") + 1
            file_name = f"{photo['stem']}_copy{number}{extension.lower()}"
        else:
            file_name = f"{photo['stem']}{extension}"
            if any(item["name"].casefold() == file_name.casefold() for item in photo["files"]):
                role = "edit"
                number = max((int(item.get("edit", 0)) for item in photo["files"]), default=0) + 1
                file_name = f"{photo['stem']}_edit{number}{extension.lower()}"

        folder = self._folder_for(owner, photo, role)
        target = folder / file_name
        if target.exists() and target != staged:
            target = self._free_path(folder, file_name)
            file_name = target.name
        if target != staged:
            self._move(staged, target)
        record = self._record(target, file_name, role, digest, name, source_kind)
        if role == "edit":
            record["edit"] = number
        for key in ("width", "height", "software"):
            if metadata.get(key):
                record[key] = metadata[key]
        photo["files"].append(record)
        if role in READ_ONLY_ROLES:
            _set_read_only(target, True)
        if metadata.get("capture_time") and role in {"original", "edit", "copy"}:
            capture = photo["capture"]
            capture.setdefault("time", metadata["capture_time"])
            for key in ("subsec", "model", "make", "offset"):
                if metadata.get(key) and not capture.get(key):
                    capture[key] = metadata[key]
            self._index_time(owner, photo)
        if role == "original" and photo.get("origin", "other") == "other":
            photo["origin"] = origin_of(metadata)
        self._index_file(owner, photo, record)
        self._touch(owner)
        return {
            "name": name,
            "status": status,
            "small": is_small_export(photo, record),
            "role": role,
            "shoot_id": owner["id"],
            "photo_id": photo["id"],
            "file": file_name,
            "detail": decision.get("reason", "new photo"),
        }

    def _record(self, path: Path, name: str, role: str, digest: str, original_name: str, source_kind: str) -> dict:
        info = path.stat()
        return {
            "name": name,
            "role": role,
            "sha256": digest,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "added_at": utc_now(),
            "source": source_kind,
            "original_name": original_name,
        }

    @staticmethod
    def _free_path(folder: Path, name: str) -> Path:
        candidate = folder / name
        index = 2
        while candidate.exists():
            candidate = folder / f"{Path(name).stem}-{index}{Path(name).suffix}"
            index += 1
        return candidate

    @staticmethod
    def _move(source: Path, target: Path) -> None:
        """Rename without ever replacing an existing file."""
        # Windows rename already rejects collisions. On other platforms it can overwrite.
        if os.name != "nt" and target.exists():
            raise KiraError(HTTPStatus.CONFLICT, f"{target.name} already exists")
        try:
            try:
                os.rename(source, target)
            except FileNotFoundError:
                if target.parent.is_dir():
                    raise
                target.parent.mkdir(parents=True, exist_ok=True)
                os.rename(source, target)
        except FileExistsError as exc:
            raise KiraError(HTTPStatus.CONFLICT, f"{target.name} already exists") from exc
        except OSError as exc:
            if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                raise
            if target.exists():
                raise KiraError(HTTPStatus.CONFLICT, f"{target.name} already exists") from exc
            shutil.move(str(source), str(target))

    def _move_group(self, plan: list[tuple[Path, Path, bool]], label: str) -> None:
        """Undo completed renames if any file in the group cannot move."""

        def move(source: Path, target: Path, read_only: bool) -> None:
            if read_only:
                _set_read_only(source, False)
            try:
                self._move(source, target)
            except (OSError, KiraError):
                if read_only:
                    _set_read_only(source, True)
                raise
            if read_only:
                _set_read_only(target, True)

        done = []
        try:
            for source, target, read_only in plan:
                move(source, target, read_only)
                done.append((source, target, read_only))
        except (OSError, KiraError) as exc:
            for source, target, read_only in reversed(done):
                move(target, source, read_only)
            raise KiraError(HTTPStatus.CONFLICT, f"Could not move {label}: {exc}") from exc

    def _touch(self, shoot: dict) -> None:
        self._invalidate_views(shoot["id"])
        shoot["dirty"] = shoot.get("dirty", 0) + 1

    def _demote(self, shoot: dict, photo: dict, name: str) -> None:
        """Turn a lower-quality original into a hidden copy to make room for a better one."""
        record = self.file_record(photo, name)
        source = self.file_path(shoot, photo, record)
        number = sum(1 for item in photo["files"] if item["role"] == "copy") + 1
        record["role"] = "copy"
        record["name"] = f"{photo['stem']}_copy{number}{Path(name).suffix.lower()}"
        target = self._free_path(shoot["path"] / COPIES_DIR, record["name"])
        record["name"] = target.name
        self._move(source, target)
        if photo.get("final") == name:
            photo["final"] = None

    def _to_trash(self, shoot: dict, path: Path, digest: str) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self._free_path(self.root / TRASH_DIR / stamp / shoot["name"], path.name)
        _set_read_only(path, False)
        relative = path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else path.name
        self._move(path, target)
        self.state.execute(
            "INSERT INTO trash VALUES (?,?,?,?,?,?)",
            (uuid.uuid4().hex[:12], shoot["id"], relative, str(target), digest, utc_now()),
        )
        return target

    # -- Review queue ---------------------------------------------------------------

    def _queue_review(
        self, decision: dict, staged: Path, name: str, digest: str, metadata: dict, shoot: dict, source_kind: str
    ) -> dict:
        review_id = uuid.uuid4().hex[:12]
        target = self.root / UNMATCHED_DIR / f"{review_id}_{name}"
        _set_read_only(staged, False)
        self._move(staged, target)
        payload = {
            "name": name,
            "sha256": digest,
            "source": source_kind,
            "shoot_id": shoot["id"],
            "reason": decision["reason"],
            "capture_time": metadata.get("capture_time", ""),
            "edited": bool(metadata.get("edited")) or source_kind == "ipad",
            "candidates": [
                {"shoot_id": owner["id"], "photo_id": photo["id"]} for owner, photo in decision["candidates"]
            ],
        }
        self.state.execute(
            "INSERT INTO review (id, created_at, kind, path, payload) VALUES (?,?,?,?,?)",
            (review_id, utc_now(), "unmatched", str(target), json.dumps(payload)),
        )
        return {"name": name, "status": "review", "review_id": review_id, "detail": decision["reason"]}

    def review_items(self) -> list[dict]:
        items = []
        for row in self.state.execute("SELECT * FROM review WHERE status='open' ORDER BY created_at"):
            payload = json.loads(row["payload"])
            candidates = []
            for candidate in payload.get("candidates", []):
                shoot = self.shoots.get(candidate["shoot_id"])
                photo = shoot["photos"].get(candidate["photo_id"]) if shoot else None
                if photo:
                    candidates.append(
                        {
                            "shoot_id": shoot["id"],
                            "shoot_name": shoot["name"],
                            "photo_id": photo["id"],
                            "stem": photo["stem"],
                            "cover": self._cover(photo),
                        }
                    )
            items.append({**payload, "id": row["id"], "created_at": row["created_at"], "candidates": candidates})
        return items

    def review_path(self, review_id: str) -> Path:
        rows = self.state.execute("SELECT path FROM review WHERE id=? AND status='open'", (review_id,))
        if not rows:
            raise KiraError(HTTPStatus.NOT_FOUND, "Review item not found")
        return Path(rows[0]["path"])

    def resolve_review(
        self, review_id: str, action: str, shoot_id: str | None = None, photo_id: str | None = None
    ) -> dict:
        """Settle a waiting file: an edit or copy of a photo, a new photo, or discard it."""
        self._require_online()
        with self.lock:
            rows = self.state.execute("SELECT * FROM review WHERE id=? AND status='open'", (review_id,))
            if not rows:
                raise KiraError(HTTPStatus.NOT_FOUND, "Review item not found")
            payload = json.loads(rows[0]["payload"])
            path = Path(rows[0]["path"])
            if not path.is_file():
                self.state.execute("UPDATE review SET status='lost' WHERE id=?", (review_id,))
                raise KiraError(HTTPStatus.NOT_FOUND, "The waiting file is no longer on disk")
            name, digest = payload["name"], payload["sha256"]
            video = path.with_suffix(".MOV") if payload.get("live_sha256") else None
            if video and not video.is_file():
                raise KiraError(HTTPStatus.NOT_FOUND, "The waiting Live Photo video is no longer on disk")
            metadata = read_metadata(path)
            if action in {"edit", "copy"}:
                owner, photo = self.photo(str(shoot_id), str(photo_id))
                decision = self._attach((owner, photo), action, "confirmed in review")
                shoot = owner
            elif action == "new":
                shoot = self.shoot(str(shoot_id or payload["shoot_id"]))
                decision = {"action": "new", "role": "edit" if payload.get("edited") else "original"}
            elif action == "discard":
                shoot = self.shoot(payload["shoot_id"]) if payload["shoot_id"] in self.shoots else None
                if video:
                    self._to_trash(shoot or {"id": "", "name": "review"}, video, payload["live_sha256"])
                self._to_trash(shoot or {"id": "", "name": "review"}, path, digest)
                self.state.execute("UPDATE review SET status='discarded' WHERE id=?", (review_id,))
                return {"status": "discarded"}
            else:
                raise KiraError(HTTPStatus.BAD_REQUEST, "Unknown review action")
            result = self._apply(
                decision, path, name, digest, path.stat().st_size, metadata, shoot, payload["source"], False, False
            )
            if video:
                self.file_live_video(result, video, payload["live_sha256"], read_metadata(video))
                video.unlink(missing_ok=True)
            self.state.execute("UPDATE review SET status='resolved' WHERE id=?", (review_id,))
            self._save(self.shoot(result["shoot_id"]))
            return result

    # -- Importing a folder or card ---------------------------------------------------

    @staticmethod
    def _source_order(path: Path) -> tuple:
        order = {"photo": 0, "video": 1, "project": 2, "sidecar": 3}
        return (
            order[file_kind(path)],
            str(path.parent).casefold(),
            natural_key(path.stem),
            format_group(path.name) != "raw",
        )

    @staticmethod
    def _source_entries(source: Path) -> dict[str, tuple[int, int]]:
        """One directory pass. On Windows DirEntry already carries both size and write time."""
        files = {}
        stack = [str(source)]
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    if entry.is_dir():
                        if not entry.is_symlink() and entry.name.casefold() not in SKIPPED_SOURCE_DIRS:
                            stack.append(entry.path)
                    elif not entry.name.startswith("~") and file_kind(entry.name) != "other" and entry.is_file():
                        info = entry.stat()
                        files[entry.path] = (info.st_size, info.st_mtime_ns)
        return files

    def _source_files(self, source: Path) -> list[Path]:
        return sorted(map(Path, self._source_entries(source)), key=self._source_order)

    def _recognise(
        self,
        source: Path,
        files: dict[str, tuple[int, int]],
        progress: Callable | None = None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, tuple[str, str, str]]:
        """Match a previous scan or import by path, size and time, then look up the digest in this library."""
        receipts = self.state.import_receipts(source)
        scans = self.state.scanned_hashes(source)
        found = {}
        unknown = []
        components = {}
        loose_names = set()
        # Components belong to a particular photo. Two unrelated sidecars can have identical bytes.
        with self.lock:
            for shoot, photo, record in self.all_files():
                if record["role"] in {"sidecar", "project"}:
                    for name in (record["name"], record.get("original_name") or record["name"]):
                        components[name.casefold(), record["sha256"]] = (shoot["id"], photo["id"])
            for shoot in self.shoots.values():
                for record in shoot.get("loose", []):
                    if not record.get("missing"):
                        for name in (record["name"], record.get("original_name") or record["name"]):
                            components[name.casefold(), record["sha256"]] = (shoot["id"], "")
                            loose_names.add((name.casefold(), record["size"]))

        def match(path: str, digest: str) -> bool:
            known = self.by_sha.get(digest)
            if not known:
                known = components.get((os.path.basename(path).casefold(), digest))
            if known:
                found[path] = (known[0], known[1], digest)
                return True
            return False

        for path, (size, mtime) in files.items():
            scan = scans.get(path)
            digest = receipts.get(self.state.receipt_key(path, size, mtime))
            if not digest and scan and scan[:2] == (size, mtime):
                digest = scan[2]
            if digest:
                match(path, digest)
            else:
                unknown.append(path)
        if not unknown:
            return found

        # A matching name and size are only a hint. Read the card once for candidates and
        # compare with the manifest hash, without seeking through the destination disk.
        with self.lock:
            names = {
                (name.casefold(), record["size"])
                for _, _, record in self.all_files()
                for name in (record["name"], record.get("original_name") or record["name"])
            }
        names.update(loose_names)
        candidates = [p for p in unknown if (os.path.basename(p).casefold(), files[p][0]) in names]
        matched = []
        for index, (path, digest, error) in enumerate(
            ordered_parallel(candidates, lambda p: sha256_file(Path(p)), HASH_WORKERS, cancelled), 1
        ):
            if error is None and match(path, digest):
                size, mtime = files[path]
                matched.append((self.state.receipt_key(path, size, mtime), digest, utc_now()))
                if len(matched) >= 256:
                    self.state.executemany("INSERT OR REPLACE INTO receipts VALUES (?,?,?)", matched)
                    matched.clear()
            if progress and index % SAVE_EVERY == 0:
                progress(len(found), len(files), f"Checking existing files ({index}/{len(candidates)})")
        if matched:
            self.state.executemany("INSERT OR REPLACE INTO receipts VALUES (?,?,?)", matched)
        return found

    def import_folder(
        self,
        source: Path,
        shoot_id: str,
        *,
        source_kind: str = "folder",
        progress: Callable | None = None,
        cancelled: threading.Event | None = None,
    ) -> dict:
        """Copy everything new from a card or folder into a shoot. The source is never changed.

        Files the library already holds are recognised first without copying them (see
        ``_recognise``). The rest are copied a couple of files ahead of filing, so the card keeps
        reading while Kira hashes and files the previous one.
        """
        root = self._require_online()
        source = source.resolve()
        if not source.is_dir():
            raise KiraError(HTTPStatus.NOT_FOUND, "Import folder not found")
        if source == root or source.is_relative_to(root) or root.is_relative_to(source):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a folder outside the Kira library")
        self.shoot(shoot_id)
        files = self._source_entries(source)
        if progress:
            progress(0, len(files), "Looking for files the library already has")
        known = self._recognise(source, files, progress, cancelled)
        report = {
            "total": len(files),
            "counts": {"duplicate": len(known)} if known else {},
            "failed": [],
            "review": 0,
            "shoot_id": shoot_id,
            "recognised": len(known),
        }
        todo = sorted((Path(path) for path in files if path not in known), key=self._source_order)
        if not todo:
            if progress:
                progress(len(files), len(files), "All files already in library")
            return report
        batch = {}
        if any(file_kind(path) != "photo" for path in todo):
            for path, found in known.items():
                folder, name = os.path.split(path)
                if file_kind(name) in {"photo", "video"}:
                    batch[folder, stem_key(name)] = found[:2]
        touched: set[str] = {shoot_id}
        receipts = []

        def checkpoint() -> None:
            self._flush(touched)
            if receipts:
                self.state.executemany("INSERT OR REPLACE INTO receipts VALUES (?,?,?)", receipts)
                receipts.clear()

        for index, (path, staged, error) in enumerate(
            ordered_parallel(
                todo,
                lambda path: self._stage(path, path.name),
                STAGE_WORKERS,
                cancelled,
                discard=lambda staged: staged[0].unlink(missing_ok=True),
            ),
            start=1,
        ):
            try:
                if error is not None:
                    raise error
                rejected = any(part.casefold() in REJECT_SOURCE_DIRS for part in path.relative_to(source).parts[:-1])
                result = self.ingest_file(
                    path, shoot_id, source_kind=source_kind, rejected=rejected, batch=batch, prestaged=staged
                )
                if result.get("file"):
                    size, mtime = files[str(path)]
                    receipts.append((self.state.receipt_key(path, size, mtime), staged[1], utc_now()))
                if result.get("shoot_id"):
                    touched.add(result["shoot_id"])
                status = result["status"]
                report["counts"][status] = report["counts"].get(status, 0) + 1
                if status == "review":
                    report["review"] += 1
            except (KiraError, OSError) as exc:
                report["failed"].append({"name": path.name, "error": getattr(exc, "message", str(exc))})
            if progress:
                progress(len(known) + index, len(files), path.name)
            if index % SAVE_EVERY == 0:
                checkpoint()
        checkpoint()
        return report

    def _flush(self, shoot_ids: set[str]) -> None:
        with self.lock:
            for shoot_id in shoot_ids:
                shoot = self.shoots.get(shoot_id)
                if shoot and shoot.get("dirty"):
                    self._save(shoot)

    def flush(self) -> None:
        self._flush(set(self.shoots))

    def check_source(self, source: Path) -> dict:
        """Is everything on a card or folder already safely in the library?"""
        source = source.resolve()
        if not source.is_dir():
            raise KiraError(HTTPStatus.NOT_FOUND, "Folder not found")
        self._require_online()
        files = self._source_entries(source)
        known = self._recognise(source, files)
        missing = [os.path.basename(path) for path in files if path not in known]
        return {
            "total": len(files),
            "imported": len(known),
            "not_imported": missing[:50],
            "sha256": [match[2] for match in known.values()],
        }

    def source_summary(self, source: Path) -> dict:
        """What a card or folder holds, and when the new part was taken, without opening any file."""
        source = resolve_directory(str(source))
        receipts = self.state.import_receipts(source)
        total, new = 0, []
        try:
            for path, (size, mtime) in self._source_entries(source).items():
                if file_kind(path) in {"photo", "video"}:
                    total += 1
                    if receipts.get(self.state.receipt_key(path, size, mtime)) not in self.by_sha:
                        new.append(mtime)
        except OSError as exc:
            raise KiraError(HTTPStatus.CONFLICT, f"Could not read {source}: {exc.strerror or exc}") from exc
        # Cameras write a file as they take it, so its date stands in for the capture time here.
        days = [str(datetime.fromtimestamp(mtime / 1e9).date()) for mtime in new if mtime > 0]
        return {"total": total, "new": len(new), "first": min(days, default=None), "last": max(days, default=None)}

    # -- Rescanning a shoot folder ----------------------------------------------------

    def _shoot_files(self, shoot: dict) -> tuple[dict[Path, tuple[dict | None, dict]], dict[Path, os.stat_result]]:
        """The files a shoot's manifest lists, and the files that are in its folders."""
        tracked: dict[Path, tuple[dict | None, dict]] = {}
        for photo in shoot["photos"].values():
            for record in photo["files"]:
                tracked[self.file_path(shoot, photo, record)] = (photo, record)
        for record in shoot.get("loose", []):
            tracked[shoot["path"] / record["name"]] = (None, record)

        # Windows directory listings include file size and write time. Snapshot each
        # folder once, before an overwritten original can be renamed into a new edit.
        listed = {}
        for folder in (shoot["path"], shoot["path"] / REJECTS_DIR, shoot["path"] / COPIES_DIR):
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.is_file():
                            listed[Path(entry.path)] = entry.stat()
            except FileNotFoundError:
                if folder == shoot["path"] or folder.exists():
                    raise
        return tracked, listed

    @staticmethod
    def _untracked(tracked: dict, listed: dict) -> list[Path]:
        return [
            path
            for path in listed
            if path not in tracked
            and path.parent.name != COPIES_DIR
            and path.name != MANIFEST_NAME
            and not path.name.startswith((".", "~"))
            and path.suffix.casefold() not in TEMPORARY_SUFFIXES
            and file_kind(path) != "other"
        ]

    def folder_changes(self) -> list[dict]:
        """Shoots whose folder no longer matches the manifest, from listings alone. ``rescan`` files the changes."""
        self._require_online()
        found = []
        for shoot in list(self.shoots.values()):
            change = {"shoot_id": shoot["id"], "name": shoot["name"], "added": 0, "changed": 0, "missing": []}
            with self.lock:
                if shoot["id"] not in self.shoots:
                    continue
                try:
                    tracked, listed = self._shoot_files(shoot)
                except OSError:
                    self._require_online()  # an unplugged drive is not a deleted folder
                    found.append({**change, "gone": True})
                    continue
                change["added"] = len(self._untracked(tracked, listed))
                for path, (_, record) in tracked.items():
                    info = listed.get(path)
                    if record.get("missing"):
                        change["added"] += bool(info and info.st_size == record["size"])  # it came back
                    elif info is None:
                        change["missing"].append(record["sha256"])
                    elif (info.st_size, info.st_mtime_ns) != (record["size"], record["mtime_ns"]):
                        change["changed"] += 1
            if change["added"] or change["changed"] or change["missing"]:
                found.append({**change, "gone": False})
        return found

    def rescan(self, shoot_id: str) -> dict:
        """Notice files saved into the shoot folder by an editor, and files that changed or vanished."""
        self._require_online()
        report = {"added": [], "changed": [], "missing": [], "waiting": [], "regrouped": []}
        with self.lock:
            shoot = self.shoot(shoot_id)
            report["regrouped"] = self._regroup_legacy(shoot)
            tracked, listed = self._shoot_files(shoot)
            for path, (photo, record) in tracked.items():
                info = listed.get(path)
                if info is None:
                    if not record.get("missing"):
                        record["missing"] = True
                        if photo and self.by_sha.get(record["sha256"]) == (shoot_id, photo["id"], record["name"]):
                            self.by_sha.pop(record["sha256"])
                        report["missing"].append(record["name"])
                        self._touch(shoot)
                    continue
                if record.get("missing"):
                    if sha256_file(path) == record["sha256"]:
                        record.pop("missing")
                        record["size"], record["mtime_ns"] = info.st_size, info.st_mtime_ns
                        if photo:
                            self._index_file(shoot, photo, record)
                        self._touch(shoot)
                    continue
                if info.st_size == record["size"] and info.st_mtime_ns == record["mtime_ns"]:
                    continue
                if time.time() - info.st_mtime < SETTLE_SECONDS:
                    report["waiting"].append(record["name"])
                    continue
                digest = sha256_file(path)
                if digest != record["sha256"] and photo and record["role"] in {"original", "edit"}:
                    self._overwritten(shoot, photo, record, path, digest)
                    report["changed"].append(record["name"])
                else:
                    if digest != record["sha256"]:
                        report["changed"].append(record["name"])
                    record.update(sha256=digest, size=info.st_size, mtime_ns=info.st_mtime_ns)
                self._touch(shoot)

            untracked = self._untracked(tracked, listed)
            order = {"photo": 0, "video": 1, "project": 2, "sidecar": 3}
            untracked.sort(key=lambda path: (order[file_kind(path)], natural_key(path.name)))
        for path in untracked:
            try:
                if time.time() - path.stat().st_mtime < SETTLE_SECONDS:
                    report["waiting"].append(path.name)
                    continue
                rejected = path.parent.name == REJECTS_DIR
                result = self.ingest_file(path, shoot_id, source_kind="desktop", in_place=True, rejected=rejected)
                report["added"].append(result)
            except (KiraError, OSError) as exc:
                report["waiting"].append(f"{path.name}: {getattr(exc, 'message', exc)}")
        self._flush(set(self.shoots))
        return report

    def _regroup_legacy(self, shoot: dict) -> list[str]:
        """Bring photos filed by older Kira versions in line with today's rules."""
        regrouped = []
        for photo in list(shoot["photos"].values()):
            if not photo["files"] and not photo.get("final") and not photo.get("tags"):
                # Older versions trashed a photo's last file but kept its entry, which then blocked the name.
                del shoot["photos"][photo["id"]]
                regrouped.append(photo["stem"])
        regrouped += self._regroup_apple_exports(shoot)
        for photo in list(shoot["photos"].values()):
            media = [record for record in photo["files"] if record["role"] in MEDIA_ROLES]
            if photo.get("kind", "photo") != "photo" or not media or any(r["role"] == "original" for r in media):
                continue
            # Edits that arrived with capture metadata, apart from an original that had none.
            keys = self._stem_keys(photo) - {stem_key(photo["stem"] + ".x")}
            captured = photo["capture"].get("time")
            owners = [
                other
                for other in shoot["photos"].values()
                if other is not photo
                and other.get("kind", "photo") == "photo"
                and any(record["role"] == "original" for record in other["files"])
                and stem_key(other["stem"] + ".x") in keys
                and (not captured or other["capture"].get("time", captured) == captured)
            ]
            if len(owners) == 1:
                self._fold_photo(shoot, photo, owners[0])
                regrouped.append(photo["stem"])
        captures: dict[tuple, list[dict]] = {}
        for photo in shoot["photos"].values():
            capture = photo["capture"]
            if photo.get("kind", "photo") == "photo" and capture.get("time"):
                key = (capture["time"], capture.get("subsec"), capture.get("model"), _camera_stem(photo["stem"]))
                captures.setdefault(key, []).append(photo)
        for pair in captures.values():
            # A RAW and its JPEG that older versions filed as two photos.
            formats = [{format_group(r["name"]) for r in photo["files"] if r["role"] == "original"} for photo in pair]
            if len(pair) != 2 or not all(formats) or formats[0] & formats[1] or "raw" not in formats[0] | formats[1]:
                continue
            source, target = sorted(
                pair, key=lambda photo: (photo["stem"] == _camera_stem(photo["stem"]), -len(photo["stem"]))
            )
            self._fold_photo(shoot, source, target, originals=True)
            regrouped.append(source["stem"])
        taken = self._shoot_stems(shoot)
        for photo in list(shoot["photos"].values()):
            # Leftover entries pushed re-imports to names like DSC02968-2-2; the camera name is free again.
            old = photo["stem"]
            wanted = _camera_stem(old)
            if wanted == old or wanted.casefold() in taken:
                continue
            if any(
                _camera_stem(Path(record.get("original_name", "")).stem).casefold() == wanted.casefold()
                for record in photo["files"]
                if record["role"] in MEDIA_ROLES
            ) and self._rename_stem(shoot, photo, wanted):
                taken.discard(old.casefold())
                taken.add(wanted.casefold())
                regrouped.append(old)
        if regrouped:
            self._touch(shoot)
        return regrouped

    def _rename_stem(self, shoot: dict, photo: dict, stem: str) -> bool:
        """Rename a photo and its files to a new stem in place; False if a target name is in use."""
        old = photo["stem"]
        plan, renamed = [], []
        for record in photo["files"]:
            name = self._renamed_for_stem(record["name"], old, stem)
            if name == record["name"]:
                continue
            renamed.append((record, name))
            if not record.get("missing"):
                path = self.file_path(shoot, photo, record)
                if path.with_name(name).exists():
                    return False
                plan.append((path, path.with_name(name), record["role"] in READ_ONLY_ROLES))
        self._move_group(plan, old)
        for record, name in renamed:
            old_name = record["name"]
            record["name"] = name
            known = self.by_sha.get(record["sha256"])
            if known and known[1] == photo["id"]:
                self.by_sha[record["sha256"]] = (shoot["id"], photo["id"], name)
            self.state.execute(
                "UPDATE outbox SET file_name=? WHERE photo_id=? AND file_name=?", (name, photo["id"], old_name)
            )
        if photo.get("final"):
            photo["final"] = self._renamed_for_stem(photo["final"], old, stem)
        photo["stem"] = stem
        self._touch(shoot)
        return True

    def _regroup_apple_exports(self, shoot: dict) -> list[str]:
        """Fold iPhone edits and adjustment files that older imports filed on their own into their photo."""
        owners: dict[str, list[dict]] = {}
        for photo in shoot["photos"].values():
            if photo.get("kind", "photo") == "photo" and not apple_variant(photo["stem"]):
                owners.setdefault(stem_key(photo["stem"] + ".x"), []).append(photo)
        regrouped = []
        for photo in list(shoot["photos"].values()):
            found = owners.get(stem_key(photo["stem"] + ".x"), [])
            if apple_variant(photo["stem"]) == "E" and photo.get("kind", "photo") == "photo" and len(found) == 1:
                self._fold_photo(shoot, photo, found[0])
                regrouped.append(photo["stem"])
        for record in list(shoot.get("loose", [])):
            source = shoot["path"] / record["name"]
            if not (apple_variant(record["name"]) and file_kind(record["name"]) == "sidecar" and source.exists()):
                continue
            key = stem_key(record["name"])
            found = [(shoot, photo) for photo in owners.get(key, [])]
            if not found:
                # Exported in a later batch than its photo, which another shoot holds.
                found = [
                    (other, photo)
                    for other in self.shoots.values()
                    for photo in other["photos"].values()
                    if photo.get("kind", "photo") == "photo"
                    and not apple_variant(photo["stem"])
                    and stem_key(photo["stem"] + ".x") == key
                ]
            if len(found) != 1:
                continue
            owner, photo = found[0]
            target = self._folder_for(owner, photo, "sidecar") / record["name"]
            if target != source:
                target = self._free_path(target.parent, record["name"])
                self._move(source, target)
            shoot["loose"].remove(record)
            record.update(name=target.name, role="sidecar")
            photo["files"].append(record)
            if owner is not shoot:
                self._touch(owner)
            regrouped.append(record["name"])
        if regrouped:
            self._touch(shoot)
        return regrouped

    def _fold_photo(self, shoot: dict, source: dict, target: dict, *, originals: bool = False) -> None:
        """Turn every file of ``source`` into a version of ``target``, then drop ``source``.

        ``originals`` keeps the originals as originals: the other half of a RAW + JPEG pair.
        """
        edit = max((int(record.get("edit", 0)) for record in target["files"]), default=0)
        copies = sum(1 for record in target["files"] if record["role"] == "copy")
        has_live = any(record["role"] == "live" for record in target["files"])
        plan, renamed = [], []
        for record in source["files"]:
            role, number, extension = record["role"], None, Path(record["name"]).suffix.lower()
            if originals and role not in {"edit", "copy"}:
                name = self._renamed_for_stem(record["name"], source["stem"], target["stem"])
            elif role in {"original", "edit"} or (role == "live" and has_live):
                edit += 1
                role, number, name = "edit", edit, f"{target['stem']}_edit{edit}{extension}"
            elif role == "copy":
                copies += 1
                name = f"{target['stem']}_copy{copies}{extension}"
            else:
                # Live videos, sidecars and project files keep their exact names.
                name = record["name"]
            current = self.file_path(shoot, source, record)
            destination = self._folder_for(shoot, target, role) / name
            if not record.get("missing") and destination != current:
                destination = self._free_path(destination.parent, name)
                name = destination.name
                plan.append((current, destination, role in READ_ONLY_ROLES))
            renamed.append((record, name, role, number))
        self._move_group(plan, source["stem"])
        final = None
        for record, name, role, number in renamed:
            old_name = record["name"]
            if source.get("final") == old_name:
                final = name
            record.update(name=name, role=role)
            if number:
                record["edit"] = number
            else:
                record.pop("edit", None)
            known = self.by_sha.get(record["sha256"])
            if known and known[1] == source["id"]:
                self.by_sha[record["sha256"]] = (shoot["id"], target["id"], name)
            target["files"].append(record)
            self.state.execute(
                "UPDATE outbox SET photo_id=?, file_name=? WHERE photo_id=? AND file_name=?",
                (target["id"], name, source["id"], old_name),
            )
        if final and not target.get("final"):
            target["final"] = final
        target["tags"] = list(dict.fromkeys([*target.get("tags", []), *source.get("tags", [])]))
        captured = source["capture"].get("time")
        if captured:
            self.by_time.get(captured, set()).discard((shoot["id"], source["id"]))
        del shoot["photos"][source["id"]]
        if captured and not target["capture"].get("time"):
            target["capture"] = dict(source["capture"])
            self._index_time(shoot, target)

    def _overwritten(self, shoot: dict, photo: dict, record: dict, path: Path, digest: str) -> None:
        """An editor saved over a tracked file: keep the new bytes as a new edit."""
        number = max((int(item.get("edit", 0)) for item in photo["files"]), default=0) + 1
        name = f"{photo['stem']}_edit{number}{path.suffix.lower()}"
        target = self._free_path(path.parent, name)
        _set_read_only(path, False)
        self._move(path, target)
        edit = self._record(target, target.name, "edit", digest, record["name"], "desktop")
        edit["edit"] = number
        photo["files"].append(edit)
        _set_read_only(target, True)
        self._index_file(shoot, photo, edit)
        if self.by_sha.get(record["sha256"], ("", "", ""))[2] == record["name"]:
            self.by_sha.pop(record["sha256"], None)
        record["missing"] = True

    def restore_file(
        self, shoot_id: str, photo_id: str, name: str, source: Path, *, digest: str | None = None, save: bool = True
    ) -> None:
        """Put back a tracked file that went missing, from a verified copy of its bytes.

        Pass ``digest`` when the caller already hashed ``source`` while writing it; ``save=False``
        leaves the manifest write to the caller's next ``flush()``.
        """
        self._require_online()
        with self.lock:
            shoot, photo = self.photo(shoot_id, photo_id)
            record = self.file_record(photo, name)
            actual = digest if digest is not None else sha256_file(source)
            if actual != record["sha256"]:
                raise KiraError(HTTPStatus.CONFLICT, "The restored copy does not match the original file")
            target = self.file_path(shoot, photo, record)
            if target.exists():
                raise KiraError(HTTPStatus.CONFLICT, f"{name} already exists")
            self._move(source, target)
            info = target.stat()
            record.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
            record.pop("missing", None)
            if record["role"] in READ_ONLY_ROLES:
                _set_read_only(target, True)
            self._index_file(shoot, photo, record)
            if save:
                self._save(shoot)
            else:
                self._touch(shoot)

    # -- Culling, Finals, tags and deletion ---------------------------------------------

    def set_rejected(self, shoot_id: str, photo_ids: list[str], rejected: bool) -> dict:
        self._require_online()
        with self.lock:
            shoot = self.shoot(shoot_id)
            moved = 0
            for photo_id in photo_ids:
                photo = shoot["photos"].get(str(photo_id))
                if photo is None or bool(photo.get("rejected")) == bool(rejected):
                    continue
                plan = []
                for record in photo["files"]:
                    if record["role"] == "copy" or record.get("missing"):
                        continue
                    source = self.file_path(shoot, photo, record)
                    folder = shoot["path"] / REJECTS_DIR if rejected else shoot["path"]
                    if (folder / record["name"]).exists():
                        raise KiraError(HTTPStatus.CONFLICT, f"{record['name']} already exists in the destination")
                    # Renames within a shoot preserve file permissions.
                    plan.append((source, folder / record["name"], False))
                self._move_group(plan, photo["stem"])
                photo["rejected"] = bool(rejected)
                self._touch(shoot)
                moved += 1
            if shoot.get("dirty"):
                self._save(shoot)
            return {"moved": moved}

    def set_final(self, shoot_id: str, photo_id: str, name: str | None) -> dict:
        self._require_online()
        with self.lock:
            shoot, photo = self.photo(shoot_id, photo_id)
            if name is not None:
                record = self.file_record(photo, name)
                if record["role"] not in {"original", "edit"} or format_group(name) == "video":
                    raise KiraError(HTTPStatus.BAD_REQUEST, "Only an original or an edit can be the Final")
            if photo.get("final") != name or shoot.get("dirty"):
                photo["final"] = name
                self._save(shoot)
            return self.photo_view(photo)

    def set_quick_edit(self, shoot_id: str, photo_id: str, adjustments: object) -> dict:
        """Save or clear non-destructive quick-edit parameters on a still photo."""
        self._require_online()
        normalized = quick_edit.normalize_quick_edit(adjustments)
        with self.lock:
            shoot, photo = self.photo(shoot_id, photo_id)
            if photo.get("kind", "photo") == "video":
                raise KiraError(HTTPStatus.BAD_REQUEST, "Quick edit is only available for photos")
            current = photo.get("quick_edit")
            if current != normalized or shoot.get("dirty"):
                if normalized is None:
                    photo.pop("quick_edit", None)
                else:
                    photo["quick_edit"] = normalized
                self._save(shoot)
            return self.photo_view(photo)

    def save_quick_edit(
        self, shoot_id: str, photo_id: str, adjustments: object, source_name: str | None = None
    ) -> dict:
        """Render the quick-edit adjustments into a new read-only ``_editN.jpg`` version."""
        self._require_online()
        normalized = quick_edit.normalize_quick_edit(adjustments)
        if normalized is None:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Make an adjustment before saving as an edit")
        with self.lock:
            shoot, photo = self.photo(shoot_id, photo_id)
            if photo.get("kind", "photo") == "video":
                raise KiraError(HTTPStatus.BAD_REQUEST, "Quick edit is only available for photos")
            chosen = source_name or self._cover(photo)
            if not chosen:
                raise KiraError(HTTPStatus.NOT_FOUND, "No image file available to edit")
            record = self.file_record(photo, chosen)
            if format_group(record["name"]) == "video":
                raise KiraError(HTTPStatus.BAD_REQUEST, "Quick edit is only available for photos")
            source_path = self.file_path(shoot, photo, record)
            if not source_path.is_file():
                raise KiraError(HTTPStatus.SERVICE_UNAVAILABLE, "The source file is not available on disk")
            is_raw = format_group(record["name"]) == "raw"
            capture = dict(photo.get("capture", {}))
            stem = photo["stem"]

        jpeg_bytes = quick_edit.render_quick_edit_jpeg(
            source_path, normalized, is_raw=is_raw, raw_preview_fn=self._raw_preview, capture=capture
        )
        digest = hashlib.sha256(jpeg_bytes).hexdigest()
        staged = self.staging_path(f"{stem}.jpg")
        placed = False
        try:
            with staged.open("xb") as output:
                output.write(jpeg_bytes)
                output.flush()
                os.fsync(output.fileno())
            metadata = read_metadata(staged)
            metadata["kind"] = "photo"
            with self.lock:
                shoot, photo = self.photo(shoot_id, photo_id)
                known = self.by_sha.get(digest)
                if known:
                    known_shoot, known_photo = self.photo(known[0], known[1])
                    photo.pop("quick_edit", None)
                    self._save(shoot)
                    return {
                        "status": "duplicate",
                        "shoot_id": known_shoot["id"],
                        "photo_id": known_photo["id"],
                        "file": known[2],
                        "photo": self.photo_view(photo),
                    }
                decision = self._attach((shoot, photo), "edit", "quick edit in Kira")
                result = self._apply(
                    decision,
                    staged,
                    f"{photo['stem']}_quick.jpg",
                    digest,
                    len(jpeg_bytes),
                    metadata,
                    shoot,
                    "kira",
                    bool(photo.get("rejected")),
                    False,
                )
                placed = True
                photo.pop("quick_edit", None)
                self._save(shoot)
                return {**result, "photo": self.photo_view(photo)}
        finally:
            if not placed:
                staged.unlink(missing_ok=True)

    def update_tags(self, shoot_id: str, photo_ids: list[str], add: list[str], remove: list[str]) -> dict:
        self._require_online()
        adds = [re.sub(r"\s+", " ", str(tag).strip())[:40] for tag in add if str(tag).strip()]
        removes = {str(tag).strip().casefold() for tag in remove}
        with self.lock:
            shoot = self.shoot(shoot_id)
            for photo_id in photo_ids:
                photo = shoot["photos"].get(str(photo_id))
                if photo is None:
                    continue
                tags = [tag for tag in photo.get("tags", []) if tag.casefold() not in removes]
                for tag in adds:
                    if tag.casefold() not in {existing.casefold() for existing in tags}:
                        tags.append(tag)
                if photo.get("tags", []) != tags[:32]:
                    photo["tags"] = tags[:32]
                    self._touch(shoot)
            if shoot.get("dirty"):
                self._save(shoot)
            return {"updated": len(photo_ids)}

    def delete_file(self, shoot_id: str, photo_id: str, name: str | None = None) -> dict:
        """Move one version, or a whole photo, to the library trash. Nothing is erased."""
        self._require_online()
        with self.lock:
            shoot, photo = self.photo(shoot_id, photo_id)
            records = [self.file_record(photo, name)] if name else list(photo["files"])
            for record in records:
                path = self.file_path(shoot, photo, record)
                if path.exists():
                    self._to_trash(shoot, path, record["sha256"])
                if self.by_sha.get(record["sha256"], ("", "", ""))[2] == record["name"]:
                    self.by_sha.pop(record["sha256"], None)
                photo["files"].remove(record)
                if photo.get("final") == record["name"]:
                    photo["final"] = None
            if not any(record["role"] in MEDIA_ROLES for record in photo["files"]):
                for record in list(photo["files"]):
                    path = self.file_path(shoot, photo, record)
                    if path.exists():
                        self._to_trash(shoot, path, record["sha256"])
                captured = photo["capture"].get("time")
                if captured:
                    self.by_time.get(captured, set()).discard((shoot["id"], photo["id"]))
                del shoot["photos"][photo["id"]]
            self._save(shoot)
            return {"trashed": len(records)}

    def delete_shoot(self, shoot_id: str) -> dict:
        """Move a whole shoot folder into the library trash. Nothing is erased until Empty trash."""
        root = self._require_online()
        with self.lock:
            shoot = self.shoot(shoot_id)
            folder = shoot["path"]
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = self._free_path(root / TRASH_DIR / stamp, f"{shoot['year']} {shoot['name']}")
            files = []

            def fail_listing(error: OSError) -> None:
                raise error

            if folder.is_dir():
                # Compute the two directory prefixes once per folder, not per file.
                for parent, _, names in os.walk(folder, onerror=fail_listing):
                    directory = Path(parent)
                    original = directory.relative_to(root).as_posix()
                    destination = str(target / directory.relative_to(folder))
                    files.extend((f"{original}/{name}", os.path.join(destination, name)) for name in names)
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    folder.rename(target)
                except OSError as exc:
                    raise KiraError(
                        HTTPStatus.CONFLICT, f"Could not move the shoot folder (is a file open in another app?): {exc}"
                    ) from exc
            digests = {
                self.relative_path(shoot, photo, record): record["sha256"]
                for photo in shoot["photos"].values()
                for record in photo["files"]
            }
            now = utc_now()
            rows = []
            for relative, destination in files:
                rows.append((uuid.uuid4().hex[:12], shoot_id, relative, destination, digests.get(relative, ""), now))
            self.state.executemany("INSERT INTO trash VALUES (?,?,?,?,?,?)", rows)
            self.state.execute("DELETE FROM outbox WHERE shoot_id=? AND state='waiting'", (shoot_id,))
            for digest, (owner, _, _) in list(self.by_sha.items()):
                if owner == shoot_id:
                    del self.by_sha[digest]
            for keys in self.by_time.values():
                keys.difference_update({key for key in keys if key[0] == shoot_id})
            del self.shoots[shoot_id]
            self._invalidate_views(shoot_id)
            for other in self.shoots.values():  # another shoot may hold a file the deleted one indexed first
                for photo in other["photos"].values():
                    for record in photo["files"]:
                        self._index_file(other, photo, record)
            (self.cache_root / f"{shoot_id}.json").unlink(missing_ok=True)
            try:
                folder.parent.rmdir()  # the year folder, only if it is now empty
            except OSError:
                pass
            return {"trashed": len(files), "trash_folder": str(target)}

    def trash_items(self) -> list[dict]:
        rows = self.state.execute(
            "SELECT trash.*, trash_reasons.reason FROM trash LEFT JOIN trash_reasons ON trash_reasons.trash_id = trash.id"
            " ORDER BY deleted_at DESC"
        )
        return [dict(row) for row in rows]

    def empty_trash(self) -> dict:
        """Permanently erase everything in the library trash. Only ever called on an explicit click."""
        root = self._require_online()
        rows = self.trash_items()
        trash = root / TRASH_DIR
        removed = 0
        for path in sorted(trash.rglob("*"), key=lambda item: len(item.parts), reverse=True):
            if path.is_file():
                _set_read_only(path, False)
                path.unlink()
                removed += 1
            else:
                try:
                    path.rmdir()
                except OSError:
                    pass
        self.state.execute("DELETE FROM trash")
        self.state.execute("DELETE FROM trash_reasons")
        with self.lock:
            # Reimports and identical retained copies still need the same previews.
            if self.root == root:
                discarded = {row["sha256"] for row in rows if row["sha256"]}
                discarded.difference_update(
                    record["sha256"]
                    for shoot in self.shoots.values()
                    for photo in shoot["photos"].values()
                    for record in photo["files"]
                )
                discarded.difference_update(
                    json.loads(row["payload"]).get("sha256")
                    for row in self.state.execute("SELECT payload FROM review WHERE status='open'")
                )
                self.preview_cache.discard_photos(discarded)
        return {"removed": removed, "items": rows}

    # -- Previews -------------------------------------------------------------------

    def preview_enabled(self, bucket: str) -> bool:
        """Whether new previews of this kind are saved. Saved ones are shown either way."""
        return self.state.get(f"preview_enabled:{bucket}") != "0"

    @staticmethod
    def _preview_key(digest: str, size: int, adjustments: dict | None = None) -> str:
        edited = quick_edit.quick_edit_hash(adjustments)
        return f"{digest}-{size}{f'-qe-{edited}' if edited else ''}"

    def _tile(self, photo: dict) -> tuple[str, str, str] | None:
        """The one tile the grid shows for a photo: its file, quick-edit hash and cache key."""
        name = self._cover(photo)
        if name is None:
            return None
        adjustments = photo.get("quick_edit") if photo.get("kind", "photo") != "video" else None
        key = self._preview_key(self.file_record(photo, name)["sha256"], GRID_SIZE, adjustments)
        return name, quick_edit.quick_edit_hash(adjustments), key

    def preview(
        self, shoot_id: str, photo_id: str, name: str, requested_size: int, *, qe: str = "", prefetch: bool = False
    ) -> bytes:
        """A JPEG preview. The grid saves one tile per photo; ``prefetch`` leaves a large view unsaved."""
        shoot, photo = self.photo(shoot_id, photo_id)
        record = self.file_record(photo, name)
        adjustments = photo.get("quick_edit") if qe and photo.get("kind", "photo") != "video" else None
        if qe not in {"1", quick_edit.quick_edit_hash(adjustments)}:
            adjustments = None
        if requested_size > 640:
            keep = not prefetch
        else:
            tile = self._tile(photo)
            keep = tile is not None and tile[2] == self._preview_key(record["sha256"], GRID_SIZE, adjustments)
        return self._preview_of(
            self.file_path(shoot, photo, record),
            record["sha256"],
            requested_size,
            group=shoot_id,
            adjustments=adjustments,
            keep=keep,
            original=record["role"] == "original",
        )

    def missing_tiles(self) -> list[tuple[str, str, str, str]]:
        """Photos whose grid tile is not made yet: what ``preview`` needs to make it.

        The shoot that changed last comes first, then the newest one.
        """
        made = self.preview_cache.keys("grid")
        missing = []
        shoots = self.overview()["shoots"]
        shoots.sort(key=lambda summary: self._changed_at.get(summary["id"], 0), reverse=True)
        for summary in shoots:
            with self.lock:
                shoot = self.shoots.get(summary["id"], {"photos": {}})
                for photo in sorted(shoot["photos"].values(), key=self._photo_order):
                    tile = self._tile(photo)
                    if tile and tile[2] not in made:
                        missing.append((shoot["id"], photo["id"], tile[0], tile[1]))
        return missing

    def review_preview(self, review_id: str, requested_size: int) -> bytes:
        path = self.review_path(review_id)
        rows = self.state.execute("SELECT payload FROM review WHERE id=?", (review_id,))
        payload = json.loads(rows[0]["payload"])
        return self._preview_of(
            path, payload["sha256"], requested_size, group=payload["shoot_id"], original=not payload.get("edited")
        )

    def _preview_of(
        self,
        source: Path,
        digest: str,
        requested_size: int,
        *,
        group: str = "",
        adjustments: dict | None = None,
        keep: bool = True,
        original: bool = True,
    ) -> bytes:
        """A saved preview, else a new one, which is saved when ``keep`` is set.

        The large view of an ``original`` is the camera's own preview when it has one: already in the
        file, it needs neither decoding nor a second copy.
        """
        size, bucket = (LARGE_SIZE, "large") if requested_size > 640 else (GRID_SIZE, "grid")
        key = self._preview_key(digest, size, adjustments)
        root = self.root
        cached = self.preview_cache.get(bucket, key)
        if cached is not None:
            return cached
        try:
            available = source.is_file()
            if available and original and size == LARGE_SIZE and not adjustments:
                stored = self._camera_preview(source)
                if stored is not None:
                    return stored
            with self.thumbnail_slots:
                cached = self.preview_cache.get(bucket, key)
                if cached is not None:
                    return cached
                if available:
                    # A tight crop of a tile stays sharp only when it is cut from the large view.
                    image = self._render(source, LARGE_SIZE if adjustments else size, stored=size == GRID_SIZE)
                else:
                    image = self._saved_base(digest, size)
                if adjustments:
                    image = quick_edit.apply_quick_edit(image, adjustments)
                image.thumbnail((size, size), Image.Resampling.LANCZOS)
                output = BytesIO()
                image.save(output, format="JPEG", quality=72, optimize=True)
                data = output.getvalue()
                if keep:
                    self._save_preview(root, bucket, key, data, group)
                return data
        except KiraError:
            raise
        except Exception as exc:  # undecodable formats have no preview
            raise KiraError(HTTPStatus.NOT_FOUND, f"No preview for {source.name}") from exc

    def _render(self, source: Path, size: int, *, stored: bool) -> Image.Image:
        """The upright picture, at most ``size`` a side. ``stored`` accepts the camera's small preview of it."""
        suffix = source.suffix.casefold()
        if suffix in VIDEO_EXTENSIONS:
            opened = self._video_frame(source)
            if opened is None:
                raise KiraError(HTTPStatus.NOT_FOUND, "This video has no frame to show")
        elif suffix in RAW_EXTENSIONS:
            preview = self._camera_preview(source) if stored else None
            opened = Image.open(BytesIO(preview)) if preview else self._raw_preview(source)
            if opened is None:
                raise KiraError(HTTPStatus.NOT_FOUND, "This RAW file has no embedded preview")
        else:
            opened = Image.open(source)
        with opened:
            if stored and suffix not in RAW_EXTENSIONS:
                self._seek_camera_preview(opened, size)
            opened.draft("RGB", (size * 2, size * 2))
            image = ImageOps.exif_transpose(opened)
            image.thumbnail((size, size), Image.Resampling.LANCZOS)
            return image if image.mode == "RGB" else image.convert("RGB")

    def _saved_base(self, digest: str, size: int) -> Image.Image:
        """What an earlier view of a file that is gone left behind."""
        for bucket, base in (("large", LARGE_SIZE), ("grid", GRID_SIZE)):
            data = self.preview_cache.get(bucket, self._preview_key(digest, base)) if base >= size else None
            if data is not None:
                return Image.open(BytesIO(data))
        raise KiraError(HTTPStatus.NOT_FOUND, "Preview is not available while the library drive is unplugged")

    def _save_preview(self, root: Path | None, bucket: str, key: str, data: bytes, group: str) -> None:
        """Save under the lock, so nothing lands in a cache that was cleared, switched off or replaced."""
        if not self.lock.acquire(timeout=0.5):
            return  # a rescan can hold it for minutes, and showing the picture matters more
        try:
            if self.root == root and self.preview_enabled(bucket):
                self.preview_cache.put(bucket, key, data, group=group)
        finally:
            self.lock.release()

    def close(self) -> None:
        try:
            if self.online:
                self.flush()
        finally:
            self.state.close()
