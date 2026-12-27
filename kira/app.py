"""Everything one running Kira holds: settings, the library and the services around it."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path

from . import archives
from .drive import DriveBackup
from .errors import KiraError
from .google_auth import GoogleAuth
from .google_photos_web import GooglePhotosWebService
from .gphotos import PhotosSync
from .gpindex import GooglePhotosIndex
from .ipad import Outbox
from .library import SKIPPED_SOURCE_DIRS, STAGING_DIR, Library
from .media import atomic_json_write, utc_now
from .metadata import file_kind
from .sources import SourceBrowser
from .sync import SyncCenter
from .tasks import TaskRunner
from .tiles import TileMaker
from .winshell import FIXED_DRIVE, drives

LIBRARY_NAME = "Kira Library"


def suggested_library() -> dict:
    """A folder for a new library on the disk with the most free space. Cards and network drives do not count."""
    home = Path.home()
    # The user's own Pictures folder rather than the one Windows may point into OneDrive.
    folder = (home / "Pictures" if (home / "Pictures").is_dir() else home) / LIBRARY_NAME
    names = drives(FIXED_DRIVE)
    free = {}
    for root in {home.anchor, *names}:
        try:
            free[root] = shutil.disk_usage(root).free
        except OSError:
            continue
    best = max(free, key=free.get, default=home.anchor)
    if best != home.anchor:
        folder = Path(best) / LIBRARY_NAME
    return {
        "path": str(folder),
        "drive": f"{names[best]} ({best[:2]})" if names.get(best) else f"drive {best[:2]}",
        "free": free.get(best, 0),
        "existing": _is_library(folder),
    }


def _is_library(folder: Path) -> bool:
    return (folder / STAGING_DIR).is_dir()


def _in_use(folder: Path) -> bool:
    """Whether a folder already holds photos or folders that are not a Kira library's."""
    if not folder.is_dir() or _is_library(folder):
        return False
    with os.scandir(folder) as entries:
        return any(
            entry.is_dir() or file_kind(entry.name) != "other"
            for entry in entries
            if not entry.name.startswith(".") and entry.name.casefold() not in SKIPPED_SOURCE_DIRS
        )


