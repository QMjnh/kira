"""What the Windows desktop app relies on: where data lives, one Kira at a time, a clean stop, mobile access."""

from __future__ import annotations

import ctypes
import http.client
import importlib.util
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kira import library, paths
from kira.api import KiraHTTPServer
from kira.app import KiraApp
from kira.errors import KiraError
from kira.google_auth import GoogleAuth
from kira.main import STATIC_ROOT, build_server, running_version
from kira.paths import APP_ROOT
from kira.tasks import TaskRunner
from kira.winshell import KEEP_STATE, SYSTEM_BUSY
from kira.writer import WriterLease


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def call(port: int, method: str, path: str, body: object = None, token: str = "", host: str = "127.0.0.1"):
    connection = http.client.HTTPConnection(host, port, timeout=10)
    try:
        headers = {"X-Kira-Token": token} if token else {}
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class TempFolderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="kira-app-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)

    def older_kira(self) -> Path:
        """A stopped source copy with a library chosen and Google credentials beside its working folder."""
        checkout = self.temp / "old copy"
        app = KiraApp(checkout / "kira-data", APP_ROOT)
        app.set_library_root(str(self.temp / "Library"))
        app.library.create_shoot("2026-07 NYC")
        app.close()
        (checkout / paths.CLIENT_FILE).write_text('{"installed": {"client_id": "own"}}', encoding="utf-8")
        return checkout


class InstalledProcessTest(TempFolderTest):
    """Runs Kira the way the desktop app does: no console, its own profile, stopped by closing stdin."""

    def setUp(self) -> None:
        super().setUp()
        self.profile = self.temp / "profile"
        self.port = free_port()

    def start(self, *arguments: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, str(APP_ROOT / "server.py"), "--port", str(self.port), "--no-open", *arguments],
            env={**os.environ, "LOCALAPPDATA": str(self.profile), "KIRA_LAUNCH": "this one"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdin.close)
        return process

    def start_app(self) -> tuple[subprocess.Popen, dict]:
        process = self.start("--installed", "--stop-with-stdin", "--host", "127.0.0.1")
        return process, self.wait_for(lambda state: True)

    def wait_for(self, ready) -> dict:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                state = call(self.port, "GET", "/api/bootstrap")[1]
                if ready(state):
                    return state
            except OSError:
                pass
            time.sleep(0.1)
        self.fail("Kira did not answer")

    def test_keeps_data_in_the_profile_logs_problems_and_stops_with_its_parent(self) -> None:
        process, state = self.start_app()
        data = self.profile / "Kira" / "data"
        self.assertEqual(Path(state["data_dir"]), data)
        self.assertTrue(state["installed"])
        self.assertFalse(state["network"])
        self.assertEqual(state["launch"], "this one")
        self.assertEqual(call(self.port, "GET", "/api/library?token=not-the-token")[0], 401)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as dropped:
            dropped.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))  # close with a reset

        process.stdin.close()
        self.assertEqual(process.wait(timeout=15), 0)
        WriterLease(data).close()  # the working folder is free again
        text = (self.profile / "Kira" / "logs" / "kira.log").read_text(encoding="utf-8")
        self.assertIn("started at", text)
        self.assertIn("Stopping Kira", text)
        self.assertIn("/api/library?token=[redacted]", text)
        self.assertNotIn("not-the-token", text)
        self.assertNotIn("/api/bootstrap", text)  # requests that worked stay out of the file
        self.assertNotIn("Traceback", text)

    def test_a_second_kira_on_the_port_says_so_instead_of_sharing_it(self) -> None:
        self.start_app()
        second = self.start("--data-dir", str(self.temp / "other"))
        self.assertEqual(second.wait(timeout=20), 1)
        self.assertIn(b"is already running at http://127.0.0.1", second.stdout.read())

    def test_without_a_console_only_problems_reach_the_app_that_started_it(self) -> None:
        with socket.socket() as other:
            other.bind(("127.0.0.1", self.port))
            other.listen()
            arguments = ["kira", "--installed", "--no-open", "--port", str(self.port)]
            code = f"import sys; sys.stdout = None; sys.argv = {arguments!r}; from kira.main import main; main()"
            result = subprocess.run(
                [sys.executable, "-c", code],
                cwd=APP_ROOT,
                env={**os.environ, "LOCALAPPDATA": str(self.profile)},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                capture_output=True,
                timeout=30,
            )
        self.assertEqual(result.returncode, 1)
        lines = result.stderr.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith(f"Kira could not start: Another program is using port {self.port}."))

    def test_carries_on_from_an_older_copy_and_remembers_it(self) -> None:
        checkout = self.older_kira()
        process, state = self.start_app()
        status, reply = call(self.port, "POST", "/api/data-folder", {"path": str(checkout)}, state["token"])
        self.assertEqual((status, Path(reply["data_dir"])), (200, checkout / "kira-data"))

        state = self.wait_for(lambda state: state["data_dir"] == reply["data_dir"])
        overview = call(self.port, "GET", "/api/library", token=state["token"])[1]
        self.assertTrue(overview["configured"])
        self.assertEqual([shoot["name"] for shoot in overview["shoots"]], ["2026-07 NYC"])
        self.assertTrue((checkout / "kira-data" / paths.CLIENT_FILE).is_file())

        process.stdin.close()
        self.assertEqual(process.wait(timeout=15), 0)
        self.assertEqual(self.start_app()[1]["data_dir"], reply["data_dir"])


