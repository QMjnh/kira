"""What the Windows desktop app relies on: where data lives, one Kira at a time, a clean stop, iPad access."""

from __future__ import annotations

import os
import shutil
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kira import library
from kira.errors import KiraError
from kira.main import build_server, running_version
from kira.writer import WriterLease


class TempFolderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="kira-app-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)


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
