"""Unit and end-to-end HTTP tests for non-destructive Quick Edit and JPEG export."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path

from PIL import Image

from kira import quick_edit
from kira.api import APP_ROOT, KiraHTTPServer
from kira.app import KiraApp
from kira.errors import KiraError
from kira.main import STATIC_ROOT
from kira.metadata import read_metadata


def make_quadrant_photo(path: Path, *, taken: str = "2026:07:01 10:00:00", size: tuple[int, int] = (400, 300)) -> Path:
    """Create a JPEG with distinct colored quadrants so rotation/crop/brightness are verifiable."""
    w, h = size
    image = Image.new("RGB", (w, h), (100, 100, 100))
    for y in range(h):
        for x in range(w):
            if x < w // 2 and y < h // 2:
                image.putpixel((x, y), (180, 40, 40))  # top-left: red
            elif x >= w // 2 and y < h // 2:
                image.putpixel((x, y), (40, 180, 40))  # top-right: green
            elif x < w // 2 and y >= h // 2:
                image.putpixel((x, y), (40, 40, 180))  # bottom-left: blue
            else:
                image.putpixel((x, y), (160, 160, 40))  # bottom-right: yellow
    exif = Image.Exif()
    exif[0x010F] = "SONY"
    exif[0x0110] = "ILCE-7M4"
    exif.get_ifd(0x8769)[0x9003] = taken
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "JPEG", quality=95, exif=exif.tobytes())
    return path


class QuickEditCoreTest(unittest.TestCase):
    def test_normalize_identity_and_clamping(self) -> None:
        self.assertIsNone(quick_edit.normalize_quick_edit(None))
        self.assertIsNone(quick_edit.normalize_quick_edit({}))
        self.assertIsNone(quick_edit.normalize_quick_edit({"brightness": 0, "rotate90": 360}))

        norm = quick_edit.normalize_quick_edit(
            {
                "brightness": 150,
                "contrast": -200,
                "rotate90": -90,
                "angle": 80,
                "shear_x": -50,
                "shear_y": 50,
                "crop": {"x": 0.9, "y": 0.1, "w": 0.5, "h": 0.5},
            }
        )
        self.assertIsNotNone(norm)
        assert norm is not None
        self.assertEqual(norm["brightness"], 100)
        self.assertEqual(norm["contrast"], -100)
        self.assertEqual(norm["rotate90"], 270)
        self.assertEqual(norm["angle"], 45)
        self.assertEqual(norm["shear_x"], -30)
        self.assertEqual(norm["shear_y"], 30)
        self.assertLessEqual(norm["crop"]["x"] + norm["crop"]["w"], 1.0001)
        self.assertGreaterEqual(norm["crop"]["w"], quick_edit.MIN_CROP_SIZE)

        with self.assertRaises(KiraError):
            quick_edit.normalize_quick_edit({"brightness": "bright"})
        with self.assertRaises(KiraError):
            quick_edit.normalize_quick_edit({"brightness": True})

    def test_apply_rotation_crop_brightness_and_shear(self) -> None:
        image = Image.new("RGB", (200, 100), (0, 0, 0))
        # Mark top-left quadrant red (100, 20, 20).
        for y in range(50):
            for x in range(100):
                image.putpixel((x, y), (100, 20, 20))

        # 90° clockwise rotation turns 200x100 into 100x200 and moves top-left red to top-right.
        rotated = quick_edit.apply_quick_edit(image, {"rotate90": 90})
        self.assertEqual(rotated.size, (100, 200))
        self.assertGreater(rotated.getpixel((80, 20))[0], 90)
        self.assertLess(rotated.getpixel((20, 20))[0], 10)

        # Cropping to top-left half returns 100x50 red image.
        cropped = quick_edit.apply_quick_edit(image, {"crop": {"x": 0, "y": 0, "w": 0.5, "h": 0.5}})
        self.assertEqual(cropped.size, (100, 50))
        self.assertEqual(cropped.getpixel((50, 25)), (100, 20, 20))

        # Brightness +50 doubles channel values (+1 EV).
        bright = quick_edit.apply_quick_edit(image, {"brightness": 50})
        self.assertEqual(bright.getpixel((20, 20)), (200, 40, 40))

        # Combined straighten + shear + the crop inscribedCrop in quick_edit.js gives produces non-blank interior pixels.
        inscribed = {"x": 0.02853, "y": 0.02853, "w": 0.94293, "h": 0.94293}
        warped = quick_edit.apply_quick_edit(
            Image.new("RGB", (200, 100), (220, 120, 60)), {"angle": 10, "shear_x": 12, "shear_y": -8, "crop": inscribed}
        )
        # Every corner pixel should match the fill color (not the dark background (16, 21, 18)).
        for px, py in [(2, 2), (warped.width - 3, 2), (2, warped.height - 3), (warped.width - 3, warped.height - 3)]:
            r, g, b = warped.getpixel((px, py))
            self.assertGreater(r, 180)
            self.assertGreater(g, 90)


class QuickEditApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="kira-qe-"))
        self.data = self.temp / "data"
        self.library_root = self.temp / "Library"
        self.card = self.temp / "card" / "DCIM"
        self.app = KiraApp(self.data, APP_ROOT)
        self.server = KiraHTTPServer(("127.0.0.1", 0), self.app, STATIC_ROOT)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.token = self.request("GET", "/api/bootstrap")["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for path in self.temp.rglob("*"):
            if path.is_file():
                path.chmod(0o666)
        shutil.rmtree(self.temp, ignore_errors=True)

    def request(self, method: str, path: str, body: object = None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if getattr(self, "token", None):
            request.add_header("X-Kira-Token", self.token)
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read()
            if response.headers.get("Content-Type", "").startswith("application/json"):
                return json.loads(payload)
            return payload

    def import_photo(self) -> tuple[str, dict]:
        self.request("POST", "/api/library/root", {"path": str(self.library_root)})
        make_quadrant_photo(self.card / "DSC00001.JPG", size=(400, 300))
        task = self.request("POST", "/api/import", {"source": str(self.card), "shoot_name": "2026-07 Test"})
        for _ in range(200):
            status = self.request("GET", f"/api/tasks/{task['id']}")
            if status["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(status["state"], "done")
        shoot_id = status["result"]["shoot_id"]
        shoot = self.request("GET", f"/api/shoots/{shoot_id}")
        return shoot_id, shoot["photos"][0]

    def test_static_quick_edit_script_is_served(self) -> None:
        script = self.request("GET", "/quick_edit.js")
        self.assertIn(b"KiraQuickEdit", script)

    def test_quick_edit_persists_renders_preview_and_resets(self) -> None:
        shoot_id, photo = self.import_photo()
        photo_id = photo["id"]
        name = photo["cover"]

        self.assertIsNone(photo["quick_edit"])
        self.assertEqual(photo["quick_edit_hash"], "")

        # Save non-destructive quick edit: rotate 90° CW, crop top half, brighten.
        adjustments = {
            "brightness": 35,
            "contrast": 10,
            "rotate90": 90,
            "angle": 2.5,
            "shear_x": -5,
            "shear_y": 3,
            "crop": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.5},
        }
        updated = self.request(
            "POST", f"/api/shoots/{shoot_id}/quick-edit", {"photo_id": photo_id, "quick_edit": adjustments}
        )
        self.assertIsNotNone(updated["quick_edit"])
        qe_hash = updated["quick_edit_hash"]
        self.assertEqual(len(qe_hash), 12)

        # Persisted in _kira.json manifest and returned by shoot view.
        shoot_after = self.request("GET", f"/api/shoots/{shoot_id}")
        self.assertEqual(shoot_after["photos"][0]["quick_edit_hash"], qe_hash)
        manifest_path = self.library_root / "2026" / "2026-07 Test" / "_kira.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["photos"][0]["quick_edit"]["brightness"], 35)

        # Base preview keeps original 400x300 landscape aspect.
        base_bytes = self.request("GET", f"/api/shoots/{shoot_id}/photos/{photo_id}/{name}/preview?size=1600")
        with Image.open(BytesIO(base_bytes)) as base_img:
            self.assertEqual(base_img.size, (400, 300))

        # Quick-edited preview rotates 90° (300x400) and crops top half (300x200).
        qe_bytes = self.request(
            "GET", f"/api/shoots/{shoot_id}/photos/{photo_id}/{name}/preview?size=1600&qe={qe_hash}"
        )
        with Image.open(BytesIO(qe_bytes)) as qe_img:
            self.assertEqual(qe_img.size, (300, 200))

        # Resetting to null removes quick_edit cleanly.
        cleared = self.request("POST", f"/api/shoots/{shoot_id}/quick-edit", {"photo_id": photo_id, "quick_edit": None})
        self.assertIsNone(cleared["quick_edit"])
        self.assertEqual(cleared["quick_edit_hash"], "")

    def test_save_quick_edit_creates_readonly_edit_version_and_clears_draft(self) -> None:
        shoot_id, photo = self.import_photo()
        photo_id = photo["id"]
        name = photo["cover"]
        adjustments = {
            "brightness": 30,
            "contrast": 0,
            "rotate90": 90,
            "angle": 0,
            "shear_x": 0,
            "shear_y": 0,
            "crop": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0},
        }
        # First save a draft, then bake it as an edit.
        self.request("POST", f"/api/shoots/{shoot_id}/quick-edit", {"photo_id": photo_id, "quick_edit": adjustments})
        saved = self.request(
            "POST",
            f"/api/shoots/{shoot_id}/quick-edit/save",
            {"photo_id": photo_id, "quick_edit": adjustments, "source": name},
        )
        self.assertEqual(saved["role"], "edit")
        self.assertEqual(saved["file"], "DSC00001_edit1.jpg")
        self.assertIsNone(saved["photo"]["quick_edit"])
        self.assertEqual(saved["photo"]["final"], "DSC00001_edit1.jpg")

        # Verify the baked file on disk has rotated dimensions and preserved capture metadata.
        edit_path = self.library_root / "2026" / "2026-07 Test" / "DSC00001_edit1.jpg"
        self.assertTrue(edit_path.is_file())
        with Image.open(edit_path) as edit_img:
            self.assertEqual(edit_img.size, (300, 400))
        meta = read_metadata(edit_path)
        self.assertEqual(meta["capture_time"], "2026:07:01 10:00:00")
        self.assertEqual(meta["model"], "ILCE-7M4")
        self.assertEqual(meta["software"], "Kira Quick Edit")

        # Original remains untouched.
        orig_path = self.library_root / "2026" / "2026-07 Test" / "DSC00001.JPG"
        with Image.open(orig_path) as orig_img:
            self.assertEqual(orig_img.size, (400, 300))

        # Rejecting empty adjustment on save returns 400.
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.request(
                "POST",
                f"/api/shoots/{shoot_id}/quick-edit/save",
                {"photo_id": photo_id, "quick_edit": {}, "source": name},
            )
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
