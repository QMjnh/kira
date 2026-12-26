"""Build Kira's Windows installer: ``python desktop/build.py`` writes ``desktop/build/Kira-Setup.exe``.

It needs Windows, the .NET SDK and any Python 3.11 or later. What ships is not taken from this PC: Python and its
packages are downloaded, and every download is pinned by its SHA-256 below.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

from kira import APP_VERSION  # noqa: E402

BUILD = HERE / "build"
DOWNLOADS = BUILD / "downloads"
FILES = BUILD / "Kira"  # what gets installed

PYTHON = (
    "https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip",
    "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964",
)
# requirements.txt and what those packages need, plus pi-heif, which opens iPhone photos.
WHEELS = {
    "pillow-13.0.0-cp314-cp314-win_amd64.whl": "f7cbb7a64e7ec664775195e4f81923bc8a93d9451b963f844e59118f63147a7a",
    "pi_heif-1.4.0-cp314-cp314-win_amd64.whl": "743b971b9c0d35be8435702443596e3e9280084e68fc8d5c4de4b31fb12a1417",
    "requests-2.32.5-py3-none-any.whl": "2462f94637a34fd532264295e186976db0f5d453d1cdd31473c85a6a161affb6",
    "certifi-2026.7.22-py3-none-any.whl": "62f22742b58a1a33014a2b6b706588a8d7e2a88ae7bd1a6ebe8c992928483775",
    "charset_normalizer-3.5.1-py3-none-any.whl": "6df0ec430f9a831772c23ca5a224cba36517a58a84bb32c32bb59a9fa67c47f6",
    "idna-3.18-py3-none-any.whl": "7f952cbe720b688055e3f87de14f5c3e5fdaa8bc3928985c4077ca689de849a2",
    "urllib3-2.7.0-py3-none-any.whl": "9fb4c81ebbb1ce9531cce37674bbc6f1360472bc18ca9a553ede278ef7276897",
    "qrcode-8.2-py3-none-any.whl": "16e64e0716c14960108e85d853062c9e8bba5ca8252c0b4d0231b9df4060ff4f",
    "websocket_client-1.9.2-py3-none-any.whl": "e1a673830a9c7bfa47b1cd3d5e4178f4c9651d80a4eab02c9c23a1c3ec6250ce",
}
INNO_SETUP = (
    "https://github.com/jrsoftware/issrc/releases/download/is-7_1_1/innosetup-7.1.1-x64.exe",
    "8a5a6711c3766a6e5fb74f280ba0e3551e719ce94538d901fdbd1f8f9920b3f0",
)

GOOGLE_CLIENT = "google-oauth-client.json"

APP = ("kira", "web", "vendor", "server.py", "LICENSE", "media/kira_light.png", "media/kira_k_light.png")
SHELL = (
    "Kira.exe",
    "Kira.exe.config",
    "Microsoft.Web.WebView2.Core.dll",
    "Microsoft.Web.WebView2.WinForms.dll",
    "WebView2Loader.dll",
    "WebView2-LICENSE.txt",
)

# Left out to keep the download small. ``check`` proves that Kira does without them.
UNUSED_PYTHON = (
    "python.exe python.cat python3.dll libtommath.dll winsound.pyd _asyncio.pyd _multiprocessing.pyd _overlapped.pyd"
    " _remote_debugging.pyd _wmi.pyd _zoneinfo.pyd _zstd.pyd"
).split()
UNUSED_STDLIB = (
    "_pydatetime. _pydecimal. _pyrepl/ asyncio/ cProfile. ctypes/macholib/ curses/ dbm/ doctest. ensurepip/ ftplib."
    " idlelib/ imaplib. mailbox. multiprocessing/ optparse. pdb. pickletools. poplib. profile. profiling/ pstats."
    " pydoc. pydoc_data/ rlcompleter. smtplib. sqlite3/dump. tabnanny. tarfile. tomllib/ trace. turtle. turtledemo/"
    " unittest/ venv/ wsgiref/ xmlrpc/ zoneinfo/"
).split()
UNUSED_PACKAGES = (
    "PIL/_avif.* PIL/_imagingft.* PIL/_imagingmorph.* PIL/_imagingtk.* PIL/ImageFont.py PIL/ImageTk.py PIL/*.pyi"
    " qrcode/tests/*.py websocket/tests/*.py websocket/tests/data/*"
).split()


def download(url: str, sha256: str) -> Path:
    path = DOWNLOADS / url.rsplit("/", 1)[1]
    if not path.exists():
        print(f"Downloading {path.name}")
        DOWNLOADS.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url) as source, path.open("wb") as target:
            shutil.copyfileobj(source, target)
    return verified(path, sha256)


def verified(path: Path, sha256: str) -> Path:
    if hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
        path.unlink()
        raise SystemExit(f"{path.name} does not have the expected SHA-256")
    return path


def download_wheel(name: str, sha256: str) -> Path:
    """PyPI's file addresses contain a hash of their own, so pip looks them up."""
    if not (DOWNLOADS / name).exists():
        print(f"Downloading {name}")
        project, version, python, abi, platform = name.removesuffix(".whl").split("-")
        run(
            [sys.executable, "-m", "pip", "download", f"{project}=={version}", "--no-deps", "--quiet"]
            + ["--disable-pip-version-check", "--only-binary=:all:", f"--implementation={python[:2]}", f"--abi={abi}"]
            + ["--python-version=314", f"--platform={platform}", f"--dest={DOWNLOADS}"]
        )
    return verified(DOWNLOADS / name, sha256)


