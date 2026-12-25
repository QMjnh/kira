"""One check of everything Kira keeps in step, and one run of whatever is behind.

* **Check** looks at the shoot folders, plugged-in drives, the mobile queue, Google Drive and Google
  Photos at the same time. It files, uploads and queues nothing. An area that fails does not hold up
  the others.
* **Run** does the chosen steps in an order where each feeds the next: photos and edits arrive before
  they are backed up. It starts the same tasks as the buttons on the other pages, so the two never
  work against each other, and looks again afterwards.

Kira cannot look inside the paired device. It knows what is queued, what went there and what came back.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

from . import archives
from .errors import KiraError
from .google_auth import SERVICES, GoogleError
from .logs import log
from .media import utc_now
from .sources import backup_drives, camera_cards
from .tasks import Task

if TYPE_CHECKING:
    from .app import KiraApp

AREAS = ("library", "drives", "ipad", "drive", "photos")
# In the order they run, with the area each belongs to and what the user reads meanwhile.
STEPS = {
    "card": ("drives", "Import new photos"),
    "folders": ("library", "File changes in shoot folders"),
    "restore": ("library", "Bring back missing files"),
    "ipad": ("ipad", "Queue photos for mobile"),
    "drive": ("drive", "Back up to Google Drive"),
    "backup": ("drives", "Update backup ZIPs"),
    "photos": ("photos", "Sync Finals with Google Photos"),
}


def _message(exc: Exception) -> str:
    if not isinstance(exc, (KiraError, GoogleError, OSError)):
        log.error("Sync failed", exc_info=exc)
    return getattr(exc, "message", "") or str(exc) or exc.__class__.__name__


class SyncCenter:
    def __init__(self, app: KiraApp) -> None:
        self.app = app
        self.report: dict[str, dict] = {}  # by area; an area nobody looked at yet is not there
        self.checked_at = ""
        self.outcomes: list[dict] = []
        self.jobs: dict[str, Task | None] = dict.fromkeys(AREAS)  # what each area is busy with

    def view(self) -> dict:
        report = self.report
        if report.get("library", {}).get("online"):
            # What the iPad fetches and what waits in Review change without another check.
            review = len(self.app.library.review_items())
            report = {**report, "library": {**report["library"], "review": review}, "ipad": self._ipad()}
        running = (task for task in self.app.tasks.list() if task["state"] == "running")
        return {
            "report": report,
            "checked_at": self.checked_at,
            "outcomes": self.outcomes,
            "busy": {area: job.view() for area, job in self.jobs.items() if job},
            "task": next((task for task in running if task["kind"] in {"sync-check", "sync-run"}), None),
        }

    def _follow(self, area: str, started: dict, parent: Task) -> object:
        """Show a task of another page as this area's progress, and return its result."""
        previous, self.jobs[area] = self.jobs[area], self.app.tasks.tasks[started["id"]]
        try:
            task = self.app.tasks.follow(started, parent)
        finally:
            self.jobs[area] = previous
        if task.state != "done":
            raise KiraError(HTTPStatus.CONFLICT, task.error or "Stopped")
        return task.result

    # -- Check --------------------------------------------------------------------------

    def start_check(self) -> dict:
        return self.app.tasks.start("sync-check", "Check everything", self.check, conflicts=("sync-run",))

    def check(self, task: Task, *, again: bool = False) -> dict:
        """``again`` follows a run: it trusts what was just verified and keeps the slow counts."""
        library = self.app.library
        # What failed to answer before the run still has to be asked.
        before = {area: facts for area, facts in self.report.items() if "error" not in facts} if again else {}
        self.report, self.checked_at = {}, ""
        if not again:
            self.outcomes = []
        try:
            library._require_online()
        except KiraError:
            if library.root is None:
                raise
            self.report, self.checked_at = {"library": {"online": False, "root": str(library.root)}}, utc_now()
            return {}
        looks = {"library": self._library, "drives": self._drives, "drive": self._drive, "photos": self._photos}
        with ThreadPoolExecutor(len(looks), thread_name_prefix="kira-sync") as pool:
            futures = {
                pool.submit(self._look, area, look, task, before.get(area)): area for area, look in looks.items()
            }
            for done, future in enumerate(as_completed(futures), 1):
                # Half a look would read as nothing to do.
                if not task.cancelled.is_set():
                    self.report = {**self.report, futures[future]: future.result()}
                task.progress(done, len(looks))
        if not task.cancelled.is_set():
            self.checked_at = utc_now()
        return {}

    def _look(self, area: str, look: Callable, task: Task, before: dict | None) -> dict:
        job = self.jobs[area] = Task(area, "")
        job.cancelled = task.cancelled
        facts: dict = {}
        try:
            look(facts, task, before)
        except Exception as exc:  # noqa: BLE001 - shown as this area's problem
            facts["error"] = _message(exc)
        finally:
            self.jobs[area] = None
        return facts

    def _library(self, facts: dict, task: Task, before: dict | None) -> None:
        library = self.app.library
        facts.update(online=True, root=str(library.root))
        changes = library.folder_changes()
        backed_up = {row["sha256"] for row in library.state.execute("SELECT sha256 FROM drive_sources")}
        missing = self.app.drive.missing()
        restorable = sum(item["restorable"] for item in missing)
        restorable += sum(digest in backed_up for change in changes for digest in change["missing"])
        facts.update(
            changes=[{**change, "missing": len(change["missing"])} for change in changes],
            missing=len(missing) + sum(len(change["missing"]) for change in changes),
            restorable=restorable,
        )

    def _drives(self, facts: dict, task: Task, before: dict | None) -> None:
        library = self.app.library
        found = {}
        for card in camera_cards():
            try:
                photos = library.source_summary(Path(card["path"]))
            except KiraError as exc:
                photos = {"error": exc.message}
            found[card["path"]] = {**card, "photos": photos, "backups": []}
        for drive in backup_drives():
            entry = found.setdefault(
                drive["path"], {"path": drive["path"], "name": drive["name"], "photos": None, "backups": []}
            )
            count = archives.behind(library, Path(drive["path"]), drive["all_jpegs"])
            entry["backups"].append({"all_jpegs": drive["all_jpegs"], "behind": count})
        facts["found"] = list(found.values())

    def _ipad(self) -> dict:
        outbox = self.app.outbox
        items = outbox.items()
        return {
            "to_send": sum(map(len, outbox.to_send().values())),
            "waiting": sum(item["state"] == "waiting" for item in items),
            "out": sum(item["state"] == "sent" and not item["returned"] for item in items),
            "replace": sum(item["status"] == "pending" for item in outbox.replacement_plan()),
            "seen_at": self.app.library.state.get("ipad_seen_at"),
        }

    def _connection(self, service: str) -> dict:
        auth = self.app.auth
        status = auth.status()
        # Once Google signed Kira out, only the scope tells which services had been connected.
        return {
            "connected": status[service],
            "signed_out": status["signed_out"] and SERVICES[service] in auth.granted(),
        }

    def _drive(self, facts: dict, task: Task, before: dict | None) -> None:
        app = self.app
        try:
            if before is None and app.auth.status()["drive"]:
                self._follow("drive", app.start_drive_check(), task)
        finally:
            status = app.drive.status()
            facts.update({key: status[key] for key in ("pending", "pending_bytes", "backed_up")})
            facts.update(self._connection("drive"))

    def _photos(self, facts: dict, task: Task, before: dict | None) -> None:
        app = self.app
        if app.web.status()["connected"]:
            app.web.verify_session()
        web = app.web.status()
        facts.update(self._connection("photos"), web=web["connected"], web_expired=bool(web.get("expired")))
        facts.update({key: before.get(key) for key in ("phone_missing", "missing", "new")} if before else {})
        if facts["connected"] or web["connected"]:
            facts.update(app.photos.check_finals(self.jobs["photos"]))
        if web["connected"] and before is None:
            index = app.gphotos_index
            known = index.known()
            self._follow("photos", app.start_gphotos_scan(), task)
            missing = index.missing()
            # The first scan finds the whole timeline, which is not news.
            facts.update(missing=len(missing), new=len(missing - known) if known else 0)
            # "Check for exact copies" would read every phone photo from the library drive to tell.
            facts["phone_missing"] = index.phone_without_copy()

    # -- Run ----------------------------------------------------------------------------

    def start_run(self, steps: object) -> dict:
        if (
            not isinstance(steps, list)
            or not steps
            or not all(isinstance(s, dict) and s.get("step") in STEPS for s in steps)
        ):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose what to sync")
        if any(step["step"] == "card" and not str(step.get("shoot_name") or "").strip() for step in steps):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Name the shoot for the new photos")
        ordered = sorted(steps, key=lambda step: list(STEPS).index(step["step"]))
        return self.app.tasks.start(
            "sync-run", "Sync everything", lambda task: self.run(ordered, task), conflicts=("sync-check", "sync-run")
        )

    def run(self, steps: list[dict], task: Task) -> dict:
        self.app.library._require_online()
        self.outcomes = []
        for index, step in enumerate(steps):
            if task.cancelled.is_set():
                break
            area, title = STEPS[step["step"]]
            task.progress(index, len(steps), title)
            job = self.jobs[area] = Task(step["step"], title)
            job.cancelled = task.cancelled
            outcome = {"step": step["step"], "title": title}
            outcome.update({field: step.get(field, "") for field in ("key", "path")})
            try:
                outcome["result"] = getattr(self, f"_run_{step['step']}")(step, task)
            except Exception as exc:  # noqa: BLE001 - one failed step does not stop the rest
                outcome["error"] = _message(exc)
            finally:
                self.jobs[area] = None
            self.outcomes = [*self.outcomes, outcome]
        if task.cancelled.is_set():
            self.report, self.checked_at = {}, ""
        else:
            task.progress(len(steps), len(steps), "Checking again")
            self.check(task, again=True)
            task.progress(len(steps), len(steps))
        return {}

    def _run_card(self, step: dict, task: Task) -> object:
        path, library = str(step.get("path", "")), self.app.library
        if path not in {card["path"] for card in camera_cards()}:
            raise KiraError(HTTPStatus.CONFLICT, "The card is no longer plugged in")
        name = str(step["shoot_name"]).strip()
        shoot_id = (library.find_shoot(name) or library.create_shoot(name))["id"]
        started = self.app.tasks.start(
            "import",
            f"Import {path}",
            lambda child: library.import_folder(
                Path(path), shoot_id, progress=child.progress, cancelled=child.cancelled
            ),
            conflicts=("import",),
        )
        return self._follow("drives", started, task)

    def _run_folders(self, step: dict, task: Task) -> dict:
        library = self.app.library
        changes = [change for change in library.folder_changes() if not change["gone"]]
        counts: Counter = Counter()
        waiting, failed = [], []
        for index, change in enumerate(changes):
            if task.cancelled.is_set():
                break
            self.jobs["library"].progress(index, len(changes), change["name"])
            try:
                report = library.rescan(change["shoot_id"])
            except (KiraError, OSError) as exc:
                failed.append({"file": change["name"], "error": _message(exc)})
                continue
            counts.update(result["status"] for result in report["added"])
            counts.update(changed=len(report["changed"]), missing=len(report["missing"]))
            waiting += report["waiting"]
        return {"shoots": len(changes), "counts": dict(+counts), "waiting": waiting, "failed": failed}

    def _run_restore(self, step: dict, task: Task) -> object:
        return self._follow("library", self.app.start_drive_restore(), task)

    def _run_ipad(self, step: dict, task: Task) -> dict:
        outbox = self.app.outbox
        return {"queued": sum(outbox.send(shoot, photos)["queued"] for shoot, photos in outbox.to_send().items())}

    def _run_drive(self, step: dict, task: Task) -> object:
        status = self.app.drive.status()
        if not status["pending"]:
            return {"uploaded": 0, "updated": 0, "unchanged": status["backed_up"], "failed": []}
        return self._follow("drive", self.app.start_drive_backup(), task)

    def _run_backup(self, step: dict, task: Task) -> object:
        path, all_jpegs = str(step.get("path", "")), step.get("all_jpegs") is True
        if not any((drive["path"], drive["all_jpegs"]) == (path, all_jpegs) for drive in backup_drives()):
            raise KiraError(HTTPStatus.CONFLICT, "The backup drive is no longer connected")
        return self._follow("drives", self.app.start_card_backup(Path(path), all_jpegs), task)

    def _run_photos(self, step: dict, task: Task) -> object:
        return self._follow("photos", self.app.start_finals_sync(), task)
