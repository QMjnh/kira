"""Check everything and Sync now: what they find, what they leave alone, and in which order work happens."""

from __future__ import annotations

import itertools
import os
import shutil
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_first_run import FirstRunTest
from test_library_api import FakeWeb, make_photo

from kira import drive as drive_module
from kira import google_auth
from kira.api import KiraRequestHandler
from kira.errors import KiraError
from kira.google_auth import DRIVE_SCOPE, PHOTOS_APPEND_SCOPE, GoogleError
from kira.gphotos import google_hash_of
from kira.media import utc_now
from kira.tasks import Task

TAKEN = "2026:07:01 10:00:0{}"


class Timeline(FakeWeb):
    """A Google Photos account that can be scanned, uploaded to, and lose its sign-in."""

    def __init__(self) -> None:
        super().__init__()
        self.signed_in = True
        self.expires = False
        self.phone: dict[str, str] = {}

    def status(self) -> dict:
        return {"connected": self.signed_in, "expired": self.expires}

    def verify_session(self) -> bool:
        self.signed_in = self.signed_in and not self.expires
        return self.signed_in

    def library_items(self, progress=None, cancelled=None) -> list[dict]:
        items = [
            {"media_key": item["media_key"], "dedup_key": item["dedup_key"], "file_name": "kira.jpg"}
            for item in self.held.values()
        ] + [{"media_key": key, "dedup_key": f"d-{key}", "file_name": name} for key, name in self.phone.items()]
        extra = {"taken_ms": 0, "local_time": "2026:06:01 08:00:00", "thumbnail_url": "", "width": 1, "height": 1}
        return [{**item, **extra, "video": False, "archived": False, "owned": True} for item in items]

    def media_details(self, keys, progress=None, cancelled=None) -> dict:
        return {key: {"file_name": self.phone.get(key, "kira.jpg"), "size": 1, "original_quality": 1} for key in keys}


