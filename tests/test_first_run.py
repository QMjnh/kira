"""Setting Kira up for the first time: what it asks for, and what it leaves off until someone wants it."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_desktop_app import TempFolderTest, call

from kira import google_auth
from kira.api import KiraHTTPServer
from kira.app import KiraApp
from kira.google_auth import DRIVE_SCOPE, PHOTOS_APPEND_SCOPE, GoogleError
from kira.main import STATIC_ROOT
from kira.paths import APP_ROOT


class FirstRunTest(TempFolderTest):
    def setUp(self) -> None:
        super().setUp()
        client = patch.dict(os.environ, {"KIRA_GOOGLE_CLIENT_ID": "client", "KIRA_GOOGLE_CLIENT_SECRET": "secret"})
        client.start()
        self.addCleanup(client.stop)
        self.app = KiraApp(self.temp / "data", APP_ROOT)
        self.server = KiraHTTPServer(("127.0.0.1", 0), self.app, STATIC_ROOT)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        return call(self.port, method, path, body, self.app.token)


class GoogleConsentTest(FirstRunTest):
    def consent(self, service: str) -> dict[str, str]:
        """What Kira's link asks Google for."""
        status, reply = self.ask("POST", "/api/google/connect", {"service": service})
        self.assertEqual(status, 200, reply)
        return {key: values[0] for key, values in parse_qs(urlsplit(reply["url"]).query).items()}

    def answer(self, asked: dict[str, str], *granted: str) -> str:
        token = {"access_token": "token", "refresh_token": "refresh", "expires_in": 3600, "scope": " ".join(granted)}
        with patch.object(google_auth, "request_json", return_value=token):
            return self.app.auth.finish("code", asked["state"])

    def test_each_service_asks_only_for_its_own_permission(self) -> None:
        asked = self.consent("drive")
        self.assertEqual(asked["scope"], DRIVE_SCOPE)
        self.assertEqual(asked["redirect_uri"], f"http://127.0.0.1:{self.port}/")
        self.assertEqual(self.answer(asked, DRIVE_SCOPE), "Google Drive")
        account = self.ask("GET", "/api/google/status")[1]["account"]
        self.assertEqual(
            account, {"configured": True, "connected": True, "signed_out": False, "drive": True, "photos": False}
        )
        self.assertEqual(self.app.auth.access_token(DRIVE_SCOPE), "token")
        with self.assertRaisesRegex(GoogleError, "Connect Google Photos"):
            self.app.auth.access_token(PHOTOS_APPEND_SCOPE)

        # The next sign-in replaces the first, so it asks for both or Drive would be lost.
        asked = self.consent("photos")
        self.assertEqual(asked["scope"].split(), [DRIVE_SCOPE, PHOTOS_APPEND_SCOPE])
        self.assertEqual(self.answer(asked, DRIVE_SCOPE, PHOTOS_APPEND_SCOPE), "Google Photos")
        status = self.ask("GET", "/api/google/status")[1]
        self.assertTrue(status["drive"]["connected"] and status["photos"]["upload_connected"])
        self.assertEqual(self.ask("POST", "/api/google/connect", {})[0], 400)

    def test_an_unticked_permission_is_explained_and_keeps_what_was_connected(self) -> None:
        self.answer(self.consent("drive"), DRIVE_SCOPE)
        with self.assertRaisesRegex(GoogleError, "Google Photos was left unticked"):
            self.answer(self.consent("photos"), DRIVE_SCOPE)
        self.assertEqual(self.app.auth.status()["drive"], True)

    def test_a_sign_in_google_ended_asks_for_the_same_again(self) -> None:
        self.answer(self.consent("photos"), DRIVE_SCOPE, PHOTOS_APPEND_SCOPE)
        with patch.object(google_auth.time, "time", return_value=time.time() + 7200):
            with patch.object(google_auth, "request_json", side_effect=GoogleError("Could not reach Google")):
                self.assertRaisesRegex(GoogleError, "reach", self.app.auth.access_token, DRIVE_SCOPE)
            self.assertTrue(self.app.auth.status()["drive"])  # being offline is not being signed out
            with patch.object(google_auth, "request_json", side_effect=GoogleError("invalid_grant", 400)):
                self.assertRaisesRegex(GoogleError, "signed Kira out", self.app.auth.access_token, DRIVE_SCOPE)
        status = self.app.auth.status()
        self.assertEqual((status["signed_out"], status["connected"], status["drive"]), (True, False, False))
        asked = self.consent("drive")
        self.assertEqual(asked["scope"].split(), [DRIVE_SCOPE, PHOTOS_APPEND_SCOPE])
        self.answer(asked, DRIVE_SCOPE, PHOTOS_APPEND_SCOPE)
        self.assertTrue(self.app.auth.status()["photos"])

    def test_older_sign_ins_with_more_permissions_keep_working(self) -> None:
        older = f"{DRIVE_SCOPE} {PHOTOS_APPEND_SCOPE} https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
        self.answer(self.consent("drive"), *older.split())
        self.assertEqual(self.app.auth.status()["photos"], True)
        self.assertEqual(self.consent("drive")["scope"].split(), [DRIVE_SCOPE, PHOTOS_APPEND_SCOPE])


class PhotosWebSwitchTest(FirstRunTest):
    def test_photos_web_stays_off_until_asked_for_and_signs_out_when_turned_off(self) -> None:
        self.assertFalse(self.ask("GET", "/api/bootstrap")[1]["photos_web"])
        self.assertTrue(self.ask("POST", "/api/photos/web", {"enabled": True})[1]["photos_web"])
        self.app.web.session_path.write_text("{}", encoding="utf-8")
        self.assertEqual(self.ask("POST", "/api/photos/web", {"enabled": "no"})[0], 400)
        self.assertTrue(self.app.web.session_path.exists())
        self.assertFalse(self.ask("POST", "/api/photos/web", {"enabled": False})[1]["photos_web"])
        self.assertFalse(self.app.web.session_path.exists())
        self.assertFalse(json.loads(self.app.config_path.read_text(encoding="utf-8"))["photos_web"])

    def test_settings_from_before_the_switch_keep_photos_web(self) -> None:
        older = self.temp / "older"
        older.mkdir()
        (older / "config.json").write_text(json.dumps({"token": "t" * 32}), encoding="utf-8")
        app = KiraApp(older, APP_ROOT)
        self.addCleanup(app.close)
        self.assertTrue(app.photos_web_enabled)


if __name__ == "__main__":
    unittest.main()
