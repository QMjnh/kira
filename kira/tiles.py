"""Makes missing grid tiles ahead of time, but only while nothing else needs the library drive."""

from __future__ import annotations

import threading
from pathlib import Path

from .errors import KiraError
from .library import Library
from .logs import log
from .tasks import TaskRunner
from .winshell import drive_idle_time

CHECK_SECONDS = 5  # how often to look whether the library changed
GAP_SECONDS = 0.05  # after each tile, to see whether someone else is using the drive
QUIET_SECONDS = 3  # how long the drive must rest once someone has
IDLE_SHARE = 0.9


class TileMaker:
    """Works through the library one tile at a time, so whatever is urgent waits for one tile at most."""

    def __init__(self, library: Library, tasks: TaskRunner) -> None:
        self.library = library
        self.tasks = tasks
        self._made = 0
        self._failed: set[tuple] = set()  # files without a preview, which would be read in vain every time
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
        """Differs once there may be other tiles to make."""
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
        """Make every missing tile. False when there is a reason to look again: a changed library or no drive."""
        state, root = self._state(), self.library.root
        if root is None or not root.is_dir():
            return False
        if not self.library.preview_enabled("grid"):
            return True
        if not self._wait_for_drive(root) or self._state() != state:
            return False
        tiles = [tile for tile in self.library.missing_tiles() if tile not in self._failed]
        retried = set()
        for tile in tiles:
            if not self._wait_for_drive(root) or self._state() != state:
                return False
            shoot_id, photo_id, name, qe = tile
            try:
                self.library.preview(shoot_id, photo_id, name, 480, qe=qe)
                self._made += 1
            except KiraError:
                if not root.is_dir():
                    return False
                if tile in retried:
                    self._failed.add(tile)
                else:  # another program may have held the file for a moment, so try once more at the end
                    retried.add(tile)
                    tiles.append(tile)
        if self._made:
            log.info("Made %s grid tiles in the background", self._made)
            self._made = 0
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