class SyncTest(FirstRunTest):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.make_writable)
        self.plugged: dict[str, str] = {}  # what Windows would list, so no test looks at real drives
        drives = patch("kira.sources.drives", side_effect=lambda kind: dict(self.plugged) if kind == 2 else {})
        drives.start()
        self.addCleanup(drives.stop)
        self.ask("POST", "/api/library/root", {"path": str(self.temp / "Library")})
        self.library = self.app.library
        self.shoot = self.library.create_shoot("2026-07 NYC")
        for number in (1, 2):
            path = make_photo(self.temp / "in" / f"DSC0000{number}.JPG", taken=TAKEN.format(number), seed=number)
            self.library.ingest_file(path, self.shoot["id"], source_kind="folder")
        self.library.flush()

    def make_writable(self) -> None:
        """Windows deletes no read-only file, which imported photos are."""
        for path in self.temp.rglob("*"):
            if path.is_file():
                path.chmod(0o666)

    def photo(self, stem: str) -> dict:
        return next(photo for photo in self.shoot["photos"].values() if photo["stem"] == stem)

    def edit(self, number: int, name: str, tint: int = 30) -> Path:
        """An export an editor left in the shoot folder a while ago."""
        path = make_photo(
            self.shoot["path"] / name, taken=TAKEN.format(number), seed=number, tint=tint, software="Lightroom"
        )
        settled = time.time() - 60
        os.utime(path, (settled, settled))
        return path

    def connect_google(self) -> None:
        """Google Drive and Google Photos as two dictionaries, behind the same calls Kira makes for real."""
        token = {
            "access_token": "token",
            "refresh_token": "refresh",
            "expires_in": 3600,
            "scope": f"{DRIVE_SCOPE} {PHOTOS_APPEND_SCOPE}",
        }
        url = self.ask("POST", "/api/google/connect", {"service": "drive"})[1]["url"]
        with patch.object(google_auth, "request_json", return_value=token):
            self.app.auth.finish("code", url.split("state=")[1].split("&")[0])

        self.cloud: dict[str, str] = {}
        drive = self.app.drive

        def upload(path, name, parent, digest, task=None):
            self.cloud[f"{parent}/{name}"] = digest
            shutil.copyfile(path, self.temp / name)
            return f"{parent}/{name}"

        def answer(url, **_):
            digest = self.cloud.get(url.split("/files/")[1].split("?")[0])
            return {"sha256Checksum": digest} if digest else {"trashed": True}

        drive._verify_root = lambda: None
        drive._folder = lambda relative: relative
        drive._upload = upload
        drive._upload_resumable = lambda path, size, name, parent, digest, previous, task: upload(
            path, name, parent, digest
        )
        remote = patch.object(drive_module, "request_json", side_effect=answer)
        remote.start()
        self.addCleanup(remote.stop)

        self.addCleanup(self.app.web.close)
        self.web = self.app.web = self.app.photos.web = self.app.gphotos_index.web = Timeline()
        self.uploads: list[str] = []

        def upload_new(todo, report, task):
            for shoot, photo, record in todo:
                self.uploads.append(record["name"])
                self.web.hold(self.library.file_path(shoot, photo, record))
                report["uploaded"] += 1

        self.app.photos._upload_new = upload_new

    def finish(self, reply: tuple[int, dict]) -> dict:
        status, task = reply
        self.assertEqual(status, 202, task)
        for _ in range(600):
            task = self.ask("GET", f"/api/tasks/{task['id']}")[1]
            if task["state"] != "running":
                return task
            time.sleep(0.02)
        self.fail("task did not finish")

    def check(self) -> dict:
        task = self.finish(self.ask("POST", "/api/sync/check"))
        self.assertEqual(task["state"], "done", task["error"])
        return self.ask("GET", "/api/sync")[1]["report"]

    def run_steps(self, *steps: dict) -> list[dict]:
        task = self.finish(self.ask("POST", "/api/sync/run", {"steps": list(steps)}))
        self.assertEqual(task["state"], "done", task["error"])
        return self.ask("GET", "/api/sync")[1]["outcomes"]

    def card(self) -> str:
        card = self.temp / "card"
        for number in (5, 6):
            make_photo(card / "DCIM" / f"DSC0000{number}.JPG", taken=TAKEN.format(number), seed=number)
        self.plugged[str(card)] = "SONY"
        return str(card)

    def files(self, folder: Path) -> dict[str, bytes]:
        return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


