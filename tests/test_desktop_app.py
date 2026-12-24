"""What the Windows desktop app relies on: where data lives, one Kira at a time, a clean stop, iPad access."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from kira import library
from kira.api import APP_ROOT, KiraHTTPServer
from kira.app import KiraApp
from kira.errors import KiraError
from kira.main import STATIC_ROOT, build_server, running_version
from kira.writer import WriterLease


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


@unittest.skipUnless(os.name == "nt" and library.av, "needs Windows, and PyAV to make a clip")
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
