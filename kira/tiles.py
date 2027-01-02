"""Makes missing grid tiles and signatures ahead of time, but only while nothing else needs the library drive."""

from __future__ import annotations

import re
import shutil
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path

from PIL import Image

from .errors import KiraError
from .gpindex import GooglePhotosIndex
from .library import Library
from .logs import log
from .preview_cache import encode_preview, is_whole_jpeg
from .tasks import TaskRunner
from .winshell import drive_idle_time

CHECK_SECONDS = 5  # how often to look whether the library changed
GAP_SECONDS = 0.05  # after each tile, to see whether someone else is using the drive
QUIET_SECONDS = 3  # how long the drive must rest once someone has
IDLE_SHARE = 0.9
OLD_PREVIEW = re.compile(r"(?P<owner>.+?)-(?P<size>400|480|1600)(?P<edit>-qe-\w+)?\.jpg")


def _old_preview(path: Path) -> bytes | None:
    """An old preview as a JPEG, which some of Google's are not. None when it is damaged."""
    data = path.read_bytes()
    if is_whole_jpeg(data):
        return data
    try:
        with Image.open(BytesIO(data)) as image:
            return encode_preview(image, max(image.size))
    except (OSError, ValueError):
        return None


def move_old_previews(library: Library) -> Iterator[None]:
    """Move the previews Kira 1.0.0 kept in its working folder to the library drive, one shoot or month at a time."""
    cache = library.preview_cache

    def shoots() -> Iterator[tuple[str, list[str]]]:
        for shoot in list(library.shoots.values()):
            with library.lock:
                photos = sorted(shoot["photos"].values(), key=library._photo_order)
                digests = [record["sha256"] for photo in photos for record in photo["files"]]
            yield shoot["id"], digests

    def months() -> Iterator[tuple[str, list[str]]]:
        found = defaultdict(list)
        for row in library.state.execute("SELECT media_key, local_time FROM gp_items ORDER BY local_time DESC"):
            found[GooglePhotosIndex._month(dict(row))].append(row["media_key"])
        yield from found.items()

    for name, prefix, groups in (("thumbnails", "", shoots), ("gphotos-thumbnails", "google_", months)):
        folder = library.data_root / name
        if not folder.is_dir():
            continue
        old = defaultdict(list)
        for path in folder.iterdir():
            if found := OLD_PREVIEW.fullmatch(path.name):
                old[found["owner"]].append((path, "large" if found["size"] == "1600" else "grid"))
        made = cache.keys(f"{prefix}grid")
        for group, owners in groups():
            previews = {"grid": {}, "large": {}}
            moved = []
            for owner in owners:
                for path, bucket in old.pop(owner, ()):
                    moved.append(path)
                    key = owner if prefix else path.stem  # the library's keys hold the size, Google's do not
                    if not (bucket == "grid" and key in made) and (data := _old_preview(path)):
                        previews[bucket][key] = data
            for bucket, found in previews.items():
                if found and not cache.put(prefix + bucket, found, group):
                    raise OSError(f"The previews in {folder} could not be moved to the library drive")
            for path in moved:
                path.unlink()
            if moved:
                yield
        shutil.rmtree(folder)  # what is left belongs to files that are not in the library
        log.info("Moved the previews in %s to the library drive", folder)


class TileMaker:
    """Works through the library one photo at a time, so whatever is urgent waits for one photo at most."""

    def __init__(self, library: Library, tasks: TaskRunner) -> None:
        self.library = library
        self.tasks = tasks
        self._made = 0
        self._failed: set[tuple] = set()  # what cannot be made, for which files would be read in vain every time
        self._requests = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="kira-tiles", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def invalidate(self) -> None:
        """Look at every tile again soon, after they were cleared or saving them was switched on or off."""
        self._failed = set()
        self._requests += 1

    def _state(self) -> tuple[int, int]:
        """Differs once there may be more to make."""
        return self.library.changes, self._requests

    def _run(self) -> None:
        finished = None
        while not self._stop.wait(CHECK_SECONDS):
            state = self._state()
            if state == finished:
                continue
            try:
                if not self.fill():
                    continue
            except Exception:
                log.exception("Making grid tiles in the background failed")
            finished = state

    def fill(self) -> bool:
        """Make all that is missing. False when there is a reason to look again: a changed library or no drive."""
        state, root = self._state(), self.library.root
        if root is None or not root.is_dir() or not self._wait_for_drive(root):
            return False
        for _ in move_old_previews(self.library):
            if not self._wait_for_drive(root):
                return False
        if self.library.preview_enabled("grid"):
            if not self._make(self.library.missing_tiles(), self._tile, root, state):
                return False
            if self._made:
                log.info("Made %s grid tiles in the background", self._made)
                self._made = 0
        return self._make(self.library.unsigned_photos(), self.library.sign_photo, root, state)

    def _tile(self, shoot_id: str, photo_id: str, name: str, qe: str) -> None:
        self.library.preview(shoot_id, photo_id, name, 480, qe=qe)
        self._made += 1

    def _make(self, missing: list[tuple], make: Callable[..., None], root: Path, state: tuple[int, int]) -> bool:
        jobs = [job for job in missing if job not in self._failed]
        retried = set()
        for job in jobs:
            if not self._wait_for_drive(root) or self._state() != state:
                return False
            try:
                make(*job)
            except (KiraError, OSError):
                if not root.is_dir():
                    return False
                if job in retried:
                    self._failed.add(job)
                else:  # another program may have held the file for a moment, so try once more at the end
                    retried.add(job)
                    jobs.append(job)
        return True

    def _wait_for_drive(self, root: Path) -> bool:
        """Wait until no task runs and no program uses the drive. False when Kira is closing."""
        pause = GAP_SECONDS
        while True:
            before = drive_idle_time(root)
            if self._stop.wait(pause):
                return False
            after = drive_idle_time(root)
            resting = not before or not after or after[0] - before[0] >= IDLE_SHARE * (after[1] - before[1])
            if resting and not self.tasks.busy:
                return True
            pause = QUIET_SECONDS