class WorkingFolderTest(TempFolderTest):
    def setUp(self) -> None:
        super().setUp()
        environment = patch.dict(os.environ, {"LOCALAPPDATA": str(self.temp / "profile")})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_missing_adopted_folder_is_an_error_not_a_fresh_start(self) -> None:
        checkout = self.older_kira()
        paths.adopt_data_dir(str(checkout / "kira-data"), self.temp / "current")
        self.assertEqual(paths.installed_data_dir(), checkout / "kira-data")
        checkout.rename(self.temp / "unplugged")
        with self.assertRaisesRegex(KiraError, "not available"):
            paths.installed_data_dir()

    def test_refuses_folders_that_are_not_kiras_or_are_in_use(self) -> None:
        checkout = self.older_kira()
        for wrong in (self.temp, self.temp / "nowhere", "kira-data", ""):
            with self.assertRaisesRegex(KiraError, "not a Kira working folder"):
                paths.adopt_data_dir(str(wrong), self.temp / "current")
        lease = WriterLease(checkout / "kira-data")
        self.addCleanup(lease.close)
        with self.assertRaisesRegex(KiraError, "stop it first"):
            paths.adopt_data_dir(str(checkout), self.temp / "current")
        self.assertEqual(paths.installed_data_dir(), self.temp / "profile" / "Kira" / "data")

    def test_google_credentials_in_the_working_folder_win_over_the_program_folder(self) -> None:
        data, program = self.temp / "data", self.temp / "program"
        for folder in (data, program):
            folder.mkdir()
            (folder / paths.CLIENT_FILE).write_text(json.dumps({"client_id": folder.name}), encoding="utf-8")
        with patch.dict(os.environ, {"KIRA_GOOGLE_CLIENT_ID": ""}):
            self.assertEqual(GoogleAuth(data, program)._client()["client_id"], "data")
            (data / paths.CLIENT_FILE).unlink()
            self.assertEqual(GoogleAuth(data, program)._client()["client_id"], "program")


class BuiltInGoogleClientTest(TempFolderTest):
    """The installer brings Kira's own Google client, so nobody has to make one."""

    def setUp(self) -> None:
        super().setUp()
        spec = importlib.util.spec_from_file_location("kira_build", APP_ROOT / "desktop" / "build.py")
        self.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.build)
        self.program = self.temp / "Kira" / "app"
        self.program.mkdir(parents=True)
        for change in (
            patch.object(self.build, "FILES", self.temp / "Kira"),
            patch.object(self.build, "REPO", self.temp),
            patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT": "", "KIRA_GOOGLE_CLIENT_ID": ""}),
        ):
            change.start()
            self.addCleanup(change.stop)

    def test_people_can_connect_without_a_file_of_their_own(self) -> None:
        google = {"client_id": "kira", "client_secret": "public", "project_id": "private-name"}
        os.environ["GOOGLE_OAUTH_CLIENT"] = json.dumps({"installed": google})
        self.build.add_google_client(required=True)
        auth = GoogleAuth(self.temp / "data", self.program)
        self.assertEqual(auth._client(), {"client_id": "kira", "client_secret": "public"})
        self.assertIn("client_id=kira&", auth.start("http://127.0.0.1:8787/", "drive"))
        self.assertNotIn("private-name", (self.program / paths.CLIENT_FILE).read_text(encoding="utf-8"))

    def test_a_release_is_never_built_without_it(self) -> None:
        with self.assertRaisesRegex(SystemExit, "needs Kira's Google client"):
            self.build.add_google_client(required=True)
        self.build.add_google_client(required=False)
        self.assertEqual(list(self.program.iterdir()), [])

    def test_refuses_anything_but_a_desktop_client(self) -> None:
        for wrong in ("not json", "[]", '{"web": {"client_id": "a", "client_secret": "b"}}', '{"installed": {}}'):
            os.environ["GOOGLE_OAUTH_CLIENT"] = wrong
            with self.assertRaisesRegex(SystemExit, "Desktop app client"):
                self.build.add_google_client(required=False)