class CheckTest(SyncTest):
    def test_nothing_was_looked_at_before_the_first_check(self) -> None:
        view = self.ask("GET", "/api/sync")[1]
        self.assertEqual((view["report"], view["checked_at"], view["outcomes"], view["task"]), ({}, "", [], None))

    def test_finds_what_is_behind_everywhere_and_changes_nothing(self) -> None:
        self.connect_google()
        card = self.card()
        self.edit(1, "DSC00001-Edit.jpg")
        self.library.update_tags(self.shoot["id"], [self.photo("DSC00002")["id"]], ["to-edit"], [])
        final = self.photo("DSC00001")
        self.library.set_final(self.shoot["id"], final["id"], "DSC00001.JPG")
        backup = self.temp / "disk"
        (backup / "Kira Backups").mkdir(parents=True)
        self.plugged[str(backup)] = "Backup"
        self.web.phone = {"p1": "IMG_1.HEIC"}
        before = self.files(self.temp / "Library"), self.files(Path(card))

        report = self.check()

        self.assertEqual((self.files(self.temp / "Library"), self.files(Path(card))), before)
        self.assertEqual((self.cloud, self.uploads, self.web.albums), ({}, [], {}))
        self.assertEqual(self.app.outbox.items(), [])
        library = report["library"]
        self.assertEqual((library["online"], library["missing"], library["review"]), (True, 0, 0))
        [change] = library["changes"]
        self.assertEqual((change["name"], change["added"], change["changed"]), ("2026-07 NYC", 1, 0))
        plugged = {entry["path"]: entry for entry in report["drives"]["found"]}
        self.assertEqual((plugged[card]["photos"]["total"], plugged[card]["photos"]["new"]), (2, 2))
        self.assertEqual(plugged[str(backup)]["backups"], [{"all_jpegs": False, "behind": 1}])
        self.assertIsNone(plugged[str(backup)]["photos"])
        self.assertEqual((report["ipad"]["to_send"], report["ipad"]["waiting"]), (1, 0))
        self.assertEqual((report["drive"]["connected"], report["drive"]["pending"]), (True, 1))
        photos = report["photos"]
        self.assertEqual((photos["finals"], photos["pending"], photos["albums"]), (1, 1, 0))
        self.assertEqual((photos["missing"], photos["new"]), (1, 0))  # a first scan is not news

        # Which phone photos have a copy there follows from the scan. Reading them all takes many minutes.
        first, second = self.photo("DSC00001"), self.photo("DSC00002")
        first["origin"] = second["origin"] = "phone"
        self.web.phone["same"] = "DSC00002.JPG"
        items = self.web.library_items
        self.web.library_items = lambda *a, **k: [
            {**item, "local_time": second["capture"]["time"]} if item["media_key"] == "same" else item
            for item in items()
        ]
        with patch("kira.gphotos.google_hash_of", side_effect=AssertionError("read a photo")):
            photos = self.check()["photos"]
        self.assertEqual(photos["phone_missing"], 1)
        del self.web.phone["same"]
        first["origin"] = second["origin"] = "camera"

        self.web.phone["p2"] = "IMG_2.HEIC"
        photos = self.check()["photos"]
        self.assertEqual((photos["missing"], photos["new"]), (2, 1))

    def test_asks_drive_whether_the_zips_are_still_there(self) -> None:
        self.connect_google()
        self.library.set_final(self.shoot["id"], self.photo("DSC00001")["id"], "DSC00001.JPG")
        self.app.drive.backup()
        self.assertEqual(self.check()["drive"]["pending"], 0)
        self.cloud.clear()
        self.assertEqual(self.app.drive.status()["pending"], 0)  # Kira's own record knows nothing of it
        self.assertEqual(self.check()["drive"]["pending"], 1)

    def test_notices_deleted_files_and_folders(self) -> None:
        self.connect_google()
        other = self.library.create_shoot("Gone")
        self.library.set_final(self.shoot["id"], self.photo("DSC00001")["id"], "DSC00001.JPG")
        self.app.drive.backup()
        for name in ("DSC00001.JPG", "DSC00002.JPG"):
            (self.shoot["path"] / name).chmod(0o666)
            (self.shoot["path"] / name).unlink()
        shutil.rmtree(other["path"])
        library = self.check()["library"]
        self.assertEqual((library["missing"], library["restorable"]), (2, 1))
        self.assertEqual(
            {(c["name"], c["missing"], c["gone"]) for c in library["changes"]},
            {("2026-07 NYC", 2, False), ("Gone", 0, True)},
        )
        self.assertFalse(any(r.get("missing") for p in self.shoot["photos"].values() for r in p["files"]))

        # A rescan that marked them missing leads to the same answer, without a change to file.
        self.library.rescan(self.shoot["id"])
        library = self.check()["library"]
        self.assertEqual((library["missing"], library["restorable"]), (2, 1))
        self.assertEqual([change["name"] for change in library["changes"]], ["Gone"])

    def test_one_place_failing_does_not_hide_the_others_or_pass_for_in_sync(self) -> None:
        self.connect_google()
        self.app.drive.backup()
        self.library.set_final(self.shoot["id"], self.photo("DSC00001")["id"], "DSC00001.JPG")
        self.app.drive.backup()
        with patch.object(self.app.drive, "check", side_effect=GoogleError("Could not reach Google: offline")):
            report = self.check()
            self.assertIn("offline", report["drive"]["error"])
            self.assertEqual(report["photos"]["pending"], 1)
            self.assertNotIn("error", report["photos"])
            # The look after a run asks Drive again, instead of trusting an answer it never got.
            self.run_steps({"step": "photos"})
            self.assertIn("offline", self.ask("GET", "/api/sync")[1]["report"]["drive"]["error"])

    def test_an_expired_web_sign_in_is_reported_next_to_what_kira_knows_itself(self) -> None:
        self.connect_google()
        self.library.set_final(self.shoot["id"], self.photo("DSC00001")["id"], "DSC00001.JPG")
        self.web.expires = True
        photos = self.check()["photos"]
        self.assertEqual((photos["web"], photos["web_expired"], photos["connected"]), (False, True, True))
        self.assertEqual((photos["pending"], photos["albums"]), (1, 0))
        self.assertNotIn("missing", photos)

    def test_without_google_or_ipad_only_this_pc_is_checked(self) -> None:
        report = self.check()
        self.assertEqual((report["drive"]["connected"], report["photos"]["connected"]), (False, False))
        self.assertEqual(report["drives"]["found"], [])
        self.assertFalse(any("error" in facts for facts in report.values()))

    def test_an_unplugged_library_drive_stops_the_check(self) -> None:
        (self.temp / "Library").rename(self.temp / "unplugged")
        report = self.check()
        self.assertEqual(report, {"library": {"online": False, "root": str(self.temp / "Library")}})
        (self.temp / "unplugged").rename(self.temp / "Library")
        self.assertTrue(self.check()["library"]["online"])

    def test_remembers_when_a_paired_device_was_here(self) -> None:
        self.check()
        self.assertEqual(self.ask("GET", "/api/sync")[1]["report"]["ipad"]["seen_at"], "")
        with patch.object(KiraRequestHandler, "_is_loopback", return_value=False):
            self.assertEqual(self.ask("GET", "/api/library")[0], 200)
            self.assertEqual(self.ask("GET", "/api/sync")[0], 403)
        self.assertTrue(self.ask("GET", "/api/sync")[1]["report"]["ipad"]["seen_at"])