class KiraApp:
    def __init__(self, data_root: Path, app_root: Path) -> None:
        self.root = data_root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "config.json"
        self.config = self._load_config()
        self.pair_code = f"{secrets.randbelow(1_000_000):06d}"
        self.pair_secret = secrets.token_urlsafe(24)
        library_root = self.config.get("library_root")
        self.library = Library(self.root, Path(library_root) if library_root else None)
        self.auth = GoogleAuth(self.root, app_root)
        self.web = GooglePhotosWebService(self.root)
        self.drive = DriveBackup(self.library, self.auth)
        self.photos = PhotosSync(self.library, self.auth, self.web)
        self.gphotos_index = GooglePhotosIndex(self.library, self.photos)
        self.outbox = Outbox(self.library)
        self.sources = SourceBrowser(self.library)
        self.tasks = TaskRunner()
        self.tiles = TileMaker(self.library, self.tasks)
        self.sync = SyncCenter(self)
        self._ipad_noted = float("-inf")
        self.web.start_keepalive(self.check_ipad_backups)

    def check_ipad_backups(self) -> None:
        if not self.library.online or not (
            self.library.ipad_auto_backup or self.photos.ipad_archive_enabled(self.web.status().get("account"))
        ):
            return
        try:
            self.tasks.start(
                "photos-ipad-archive",
                "Check mobile backups in Google Photos",
                self.photos.check_ipad_backups,
                conflicts=("photos-cleanup", "photos-check", "photos-upload", "gphotos-scan"),
                awake=False,  # it runs every ten minutes, so the PC would never sleep
            )
        except KiraError as exc:
            if exc.status != HTTPStatus.CONFLICT:
                raise
            # A foreground operation is active. Retry at the next session check.

    def note_ipad(self) -> None:
        """Remember that a paired device just reached Kira, to the minute."""
        now = time.monotonic()
        if now - self._ipad_noted >= 60:
            self._ipad_noted = now
            self.library.state.set("ipad_seen_at", utc_now())

    # -- Tasks that both their own page and Sync can start -------------------------------

    def start_import(self, source: Path, shoot_for: Callable[[], str]) -> dict:
        """``shoot_for`` finds or creates the shoot only once the import slot is reserved."""
        return self.tasks.start(
            "import",
            f"Import {source.name or source}",
            lambda task, shoot_id: self.library.import_folder(
                source, shoot_id, progress=task.progress, cancelled=task.cancelled
            ),
            conflicts=("import",),
            prepare=shoot_for,
        )

    def start_drive_check(self) -> dict:
        return self.tasks.start(
            "drive-check", "Check Google Drive", self.drive.check, conflicts=("drive-backup", "drive-restore")
        )

    def start_drive_backup(self) -> dict:
        # A check would take a ZIP that is just being replaced for one changed outside Kira.
        return self.tasks.start(
            "drive-backup",
            "Back up shoot ZIPs to Google Drive",
            self.drive.backup,
            conflicts=("drive-check", "drive-restore"),
        )

    def start_drive_restore(self) -> dict:
        return self.tasks.start(
            "drive-restore",
            "Restore missing files from Drive",
            self.drive.restore,
            conflicts=("drive-check", "drive-backup"),
        )

    def start_card_backup(self, folder: Path, all_jpegs: bool) -> dict:
        return self.tasks.start(
            "card-backup",
            "Save shoot ZIPs to card",
            lambda task: archives.export_card(self.library, folder, all_jpegs, task),
            conflicts=("card-backup",),
        )

    def start_finals_sync(self) -> dict:
        return self.tasks.start("photos-upload", "Sync Finals with Google Photos", self.photos.upload_finals)

    def start_gphotos_scan(self) -> dict:
        return self.tasks.start(
            "gphotos-scan",
            "Compare Google Photos with the library",
            self.gphotos_index.scan,
            conflicts=("gphotos-import",),
        )

    @property
    def token(self) -> str:
        return str(self.config["token"])

    @property
    def network_enabled(self) -> bool:
        """Whether the iPad may connect. Settings from before this was a choice keep it on."""
        return bool(self.config.get("network", True))

    @property
    def photos_web_enabled(self) -> bool:
        """Whether the experimental Photos web features show. Settings from before this was a choice keep them."""
        return bool(self.config.get("photos_web", True))

    def save_setting(self, name: str, value: object) -> None:
        self.config[name] = value
        atomic_json_write(self.config_path, self.config)

    def _load_config(self) -> dict:
        if self.config_path.exists():
            try:
                payload = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(payload.get("token"), str) and len(payload["token"]) >= 24:
                    return payload
            except (OSError, json.JSONDecodeError):
                pass
        payload = {"token": secrets.token_urlsafe(32), "created_at": utc_now(), "network": False, "photos_web": False}
        atomic_json_write(self.config_path, payload)
        return payload

    def set_library_root(self, value: str, *, anyway: bool = False) -> dict:
        """``anyway`` accepts a folder that holds other files, such as shoots from before Kira."""
        path = Path(str(value).strip()).expanduser()
        if not path.is_absolute():
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a full folder path, for example G:\\Kira Library")
        if path.resolve() == self.root or path.resolve().is_relative_to(self.root):
            raise KiraError(HTTPStatus.BAD_REQUEST, "The library cannot live inside Kira's working folder")
        try:
            if not anyway and _in_use(path):
                raise KiraError(
                    HTTPStatus.CONFLICT,
                    f"{path} already has other files in it, so Kira suggests a new folder inside. "
                    "To use the first one anyway, choose it again.",
                    suggestion=str(path / LIBRARY_NAME),
                )
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise KiraError(HTTPStatus.BAD_REQUEST, f"Could not use {path}: {exc}") from exc
        if self.library.online:
            self.library.flush()
        self.library.open(path)
        self.save_setting("library_root", str(path))
        return self.library.overview()

    def close(self) -> None:
        self.tasks.cancel_all()  # or a check of a large Google Photos library would hold up quitting
        self.tiles.close()
        try:
            self.outbox.close()
        finally:
            try:
                self.web.close()
            finally:
                self.library.close()
