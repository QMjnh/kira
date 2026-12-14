"""The migration script turns folders without a manifest into shoots."""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

from test_library_api import make_photo

from kira.errors import KiraError
from kira.library import MANIFEST_NAME, Library

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_old_folders.py"
spec = importlib.util.spec_from_file_location("migrate_old_folders", SCRIPT)
migrate_old_folders = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate_old_folders)


class MigrateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="kira-test-"))
        self.root = self.temp / "Library"
        self.root.mkdir()
        self.library = Library(self.temp / "data", self.root)

    def tearDown(self) -> None:
        self.library.close()
        for path in self.temp.rglob("*"):
            if path.is_file():
                path.chmod(0o666)
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_folder_copied_in_by_hand_becomes_a_shoot_where_it_is(self) -> None:
        folder = self.root / "2026" / "Sydney"
        make_photo(folder / "DSC07297.JPG", taken="2026:12:04 21:26:00", seed=1)
        make_photo(folder / "DSC07298.JPG", taken="2026:12:04 22:33:00", seed=2)
        shutil.copy(folder / "DSC07297.JPG", folder / "DSC07297 copy.JPG")

        plan = migrate_old_folders.old_folders(self.library)
        self.assertEqual(plan, [(folder, "2026", "Sydney")])
        report = migrate_old_folders.migrate(self.library, *plan[0])

        self.assertTrue(report["in_place"])
        self.assertEqual(report["counts"], {"new": 2, "duplicate": 1})
        self.assertEqual(report["failed"], [])
        self.assertTrue((folder / MANIFEST_NAME).exists())
        self.assertTrue((folder / "DSC07297.JPG").exists())
        self.assertTrue((folder / "DSC07298.JPG").exists())
        self.assertFalse((folder / "DSC07297 copy.JPG").exists())

        # The shoot survives a reopen, and the script has nothing left to do.
        self.library.open(self.root)
        [shoot] = self.library.shoots.values()
        self.assertEqual((shoot["year"], shoot["name"], len(shoot["photos"])), ("2026", "Sydney", 2))
        self.assertEqual(migrate_old_folders.old_folders(self.library), [])

    def test_a_folder_that_is_already_a_shoot_is_never_adopted(self) -> None:
        self.library.create_shoot("Sydney", "2026")
        with self.assertRaises(KiraError):
            self.library.create_shoot("Sydney", "2026", adopt=True)


if __name__ == "__main__":
    unittest.main()