def run(command: list, **options) -> None:
    subprocess.run(list(map(str, command)), check=True, **options)


def add_app() -> None:
    for name in APP:
        source, target = REPO / name, FILES / "app" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(source, target)


def add_google_client(required: bool) -> None:
    """Kira's registration with Google, so people only have to sign in. It gives no access to anyone's account.

    Anyone can read it out of the app, which Google expects of desktop apps. This repository is public though, so
    it comes from the GOOGLE_OAUTH_CLIENT variable or an ignored file in the checkout.
    """
    text, file = os.environ.get("GOOGLE_OAUTH_CLIENT", ""), REPO / GOOGLE_CLIENT
    if not text and file.exists():
        text = file.read_text(encoding="utf-8")
    if not text:
        if required:
            raise SystemExit("A release needs Kira's Google client in GOOGLE_OAUTH_CLIENT")
        print("No Google client: people would have to add their own")
        return
    try:
        client = json.loads(text)["installed"]
        client = {key: client[key] for key in ("client_id", "client_secret")}
    except (ValueError, KeyError, TypeError):
        raise SystemExit("The Google client is not the JSON file of a Desktop app client") from None
    (FILES / "app" / GOOGLE_CLIENT).write_text(json.dumps({"installed": client}), encoding="utf-8")


def add_python() -> None:
    """Python with only what Kira uses, and everything compiled ahead so the first start is quick."""
    python, packages = FILES / "python", FILES / "site-packages"
    with zipfile.ZipFile(download(*PYTHON)) as archive:
        archive.extractall(python)
    for name, sha256 in WHEELS.items():
        with zipfile.ZipFile(download_wheel(name, sha256)) as archive:
            archive.extractall(packages)
    for library in packages.glob("*.data/platlib/*"):
        shutil.move(library, packages / library.name)
    for folder in packages.glob("*.data"):
        shutil.rmtree(folder)
    for pattern in UNUSED_PACKAGES:
        for path in packages.glob(pattern):
            path.unlink()

    stdlib = next(python.glob("python3*.zip"))
    next(python.glob("*._pth")).write_text(f"{stdlib.name}\n.\n..\\site-packages\n..\\app\n", encoding="utf-8")
    compile_all = [python / "python.exe", "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash"]
    run([*compile_all, FILES / "app", packages])

    # Not compressed here, since the installer and then Windows do that better.
    trimmed = stdlib.with_suffix(".new")
    with zipfile.ZipFile(stdlib) as source, zipfile.ZipFile(trimmed, "w", zipfile.ZIP_STORED) as target:
        for name in source.namelist():
            if not name.startswith(tuple(UNUSED_STDLIB)):
                target.writestr(name, source.read(name))
    trimmed.replace(stdlib)


def check() -> None:
    """Import everything Kira can need with the trimmed Python, before python.exe itself goes."""
    modules = [
        ".".join(path.relative_to(REPO).with_suffix("").parts)
        for path in sorted((REPO / "kira").glob("*.py"))
        if path.stem != "__init__"
    ]
    modules += "encodings.idna email.parser html.parser _strptime qrcode.image.svg gpwc.client gpwc.payloads".split()
    modules += [f"PIL.{name}ImagePlugin" for name in ("Gif", "Jpeg", "Mpo", "Png", "Tiff", "WebP")]
    for name in UNUSED_PYTHON:
        if name != "python.exe":
            (FILES / "python" / name).unlink()
    code = f"import {', '.join(modules)}; assert '.heic' in PIL.Image.registered_extensions()"
    run([FILES / "python" / "python.exe", "-c", code])
    (FILES / "python" / "python.exe").unlink()


def add_shell() -> None:
    run(["dotnet", "build", HERE, "-c", "Release", "-nologo", "-v", "quiet"])
    for name in SHELL:
        shutil.copyfile(HERE / "bin" / "Release" / "net48" / name, FILES / name)


def make_installer() -> Path:
    compiler = BUILD / "inno-setup"
    if not compiler.exists():
        setup = download(*INNO_SETUP)
        run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/CURRENTUSER", "/PORTABLE=1", f"/DIR={compiler}"])
    run(
        [compiler / "ISCC.exe", "/Q", f"/DVersion={APP_VERSION}", f"/DFiles={FILES}", f"/DOutput={BUILD}"]
        + [HERE / "setup.iss"]
    )
    return BUILD / "Kira-Setup.exe"


def size(path: Path) -> str:
    files = [path] if path.is_file() else [item for item in path.rglob("*") if item.is_file()]
    return f"{sum(item.stat().st_size for item in files) / 1e6:.1f} MB"


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Kira's Windows installer")
    parser.add_argument("--release", metavar="TAG", default="", help="Build the release for this version tag")
    release = parser.parse_args().release
    if release and release != f"v{APP_VERSION}":
        raise SystemExit(f"The tag is {release}, but kira/__init__.py says {APP_VERSION}")

    if FILES.exists():
        shutil.rmtree(FILES)
    add_app()
    add_google_client(required=bool(release))
    add_python()
    check()
    add_shell()
    installer = make_installer()
    print(f"Kira {APP_VERSION}: {size(FILES)} of files, {size(installer)} installer at {installer}")
    print(f"SHA-256 {hashlib.sha256(installer.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