@unittest.skipUnless(os.name == "nt", "one port cannot be open to this PC and the network separately elsewhere")
class NetworkAccessTest(TempFolderTest):
    """Another loopback address stands in for the local network, so tests never open a real port to it."""

    NETWORK = "127.0.0.2"

    def setUp(self) -> None:
        super().setUp()
        address = patch("kira.api.NETWORK_ADDRESS", self.NETWORK)
        address.start()
        self.addCleanup(address.stop)
        self.app = KiraApp(self.temp / "data", APP_ROOT)
        self.server = KiraHTTPServer(("127.0.0.1", 0), self.app, STATIC_ROOT)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def switch(self, enabled: object) -> tuple[int, dict]:
        return call(self.port, "POST", "/api/network", {"enabled": enabled}, self.app.token)

    def test_only_this_pc_can_connect_until_ipad_access_is_turned_on(self) -> None:
        with self.assertRaises(OSError):
            call(self.port, "GET", "/api/system", host=self.NETWORK)

        self.assertEqual((self.switch(True)[1]["network"], self.app.network_enabled), (True, True))
        self.assertEqual(call(self.port, "GET", "/api/system", host=self.NETWORK)[0], 200)
        self.assertEqual(self.switch(True)[0], 200)  # already on

        kept_open = http.client.HTTPConnection(self.NETWORK, self.port, timeout=10)
        self.addCleanup(kept_open.close)
        kept_open.request("GET", "/api/system")
        kept_open.getresponse().read()

        self.assertEqual((self.switch(False)[1]["network"], self.app.network_enabled), (False, False))
        kept_open.request("GET", "/api/system")
        self.assertEqual(kept_open.getresponse().status, 503)
        with self.assertRaises(OSError):
            call(self.port, "GET", "/api/system", host=self.NETWORK)
        self.assertEqual(call(self.port, "GET", "/api/system")[0], 200)

    def test_a_port_taken_on_the_network_is_reported_and_leaves_access_off(self) -> None:
        with socket.socket() as other:
            other.bind((self.NETWORK, self.port))
            other.listen()
            status, reply = self.switch(True)
        self.assertEqual(status, 409)
        self.assertIn("Another program", reply["error"])
        self.assertFalse(self.app.network_enabled)
        self.assertEqual(self.switch("yes")[0], 400)

    def test_settings_from_before_the_switch_keep_the_ipad_connected(self) -> None:
        config = self.temp / "older" / "config.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"token": "t" * 32}), encoding="utf-8")
        app = KiraApp(config.parent, APP_ROOT)
        self.addCleanup(app.close)
        self.assertTrue(app.network_enabled)


class StartupTest(TempFolderTest):
    def test_a_port_used_by_another_program_is_explained_and_frees_the_folder(self) -> None:
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            with self.assertRaisesRegex(KiraError, f"using port {port}"):
                build_server("127.0.0.1", port, self.temp / "data")
        WriterLease(self.temp / "data").close()
        self.assertIsNone(running_version(port))


@unittest.skipUnless(os.name == "nt", "Windows power management")
class KeepAwakeTest(unittest.TestCase):
    def test_the_pc_stays_awake_for_tasks_except_the_recurring_background_check(self) -> None:
        def state(_task: object) -> int:
            # Setting the state returns the one before it.
            return ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(KEEP_STATE)) & 0xFFFFFFFF

        runner = TaskRunner()
        for awake, expected in ((True, KEEP_STATE | SYSTEM_BUSY), (False, KEEP_STATE)):
            task = runner.start("test", "Test", state, awake=awake)
            while (view := runner.get(task["id"]))["state"] == "running":
                time.sleep(0.01)
            self.assertEqual((view["state"], view["result"]), ("done", expected))


WINDOWS_PLAYS_VIDEO = Path(os.environ.get("SystemRoot", ""), "System32", "mfplat.dll").exists()  # not every edition


@unittest.skipUnless(WINDOWS_PLAYS_VIDEO and library.av, "needs Windows with video support, and PyAV to make a clip")
class WindowsVideoFrameTest(TempFolderTest):
    def test_windows_supplies_an_upright_frame_without_pyav(self) -> None:
        av = library.av
        clip = self.temp / "tall clip.mp4"
        with av.open(str(clip), "w") as container:
            stream = container.add_stream("mpeg4", rate=10)
            stream.width, stream.height, stream.pix_fmt = 240, 320, "yuv420p"
            image = library.Image.new("RGB", (240, 320), (30, 30, 200))
            image.paste((200, 30, 30), (0, 0, 240, 160))
            for _ in range(12):
                container.mux(stream.encode(av.VideoFrame.from_image(image)))
            container.mux(stream.encode())
        with patch.object(library, "av", None):
            frame = library.Library._video_frame(clip)
            self.assertEqual(frame.size, (240, 320))
            red, _, blue = frame.getpixel((120, 20))
            self.assertGreater(red, blue)
            red, _, blue = frame.getpixel((120, 300))
            self.assertGreater(blue, red)
            clip.write_bytes(b"not a video")
            with self.assertRaises(OSError):
                library.Library._video_frame(clip)


if __name__ == "__main__":
    unittest.main()
