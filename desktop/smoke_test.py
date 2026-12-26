"""Install, use, update and remove Kira the way a user would: ``python desktop/smoke_test.py``.

It needs a PC without Kira, such as GitHub's build machines, and ``desktop/build/Kira-Setup.exe`` from build.py.
Settings go to a temporary folder. The Start menu entry and the list of installed apps are the real ones.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALLER = HERE / "build" / "Kira-Setup.exe"
ADDRESS = "http://127.0.0.1:8787"
SHORTCUT = Path(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs", "Kira.lnk")
MOST_ON_DISK = 25e6

temp = Path(tempfile.mkdtemp(prefix="kira-smoke-")).resolve()
program = temp / "Program Files" / "Kira"
profile = temp / "profile"
system = Path(os.environ["SystemRoot"], "System32")
# Nothing but Windows itself on PATH, so a Python installed on this PC cannot help.
environment = {**os.environ, "LOCALAPPDATA": str(profile), "PATH": str(system)}


def ask(path: str, body: object = None, *, token: str = "") -> bytes:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(ADDRESS + path, data=data, headers={"X-Kira-Token": token})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read()


def bootstrap() -> dict | None:
    try:
        return json.loads(ask("/api/bootstrap"))
    except OSError:
        return None


def wait(what: str, ready: Callable, seconds: float = 90):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := ready():
            print(f"ok    {what}", flush=True)
            return value
        time.sleep(0.25)
    log = profile / "Kira" / "logs" / "kira.log"
    raise SystemExit(f"FAIL  {what}\n{log.read_text(encoding='utf-8') if log.exists() else 'no log'}")


def check(what: str, passed: object) -> None:
    wait(what, lambda: passed, 0.1)


def setup(*options: str) -> None:
    command = [INSTALLER, "/VERYSILENT", "/SUPPRESSMSGBOXES", f"/DIR={program}", f"/LOG={temp / 'setup.log'}", *options]
    code = subprocess.run(command, env=environment, timeout=300).returncode
    if code:
        raise SystemExit(f"FAIL  the installer ended with {code}\n{(temp / 'setup.log').read_text(errors='replace')}")


def on_disk(folder: Path) -> int:
    """What the files really take up, after Windows compressed them."""
    size_of = ctypes.WinDLL("kernel32").GetCompressedFileSizeW
    size_of.argtypes, size_of.restype = (wintypes.LPCWSTR, ctypes.c_void_p), wintypes.DWORD
    return sum(size_of(str(path), None) for path in folder.rglob("*") if path.is_file())


def use(kira: dict) -> None:
    """Import a picture and look at it, which takes the database, the image library and the web page."""
    token, photos = kira["token"], temp / "photos"
    photos.mkdir()
    shutil.copyfile(HERE.parent / "media" / "kira_banner.png", photos / "banner.png")
    check("the page loads", b"<title>Kira</title>" in ask("/"))
    ask("/api/library/root", {"path": str(temp / "Library")}, token=token)
    task = json.loads(ask("/api/import", {"source": str(photos), "shoot_name": "2026-12 Test"}, token=token))
    done = wait(
        "a picture is imported",
        lambda: (state := json.loads(ask(f"/api/tasks/{task['id']}", token=token)))["state"] != "running" and state,
    )
    check("without problems", done["state"] == "done" and done["result"]["counts"] == {"new": 1})
    shoot = done["result"]["shoot_id"]
    photo = json.loads(ask(f"/api/shoots/{shoot}", token=token))["photos"][0]
    preview = ask(f"/api/shoots/{shoot}/photos/{photo['id']}/{photo['cover']}/preview", token=token)
    check("it has a preview", preview.startswith(b"\xff\xd8\xff"))


def connect_google(token: str) -> None:
    """Only as far as the address of Google's sign-in page, where people use their own account."""
    if not (program / "app" / "google-oauth-client.json").exists():
        print("--    built without a Google client", flush=True)
        return
    for service in ("drive", "photos"):
        url = json.loads(ask("/api/google/connect", {"service": service}, token=token))["url"]
        check(f"Google {service} asks for a sign-in and no file", url.startswith("https://accounts.google.com/"))


def main() -> None:
    if bootstrap() or SHORTCUT.exists():
        raise SystemExit("Kira is already on this PC. Quit and remove it first.")

    # Some people keep Kira's settings on another drive through a link.
    elsewhere = temp / "other drive"
    elsewhere.mkdir()
    profile.mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", profile / "Kira", elsewhere], check=True, stdout=subprocess.DEVNULL)

    setup()
    check("it installs without asking anything", (program / "Kira.exe").exists() and SHORTCUT.exists())
    print(f"      {on_disk(program) / 1e6:.1f} MB on disk", flush=True)
    check("Windows compressed the files", on_disk(program) < MOST_ON_DISK)

    subprocess.Popen([program / "Kira.exe"], env=environment)
    started = time.monotonic()
    kira = wait("it starts without Python on this PC", bootstrap)
    print(f"      after {time.monotonic() - started:.1f} s", flush=True)
    check("with its data in the Windows profile", Path(kira["data_dir"]).samefile(profile / "Kira" / "data"))
    use(kira)
    connect_google(kira["token"])

    stale = program / "app" / "stale.txt"
    stale.write_text("left over from an older version", encoding="utf-8")
    setup("/RELAUNCH")
    again = wait(
        "an update closes Kira and opens it again",
        lambda: (now := bootstrap()) and now["launch"] != kira["launch"] and now,
    )
    check("without leaving old files behind", not stale.exists())
    check("the settings are still there", again["token"] == kira["token"] and not again["suggested_library"])

    in_use = (profile / "Kira" / "webview" / "in use.txt").open("w", encoding="utf-8")
    log = temp / "uninstall.log"
    uninstall = [program / "unins000.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES", f"/LOG={log}"]
    subprocess.run(uninstall, env=environment, timeout=300)
    wait("removing it closes Kira and deletes it", lambda: not bootstrap() and not program.exists())
    time.sleep(1)  # the cache comes after the program, and a file in it is still open
    in_use.close()
    # It goes on in the background, and what happens to the settings comes last.
    wait("the uninstaller finishes", lambda: "Log closed." in log.read_text(encoding="utf-8", errors="replace"))
    check("also from the Start menu", not SHORTCUT.exists())
    check("with its browser cache, even when that is in use for a moment", not (profile / "Kira" / "webview").exists())
    check(
        "but keeps the settings and the photos",
        (profile / "Kira/data/config.json").exists() and (temp / "Library").exists(),
    )
    check("and the way to them", (profile / "Kira" / "data").resolve() == elsewhere / "data")
    for path in temp.rglob("*"):
        if path.is_file():
            path.chmod(0o666)  # the library protects its photos
    shutil.rmtree(temp, ignore_errors=True)
    print("Kira installs, works, updates and goes away again")


if __name__ == "__main__":
    sys.exit(main())
