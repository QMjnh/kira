"""Portable shoot backups shared by Google Drive and the optional card export."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
import zipfile
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from .errors import KiraError
from .library import Library
from .media import CHUNK_COPY_SIZE, JPEG_EXTENSIONS, PHOTO_EXTENSIONS, RAW_EXTENSIONS

# Where ZIPs go on a card, by whether they include JPEGs without a Final.
CARD_FOLDERS = {False: "Kira Backups", True: "Kira Backups - All JPEGs"}


@dataclass(frozen=True)
class Member:
    name: str
    path: Path
    digest: str
    size: int


@dataclass(frozen=True)
class Archive:
    shoot_id: str
    relative: str
    members: tuple[Member, ...]
    missing: frozenset[str]

    @property
    def size(self) -> int:
        return sum(m.size for m in self.members)

    @property
    def fingerprint(self) -> str:
        contents = [(m.name, m.digest) for m in self.members]
        return hashlib.sha256(json.dumps([self.relative, contents]).encode()).hexdigest()

    @property
    def marker(self) -> bytes:
        return f"Kira/1/{self.shoot_id}/".encode()

    @property
    def comment(self) -> bytes:
        return self.marker + self.fingerprint.encode()

    def write(self, target: Path, task=None) -> None:
        """Stream the selected bytes and check against the import hashes before publishing."""
        with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_STORED) as out:
            out.comment = self.comment
            for member in self.members:
                digest = hashlib.sha256()
                with (
                    member.path.open("rb") as source,
                    out.open(member.name, "w", force_zip64=member.size >= zipfile.ZIP64_LIMIT) as dest,
                ):
                    while chunk := source.read(CHUNK_COPY_SIZE):
                        if task and task.cancelled.is_set():
                            raise InterruptedError("Backup cancelled")
                        digest.update(chunk)
                        dest.write(chunk)
                if digest.hexdigest() != member.digest:
                    raise KiraError(HTTPStatus.CONFLICT, f"{member.path.name} changed. Rescan this shoot first.")

    def verify(self, path: Path, task=None) -> None:
        with zipfile.ZipFile(path) as archive:
            if archive.namelist() != [m.name for m in self.members]:
                raise OSError("Unexpected ZIP contents")
            for m in self.members:
                if task and task.cancelled.is_set():
                    raise InterruptedError("Backup cancelled")
                with archive.open(m.name) as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != m.digest:
                        raise OSError(f"Could not verify {m.name}")


def plan(library: Library, *, raws: bool = False, all_jpegs: bool = False) -> list[Archive]:
    """Snapshot the selected paths and hashes under the library lock. No disk or network I/O.

    With ``raws``, a Final brings its original in every still format it has, otherwise only as JPEG.
    """
    originals = PHOTO_EXTENSIONS if raws else JPEG_EXTENSIONS
    result = []
    with library.lock:
        for shoot in library.shoots.values():
            members = []
            missing = set()
            for photo in shoot["photos"].values():
                missing.update(r["sha256"] for r in photo["files"] if r.get("missing"))
                if photo.get("rejected"):
                    continue
                name = library.effective_final(photo)
                final = library.file_record(photo, name) if name else None
                if final and (
                    final.get("missing") or Path(name).suffix.lower() not in PHOTO_EXTENSIONS - RAW_EXTENSIONS
                ):
                    final = None
                if not final and not all_jpegs:
                    continue
                for record in photo["files"]:
                    if record.get("missing"):
                        continue
                    if record is final:
                        folder = "Finals"
                    elif record["role"] == "original" and Path(record["name"]).suffix.lower() in originals:
                        if final and record["sha256"] == final["sha256"]:
                            continue
                        folder = "Unedited"
                    else:
                        continue
                    path = library.file_path(shoot, photo, record)
                    if path.parent != shoot["path"] or path.name != record["name"] or "\\" in path.name:
                        raise KiraError(HTTPStatus.CONFLICT, "Unexpected backup filename. Rescan the shoot.")
                    members.append(Member(f"{folder}/{path.name}", path, record["sha256"], record["size"]))
            if members:
                relative = f"{shoot['path'].parent.name}/{shoot['path'].name}.zip"
                members.sort(key=lambda m: m.name)
                result.append(Archive(shoot["id"], relative, tuple(members), frozenset(missing)))
    return sorted(result, key=lambda a: a.relative)


def behind(library: Library, folder: Path, all_jpegs: bool) -> int:
    """How many ZIPs ``export_card`` would write there, from the comment each ZIP carries. The files stay unread."""
    count = 0
    for archive in plan(library, all_jpegs=all_jpegs):
        try:
            with zipfile.ZipFile(folder / CARD_FOLDERS[all_jpegs] / archive.relative) as old:
                count += old.comment != archive.comment
        except (OSError, zipfile.BadZipFile):
            count += 1
    return count


def export_card(library: Library, folder: Path, all_jpegs: bool, task=None) -> dict:
    """Write verified ZIPs beside camera folders. Never remove other files to make room."""
    root = library._require_online().resolve()
    folder = folder.resolve()
    if not folder.is_dir() or folder.is_relative_to(root):
        raise KiraError(HTTPStatus.BAD_REQUEST, "Choose an existing destination outside the library.")
    if any(part.upper() in {"DCIM", "PRIVATE", "AVF_INFO"} for part in folder.parts):
        raise KiraError(HTTPStatus.BAD_REQUEST, "Choose the card root, outside camera folders.")
    base = folder / CARD_FOLDERS[all_jpegs]
    if base.resolve() != base or base.is_relative_to(root) or root.is_relative_to(base):
        raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a different backup destination.")
    report = {"written": 0, "unchanged": 0, "failed": [], "folder": str(base)}
    pending = []
    required = 0
    growth = 0
    plans = plan(library, all_jpegs=all_jpegs)
    for i, archive in enumerate(plans):
        if task:
            if task.cancelled.is_set():
                return report
            task.progress(i, len(plans), f"Checking {archive.relative}")
        target = base / archive.relative
        if target.resolve() != target or target.is_symlink():
            raise KiraError(HTTPStatus.CONFLICT, f"Cannot back up through a link at {target}")
        old_size = 0
        if target.exists():
            with zipfile.ZipFile(target) as old:
                if not old.comment.startswith(archive.marker):
                    raise KiraError(HTTPStatus.CONFLICT, f"Another ZIP already exists at {target}")
                if old.comment == archive.comment:
                    try:
                        archive.verify(target, task)
                    except InterruptedError:
                        if task and task.cancelled.is_set():
                            return report
                        raise
                    report["unchanged"] += 1
                    continue
                if archive.missing:
                    raise KiraError(HTTPStatus.CONFLICT, f"Restore missing files before replacing {target.name}")
            old_size = target.stat().st_size
        # Include room for ZIP headers and a complete temporary file beside the previous ZIP.
        size = archive.size + sum(256 + 2 * len(m.name.encode()) for m in archive.members) + 4096
        required = max(required, growth + size)
        growth += max(0, size - old_size)
        pending.append((archive, target))
    space = shutil.disk_usage(folder)
    if pending and required > space.free - space.total // 4:
        raise KiraError(
            HTTPStatus.CONFLICT,
            f"Need {required / 1e9:.2f} GB to write the ZIPs and keep 25% free. "
            "Try the smaller backup or another card.",
        )
    for i, (archive, target) in enumerate(pending):
        if task:
            if task.cancelled.is_set():
                break
            task.progress(i, len(pending), archive.relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{uuid.uuid4().hex}.tmp")
        try:
            archive.write(temp, task)
            archive.verify(temp, task)
            if task and task.cancelled.is_set():
                break
            temp.replace(target)
            report["written"] += 1
        except (OSError, KiraError, zipfile.BadZipFile) as exc:
            report["failed"].append({"file": archive.relative, "error": str(exc)})
            break
        finally:
            temp.unlink(missing_ok=True)
    return report