class RunTest(SyncTest):
    def test_one_run_carries_a_new_edit_all_the_way_and_leaves_nothing_behind(self) -> None:
        self.connect_google()
        card = self.card()
        self.edit(1, "DSC00001-Edit.jpg")
        self.library.update_tags(self.shoot["id"], [self.photo("DSC00002")["id"]], ["to-edit"], [])
        report = self.check()
        self.assertEqual((report["drive"]["pending"], report["photos"]["pending"]), (0, 0))  # not filed yet

        steps = ["photos", "drive", "ipad", "folders"]  # Kira puts them in order
        outcomes = self.run_steps(
            *({"step": step} for step in steps), {"step": "card", "path": card, "shoot_name": "2026-07 Boston"}
        )

        self.assertEqual([item["step"] for item in outcomes], ["card", "folders", "ipad", "drive", "photos"])
        self.assertEqual([item.get("error") for item in outcomes], [None] * 5)
        results = {item["step"]: item["result"] for item in outcomes}
        self.assertEqual(results["card"]["counts"], {"new": 2})
        self.assertEqual(self.library.find_shoot("2026-07 Boston")["id"], results["card"]["shoot_id"])
        self.assertEqual(results["folders"]["counts"], {"edit": 1})
        self.assertEqual(results["ipad"], {"queued": 1})
        self.assertEqual(self.uploads, ["DSC00001_edit1.jpg"])
        with zipfile.ZipFile(self.temp / "2026-07 NYC.zip") as saved:
            self.assertEqual(saved.namelist(), ["Finals/DSC00001_edit1.jpg", "Unedited/DSC00001.JPG"])
        self.assertEqual(sorted(self.web.albums), ["Finals · 2026-07 NYC", "★ All Finals"])

        report = self.ask("GET", "/api/sync")[1]["report"]
        self.assertEqual(report["library"]["changes"], [])
        self.assertEqual(report["drives"]["found"][0]["photos"]["new"], 0)
        self.assertEqual((report["ipad"]["to_send"], report["ipad"]["waiting"]), (0, 1))
        self.assertEqual(report["drive"]["pending"], 0)
        self.assertEqual((report["photos"]["pending"], report["photos"]["albums"]), (0, 0))

        # A new Final that Google Photos already holds leaves only the albums behind.
        self.edit(1, "DSC00001-Edit2.jpg", tint=60)
        self.web.hold(self.shoot["path"] / "DSC00001-Edit2.jpg")
        self.library.rescan(self.shoot["id"])
        photos = self.check()["photos"]
        self.assertEqual((photos["pending"], photos["albums"]), (0, 2))
        self.run_steps({"step": "photos"})
        self.assertEqual(self.ask("GET", "/api/sync")[1]["report"]["photos"]["albums"], 0)

    def test_restores_missing_files_only_when_asked(self) -> None:
        self.connect_google()
        self.library.set_final(self.shoot["id"], self.photo("DSC00001")["id"], "DSC00001.JPG")
        self.app.drive.backup()
        lost = self.shoot["path"] / "DSC00001.JPG"
        lost.chmod(0o666)
        content = lost.read_bytes()
        lost.unlink()

        def download(file_id, path, **_):
            shutil.copyfile(self.temp / "2026-07 NYC.zip", path)
            return self.cloud[file_id]

        self.app.drive._download = download
        self.check()
        [folders] = self.run_steps({"step": "folders"})
        self.assertEqual(folders["result"]["counts"], {"missing": 1})
        self.assertFalse(lost.exists())
        [restored] = self.run_steps({"step": "restore"})
        self.assertEqual(restored["result"]["restored"], 1)
        self.assertEqual(lost.read_bytes(), content)
        self.assertEqual(self.ask("GET", "/api/sync")[1]["report"]["library"]["missing"], 0)

    def test_updates_backup_zips_on_a_connected_drive(self) -> None:
        self.library.set_final(self.shoot["id"], self.photo("DSC00001")["id"], "DSC00001.JPG")
        disk = self.temp / "disk"
        (disk / "Kira Backups").mkdir(parents=True)
        self.plugged[str(disk)] = "Backup"
        self.assertEqual(self.check()["drives"]["found"][0]["backups"], [{"all_jpegs": False, "behind": 1}])
        with patch("kira.archives.shutil.disk_usage", return_value=SimpleNamespace(total=10**9, free=10**9)):
            [outcome] = self.run_steps({"step": "backup", "path": str(disk), "all_jpegs": False})
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["result"]["written"], 1)
        report = self.ask("GET", "/api/sync")[1]["report"]
        self.assertEqual(report["drives"]["found"][0]["backups"], [{"all_jpegs": False, "behind": 0}])

        # Kira writes to drives it offered, not to any path a request names.
        [refused] = self.run_steps({"step": "backup", "path": str(self.temp), "all_jpegs": False})
        self.assertIn("no longer connected", refused["error"])

    def test_a_failed_step_does_not_stop_the_next(self) -> None:
        card = self.card()
        self.edit(1, "DSC00001-Edit.jpg")
        self.check()
        self.plugged.clear()  # pulled out in the meantime
        card_step = {"step": "card", "path": card, "shoot_name": "Boston"}
        outcomes = self.run_steps(card_step, {"step": "folders"})
        self.assertIn("no longer plugged in", outcomes[0]["error"])
        self.assertIsNone(self.library.find_shoot("Boston"))
        self.assertEqual(outcomes[1]["result"]["counts"], {"edit": 1})

    def test_refuses_steps_it_does_not_know_or_cannot_name(self) -> None:
        card = {"step": "card", "path": self.card(), "shoot_name": " "}
        for steps in (None, [], "drive", [{"step": "run"}], [{}], [card]):
            self.assertEqual(self.ask("POST", "/api/sync/run", {"steps": steps})[0], 400, steps)

    def test_stopping_ends_the_work_underneath_and_claims_nothing(self) -> None:
        self.connect_google()
        reading, seen = threading.Event(), []

        def scan(progress, cancelled):
            reading.set()
            seen.append(cancelled.wait(10))
            return []

        self.web.library_items = scan
        status, task = self.ask("POST", "/api/sync/check")
        self.assertEqual(status, 202)
        self.assertTrue(reading.wait(10))
        busy = self.ask("GET", "/api/sync")[1]
        self.assertEqual((busy["task"]["id"], busy["busy"]["photos"]["kind"]), (task["id"], "gphotos-scan"))
        self.assertEqual(self.ask("POST", "/api/sync/check")[1]["id"], task["id"])  # one check at a time
        self.assertEqual(self.ask("POST", "/api/sync/run", {"steps": [{"step": "folders"}]})[0], 409)
        self.ask("POST", f"/api/tasks/{task['id']}/cancel")
        self.assertEqual(self.finish((202, task))["state"], "cancelled")
        self.assertEqual(seen, [True])
        view = self.ask("GET", "/api/sync")[1]
        self.assertEqual((view["checked_at"], view["busy"], view["task"]), ("", {}, None))
        self.assertNotIn("photos", view["report"])

    def test_stopping_a_card_import_keeps_what_was_filed_and_the_rest_for_later(self) -> None:
        card = Path(self.card())
        for number in range(10, 60):
            make_photo(
                card / "DCIM" / f"DSC000{number}.JPG", taken=f"2026:07:02 10:00:{number}", seed=number, size=(200, 420)
            )
        real, seen = self.library.ingest_file, []

        def ingest(*args, **kwargs):
            seen.append(args[0].name)
            if len(seen) == 3:
                self.ask("POST", f"/api/tasks/{task['id']}/cancel")
                time.sleep(0.5)  # the stop reaches the import through the run waiting for it
            return real(*args, **kwargs)

        gate = threading.Event()
        with patch.object(self.library, "ingest_file", side_effect=lambda *a, **k: gate.wait(10) and ingest(*a, **k)):
            step = {"step": "card", "path": str(card), "shoot_name": "Boston"}
            reply = self.ask("POST", "/api/sync/run", {"steps": [step, {"step": "folders"}]})
            task = reply[1]
            gate.set()
            self.assertEqual(self.finish(reply)["state"], "cancelled")
        view = self.ask("GET", "/api/sync")[1]
        self.assertEqual([item["step"] for item in view["outcomes"]], ["card"])
        self.assertLess(len(seen), 20)
        self.assertEqual(len(self.library.find_shoot("Boston")["photos"]), len(seen))
        self.assertEqual(list((self.temp / "Library" / ".kira-staging").iterdir()), [])
        [entry] = self.check()["drives"]["found"]
        self.assertEqual(entry["photos"]["new"], 52 - len(seen))

    def test_drive_work_never_overlaps_whichever_starts_first(self) -> None:
        self.connect_google()
        go = threading.Event()
        self.addCleanup(go.set)
        drive = self.app.drive
        drive.check = drive.backup = drive.restore = lambda task: go.wait(10)
        starts = (self.app.start_drive_check, self.app.start_drive_backup, self.app.start_drive_restore)
        for first, second in itertools.permutations(starts, 2):
            with self.subTest(first=first.__name__, second=second.__name__):
                running = first()
                with self.assertRaises(KiraError) as refused:
                    second()
                self.assertEqual(refused.exception.status, 409)
                self.assertEqual(first()["id"], running["id"])
                go.set()
                self.assertTrue(self.app.tasks.tasks[running["id"]].ended.wait(10))
                go.clear()
        self.app.start_drive_backup()
        self.assertIn("Already running", self.check()["drive"]["error"])

    def test_a_second_import_is_refused_and_leaves_no_empty_shoot(self) -> None:
        card, folder = self.card(), self.temp / "phone"
        make_photo(folder / "IMG_0001.JPG", taken=TAKEN.format(7), seed=7)
        steps = {"steps": [{"step": "card", "path": card, "shoot_name": "From the card"}]}
        real, reading, go = self.library.import_folder, threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def held(*args, **kwargs):
            reading.set()
            go.wait(10)
            return real(*args, **kwargs)

        def import_from(source, name):
            return self.ask("POST", "/api/import", {"source": str(source), "shoot_name": name})

        with patch.object(self.library, "import_folder", side_effect=held):
            first = import_from(folder, "From the phone")
            self.assertTrue(reading.wait(10))
            status, refused = import_from(card, "Refused")
            self.assertEqual((status, refused["error"]), (409, "Already running: Import phone. Wait for it to finish."))
            self.finish(self.ask("POST", "/api/sync/run", steps))
            [outcome] = self.ask("GET", "/api/sync")[1]["outcomes"]
            self.assertEqual(outcome["error"], refused["error"])
            names = {shoot["name"] for shoot in self.library.shoots.values()}
            self.assertEqual(names, {"2026-07 NYC", "From the phone"})
            go.set()
            self.assertEqual(self.finish(first)["result"]["counts"], {"new": 1})

            reading.clear()
            go.clear()
            run = self.ask("POST", "/api/sync/run", steps)
            self.assertTrue(reading.wait(10))
            self.assertEqual(import_from(folder, "Refused")[0], 409)
            self.assertIsNone(self.library.find_shoot("Refused"))
            go.set()
            self.finish(run)
        [outcome] = self.ask("GET", "/api/sync")[1]["outcomes"]
        self.assertEqual(outcome["result"]["counts"], {"new": 2})

    def test_an_import_from_its_own_page_can_be_stopped_and_picked_up_again(self) -> None:
        folder = self.temp / "phone"
        for number in range(10, 40):
            make_photo(folder / f"IMG_00{number}.JPG", taken=f"2026:07:02 10:00:{number}", seed=number, size=(200, 420))
        real, seen, go = self.library.ingest_file, [], threading.Event()

        def ingest(*args, **kwargs):
            go.wait(10)
            seen.append(args[0].name)
            if len(seen) == 3:
                self.ask("POST", f"/api/tasks/{task['id']}/cancel")
            return real(*args, **kwargs)

        body = {"source": str(folder), "shoot_name": "Boston"}
        with patch.object(self.library, "ingest_file", side_effect=ingest):
            reply = self.ask("POST", "/api/import", body)
            task = reply[1]
            go.set()
            self.assertEqual(self.finish(reply)["state"], "cancelled")
        self.assertLess(len(seen), 20)
        self.assertEqual(len(self.library.find_shoot("Boston")["photos"]), len(seen))
        self.assertEqual(list((self.temp / "Library" / ".kira-staging").iterdir()), [])
        again = self.finish(self.ask("POST", "/api/import", body))["result"]
        self.assertEqual(again["counts"], {"duplicate": len(seen), "new": 30 - len(seen)})


class FinalsCheckTest(SyncTest):
    def test_tells_finals_google_photos_lost_from_ones_never_sent(self) -> None:
        self.connect_google()
        for stem in ("DSC00001", "DSC00002"):
            self.library.set_final(self.shoot["id"], self.photo(stem)["id"], f"{stem}.JPG")
        first = self.shoot["path"] / "DSC00001.JPG"
        record = self.photo("DSC00001")["files"][0]
        self.app.photos.state.execute(
            "INSERT INTO gphotos_uploads VALUES (?,?,?,?)",
            (record["sha256"], "item", None, "2026-07-01T00:00:00+00:00"),
        )
        facts = self.app.photos.check_finals(Task("check", "check"))
        self.assertEqual((facts["finals"], facts["pending"], facts["unconfirmed"]), (2, 1, 1))
        # Google needs a while to show a new upload, which is not the same as having lost it.
        self.app.photos.state.execute("UPDATE gphotos_uploads SET uploaded_at=?", (utc_now(),))
        facts = self.app.photos.check_finals(Task("check", "check"))
        self.assertEqual((facts["pending"], facts["indexing"], facts["unconfirmed"]), (1, 1, 0))
        self.web.held[google_hash_of(first)] = {"media_key": "m", "dedup_key": "d"}
        facts = self.app.photos.check_finals(Task("check", "check"))
        self.assertEqual((facts["pending"], facts["unconfirmed"], facts["albums"]), (1, 0, 2))
        self.assertEqual(self.web.albums, {})


if __name__ == "__main__":
    unittest.main()
